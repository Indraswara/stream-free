"""Netflix-styled libmpv playback view preserving all stream & OSC reliability."""

import os
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from . import api, imaging, store
from .feeder import Feeder
from .mpris import MprisService
from .mpv import (
    MPV_END_FILE_REASON_EOF,
    MPV_END_FILE_REASON_ERROR,
    MPV_EVENT_CLIENT_MESSAGE,
    MPV_EVENT_END_FILE,
    MPV_EVENT_FILE_LOADED,
    Mpv,
)

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OSC_SCRIPT = os.path.join(APP_DIR, "assets", "idlix_osc.lua")
MAX_SUBTITLE_BYTES = 2 * 1024 * 1024  # Spec limit: 2 MB
MAX_IMPORTED_SUBTITLES = 8  # Spec limit: 8 imported subtitles per viewing
CLAIM_REFRESH_INTERVAL_MS = 180000  # 3 min conservative refresh cadence


def _choose_hwdec():
    override = os.environ.get("IDLIX_HWDEC")
    if override:
        return override
    if os.path.exists("/dev/nvidia0"):
        return "auto-safe"
    return "vaapi,vaapi-copy"


def _resolve_hwdec_setting(setting_val):
    val = str(setting_val or "auto").strip().lower()
    if val in ("auto", ""):
        return _choose_hwdec()
    if val in ("off", "no", "none", "disabled"):
        return "no"
    return val


def _terminate_proc(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
    except Exception:
        pass


def _mint_with_cancel(action, cancel=None, timeout=60):
    """Run the WebKitGTK Turnstile subprocess and terminate it cleanly if cancelled."""
    if cancel is not None and cancel.is_set():
        return None
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "idlix_linux.turnstile", str(action or "play")],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except Exception:
        return None

    deadline = time.monotonic() + max(5.0, float(timeout))
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        if cancel is not None and cancel.is_set():
            _terminate_proc(proc)
            return None
        if time.monotonic() >= deadline:
            _terminate_proc(proc)
            return None
        if cancel is not None:
            if cancel.wait(0.15):
                _terminate_proc(proc)
                return None
        else:
            time.sleep(0.15)

    try:
        out = proc.stdout.read().strip() if proc.stdout else ""
    except Exception:
        out = ""
    if proc.returncode != 0 or not out:
        return None
    return out


class PlayerView:
    """Embedded libmpv video surface with Netflix-style loading/error overlay."""

    def __init__(
        self,
        window,
        client,
        on_leave,
        on_toggle_fullscreen,
        run_bg,
        on_playback_active=None,
    ):
        self.window = window
        self.client = client
        self.on_leave = on_leave
        self.on_toggle_fullscreen = on_toggle_fullscreen
        self.run_bg = run_bg
        self.on_playback_active = on_playback_active

        self.player = None
        self.feeder = None
        self.event_id = None
        self.save_id = None
        self._claim_refresh_id = None
        self._renewal_token = None
        self._qualities = []
        self._active_quality = 0
        self._imported_sub_count = 0
        self._imported_sub_paths = []  # [(filename, label), ...]
        self.fullscreen = False

        self._last_play_args = None
        self._play_meta = None
        self._play_title = ""
        self._playlist = []
        self._playlist_index = -1
        self._pending_subs = []
        self._redeemed_subs = []
        self._pending_resume = 0.0
        self._has_loaded = False
        self._auto_recovered = False
        self._up_next_dismissed = False
        self._skip_intro_done = False
        self._caption_prefs = store.load_caption_prefs()
        self._settings = store.load_settings()

        self._play_gen = 0
        self._play_cancel = None

        self._mpris = MprisService(
            on_play_pause=self._mpris_play_pause,
            on_play=self._mpris_play,
            on_pause=self._mpris_pause,
            on_stop=self.leave,
            on_next=lambda: self._play_adjacent(1),
            on_prev=lambda: self._play_adjacent(-1),
            on_seek=self._mpris_seek,
            on_raise=self._mpris_raise,
        )

        self.widget = self._build()

    # --- UI construction -------------------------------------------------

    def _build(self):
        # EventBox with visible_window=True guarantees an opaque black X11 backdrop
        # so previous Gtk.Stack pages never bleed through behind the video surface.
        page = Gtk.EventBox()
        page.set_visible_window(True)
        page.get_style_context().add_class("player-bg")

        overlay = Gtk.Overlay()
        overlay.get_style_context().add_class("player-bg")

        # Native X11 surface for libmpv wid embedding (no cairo draw handler).
        self.video_area = Gtk.DrawingArea()
        self.video_area.get_style_context().add_class("player-bg")
        self.video_area.set_hexpand(True)
        self.video_area.set_vexpand(True)
        self.video_area.set_can_focus(True)
        overlay.add(self.video_area)

        # Netflix-style centered dark loading / error card.
        self._overlay_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._overlay_box.get_style_context().add_class("player-overlay-card")
        self._overlay_box.set_valign(Gtk.Align.CENTER)
        self._overlay_box.set_halign(Gtk.Align.CENTER)
        self._overlay_box.set_size_request(380, -1)

        kicker_row = Gtk.Box(spacing=6)
        kicker_row.set_halign(Gtk.Align.CENTER)
        mono = Gtk.Label(label="I")
        mono.get_style_context().add_class("billboard-monogram")
        kicker_row.pack_start(mono, False, False, 0)
        kicker = Gtk.Label(label="N O W  P L A Y I N G")
        kicker.get_style_context().add_class("billboard-kicker")
        kicker_row.pack_start(kicker, False, False, 0)
        self._kicker_row = kicker_row
        self._overlay_box.pack_start(kicker_row, False, False, 0)

        self._spinner = Gtk.Spinner()
        self._spinner.set_size_request(36, 36)
        self._spinner.set_halign(Gtk.Align.CENTER)
        self._spinner.set_margin_top(4)
        self._overlay_box.pack_start(self._spinner, False, False, 0)

        self._title_lbl = Gtk.Label(label="")
        self._title_lbl.get_style_context().add_class("row-title")
        self._title_lbl.set_max_width_chars(46)
        self._title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._title_lbl.set_justify(Gtk.Justification.CENTER)
        self._overlay_box.pack_start(self._title_lbl, False, False, 0)

        self._status_lbl = Gtk.Label(label="")
        self._status_lbl.get_style_context().add_class("subtle")
        self._status_lbl.set_line_wrap(True)
        self._status_lbl.set_max_width_chars(42)
        self._status_lbl.set_justify(Gtk.Justification.CENTER)
        self._overlay_box.pack_start(self._status_lbl, False, False, 0)

        self._btn_row = Gtk.Box(spacing=10)
        self._btn_row.set_halign(Gtk.Align.CENTER)
        self._btn_row.set_margin_top(8)

        self._retry_btn = Gtk.Button(label="↻  Retry")
        self._retry_btn.get_style_context().add_class("nf-play")
        self._retry_btn.connect("clicked", self._on_retry)
        self._btn_row.pack_start(self._retry_btn, False, False, 0)

        self._cancel_btn = Gtk.Button(label="Cancel")
        self._cancel_btn.get_style_context().add_class("nf-info")
        self._cancel_btn.connect("clicked", lambda _b: self.leave())
        self._btn_row.pack_start(self._cancel_btn, False, False, 0)

        self._overlay_box.pack_start(self._btn_row, False, False, 0)

        self._overlay_box.set_no_show_all(True)
        self._spinner.set_no_show_all(True)
        self._retry_btn.set_no_show_all(True)
        self._overlay_box.hide()
        overlay.add_overlay(self._overlay_box)

        # Bottom-right Next-Episode Countdown card.
        self._up_next_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._up_next_card.get_style_context().add_class("up-next-card")
        self._up_next_card.set_halign(Gtk.Align.END)
        self._up_next_card.set_valign(Gtk.Align.END)
        self._up_next_card.set_margin_end(28)
        self._up_next_card.set_margin_bottom(92)
        self._up_next_card.set_size_request(290, -1)

        self._up_next_title = Gtk.Label(label="")
        self._up_next_title.get_style_context().add_class("up-next-title")
        self._up_next_title.set_xalign(0.0)
        self._up_next_title.set_max_width_chars(34)
        self._up_next_title.set_ellipsize(Pango.EllipsizeMode.END)
        self._up_next_card.pack_start(self._up_next_title, False, False, 0)

        self._up_next_countdown = Gtk.Label(label="")
        self._up_next_countdown.get_style_context().add_class("subtle")
        self._up_next_countdown.set_xalign(0.0)
        self._up_next_card.pack_start(self._up_next_countdown, False, False, 0)

        up_btns = Gtk.Box(spacing=8)
        self._up_next_play_btn = Gtk.Button(label="▶ Play Now")
        self._up_next_play_btn.get_style_context().add_class("nf-play")
        self._up_next_play_btn.connect("clicked", self._on_up_next_play)
        up_btns.pack_start(self._up_next_play_btn, False, False, 0)

        self._up_next_cancel_btn = Gtk.Button(label="Cancel")
        self._up_next_cancel_btn.get_style_context().add_class("nf-info")
        self._up_next_cancel_btn.connect("clicked", self._on_up_next_cancel)
        up_btns.pack_start(self._up_next_cancel_btn, False, False, 0)
        self._up_next_card.pack_start(up_btns, False, False, 0)

        self._up_next_card.set_no_show_all(True)
        self._up_next_card.hide()
        overlay.add_overlay(self._up_next_card)

        # Bottom-left Skip Intro pill button.
        self._skip_intro_btn = Gtk.Button(label="Skip Intro →")
        self._skip_intro_btn.get_style_context().add_class("skip-intro-btn")
        self._skip_intro_btn.set_halign(Gtk.Align.START)
        self._skip_intro_btn.set_valign(Gtk.Align.END)
        self._skip_intro_btn.set_margin_start(28)
        self._skip_intro_btn.set_margin_bottom(92)
        self._skip_intro_btn.connect("clicked", lambda _b: self._do_skip_intro())
        self._skip_intro_btn.set_no_show_all(True)
        self._skip_intro_btn.hide()
        overlay.add_overlay(self._skip_intro_btn)

        page.add(overlay)
        return page

    # --- overlay helpers -------------------------------------------------

    def _show_loading(self, title, status):
        self._hide_prompt_overlays()
        self._kicker_row.show_all()
        self._title_lbl.set_text(title)
        self._title_lbl.show()
        self._status_lbl.set_text(status)
        self._status_lbl.show()
        self._spinner.show()
        self._spinner.start()
        self._retry_btn.hide()
        self._cancel_btn.set_label("Cancel")
        self._cancel_btn.show()
        self._btn_row.show()
        self._overlay_box.show()

    def _show_error(self, message):
        self._hide_prompt_overlays()
        self._kicker_row.show_all()
        self._spinner.stop()
        self._spinner.hide()
        self._title_lbl.show()
        self._status_lbl.set_text(message)
        self._status_lbl.show()
        self._retry_btn.show()
        self._cancel_btn.set_label("Back")
        self._cancel_btn.show()
        self._btn_row.show()
        self._overlay_box.show()

    def _hide_overlay(self):
        self._spinner.stop()
        self._overlay_box.hide()

    def _hide_prompt_overlays(self):
        if hasattr(self, "_up_next_card"):
            self._up_next_card.hide()
        if hasattr(self, "_skip_intro_btn"):
            self._skip_intro_btn.hide()

    def _on_up_next_play(self, _btn):
        self._up_next_card.hide()
        self._play_adjacent(1)

    def _on_up_next_cancel(self, _btn):
        self._up_next_dismissed = True
        self._up_next_card.hide()

    def _is_episode(self):
        if self._play_meta and self._play_meta.get("contentType") == "episode":
            return True
        if self._playlist and len(self._playlist) > 1:
            return True
        return False

    def _do_skip_intro(self):
        if not (self.player and self.player.handle and self._has_loaded):
            return False
        secs = int(self._settings.get("skip_intro_secs", 85) or 0)
        if secs <= 0:
            return False
        self._skip_intro_done = True
        self._skip_intro_btn.hide()
        self.player.command_async("seek", str(secs), "relative")
        self.player.command_async("show-text", f"Skipped {secs}s", "2000")
        return True

    def _next_episode_item(self):
        if not self._playlist:
            return None, -1
        nxt = self._playlist_index + 1
        while 0 <= nxt < len(self._playlist):
            item = self._playlist[nxt]
            if item.get("has_video", True):
                return item, nxt
            nxt += 1
        return None, -1

    def _has_next_episode(self):
        item, _ = self._next_episode_item()
        return item is not None

    def _has_prev_episode(self):
        if not self._playlist:
            return False
        prev = self._playlist_index - 1
        while prev >= 0:
            if self._playlist[prev].get("has_video", True):
                return True
            prev -= 1
        return False

    def _update_prompt_overlays(self):
        if not (self.player and self.player.handle and self._has_loaded):
            self._hide_prompt_overlays()
            return
        pos = self.player.get_double("time-pos", 0.0)
        dur = self.player.get_double("duration", 0.0)

        # Skip Intro pill: visible during 5s..240s of an episode.
        skip_secs = int(self._settings.get("skip_intro_secs", 85) or 0)
        if (
            self._is_episode()
            and not self._skip_intro_done
            and skip_secs > 0
            and 5.0 <= pos <= 240.0
        ):
            self._skip_intro_btn.show()
        else:
            self._skip_intro_btn.hide()

        # Up Next countdown card: last 30s of episode when autoplay_next enabled.
        nxt_item, _ = self._next_episode_item()
        remaining = dur - pos
        if (
            self._settings.get("autoplay_next", True)
            and not self._up_next_dismissed
            and nxt_item is not None
            and dur > 60
            and 0 < remaining <= 30.0
        ):
            meta = nxt_item.get("meta") or {}
            ep_num = meta.get("episodeNumber")
            ep_name = nxt_item.get("title") or meta.get("title") or "Next Episode"
            if ep_num is not None:
                heading = f"Up Next: E{ep_num} · {ep_name}"
            else:
                heading = f"Up Next: {ep_name}"
            self._up_next_title.set_text(heading)
            self._up_next_countdown.set_text(f"Starting in {max(1, int(round(remaining)))}s")
            self._up_next_card.show_all()
        else:
            self._up_next_card.hide()

    # --- MPRIS callbacks -------------------------------------------------

    def _mpris_play_pause(self):
        if self.player and self.player.handle and self._has_loaded:
            self.player.command_async("cycle", "pause")
            self._sync_mpris()

    def _mpris_play(self):
        if self.player and self.player.handle and self._has_loaded:
            self.player.set_flag("pause", False)
            self._sync_mpris(playing=True)

    def _mpris_pause(self):
        if self.player and self.player.handle and self._has_loaded:
            self.player.set_flag("pause", True)
            self._sync_mpris(playing=False)

    def _mpris_seek(self, delta_s):
        if self.player and self.player.handle and self._has_loaded:
            self.player.command_async("seek", f"{float(delta_s):.2f}", "relative")

    def _mpris_raise(self):
        try:
            self.window.present()
        except Exception:
            pass

    def _sync_mpris(self, playing=None):
        if not (self.player and self.player.handle and self._has_loaded):
            return
        if playing is None:
            playing = not self.player.get_flag("pause", False)
        dur = self.player.get_double("duration", 0.0)
        pos = self.player.get_double("time-pos", 0.0)
        self._mpris.update(
            title=self._play_title,
            duration_s=dur,
            playing=playing,
            can_next=self._has_next_episode(),
            can_prev=self._has_prev_episode(),
            position_s=pos,
        )

    # --- public API ------------------------------------------------------

    def play(
        self,
        content_type,
        content_id,
        title,
        meta=None,
        playlist=None,
        playlist_index=-1,
        resume_at=0.0,
    ):
        self._start_play(
            content_type,
            content_id,
            title,
            meta=meta,
            playlist=playlist,
            playlist_index=playlist_index,
            resume_at=resume_at,
            is_recovery=False,
        )

    def _start_play(
        self,
        content_type,
        content_id,
        title,
        meta=None,
        playlist=None,
        playlist_index=-1,
        resume_at=0.0,
        is_recovery=False,
        status_message="Preparing stream…",
    ):
        if not is_recovery:
            self._save_current_progress(sync=True)
        self._teardown_mpv()

        if self._play_cancel:
            self._play_cancel.set()
            self._play_cancel = None

        self._play_gen += 1
        gen = self._play_gen
        cancel = threading.Event()
        self._play_cancel = cancel

        self._settings = store.load_settings()
        self._caption_prefs = store.load_caption_prefs()

        self._last_play_args = (
            content_type,
            content_id,
            title,
            meta,
            playlist,
            playlist_index,
            resume_at,
        )
        self._play_meta = dict(meta) if isinstance(meta, dict) else {
            "contentType": content_type,
            "id": content_id,
            "title": title,
        }
        self._play_title = title
        self._playlist = list(playlist) if playlist else []
        self._playlist_index = playlist_index
        self._pending_subs = []
        self._redeemed_subs = []
        self._pending_resume = float(resume_at or 0.0)
        if not is_recovery:
            self._imported_sub_count = 0
            self._imported_sub_paths = []
            self._auto_recovered = False
        self._up_next_dismissed = False
        self._skip_intro_done = False
        self._qualities = []
        self._active_quality = 0
        self._renewal_token = None
        self._has_loaded = False

        self._show_loading(title, status_message)
        self.window.realize()
        self.video_area.realize()

        def set_status_async(msg):
            def _upd():
                if gen == self._play_gen and not self._has_loaded:
                    self._status_lbl.set_text(msg)
                return False

            GLib.idle_add(_upd)

        def prepare():
            return api.resolve_stream(
                self.client,
                content_type,
                content_id,
                lambda action: _mint_with_cancel(action, cancel),
                on_status=set_status_async,
                cancel=cancel,
            )

        def ok(redeemed):
            if gen != self._play_gen:
                return
            try:
                self._start_playback(redeemed, title, gen)
            except Exception as exc:
                self._teardown_mpv()
                self._show_error(f"Could not start playback: {exc}")

        def err(message):
            if gen != self._play_gen:
                return
            self._show_error(f"Playback failed: {message}")

        self.run_bg(prepare, ok, err)

    def leave(self):
        self._save_current_progress(sync=True)
        store.flush_progress(1.5)
        self._play_gen += 1
        if self._play_cancel:
            self._play_cancel.set()
            self._play_cancel = None
        self._teardown_mpv()
        self._hide_overlay()
        if self.fullscreen:
            self.window.unfullscreen()
        if callable(self.on_leave):
            self.on_leave()

    def stop(self):
        """Clean teardown (safe to call on window destroy)."""
        self._save_current_progress(sync=True)
        store.flush_progress(1.5)
        self._play_gen += 1
        if self._play_cancel:
            self._play_cancel.set()
            self._play_cancel = None
        self._teardown_mpv()

    def sync_fullscreen(self, is_fs):
        self.fullscreen = bool(is_fs)
        if self.player and self.player.handle:
            self.player.set_flag("fullscreen", self.fullscreen)

    def handle_key(self, keyval):
        if keyval == Gdk.KEY_Escape:
            if self.fullscreen:
                if callable(self.on_toggle_fullscreen):
                    self.on_toggle_fullscreen()
            else:
                self.leave()
            return True
        if keyval in (Gdk.KEY_f, Gdk.KEY_F):
            if callable(self.on_toggle_fullscreen):
                self.on_toggle_fullscreen()
            return True
        if keyval == Gdk.KEY_BackSpace:
            self.leave()
            return True

        if not (self.player and self.player.handle and self._has_loaded):
            return False

        if keyval == Gdk.KEY_space:
            self.player.command_async("cycle", "pause")
            self._sync_mpris()
            return True
        if keyval == Gdk.KEY_Right:
            self.player.command_async("seek", "10")
            self.player.command_async("show-text", "+10s", "900")
            return True
        if keyval == Gdk.KEY_Left:
            self.player.command_async("seek", "-10")
            self.player.command_async("show-text", "-10s", "900")
            return True
        if keyval == Gdk.KEY_Up:
            vol = min(100.0, self.player.get_double("volume", 100.0) + 5.0)
            self.player.set_double("volume", vol)
            self.player.command_async("show-text", f"Volume {int(round(vol))}%", "900")
            return True
        if keyval == Gdk.KEY_Down:
            vol = max(0.0, self.player.get_double("volume", 100.0) - 5.0)
            self.player.set_double("volume", vol)
            self.player.command_async("show-text", f"Volume {int(round(vol))}%", "900")
            return True
        if keyval in (Gdk.KEY_m, Gdk.KEY_M):
            self.player.command_async("cycle", "mute")
            return True
        if keyval in (Gdk.KEY_s, Gdk.KEY_S):
            if self._is_episode() and not self._skip_intro_done:
                return self._do_skip_intro()
            return False
        if keyval in (Gdk.KEY_b, Gdk.KEY_B):
            pos = self.player.get_double("time-pos", 0.0)
            if pos >= 1.0 and self._play_meta:
                store.add_scene_bookmark(self._play_meta, pos)
                self.player.command_async(
                    "show-text",
                    f"★ Bookmarked moment at {imaging.fmt_time(pos)}",
                    "2500",
                )
            elif self._play_meta:
                self.player.command_async(
                    "show-text",
                    "Play a moment further to bookmark",
                    "2000",
                )
            return True
        return False

    # --- playback internals ----------------------------------------------

    def _on_retry(self, _btn):
        if not self._last_play_args:
            return
        self.play(*self._last_play_args)

    def _build_script_opts(self):
        has_next = self._has_next_episode()
        has_prev = self._has_prev_episode()
        c = self._caption_prefs
        opts = [
            "idlix_osc-mode=title",
            "idlix_osc-cast_allowed=no",
            "idlix_osc-pip_allowed=no",
            "idlix_osc-follower=no",
            "idlix_osc-subscriber_speeds=yes",
            f"idlix_osc-quality={self._active_quality}",
            f"idlix_osc-has_next={'yes' if has_next else 'no'}",
            f"idlix_osc-has_previous={'yes' if has_prev else 'no'}",
            f"idlix_osc-caption_font={c.get('font', 'sans-serif')}",
            f"idlix_osc-caption_text={c.get('text', '#FFFFFF')}",
            f"idlix_osc-caption_scale={c.get('scale', 100)}",
            f"idlix_osc-caption_color={c.get('color', '#000000')}",
            f"idlix_osc-caption_opacity={c.get('opacity', 55)}",
            f"idlix_osc-caption_position={c.get('position', 0)}",
            f"idlix_osc-caption_latency={c.get('latency', 0)}",
        ]
        return ",".join(opts)

    def _on_feeder_qualities(self, gen, heights, active_height=0):
        def _upd():
            if gen != self._play_gen:
                return False
            self._qualities = list(heights or [])
            if active_height and active_height > 0:
                self._active_quality = int(active_height)
            elif self._qualities and self._active_quality <= 0:
                self._active_quality = self._qualities[-1]
            if self.player and self.player.handle and self._qualities:
                q_str = ",".join(str(q) for q in self._qualities)
                self.player.command_async(
                    "script-message",
                    "idlix-osc-quality",
                    str(self._active_quality or self._qualities[-1]),
                    q_str,
                )
            return False

        GLib.idle_add(_upd)

    def _start_playback(self, redeemed, title, gen):
        self.window.realize()
        self.video_area.realize()
        gdk_win = self.video_area.get_window()
        if gdk_win is None:
            self._show_error("Video surface unavailable.")
            return

        xid = gdk_win.get_xid() if hasattr(gdk_win, "get_xid") else None
        settings = self._settings
        max_quality = int(settings.get("max_quality", 720) or 0)

        self.feeder = Feeder(
            redeemed["url"],
            on_qualities=lambda qs, act=0: self._on_feeder_qualities(gen, qs, act),
            preferred_quality=max_quality,
        )
        self.feeder.start()
        self._redeemed_subs = list(redeemed.get("subtitles") or [])
        self._pending_subs = list(self._redeemed_subs)
        claim_data = redeemed.get("_claim") or {}
        self._renewal_token = (
            claim_data.get("renewalToken")
            or redeemed.get("renewalToken")
            or None
        )

        os.makedirs(store.CACHE_DIR, exist_ok=True)
        mpv_log = os.path.join(store.CACHE_DIR, "mpv.log")

        self.player = Mpv()
        options = [
            ("osc", "no"),
            ("vo", "gpu"),
            ("ao", "pulse,pipewire,alsa"),
            ("hwdec", _resolve_hwdec_setting(settings.get("hwdec", "auto"))),
            ("alang", str(settings.get("audio_lang") or "en")),
            ("demuxer-lavf-o", "extension_picky=0"),
            ("msg-level", "all=warn"),
            ("log-file", mpv_log),
            ("keep-open", "no"),
            ("stop-screensaver", "yes"),
            ("keepaspect-window", "yes"),
            ("hidpi-window-scale", "yes"),
            ("cursor-autohide", "1500"),
            ("input-vo-keyboard", "yes"),
            ("force-media-title", title),
            ("osd-font", "Plus Jakarta Sans"),
            ("sub-font", "Plus Jakarta Sans"),
            ("sub-font-size", "46"),
            ("sub-border-size", "2.5"),
            ("sub-ass-override", str(settings.get("sub_ass_override") or "strip")),
            ("volume-max", "100"),
            ("hls-bitrate", "max"),
            ("network-timeout", "30"),
            ("cache", "yes"),
            ("demuxer-max-bytes", "64MiB"),
            ("demuxer-max-back-bytes", "16MiB"),
            ("demuxer-readahead-secs", "30"),
        ]
        if settings.get("volume_boost"):
            options.append(("volume-gain", "6.0206"))
        if xid is not None:
            options.insert(0, ("wid", str(xid)))
            options.append(("gpu-api", "opengl"))
            options.append(("gpu-context", "x11egl"))
        else:
            options.append(("gpu-context", "auto"))
        for name, value in options:
            self.player.set_option(name, value)
        if os.path.isdir(imaging.FONT_DIR):
            self.player.set_option("osd-fonts-dir", imaging.FONT_DIR)
            self.player.set_option("sub-fonts-dir", imaging.FONT_DIR)
        if os.path.exists(OSC_SCRIPT):
            self.player.set_option("scripts", OSC_SCRIPT)
            self.player.set_option("script-opts", self._build_script_opts())

        try:
            self.player.initialize()
        except Exception as e:
            self._teardown_mpv()
            self._show_error(f"Could not initialize video player: {e}")
            return

        if xid is not None:
            self.player.set_flag("fullscreen", self.fullscreen)
            self._status_lbl.set_text("Buffering stream…")
        else:
            self._status_lbl.set_text("Playing in external mpv window (Wayland)…")
        self.player.command_async("loadfile", self.feeder.url)
        self.video_area.grab_focus()

        if callable(self.on_playback_active):
            self.on_playback_active(True)
        self._mpris.start()
        self._mpris.update(
            title=title,
            duration_s=0.0,
            playing=True,
            can_next=self._has_next_episode(),
            can_prev=self._has_prev_episode(),
        )

        self.event_id = GLib.timeout_add(80, self._poll_mpv_events)
        self.save_id = GLib.timeout_add(5000, self._periodic_save)
        if self._renewal_token:
            self._claim_refresh_id = GLib.timeout_add(
                CLAIM_REFRESH_INTERVAL_MS, self._periodic_claim_refresh
            )

    def _attach_pending_subtitles(self):
        if not self.player or not self.player.handle or not self._pending_subs:
            return
        subs = self._pending_subs
        self._pending_subs = []
        pref_lang = (
            self._settings.get("sub_lang")
            or self._caption_prefs.get("language")
            or "id"
        ).lower()
        enabled = bool(
            self._settings.get("sub_enabled", True)
            and self._caption_prefs.get("enabled", True)
        )

        selected_idx = -1
        if enabled:
            id_candidates = ["id", "in", "ind", "indonesian", "bahasa"]
            pref_candidates = [pref_lang] + (
                id_candidates if pref_lang in id_candidates else []
            )
            for candidate_langs in (
                pref_candidates,
                id_candidates,
                ["en", "eng", "english"],
            ):
                for i, sub in enumerate(subs):
                    lang = str(sub.get("lang") or sub.get("language") or "").lower()
                    lbl = str(sub.get("label") or "").lower()
                    if any(lang == c or c in lbl for c in candidate_langs):
                        selected_idx = i
                        break
                if selected_idx >= 0:
                    break
            if selected_idx < 0:
                selected_idx = 0

        for i, sub in enumerate(subs):
            raw_path = sub.get("path") or sub.get("url")
            if not raw_path:
                continue
            sub_url = raw_path
            if self.feeder and raw_path.startswith(("http://", "https://")):
                sub_url = self.feeder.proxy_url(raw_path, inject_token=False)
            flag = "select" if i == selected_idx else "auto"
            label = sub.get("label") or sub.get("lang") or f"Subtitle {i + 1}"
            lang = sub.get("lang") or sub.get("language") or ""
            if lang:
                self.player.command_async("sub-add", sub_url, flag, label, lang)
            else:
                self.player.command_async("sub-add", sub_url, flag, label)

    def _reattach_imported_subtitles(self):
        if not self.player or not self.player.handle or not self._imported_sub_paths:
            return
        for filename, label in self._imported_sub_paths:
            if os.path.exists(filename):
                self.player.command_async("sub-add", filename, "auto", label)

    def _poll_mpv_events(self):
        if self.player is None or self.player.handle is None:
            return False
        for eid, payload in self.player.poll_events():
            if eid == MPV_EVENT_FILE_LOADED:
                self._has_loaded = True
                self._hide_overlay()
                if self._play_meta:
                    store.record_watched(self._play_meta)
                ass_override = str(self._settings.get("sub_ass_override") or "strip")
                self.player.set_string("sub-ass-override", ass_override)
                if self._qualities:
                    q_str = ",".join(str(q) for q in self._qualities)
                    self.player.command_async(
                        "script-message",
                        "idlix-osc-quality",
                        str(self._active_quality or self._qualities[-1]),
                        q_str,
                    )
                self._attach_pending_subtitles()
                self._reattach_imported_subtitles()
                if self._pending_resume > 1.0:
                    target = self._pending_resume
                    self._pending_resume = 0.0
                    self.player.command_async("seek", str(target), "absolute")
                    self.player.command_async(
                        "show-text",
                        f"Resumed from {imaging.fmt_time(target)}",
                        "2500",
                    )
                self._sync_mpris()
            elif eid == MPV_EVENT_END_FILE and payload:
                reason = payload.get("reason")
                if reason == MPV_END_FILE_REASON_ERROR:
                    pos = self.player.get_double("time-pos", 0.0) if self.player else 0.0
                    if self._last_play_args and pos > 1.0:
                        args = list(self._last_play_args)
                        args[6] = pos
                        self._last_play_args = tuple(args)
                    msg = payload.get("error_string") or "Stream error"
                    self.event_id = None
                    self._show_error(f"Stream ended with error: {msg}")
                    return False
                elif reason == MPV_END_FILE_REASON_EOF:
                    pos = self.player.get_double("time-pos", 0.0) if self.player else 0.0
                    dur = self.player.get_double("duration", 0.0) if self.player else 0.0
                    self.event_id = None
                    if dur > 120 and pos < dur - 35 and not self._auto_recovered and self._last_play_args:
                        self._auto_recovered = True
                        args = list(self._last_play_args)
                        args[6] = max(0.0, pos)
                        self._start_play(
                            *args,
                            is_recovery=True,
                            status_message="Reconnecting stream…",
                        )
                        return False
                    self._save_current_progress(sync=True)
                    if self._play_meta:
                        store.mark_watched(
                            self._play_meta.get("contentType"),
                            self._play_meta.get("id"),
                            series_slug=self._play_meta.get("seriesSlug"),
                            season_number=self._play_meta.get("seasonNumber"),
                            episode_number=self._play_meta.get("episodeNumber"),
                        )
                    if self._settings.get("autoplay_next", True) and self._play_adjacent(1):
                        return False
                    self.leave()
                    return False
            elif eid == MPV_EVENT_CLIENT_MESSAGE and payload:
                self._handle_osc_message(payload)
        self._update_prompt_overlays()
        return True

    def _handle_osc_message(self, args):
        if not args:
            return
        cmd = args[0]
        if cmd == "idlix-back":
            self.leave()
        elif cmd == "idlix-fullscreen":
            if callable(self.on_toggle_fullscreen):
                self.on_toggle_fullscreen()
        elif cmd == "idlix-escape":
            if self.fullscreen:
                if callable(self.on_toggle_fullscreen):
                    self.on_toggle_fullscreen()
            else:
                self.leave()
        elif cmd == "idlix-next":
            self._play_adjacent(1)
        elif cmd == "idlix-previous":
            self._play_adjacent(-1)
        elif cmd == "idlix-quality" and len(args) >= 2:
            self._switch_quality(args[1])
        elif cmd == "idlix-import-subtitle":
            self._import_subtitle_dialog()
        elif cmd == "idlix-caption" and len(args) >= 2:
            field = args[1]
            value = args[2] if len(args) >= 3 else ""
            self._caption_prefs = store.update_caption_pref(field, value)
            if field == "reset" and self.player and self.player.handle:
                c = self._caption_prefs
                self.player.command_async(
                    "script-message",
                    "idlix-remote-captions",
                    str(c["scale"]),
                    c["color"],
                    str(c["opacity"]),
                    str(c["position"]),
                    str(c["latency"]),
                    c["font"],
                    c["text"],
                )

    def _play_adjacent(self, step):
        if not self._playlist:
            return False
        nxt = self._playlist_index + step
        while 0 <= nxt < len(self._playlist):
            item = self._playlist[nxt]
            if item.get("has_video", True):
                self.play(
                    item["content_type"],
                    item["content_id"],
                    item["title"],
                    meta=item["meta"],
                    playlist=self._playlist,
                    playlist_index=nxt,
                )
                return True
            nxt += step
        return False

    def _switch_quality(self, height_str):
        if not (self.player and self.player.handle and self.feeder):
            return
        try:
            height = max(0, int(height_str))
        except Exception:
            return
        if height == self._active_quality:
            return
        self._active_quality = height
        self.feeder.set_quality(height)
        pos = self.player.get_double("time-pos", 0.0)
        if pos > 1.0:
            self._pending_resume = pos
        self._pending_subs = list(self._redeemed_subs)
        self.player.command_async("loadfile", self.feeder.url, "replace")
        q_str = ",".join(str(q) for q in self._qualities)
        self.player.command_async(
            "script-message", "idlix-osc-quality", str(height), q_str
        )
        label = f"{height}p" if height > 0 else "Auto"
        self.player.command_async("show-text", f"Quality: {label}", "2000")

    def _periodic_claim_refresh(self):
        token = self._renewal_token
        if not token or self.player is None or self.player.handle is None:
            return False
        gen = self._play_gen

        def ok(res):
            if gen == self._play_gen and isinstance(res, dict):
                new_tok = res.get("renewalToken")
                if new_tok:
                    self._renewal_token = new_tok

        def err(_msg):
            # Best-effort renewal; never interrupt active playback.
            pass

        self.run_bg(lambda: self.client.refresh_claim(token), ok, err)
        return True

    def _import_subtitle_dialog(self):
        if not self.player or not self.player.handle:
            return
        if self._imported_sub_count >= MAX_IMPORTED_SUBTITLES:
            self.player.command_async(
                "show-text",
                f"Subtitle limit reached (max {MAX_IMPORTED_SUBTITLES} files)",
                "3000",
            )
            return
        dialog = Gtk.FileChooserDialog(
            title="Import Subtitle",
            parent=self.window,
            action=Gtk.FileChooserAction.OPEN,
        )
        dialog.add_buttons(
            Gtk.STOCK_CANCEL,
            Gtk.ResponseType.CANCEL,
            Gtk.STOCK_OPEN,
            Gtk.ResponseType.OK,
        )
        flt = Gtk.FileFilter()
        flt.set_name("Subtitle files (*.srt, *.vtt, *.ass, *.ssa, *.sub)")
        for pat in ("*.srt", "*.vtt", "*.ass", "*.ssa", "*.sub"):
            flt.add_pattern(pat)
        dialog.add_filter(flt)
        resp = dialog.run()
        filename = dialog.get_filename()
        dialog.destroy()
        if (
            resp == Gtk.ResponseType.OK
            and filename
            and self.player
            and self.player.handle
        ):
            try:
                size = os.path.getsize(filename)
                if size <= 0:
                    self.player.command_async("show-text", "Invalid subtitle file (empty)", "3000")
                    return
                if size > MAX_SUBTITLE_BYTES:
                    self.player.command_async("show-text", "Subtitle file too large (max 2 MB)", "3000")
                    return
                with open(filename, "rb") as f:
                    sample = f.read(4096)
                if not sample or b"\x00" in sample[:512]:
                    self.player.command_async("show-text", "Invalid subtitle file", "3000")
                    return
            except OSError:
                self.player.command_async("show-text", "Could not read subtitle file", "3000")
                return
            label = os.path.basename(filename)
            self._imported_sub_count += 1
            self._imported_sub_paths.append((filename, label))
            self.player.command_async("sub-add", filename, "select", label)
            self.player.command_async("show-text", f"Loaded subtitle: {label}", "2500")

    def _save_current_progress(self, sync=False):
        if (
            self.player
            and self.player.handle
            and self._has_loaded
            and self._play_meta
        ):
            pos = self.player.get_double("time-pos", 0.0)
            dur = self.player.get_double("duration", 0.0)
            if dur > 60 and pos > 0:
                if sync:
                    store.save_progress(self._play_meta, pos, dur)
                else:
                    store.save_progress_async(self._play_meta, pos, dur)

    def _periodic_save(self):
        if self.player is None or self.player.handle is None:
            return False
        self._save_current_progress(sync=False)
        self._sync_mpris()
        return True

    def _teardown_mpv(self):
        if self.event_id:
            GLib.source_remove(self.event_id)
            self.event_id = None
        if self.save_id:
            GLib.source_remove(self.save_id)
            self.save_id = None
        if self._claim_refresh_id:
            GLib.source_remove(self._claim_refresh_id)
            self._claim_refresh_id = None
        self._renewal_token = None
        if callable(self.on_playback_active):
            try:
                self.on_playback_active(False)
            except Exception:
                pass
        self._mpris.stop()
        self._hide_prompt_overlays()
        # Stop feeder FIRST so any in-flight local HTTP read unblocks immediately.
        if self.feeder:
            self.feeder.stop()
            self.feeder = None
        if self.player:
            self.player.terminate()
            self.player = None
        self._has_loaded = False
