"""Netflix + Disney+ + iQIYI-inspired BrowseView for IDLIX Linux (GTK3 + Pillow, no gi-cairo)."""

import re

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

from . import api, imaging, store, theme

BILLBOARD_WIDTH = 1440
BILLBOARD_HEIGHT = 450

COLLECTION_HERO_W = 1440
COLLECTION_HERO_H = 340

CONTINUE_W = 260
CONTINUE_H = 146

LANDSCAPE_W = 252
LANDSCAPE_H = 142

HUB_W = 240
HUB_H = 135

POSTER_W = 172
POSTER_H = 258

TOP10_RANK_W = 92
TOP10_POSTER_W = 148
TOP10_H = 218
TOP10_OVERLAP = 20
TOP10_TOTAL_W = TOP10_RANK_W + TOP10_POSTER_W - TOP10_OVERLAP

FALLBACK_TITLES = {
    "tmdb_trending": "Trending Globally",
    "featured": "Featured",
    "trending": "Trending Now",
    "latest_movies": "Recently Added Movies",
    "latest_series": "Recently Added Series",
    "latest_episodes": "Recently Added Episodes",
}

NAV_TABS = (
    ("home", "Home"),
    ("tv", "TV Shows"),
    ("movies", "Movies"),
    ("popular", "New & Popular"),
    ("universes", "Universes"),
    ("library", "Library"),
)

LIB_TABS = (
    ("wishlist", "To Watch"),
    ("bookmarks", "Bookmarks"),
    ("history", "History"),
    ("missing", "Missing / Requests"),
)

MOOD_CHIPS = (
    ("Anime", "__anime__"),
    ("Action", "action"),
    ("Sci-Fi", "science-fiction"),
    ("Animation", "animation"),
    ("Thriller", "thriller"),
    ("Horror", "horror"),
    ("Comedy", "comedy"),
    ("Drama", "drama"),
    ("Fantasy", "fantasy"),
    ("Romance", "romance"),
    ("Crime", "crime"),
)

PRIORITY_COUNTRIES = ("JP", "KR", "ID", "US", "GB", "CN", "TH", "IN", "FR", "ES")

CATALOG_PRESETS = (
    ("All", {"genre": "", "country": "", "year": "", "quality": ""}),
    ("Anime", {"genre": "animation", "country": "JP", "year": "", "quality": ""}),
    ("Korean", {"genre": "", "country": "KR", "year": "", "quality": ""}),
    ("Indonesian", {"genre": "", "country": "ID", "year": "", "quality": ""}),
    ("2026", {"genre": "", "country": "", "year": "2026", "quality": ""}),
    ("2025", {"genre": "", "country": "", "year": "2025", "quality": ""}),
    ("2024", {"genre": "", "country": "", "year": "2024", "quality": ""}),
    ("Action", {"genre": "action", "country": "", "year": "", "quality": ""}),
    ("Sci-Fi", {"genre": "science-fiction", "country": "", "year": "", "quality": ""}),
    ("Horror", {"genre": "horror", "country": "", "year": "", "quality": ""}),
    ("Comedy", {"genre": "comedy", "country": "", "year": "", "quality": ""}),
    ("Romance", {"genre": "romance", "country": "", "year": "", "quality": ""}),
)

_POSTER_SECTION_TYPES = frozenset(
    {
        "network",
        "networks",
        "collection",
        "collections",
        "originals",
        "network_originals",
    }
)


def _clear_box(box):
    for child in box.get_children():
        child.destroy()


def _unwrap_item(item):
    """Normalize wrapped homepage items and raw search/watchlist/collection items."""
    if not isinstance(item, dict):
        return None, None
    inner = item.get("content")
    content = inner if isinstance(inner, dict) else item
    content_type = (
        item.get("contentType")
        or content.get("contentType")
        or (
            "tv_series"
            if content.get("firstAirDate") and not content.get("releaseDate")
            else "movie"
        )
    )
    return content_type, content


def _item_key(item):
    ct, content = _unwrap_item(item)
    if not content:
        return None
    ident = content.get("id")
    if ident is None or ident == "":
        ident = content.get("slug") or content.get("title") or content.get("name")
    if ident is None or ident == "":
        return None
    return (ct, str(ident))


def _dedup_items(items):
    seen = set()
    out = []
    for item in items:
        key = _item_key(item)
        if key is None or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _build_item_meta(item):
    ct, content = _unwrap_item(item)
    if not content:
        return None
    title = (
        content.get("title")
        or content.get("name")
        or (item.get("title") if isinstance(item, dict) else "")
        or ""
    )
    slug = content.get("slug")
    cid = content.get("id")
    if cid is None:
        cid = slug
    return {
        "contentType": ct,
        "id": cid,
        "slug": slug,
        "title": title,
        "posterPath": content.get("posterPath"),
        "backdropPath": (
            (item.get("backdropOverride") if isinstance(item, dict) else None)
            or content.get("backdropPath")
        ),
        "stillPath": content.get("stillPath"),
        "logoPath": content.get("logoPath"),
        "voteAverage": content.get("voteAverage"),
        "releaseDate": content.get("releaseDate"),
        "firstAirDate": content.get("firstAirDate"),
        "quality": content.get("quality"),
        "numberOfSeasons": content.get("numberOfSeasons"),
        "runtime": content.get("runtime"),
        "hasVideo": content.get("hasVideo", True),
        "overview": (
            content.get("overview")
            or (item.get("description") if isinstance(item, dict) else "")
            or ""
        ),
    }


def _fmt_remaining(seconds):
    sec = max(0, int(seconds or 0))
    if sec < 60:
        return f"{sec}s left"
    mins = sec // 60
    if mins < 60:
        return f"{mins}m left"
    hours, rem_m = divmod(mins, 60)
    if rem_m:
        return f"{hours}h {rem_m}m left"
    return f"{hours}h left"


def _section_title(section):
    title = (section.get("title") or "").strip()
    if title:
        return title
    sec_type = section.get("type") or ""
    return FALLBACK_TITLES.get(sec_type, sec_type.replace("_", " ").title())


def _is_poster_section(section):
    sec_type = (section.get("type") or "").lower()
    if sec_type in _POSTER_SECTION_TYPES:
        return True
    title = (section.get("title") or "").lower()
    return any(tok in title for tok in ("original", "collection", "network"))


def _widget_alive(widget):
    if widget is None:
        return False
    try:
        return not widget.in_destruction()
    except Exception:
        return False


def _norm_title(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _find_best_search_match(req, results):
    """Find a close/exact IDLIX match for a missing-movie request."""
    target = _norm_title(req.get("title") or "")
    if not target or not results:
        return None
    req_ct = (req.get("contentType") or "").strip().lower()
    req_year = str(req.get("year") or "").strip()
    target_tokens = set(target.split())

    best_score = 0
    best_item = None
    for item in results:
        ct, content = _unwrap_item(item)
        if not content:
            continue
        title = content.get("title") or content.get("name") or ""
        cand = _norm_title(title)
        if not cand:
            continue
        score = 0
        if cand == target:
            score = 100
        elif cand.startswith(target) or target.startswith(cand):
            min_len = min(len(cand), len(target))
            max_len = max(len(cand), len(target))
            if max_len > 0 and min_len / max_len >= 0.72:
                score = 82
        else:
            cand_tokens = set(cand.split())
            if target_tokens and cand_tokens:
                overlap = len(target_tokens & cand_tokens)
                jaccard = overlap / len(target_tokens | cand_tokens)
                if jaccard >= 0.75:
                    score = int(round(70 * jaccard))

        if score == 0:
            continue
        if req_ct and ct == req_ct:
            score += 8
        if req_year:
            cand_year = imaging.format_year(
                content.get("releaseDate") or content.get("firstAirDate")
            )
            if cand_year == req_year:
                score += 12
        if score > best_score:
            best_score = score
            best_item = item

    if best_score >= 70 and best_item is not None:
        return _build_item_meta(best_item)
    return None


def _smooth_scroll(scroller, delta, duration_ms=220):
    """Ease-out horizontal scroll animation using GLib timeouts (no threads)."""
    adj = scroller.get_hadjustment()
    if adj is None:
        return
    start = adj.get_value()
    upper = max(adj.get_lower(), adj.get_upper() - adj.get_page_size())
    target = max(adj.get_lower(), min(upper, start + delta))
    dist = target - start
    if abs(dist) < 1.0:
        return

    step_ms = 16
    steps = max(1, duration_ms // step_ms)
    state = {"i": 0}

    def tick():
        if not _widget_alive(scroller):
            return False
        state["i"] += 1
        t = min(1.0, state["i"] / steps)
        # Cubic ease-out for crisp Netflix-style carousel glide.
        eased = 1.0 - (1.0 - t) ** 3
        adj.set_value(start + dist * eased)
        return state["i"] < steps

    GLib.timeout_add(step_ms, tick)


def _smooth_vscroll_to_top(scroller, duration_ms=260):
    """Ease-out vertical scroll animation back to top."""
    adj = scroller.get_vadjustment()
    if adj is None:
        return
    start = adj.get_value()
    target = adj.get_lower()
    dist = target - start
    if abs(dist) < 1.0:
        return

    step_ms = 16
    steps = max(1, duration_ms // step_ms)
    state = {"i": 0}

    def tick():
        if not _widget_alive(scroller):
            return False
        state["i"] += 1
        t = min(1.0, state["i"] / steps)
        eased = 1.0 - (1.0 - t) ** 3
        adj.set_value(start + dist * eased)
        return state["i"] < steps

    GLib.timeout_add(step_ms, tick)


def _find_series_resume_entry(series_slug):
    """Return the most recent in-progress episode entry for a given seriesSlug."""
    if not series_slug:
        return None
    target = str(series_slug)
    history = store.load_history() or {}
    best = None
    best_ts = -1.0
    for entry in history.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("contentType") != "episode":
            continue
        if str(entry.get("seriesSlug") or "") != target:
            continue
        pos = float(entry.get("position") or 0)
        dur = float(entry.get("duration") or 0)
        if dur <= 60 or pos < 15:
            continue
        if pos / dur >= 0.94 or (dur - pos) <= 45:
            continue
        ts = float(entry.get("updatedAt") or 0)
        if ts > best_ts:
            best_ts = ts
            best = entry
    return best


class BrowseView:
    """Top navigation bar, billboard, mood strip, universe hubs, personalized rows, library, and search."""

    def __init__(
        self,
        client,
        on_open_movie,
        on_open_series,
        on_play,
        run_bg,
        on_open_settings=None,
        on_open_shortcuts=None,
    ):
        self.client = client
        self.on_open_movie = on_open_movie
        self.on_open_series = on_open_series
        self.on_play = on_play
        self.run_bg = run_bg
        self.on_open_settings = on_open_settings
        self.on_open_shortcuts = on_open_shortcuts

        self._home_data = None
        self._active_tab = "home"
        self._featured_items = []
        self._featured_idx = 0
        self._hero_container = None
        self._hero_gen = 0
        self._topbar = None
        self._back_to_top_btn = None
        self._continue_container = None
        self._trending_search_container = None

        self._browse_gen = 0
        self._is_searching = False
        self._search_query = ""
        self._search_results = []
        self._search_filter = "all"
        self._trending_queries = None
        self._suggest_timer_id = None
        self._suggest_gen = 0
        self._suggest_popover = None
        self._suggest_box = None
        self._suggest_rows = []
        self._suggest_selected_idx = -1
        self._suppress_suggest_once = False
        self._popular_filter = "all"

        self._collections_data = None
        self._collections_loading = False
        self._collection_filter = ""
        self._active_collection_slug = None
        self._collection_return_tab = "universes"
        self._universes_flow = None
        self._universes_count_lbl = None

        self._related_cache = {}
        self._related_loading = set()

        self._lib_tab = "wishlist"
        self._bookmark_folder = None
        self._missing_checking = False
        self._missing_type = "movie"
        self._missing_status_msg = ""

        self._filter_options = {"movie": None, "tv_series": None}
        self._catalog_state = {
            "movie": {
                "sort": "popular",
                "genre": "",
                "country": "",
                "year": "",
                "quality": "",
                "page": 1,
                "total_pages": 1,
                "total": 0,
                "items": [],
                "loading": False,
            },
            "tv_series": {
                "sort": "popular",
                "genre": "",
                "country": "",
                "year": "",
                "quality": "",
                "page": 1,
                "total_pages": 1,
                "total": 0,
                "items": [],
                "loading": False,
            },
        }
        self._catalog_gen = 0
        self._catalog_flow = None
        self._catalog_status_lbl = None
        self._catalog_footer = None
        self._catalog_spinner = None
        self._catalog_footer_lbl = None
        self._catalog_retry_btn = None

        self._tab_buttons = {}
        self.widget = self._build_ui()

    # --- UI construction -------------------------------------------------

    def _build_ui(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.get_style_context().add_class("page")

        topbar = Gtk.Box(spacing=12)
        topbar.get_style_context().add_class("topbar")
        topbar.set_valign(Gtk.Align.CENTER)
        self._topbar = topbar

        brand = Gtk.Button(label="IDLIX")
        brand.set_relief(Gtk.ReliefStyle.NONE)
        brand.get_style_context().add_class("netflix-brand")
        brand.set_tooltip_text("Home")
        brand.connect("clicked", self._on_brand_clicked)
        topbar.pack_start(brand, False, False, 0)

        nav_box = Gtk.Box(spacing=2)
        nav_box.set_valign(Gtk.Align.CENTER)
        for key, label in NAV_TABS:
            btn = Gtk.Button(label=label)
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.get_style_context().add_class("nav-tab")
            if key == self._active_tab:
                btn.get_style_context().add_class("active")
            btn.connect("clicked", self._on_tab_clicked, key)
            self._tab_buttons[key] = btn
            nav_box.pack_start(btn, False, False, 0)
        topbar.pack_start(nav_box, False, False, 8)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        topbar.pack_start(spacer, True, True, 0)

        self.search_entry = Gtk.Entry()
        self.search_entry.get_style_context().add_class("search")
        self.search_entry.set_placeholder_text("Titles, series, movies…")
        self.search_entry.set_size_request(250, -1)
        self.search_entry.set_icon_from_icon_name(
            Gtk.EntryIconPosition.PRIMARY, "edit-find-symbolic"
        )
        self.search_entry.set_icon_from_icon_name(
            Gtk.EntryIconPosition.SECONDARY, "edit-clear-symbolic"
        )
        self.search_entry.connect("icon-press", self._on_search_icon)
        self.search_entry.connect("activate", self._on_search_activate)
        self.search_entry.connect("changed", self._on_search_text_changed)
        self.search_entry.connect("focus-in-event", self._on_search_focus_in)
        self.search_entry.connect("key-press-event", self._on_search_key_press)
        topbar.pack_start(self.search_entry, False, False, 4)

        # Non-modal live autocomplete dropdown anchored below search_entry.
        self._suggest_popover = Gtk.Popover.new(self.search_entry)
        self._suggest_popover.set_modal(False)
        self._suggest_popover.set_position(Gtk.PositionType.BOTTOM)
        self._suggest_popover.get_style_context().add_class("search-popover")
        suggest_scroll = Gtk.ScrolledWindow()
        suggest_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        suggest_scroll.set_propagate_natural_height(True)
        suggest_scroll.set_max_content_height(460)
        suggest_scroll.set_min_content_width(400)
        self._suggest_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        suggest_scroll.add(self._suggest_box)
        suggest_scroll.show_all()
        self._suggest_popover.add(suggest_scroll)

        refresh_btn = Gtk.Button()
        refresh_btn.set_relief(Gtk.ReliefStyle.NONE)
        refresh_btn.get_style_context().add_class("icon-btn")
        refresh_btn.set_image(
            Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON)
        )
        refresh_btn.set_tooltip_text("Refresh catalog")
        refresh_btn.connect("clicked", lambda _b: self.load_home(force=True))
        topbar.pack_start(refresh_btn, False, False, 0)

        shortcuts_btn = Gtk.Button(label="?")
        shortcuts_btn.set_relief(Gtk.ReliefStyle.NONE)
        shortcuts_btn.get_style_context().add_class("icon-btn")
        shortcuts_btn.set_tooltip_text("Keyboard shortcuts (? / Ctrl+/)")
        shortcuts_btn.connect(
            "clicked",
            lambda _b: self.on_open_shortcuts() if self.on_open_shortcuts else None,
        )
        topbar.pack_start(shortcuts_btn, False, False, 0)

        settings_btn = Gtk.Button(label="⚙ Settings")
        settings_btn.set_relief(Gtk.ReliefStyle.NONE)
        settings_btn.get_style_context().add_class("profile-badge")
        settings_btn.set_valign(Gtk.Align.CENTER)
        settings_btn.set_tooltip_text("Settings (Ctrl+,)")
        settings_btn.connect(
            "clicked",
            lambda _b: self.on_open_settings() if self.on_open_settings else None,
        )
        topbar.pack_start(settings_btn, False, False, 2)

        root.pack_start(topbar, False, False, 0)

        scroll_overlay = Gtk.Overlay()
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        vadj = self.scroll.get_vadjustment()
        if vadj is not None:
            vadj.connect("value-changed", self._on_vscroll_changed)
        self.rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.rows_box.set_margin_bottom(42)
        self.scroll.add(self.rows_box)
        scroll_overlay.add(self.scroll)

        btt_btn = Gtk.Button(label="↑")
        btt_btn.get_style_context().add_class("back-to-top")
        btt_btn.set_halign(Gtk.Align.END)
        btt_btn.set_valign(Gtk.Align.END)
        btt_btn.set_margin_end(24)
        btt_btn.set_margin_bottom(24)
        btt_btn.set_tooltip_text("Back to top")
        btt_btn.set_no_show_all(True)
        btt_btn.hide()
        btt_btn.connect("clicked", lambda _b: _smooth_vscroll_to_top(self.scroll))
        self._back_to_top_btn = btt_btn
        scroll_overlay.add_overlay(btt_btn)

        root.pack_start(scroll_overlay, True, True, 0)
        return root

    # --- public API for App ----------------------------------------------

    def load_home(self, force=False):
        if force:
            self._collections_data = None
        if not force and self._home_data is not None and not self._is_searching and not self._active_collection_slug:
            self._render_current_tab()
            return
        self._is_searching = False
        self._active_collection_slug = None
        self._browse_gen += 1
        gen = self._browse_gen
        self._show_skeleton(message="Loading catalog…")

        def ok(data):
            if gen != self._browse_gen:
                return
            self._home_data = data
            self._render_current_tab()

        def err(msg):
            if gen != self._browse_gen:
                return
            self._show_error(
                f"Could not load homepage: {msg}", lambda: self.load_home(force=True)
            )

        self.run_bg(self.client.homepage, ok, err)

    def refresh_home_rows(self):
        if self._is_searching or self._active_collection_slug:
            return
        if self._active_tab == "home" and self._home_data is not None:
            if _widget_alive(self._continue_container):
                self._render_continue_watching()
                return
            self._render_current_tab()
        elif self._active_tab == "library":
            self._render_library()
        elif self._active_tab == "universes":
            self._render_universes()
        elif self._home_data is not None:
            self._render_current_tab()

    def refresh_current(self):
        """Refresh whichever browse sub-view is currently active."""
        if self._is_searching and self._search_query:
            self.search_for(self._search_query)
        elif self._active_collection_slug:
            self.open_collection(self._active_collection_slug)
        elif self._active_tab == "library":
            self._render_library()
        elif self._active_tab == "universes":
            self._collections_data = None
            self._render_universes()
        else:
            self.load_home(force=True)

    def focus_search(self):
        self.search_entry.grab_focus()
        self.search_entry.select_region(0, -1)

    def search_for(self, query):
        """Programmatically execute a search (CLI / idlix://search/<q>)."""
        q = str(query or "").strip()
        if not q:
            self.clear_search()
            return
        self.dismiss_suggestions()
        self._suppress_suggest_once = True
        self.search_entry.set_text(q)
        self._suppress_suggest_once = False
        self._on_search_activate(None)

    def clear_search(self):
        self.dismiss_suggestions()
        self._suppress_suggest_once = True
        self.search_entry.set_text("")
        self._suppress_suggest_once = False
        self._search_query = ""
        self._search_results = []
        self._is_searching = False
        self._update_tab_styles()
        self._scroll_top()
        if self._active_collection_slug:
            self.open_collection(self._active_collection_slug)
        elif self._active_tab == "library":
            self._render_library()
        elif self._active_tab == "universes":
            self._render_universes()
        elif self._home_data is not None:
            self._render_current_tab()
        else:
            self.load_home()

    def is_searching(self):
        return bool(self._is_searching)

    def is_in_collection(self):
        return bool(self._active_collection_slug)

    def close_collection(self):
        if not self._active_collection_slug:
            return
        target_tab = self._collection_return_tab or "universes"
        self._active_collection_slug = None
        self._on_tab_clicked(None, target_tab)

    def has_active_suggestions(self):
        return bool(
            self._suggest_popover is not None and self._suggest_popover.get_visible()
        )

    def dismiss_suggestions(self):
        if self._suggest_timer_id:
            GLib.source_remove(self._suggest_timer_id)
            self._suggest_timer_id = None
        self._suggest_gen += 1
        self._suggest_rows = []
        self._suggest_selected_idx = -1
        if self._suggest_popover is not None:
            self._suggest_popover.popdown()

    def open_collection(self, slug):
        """Open a Disney+-style Collection / Universe Saga view."""
        self._dismiss_suggestions()
        slug = (slug or "").strip()
        if not slug:
            return
        if not self._active_collection_slug and not self._is_searching:
            self._collection_return_tab = self._active_tab or "universes"
        self._active_collection_slug = slug
        self._is_searching = False
        self._update_tab_styles()
        self._scroll_top()

        self._browse_gen += 1
        gen = self._browse_gen
        self._show_collection_loading()

        def ok(data):
            if gen != self._browse_gen or self._active_collection_slug != slug:
                return
            self._render_collection_detail(slug, data)

        def err(msg):
            if gen != self._browse_gen or self._active_collection_slug != slug:
                return
            self._show_error(
                f"Could not load collection: {msg}",
                lambda: self.open_collection(slug),
            )

        self.run_bg(lambda: self.client.collection_detail(slug), ok, err)

    # --- navigation & events ---------------------------------------------

    def _scroll_top(self):
        vadj = self.scroll.get_vadjustment()
        if vadj is not None:
            vadj.set_value(vadj.get_lower())

    def _update_tab_styles(self):
        highlight_key = "universes" if self._active_collection_slug else self._active_tab
        for key, btn in self._tab_buttons.items():
            ctx = btn.get_style_context()
            if not self._is_searching and key == highlight_key:
                ctx.add_class("active")
            else:
                ctx.remove_class("active")

    def _on_brand_clicked(self, _btn):
        self._active_tab = "home"
        self._active_collection_slug = None
        self._featured_idx = 0
        self.clear_search()

    def _on_tab_clicked(self, _btn, tab_key):
        self._dismiss_suggestions()
        if tab_key == "mylist":
            tab_key = "library"
            self._lib_tab = "wishlist"
        self._active_tab = tab_key
        self._active_collection_slug = None
        self._featured_idx = 0
        if self._is_searching or self.search_entry.get_text():
            self.search_entry.set_text("")
            self._search_query = ""
            self._search_results = []
            self._is_searching = False
        self._update_tab_styles()
        self._scroll_top()
        if tab_key == "library":
            self._render_library()
        elif tab_key == "universes":
            self._render_universes()
        elif self._home_data is not None:
            self._render_current_tab()
        else:
            self.load_home()

    def _open_library_tab(self, sub_tab):
        self._lib_tab = sub_tab
        self._on_tab_clicked(None, "library")

    def _open_movies_genre(self, slug):
        if slug == "__anime__":
            st = self._catalog_state["tv_series"]
            self._catalog_gen += 1
            st["genre"] = "animation"
            st["country"] = "JP"
            st["year"] = ""
            st["page"] = 1
            st["items"] = []
            st["total"] = 0
            st["total_pages"] = 1
            st["loading"] = False
            self._on_tab_clicked(None, "tv")
            return
        st = self._catalog_state["movie"]
        self._catalog_gen += 1
        st["genre"] = str(slug or "")
        st["country"] = ""
        st["year"] = ""
        st["page"] = 1
        st["items"] = []
        st["total"] = 0
        st["total_pages"] = 1
        st["loading"] = False
        self._on_tab_clicked(None, "movies")

    def _dismiss_suggestions(self):
        self.dismiss_suggestions()

    def _set_suggest_highlight(self, idx):
        if not self._suggest_rows:
            self._suggest_selected_idx = -1
            return
        idx = idx % len(self._suggest_rows)
        self._suggest_selected_idx = idx
        for i, (btn, _cb) in enumerate(self._suggest_rows):
            if not _widget_alive(btn):
                continue
            ctx = btn.get_style_context()
            if i == idx:
                ctx.add_class("active")
                btn.set_state_flags(Gtk.StateFlags.PRELIGHT, False)
            else:
                ctx.remove_class("active")
                btn.unset_state_flags(Gtk.StateFlags.PRELIGHT)

    def _on_search_focus_in(self, entry, _event):
        if not entry.get_text().strip():
            self._show_recent_search_suggestions()
        return False

    def _on_search_key_press(self, _entry, event):
        key = event.keyval
        if not self.has_active_suggestions():
            return False
        if key == Gdk.KEY_Escape:
            self.dismiss_suggestions()
            return True
        if key == Gdk.KEY_Down:
            if self._suggest_rows:
                nxt = 0 if self._suggest_selected_idx < 0 else self._suggest_selected_idx + 1
                self._set_suggest_highlight(nxt)
                return True
        elif key == Gdk.KEY_Up:
            if self._suggest_rows:
                prv = len(self._suggest_rows) - 1 if self._suggest_selected_idx < 0 else self._suggest_selected_idx - 1
                self._set_suggest_highlight(prv)
                return True
        elif key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if 0 <= self._suggest_selected_idx < len(self._suggest_rows):
                _btn, cb = self._suggest_rows[self._suggest_selected_idx]
                cb()
                return True
        return False

    def _show_recent_search_suggestions(self):
        if self._suggest_box is None or self._suggest_popover is None:
            return
        history = store.list_search_history(limit=8) or []
        if not history:
            return
        _clear_box(self._suggest_box)
        self._suggest_rows = []
        self._suggest_selected_idx = -1

        hdr = Gtk.Box(spacing=8)
        hdr.set_margin_top(6)
        hdr.set_margin_bottom(4)
        hdr.set_margin_start(10)
        hdr.set_margin_end(8)
        tl = Gtk.Label(label="Recent searches", xalign=0)
        tl.get_style_context().add_class("trending-label")
        hdr.pack_start(tl, True, True, 0)
        clear_btn = Gtk.Button(label="Clear")
        clear_btn.set_relief(Gtk.ReliefStyle.NONE)
        clear_btn.get_style_context().add_class("pill")

        def on_clear_all(_b):
            store.clear_search_history()
            self.dismiss_suggestions()

        clear_btn.connect("clicked", on_clear_all)
        hdr.pack_start(clear_btn, False, False, 0)
        self._suggest_box.pack_start(hdr, False, False, 0)

        for q in history:
            row = Gtk.Box(spacing=6)
            pick_btn = Gtk.Button()
            pick_btn.set_relief(Gtk.ReliefStyle.NONE)
            pick_btn.get_style_context().add_class("search-result-row")
            lbl = Gtk.Label(label=f"↺  {q}", xalign=0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            pick_btn.add(lbl)

            def on_pick(_b=None, query=q):
                self.search_for(query)

            pick_btn.connect("clicked", on_pick)
            self._suggest_rows.append((pick_btn, on_pick))
            row.pack_start(pick_btn, True, True, 0)

            rm_btn = Gtk.Button(label="×")
            rm_btn.set_relief(Gtk.ReliefStyle.NONE)
            rm_btn.get_style_context().add_class("remove-btn")
            rm_btn.set_valign(Gtk.Align.CENTER)
            rm_btn.set_tooltip_text("Remove from search history")

            def on_rm(_b, query=q):
                store.remove_search_history(query)
                if store.list_search_history(limit=8):
                    self._show_recent_search_suggestions()
                else:
                    self.dismiss_suggestions()

            rm_btn.connect("clicked", on_rm)
            row.pack_start(rm_btn, False, False, 0)
            self._suggest_box.pack_start(row, False, False, 0)

        self._suggest_box.show_all()
        self._suggest_popover.popup()

    def _on_search_text_changed(self, entry):
        if self._suppress_suggest_once:
            return
        query = entry.get_text().strip()
        if self._suggest_timer_id:
            GLib.source_remove(self._suggest_timer_id)
            self._suggest_timer_id = None
        if len(query) < 2:
            self._suggest_gen += 1
            self._suggest_rows = []
            self._suggest_selected_idx = -1
            if not query and entry.has_focus():
                self._show_recent_search_suggestions()
            elif self._suggest_popover is not None:
                self._suggest_popover.popdown()
            return
        self._suggest_timer_id = GLib.timeout_add(
            260, self._run_live_suggestions, query
        )

    def _run_live_suggestions(self, query):
        self._suggest_timer_id = None
        if self.search_entry.get_text().strip() != query:
            return False
        self._suggest_gen += 1
        gen = self._suggest_gen
        self._show_suggest_loading(query)

        def ok(data):
            if gen != self._suggest_gen:
                return
            if self.search_entry.get_text().strip() != query:
                return
            results = (data.get("results") or []) if isinstance(data, dict) else []
            self._render_suggest_results(query, results)

        def err(_msg):
            if gen != self._suggest_gen:
                return
            if self._suggest_popover is not None:
                self._suggest_popover.popdown()

        self.run_bg(lambda: self.client.search(query), ok, err)
        return False

    def _show_suggest_loading(self, query):
        if self._suggest_box is None or self._suggest_popover is None:
            return
        _clear_box(self._suggest_box)
        self._suggest_rows = []
        self._suggest_selected_idx = -1
        row = Gtk.Box(spacing=10)
        row.set_margin_top(10)
        row.set_margin_bottom(10)
        row.set_margin_start(10)
        sp = Gtk.Spinner()
        sp.start()
        lbl = Gtk.Label(label=f'Searching "{query}"…', xalign=0)
        lbl.get_style_context().add_class("muted")
        row.pack_start(sp, False, False, 0)
        row.pack_start(lbl, True, True, 0)
        self._suggest_box.pack_start(row, False, False, 0)
        self._suggest_box.show_all()
        self._suggest_popover.popup()

    def _render_suggest_results(self, query, results):
        if self._suggest_box is None or self._suggest_popover is None:
            return
        _clear_box(self._suggest_box)
        self._suggest_rows = []
        self._suggest_selected_idx = -1

        shown = results[:7]
        for item in shown:
            ct, content = _unwrap_item(item)
            if not content:
                continue
            meta = _build_item_meta(item)
            title = meta["title"]
            if not title:
                continue
            poster = meta["posterPath"] or meta["backdropPath"]
            year = imaging.format_year(
                content.get("releaseDate") or content.get("firstAirDate")
            )
            rating = imaging.format_rating(content.get("voteAverage"))
            quality = imaging.short_quality(content.get("quality"))

            row_btn = Gtk.Button()
            row_btn.set_relief(Gtk.ReliefStyle.NONE)
            row_btn.get_style_context().add_class("search-result-row")

            hbox = Gtk.Box(spacing=10)
            thumb = Gtk.Image()
            thumb.set_size_request(40, 58)
            thumb.get_style_context().add_class("skeleton-box")
            hbox.pack_start(thumb, False, False, 0)

            vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            vbox.set_valign(Gtk.Align.CENTER)
            tl = Gtk.Label(label=title, xalign=0)
            tl.get_style_context().add_class("card-title")
            tl.set_ellipsize(Pango.EllipsizeMode.END)
            tl.set_max_width_chars(34)
            vbox.pack_start(tl, False, False, 0)

            sub_bits = []
            if year:
                sub_bits.append(year)
            sub_bits.append("TV Series" if ct == "tv_series" else "Movie")
            if rating:
                sub_bits.append(f"★ {rating}")
            if quality:
                sub_bits.append(quality)
            sl = Gtk.Label(label=" · ".join(sub_bits), xalign=0)
            sl.get_style_context().add_class("card-sub")
            sl.set_ellipsize(Pango.EllipsizeMode.END)
            vbox.pack_start(sl, False, False, 0)

            hbox.pack_start(vbox, True, True, 0)
            row_btn.add(hbox)

            def on_pick(_b=None, c=ct, m=meta, t=title):
                self._dismiss_suggestions()
                self._open_detail(c, m["slug"], m["id"], t, m)

            row_btn.connect("clicked", on_pick)
            self._suggest_rows.append((row_btn, on_pick))
            self._suggest_box.pack_start(row_btn, False, False, 0)

            imaging.load_card_image(
                poster,
                40,
                58,
                lambda pix, im=thumb: im.set_from_pixbuf(pix)
                if pix and _widget_alive(im)
                else None,
                size=imaging.TMDB_POSTER,
                radius=4,
                bottom_fade=False,
                widget=thumb,
            )

        if results:
            all_btn = Gtk.Button(
                label=f'See all {len(results)} results for "{query}"  →'
            )
            all_btn.get_style_context().add_class("search-footer-btn")
            all_btn.set_margin_top(4)

            def on_see_all(_b=None):
                store.add_search_history(query)
                self._dismiss_suggestions()
                self._is_searching = True
                self._active_collection_slug = None
                self._search_query = query
                self._search_filter = "all"
                self._search_results = list(results)
                self._update_tab_styles()
                self._scroll_top()
                self._render_search()

            all_btn.connect("clicked", on_see_all)
            self._suggest_rows.append((all_btn, on_see_all))
            self._suggest_box.pack_start(all_btn, False, False, 0)
        else:
            empty_lbl = Gtk.Label(label=f'No titles found for "{query}"', xalign=0)
            empty_lbl.get_style_context().add_class("muted")
            empty_lbl.set_margin_top(6)
            empty_lbl.set_margin_start(8)
            empty_lbl.set_margin_bottom(6)
            self._suggest_box.pack_start(empty_lbl, False, False, 0)

            add_btn = Gtk.Button(label=f'+ Save "{query}" to Missing / Request List')
            add_btn.get_style_context().add_class("search-footer-btn")

            def on_save_missing(_b=None):
                default_ct = "tv_series" if self._active_tab == "tv" else "movie"
                store.add_missing_request(query, content_type=default_ct)
                self._dismiss_suggestions()
                self._open_library_tab("missing")

            add_btn.connect("clicked", on_save_missing)
            self._suggest_rows.append((add_btn, on_save_missing))
            self._suggest_box.pack_start(add_btn, False, False, 0)

        self._suggest_box.show_all()
        self._suggest_popover.popup()

    def _on_search_icon(self, _entry, pos, _event):
        if pos == Gtk.EntryIconPosition.SECONDARY:
            self._dismiss_suggestions()
            self.clear_search()
        else:
            self._dismiss_suggestions()
            self._on_search_activate(None)

    def _on_search_activate(self, _widget):
        self._dismiss_suggestions()
        query = self.search_entry.get_text().strip()
        if not query:
            self.clear_search()
            return
        store.add_search_history(query)
        self._is_searching = True
        self._active_collection_slug = None
        self._search_query = query
        self._search_filter = "all"
        self._update_tab_styles()
        self._scroll_top()

        self._browse_gen += 1
        gen = self._browse_gen
        self._show_search_loading(query)

        def ok(data):
            if gen != self._browse_gen:
                return
            self._search_results = (
                (data.get("results") or []) if isinstance(data, dict) else []
            )
            self._render_search()

        def err(msg):
            if gen != self._browse_gen:
                return
            self._show_error(
                f"Search failed: {msg}", lambda: self._on_search_activate(None)
            )

        self.run_bg(lambda: self.client.search(query), ok, err)

    # --- loading & error states ------------------------------------------

    def _show_skeleton(self, message="Loading catalog…"):
        _clear_box(self.rows_box)

        hero_overlay = Gtk.Overlay()
        hero_skel = Gtk.Box()
        hero_skel.get_style_context().add_class("skeleton-box")
        hero_skel.set_size_request(-1, BILLBOARD_HEIGHT)
        hero_skel.set_hexpand(True)
        hero_overlay.add(hero_skel)

        status_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        status_col.set_valign(Gtk.Align.END)
        status_col.set_halign(Gtk.Align.START)
        status_col.set_margin_start(48)
        status_col.set_margin_bottom(48)

        bar_kicker = Gtk.Box()
        bar_kicker.get_style_context().add_class("skeleton-box")
        bar_kicker.set_size_request(120, 14)
        bar_kicker.set_halign(Gtk.Align.START)
        status_col.pack_start(bar_kicker, False, False, 0)

        bar_title = Gtk.Box()
        bar_title.get_style_context().add_class("skeleton-box")
        bar_title.set_size_request(360, 48)
        bar_title.set_halign(Gtk.Align.START)
        status_col.pack_start(bar_title, False, False, 0)

        status_row = Gtk.Box(spacing=10)
        spinner = Gtk.Spinner()
        spinner.start()
        lbl = Gtk.Label(label=message, xalign=0)
        lbl.get_style_context().add_class("muted")
        status_row.pack_start(spinner, False, False, 0)
        status_row.pack_start(lbl, False, False, 0)
        status_col.pack_start(status_row, False, False, 6)

        hero_overlay.add_overlay(status_col)
        self.rows_box.pack_start(hero_overlay, False, False, 0)

        for _ in range(2):
            hdr = Gtk.Box()
            hdr.get_style_context().add_class("skeleton-box")
            hdr.set_size_request(210, 20)
            hdr.set_halign(Gtk.Align.START)
            hdr.set_margin_start(48)
            hdr.set_margin_top(26)
            hdr.set_margin_bottom(10)
            self.rows_box.pack_start(hdr, False, False, 0)

            row = Gtk.Box(spacing=12)
            row.set_margin_start(48)
            row.set_margin_end(48)
            for _ in range(5):
                card = Gtk.Box()
                card.get_style_context().add_class("skeleton-box")
                card.set_size_request(LANDSCAPE_W, LANDSCAPE_H)
                row.pack_start(card, False, False, 0)
            self.rows_box.pack_start(row, False, False, 0)

        self.rows_box.show_all()

    def _show_collection_loading(self):
        _clear_box(self.rows_box)
        hero = Gtk.Overlay()
        skel = Gtk.Box()
        skel.get_style_context().add_class("skeleton-box")
        skel.set_size_request(-1, COLLECTION_HERO_H)
        skel.set_hexpand(True)
        hero.add(skel)

        status_row = Gtk.Box(spacing=10)
        status_row.set_valign(Gtk.Align.END)
        status_row.set_halign(Gtk.Align.START)
        status_row.set_margin_start(48)
        status_row.set_margin_bottom(36)
        spinner = Gtk.Spinner()
        spinner.start()
        lbl = Gtk.Label(label="Loading collection saga…")
        lbl.get_style_context().add_class("muted")
        status_row.pack_start(spinner, False, False, 0)
        status_row.pack_start(lbl, False, False, 0)
        hero.add_overlay(status_row)
        self.rows_box.pack_start(hero, False, False, 0)
        self.rows_box.show_all()

    def _show_search_loading(self, query):
        _clear_box(self.rows_box)
        box = Gtk.Box(spacing=10)
        box.set_halign(Gtk.Align.CENTER)
        box.set_margin_top(64)
        spinner = Gtk.Spinner()
        spinner.start()
        lbl = Gtk.Label(label=f'Searching for "{query}"…')
        lbl.get_style_context().add_class("muted")
        box.pack_start(spinner, False, False, 0)
        box.pack_start(lbl, False, False, 0)
        self.rows_box.pack_start(box, False, False, 0)
        self.rows_box.show_all()

    def _show_error(self, message, retry_fn):
        _clear_box(self.rows_box)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)
        box.set_margin_top(96)
        box.set_margin_start(32)
        box.set_margin_end(32)

        title = Gtk.Label(label="Something went wrong")
        title.get_style_context().add_class("row-title")
        box.pack_start(title, False, False, 0)

        msg = Gtk.Label(label=message)
        msg.get_style_context().add_class("muted")
        msg.set_line_wrap(True)
        msg.set_max_width_chars(60)
        msg.set_justify(Gtk.Justification.CENTER)
        box.pack_start(msg, False, False, 0)

        retry = Gtk.Button(label="Retry")
        retry.get_style_context().add_class("nf-play")
        retry.set_halign(Gtk.Align.CENTER)
        retry.connect("clicked", lambda _b: retry_fn())
        box.pack_start(retry, False, False, 6)

        self.rows_box.pack_start(box, False, False, 0)
        self.rows_box.show_all()

    # --- section helpers -------------------------------------------------

    def _get_sections(self):
        if not isinstance(self._home_data, dict):
            return []
        return list(self._home_data.get("above") or []) + list(
            self._home_data.get("below") or []
        )

    def _find_top10_section_index(self, sections):
        for idx, section in enumerate(sections):
            title = (section.get("title") or "").lower()
            if "indonesia" in title or "top 10" in title:
                if section.get("data"):
                    return idx
        for idx, section in enumerate(sections):
            if section.get("type") == "trending" and section.get("data"):
                return idx
        return -1

    def _collect_featured(self, sections, filter_type=None):
        candidates = []
        for section in sections:
            if section.get("type") == "featured":
                candidates.extend(section.get("data") or [])
        if not candidates:
            for section in sections:
                if section.get("type") in ("trending", "tmdb_trending"):
                    candidates.extend(section.get("data") or [])
                    if len(candidates) >= 8:
                        break
        if filter_type:
            filtered = [it for it in candidates if _unwrap_item(it)[0] == filter_type]
            if not filtered:
                for section in sections:
                    if section.get("type") == "latest_episodes":
                        continue
                    for it in section.get("data") or []:
                        if _unwrap_item(it)[0] == filter_type:
                            filtered.append(it)
                            if len(filtered) >= 6:
                                break
                    if len(filtered) >= 6:
                        break
            return _dedup_items(filtered)[:8]
        return _dedup_items(candidates)[:10]

    # --- tab rendering ---------------------------------------------------

    def _render_current_tab(self):
        self._update_tab_styles()
        if self._active_tab == "home":
            self._render_home()
        elif self._active_tab == "tv":
            self._render_category("tv_series", "TV Shows")
        elif self._active_tab == "movies":
            self._render_category("movie", "Movies")
        elif self._active_tab == "popular":
            self._render_popular()
        elif self._active_tab == "universes":
            self._render_universes()
        elif self._active_tab == "library":
            self._render_library()
        else:
            self._render_home()

    def _render_home(self):
        _clear_box(self.rows_box)
        self._browse_gen += 1
        gen = self._browse_gen
        sections = self._get_sections()
        top10_idx = self._find_top10_section_index(sections)

        self._featured_items = self._collect_featured(sections)
        self._mount_billboard()

        # iQIYI-style quick genre / mood strip right below Billboard.
        self._mount_mood_strip()

        # Disney+-style Universe & Franchise Brand Hubs row.
        hubs_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.rows_box.pack_start(hubs_box, False, False, 0)
        self._populate_home_hubs(hubs_box, gen)

        # Continue Watching from local store (in-place container preserves scroll).
        self._continue_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.rows_box.pack_start(self._continue_container, False, False, 0)
        self._render_continue_watching()

        # Personalized "Because you watched ..." rows right after Continue Watching.
        related_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.rows_box.pack_start(related_box, False, False, 0)
        self._populate_home_related(related_box, gen)

        for idx, section in enumerate(sections):
            sec_type = section.get("type") or ""
            items = section.get("data") or []
            if not items:
                continue
            title = _section_title(section)

            if idx == top10_idx:
                cards = []
                for rank, item in enumerate(items[:10], start=1):
                    card = self._make_top10_card(item, rank)
                    if card:
                        cards.append(card)
                display_title = title if "top 10" in title.lower() else f"Top 10 · {title}"
                self._add_carousel(display_title, cards, top_margin=20, spacing=18)
                continue

            if sec_type == "latest_episodes":
                cards = [self._make_episode_card(it) for it in items]
                self._add_carousel(title, [c for c in cards if c], top_margin=20)
                continue

            if _is_poster_section(section):
                cards = [self._make_poster_card(it) for it in items]
                self._add_carousel(title, [c for c in cards if c], top_margin=20)
                continue

            cards = [self._make_landscape_card(it) for it in items]
            self._add_carousel(title, [c for c in cards if c], top_margin=20)

        self.rows_box.show_all()

    def _render_continue_watching(self):
        container = self._continue_container
        if not _widget_alive(container):
            return
        _clear_box(container)
        cont = store.list_continue_watching(limit=12)
        if not cont:
            container.hide()
            return
        cards = [self._make_continue_card(entry) for entry in cont]
        self._add_carousel_into(container, "Continue Watching", cards, top_margin=18)
        container.show_all()

    def _mount_mood_strip(self):
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        scroller.set_propagate_natural_height(True)
        scroller.set_margin_start(48)
        scroller.set_margin_end(48)
        scroller.set_margin_top(16)
        scroller.set_margin_bottom(4)

        bar = Gtk.Box(spacing=8)
        for label, slug in MOOD_CHIPS:
            chip = Gtk.Button(label=label)
            chip.get_style_context().add_class("mood-chip")
            chip.set_tooltip_text(f"Browse {label} movies")
            chip.connect("clicked", lambda _b, s=slug: self._open_movies_genre(s))
            bar.pack_start(chip, False, False, 0)

        scroller.add(bar)
        self.rows_box.pack_start(scroller, False, False, 0)

    def _populate_home_hubs(self, container, gen):
        if self._collections_data is not None:
            self._render_home_hubs_into(container, self._collections_data)
            return

        def ok(data):
            cols = (data.get("collections") or []) if isinstance(data, dict) else []
            self._collections_data = list(cols)
            if gen != self._browse_gen or not _widget_alive(container):
                return
            self._render_home_hubs_into(container, self._collections_data)

        self.run_bg(self.client.collections, ok, lambda _m: None)

    def _render_home_hubs_into(self, container, collections):
        _clear_box(container)
        top_cols = [c for c in (collections or [])[:12] if isinstance(c, dict) and c.get("slug")]
        if not top_cols:
            return
        cards = [self._make_hub_card(c) for c in top_cols]
        see_all = Gtk.Button(label="See all →")
        see_all.set_relief(Gtk.ReliefStyle.NONE)
        see_all.get_style_context().add_class("pill")
        see_all.connect("clicked", lambda _b: self._on_tab_clicked(None, "universes"))
        self._add_carousel_into(
            container,
            "Universes & Franchises",
            cards,
            top_margin=16,
            subtitle=f"{len(collections)} sagas",
            spacing=12,
            action_widget=see_all,
        )
        container.show_all()

    def _pick_recommendation_seeds(self, max_seeds=2):
        sources = [
            store.list_recent_watched(limit=6) or [],
            store.list_bookmarks() or [],
            store.list_wishlist() or [],
        ]
        seeds = []
        seen = set()
        for src in sources:
            for entry in src:
                if not isinstance(entry, dict):
                    continue
                ct = entry.get("contentType") or "movie"
                if ct == "episode":
                    slug = entry.get("seriesSlug")
                    title = entry.get("seriesTitle") or entry.get("title") or ""
                    seed_ct = "tv_series"
                else:
                    slug = entry.get("slug")
                    title = entry.get("title") or ""
                    seed_ct = ct
                if seed_ct not in ("movie", "tv_series") or not slug or not title:
                    continue
                key = (seed_ct, str(slug))
                if key in seen:
                    continue
                seen.add(key)
                seeds.append((seed_ct, str(slug), title))
                if len(seeds) >= max_seeds:
                    return seeds
        return seeds

    def _populate_home_related(self, container, gen):
        seeds = self._pick_recommendation_seeds(max_seeds=2)
        if not seeds:
            return

        def render_available():
            if gen != self._browse_gen or not _widget_alive(container):
                return
            _clear_box(container)
            shown_keys = set()
            for ct, slug, title in seeds:
                items = self._related_cache.get((ct, slug))
                if not items:
                    continue
                filtered = []
                for it in items:
                    ict, ic = _unwrap_item(it)
                    if not ic:
                        continue
                    islug = str(ic.get("slug") or "")
                    iid = ic.get("id")
                    if islug == slug:
                        continue
                    key = (ict, str(iid if iid is not None else islug))
                    if key in shown_keys:
                        continue
                    if (iid is not None and store.is_watched(ict, iid)) or (
                        islug and store.is_watched(ict, islug)
                    ):
                        continue
                    shown_keys.add(key)
                    filtered.append(it)
                if not filtered:
                    continue
                cards = [self._make_poster_card(it) for it in filtered[:14]]
                self._add_carousel_into(
                    container,
                    f"Because you watched {title}",
                    cards,
                    top_margin=20,
                    spacing=12,
                )
            container.show_all()

        # Mount any cached rows right away.
        render_available()

        for ct, slug, _title in seeds:
            key = (ct, slug)
            if key in self._related_cache or key in self._related_loading:
                continue
            self._related_loading.add(key)

            def fetch(c=ct, s=slug):
                if c == "tv_series":
                    return self.client.series_related(s)
                return self.client.movie_related(s)

            def ok(data, k=key):
                self._related_loading.discard(k)
                rows = (data.get("data") or []) if isinstance(data, dict) else []
                self._related_cache[k] = list(rows)
                render_available()

            def err(_msg, k=key):
                self._related_loading.discard(k)

            self.run_bg(fetch, ok, err)

    def _render_category(self, target_type, heading):
        _clear_box(self.rows_box)
        sections = self._get_sections()

        self._featured_items = self._collect_featured(sections, filter_type=target_type)
        if self._featured_items:
            self._mount_billboard()
        else:
            self._hero_container = None
            self._add_page_heading(heading)

        all_items = []
        for section in sections:
            sec_type = section.get("type") or ""
            if sec_type == "latest_episodes":
                continue
            raw_items = section.get("data") or []
            matched = [it for it in raw_items if _unwrap_item(it)[0] == target_type]
            if not matched:
                continue
            all_items.extend(matched)
            if len(matched) < 5:
                continue
            title = _section_title(section)
            if _is_poster_section(section):
                cards = [self._make_poster_card(it) for it in matched]
            else:
                cards = [self._make_landscape_card(it) for it in matched]
            self._add_carousel(title, [c for c in cards if c], top_margin=20)

        deduped = _dedup_items(all_items)
        self._mount_catalog_section(target_type, heading, fallback_items=deduped)
        self.rows_box.show_all()

    def _on_vscroll_changed(self, vadj):
        val = vadj.get_value() if vadj is not None else 0.0
        if self._topbar is not None:
            ctx = self._topbar.get_style_context()
            if val > 24:
                ctx.add_class("scrolled")
            else:
                ctx.remove_class("scrolled")
        if self._back_to_top_btn is not None:
            if val > 700:
                self._back_to_top_btn.show()
            else:
                self._back_to_top_btn.hide()
        self._maybe_autoload_more(vadj)

    def _maybe_autoload_more(self, vadj=None):
        if (
            self._is_searching
            or self._active_collection_slug
            or self._active_tab not in ("movies", "tv")
        ):
            return False
        target_type = "movie" if self._active_tab == "movies" else "tv_series"
        st = self._catalog_state[target_type]
        if st["loading"] or not st["items"] or st["page"] >= st["total_pages"]:
            return False
        if vadj is None:
            vadj = self.scroll.get_vadjustment()
        if vadj is None:
            return False
        upper = vadj.get_upper()
        page_size = vadj.get_page_size()
        if upper <= 0 or page_size <= 0:
            return False
        if vadj.get_value() + page_size >= upper - 520:
            self._fetch_catalog(target_type, append=True)
        return False

    def _make_filter_button(self, target_type, field, default_label, options, active_value):
        """Compact dark Gtk.MenuButton + Gtk.Popover dropdown."""
        active_label = default_label
        for val, lbl in options:
            if val == active_value:
                active_label = lbl
                break

        btn = Gtk.MenuButton()
        btn.get_style_context().add_class("filter-btn")
        if field != "sort" and active_value:
            btn.get_style_context().add_class("has-filter")

        btn_box = Gtk.Box(spacing=8)
        lbl_widget = Gtk.Label(label=active_label)
        arrow = Gtk.Label(label="▾")
        arrow.get_style_context().add_class("muted")
        btn_box.pack_start(lbl_widget, False, False, 0)
        btn_box.pack_start(arrow, False, False, 0)
        btn.add(btn_box)

        pop = Gtk.Popover.new(btn)
        pop.get_style_context().add_class("filter-popover")
        pop.set_position(Gtk.PositionType.BOTTOM)

        sc = Gtk.ScrolledWindow()
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sc.set_propagate_natural_height(True)
        sc.set_max_content_height(280)
        sc.set_min_content_width(172)

        list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for val, lbl in options:
            item_btn = Gtk.Button()
            item_btn.set_relief(Gtk.ReliefStyle.NONE)
            item_btn.get_style_context().add_class("popover-item")
            is_active = val == active_value
            if is_active:
                item_btn.get_style_context().add_class("active")
            row = Gtk.Box(spacing=8)
            txt = Gtk.Label(label=lbl, xalign=0)
            row.pack_start(txt, True, True, 0)
            if is_active:
                chk = Gtk.Label(label="✓")
                row.pack_start(chk, False, False, 0)
            item_btn.add(row)

            def on_pick(_b, chosen=val, p=pop):
                p.popdown()
                self._apply_catalog_filter(target_type, field, chosen)

            item_btn.connect("clicked", on_pick)
            list_box.pack_start(item_btn, False, False, 0)

        sc.add(list_box)
        sc.show_all()
        pop.add(sc)
        btn.set_popover(pop)
        return btn

    def _mount_catalog_section(self, target_type, heading, fallback_items=None):
        st = self._catalog_state[target_type]
        opts = self._filter_options.get(target_type)

        header = Gtk.Box(spacing=10)
        header.get_style_context().add_class("row-header")
        header.set_margin_start(48)
        header.set_margin_end(48)
        header.set_margin_top(26)
        header.set_margin_bottom(14)

        tl = Gtk.Label(label=f"Browse {heading}", xalign=0)
        tl.get_style_context().add_class("row-title")
        header.pack_start(tl, False, False, 0)

        self._catalog_status_lbl = Gtk.Label(label="", xalign=0)
        self._catalog_status_lbl.get_style_context().add_class("row-explore")
        self._catalog_status_lbl.set_valign(Gtk.Align.CENTER)
        if st["total"] > 0:
            self._catalog_status_lbl.set_text(f"{st['total']:,} titles")
        elif fallback_items:
            self._catalog_status_lbl.set_text(f"{len(fallback_items)} featured")
        header.pack_start(self._catalog_status_lbl, False, False, 6)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        header.pack_start(spacer, True, True, 0)

        sort_opts = [
            ("popular", "Popular"),
            ("latest", "Latest"),
            ("release", "Release Date"),
            ("rating", "Top Rated"),
        ]
        header.pack_start(
            self._make_filter_button(target_type, "sort", "Popular", sort_opts, st["sort"]),
            False,
            False,
            0,
        )

        genre_opts = [("", "All Genres")]
        for g in (opts or {}).get("genres") or []:
            if isinstance(g, dict) and g.get("slug") and g.get("name"):
                genre_opts.append((str(g["slug"]), str(g["name"])))
        if st["genre"] and not any(v == st["genre"] for v, _l in genre_opts):
            genre_opts.append((st["genre"], st["genre"].replace("-", " ").title()))
        header.pack_start(
            self._make_filter_button(
                target_type, "genre", "All Genres", genre_opts, st["genre"] or ""
            ),
            False,
            False,
            0,
        )

        year_opts = [("", "All Years")]
        for y in (opts or {}).get("years") or []:
            ys = str(y)
            year_opts.append((ys, ys))
        if st["year"] and not any(v == st["year"] for v, _l in year_opts):
            year_opts.append((st["year"], st["year"]))

        # Country filter (Japan, South Korea, Indonesia, US, etc. pinned at top)
        raw_countries = [
            (str(c["code"]), str(c["name"]))
            for c in ((opts or {}).get("countries") or [])
            if isinstance(c, dict) and c.get("code") and c.get("name")
        ]
        by_code = dict(raw_countries)
        country_opts = [("", "All Countries")]
        used_codes = set()
        for code in PRIORITY_COUNTRIES:
            if code in by_code:
                country_opts.append((code, by_code[code]))
                used_codes.add(code)
        for code, name in raw_countries:
            if code not in used_codes:
                country_opts.append((code, name))
        if st["country"] and not any(v == st["country"] for v, _l in country_opts):
            country_opts.append((st["country"], st["country"]))
        header.pack_start(
            self._make_filter_button(
                target_type,
                "country",
                "All Countries",
                country_opts,
                st["country"] or "",
            ),
            False,
            False,
            0,
        )

        header.pack_start(
            self._make_filter_button(
                target_type, "year", "All Years", year_opts, st["year"] or ""
            ),
            False,
            False,
            0,
        )

        if target_type == "movie":
            qual_opts = [("", "All Qualities")]
            for q in (opts or {}).get("qualities") or []:
                qs = str(q)
                qual_opts.append((qs, qs))
            header.pack_start(
                self._make_filter_button(
                    target_type,
                    "quality",
                    "All Qualities",
                    qual_opts,
                    st["quality"] or "",
                ),
                False,
                False,
                0,
            )

        self.rows_box.pack_start(header, False, False, 0)

        # Quick preset chips row (Anime, Korean, Indonesian, 2026, 2025, Action, Sci-Fi, ...)
        preset_scroll = Gtk.ScrolledWindow()
        preset_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        preset_scroll.set_propagate_natural_height(True)
        preset_scroll.set_margin_start(48)
        preset_scroll.set_margin_end(48)
        preset_scroll.set_margin_bottom(14)
        preset_bar = Gtk.Box(spacing=8)

        any_active = bool(st["genre"] or st["country"] or st["year"] or st["quality"])
        for plabel, pvals in CATALOG_PRESETS:
            pbtn = Gtk.Button(label=plabel)
            pbtn.get_style_context().add_class("mood-chip")
            is_match = (
                st["genre"] == pvals["genre"]
                and st["country"] == pvals["country"]
                and st["year"] == pvals["year"]
                and (target_type != "movie" or st["quality"] == pvals["quality"])
            )
            if is_match:
                pbtn.get_style_context().add_class("active")
            pbtn.connect(
                "clicked",
                lambda _b, tt=target_type, pv=pvals: self._apply_catalog_preset(tt, pv),
            )
            preset_bar.pack_start(pbtn, False, False, 0)

        if any_active:
            reset_btn = Gtk.Button(label="✕ Reset")
            reset_btn.get_style_context().add_class("pill")
            reset_btn.connect(
                "clicked",
                lambda _b, tt=target_type: self._apply_catalog_preset(
                    tt, {"genre": "", "country": "", "year": "", "quality": ""}
                ),
            )
            preset_bar.pack_start(reset_btn, False, False, 4)

        preset_scroll.add(preset_bar)
        self.rows_box.pack_start(preset_scroll, False, False, 0)

        self._catalog_flow = self._make_flowbox()
        display_items = st["items"] if st["items"] else (fallback_items or [])
        for item in display_items:
            card = self._make_poster_card(item)
            if card:
                self._catalog_flow.add(card)
        self.rows_box.pack_start(self._catalog_flow, True, True, 0)

        # Infinite-scroll footer (auto-loads on scroll; retry button only on error).
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        footer.set_halign(Gtk.Align.CENTER)
        footer.set_margin_top(22)
        footer.set_margin_bottom(12)
        footer.set_no_show_all(True)

        self._catalog_spinner = Gtk.Spinner()
        self._catalog_spinner.set_no_show_all(True)
        self._catalog_footer_lbl = Gtk.Label(label="")
        self._catalog_footer_lbl.get_style_context().add_class("muted")
        self._catalog_retry_btn = Gtk.Button(label="Retry")
        self._catalog_retry_btn.get_style_context().add_class("pill")
        self._catalog_retry_btn.set_no_show_all(True)
        self._catalog_retry_btn.connect(
            "clicked",
            lambda _b: self._fetch_catalog(target_type, append=bool(st["items"])),
        )

        footer.pack_start(self._catalog_spinner, False, False, 0)
        footer.pack_start(self._catalog_footer_lbl, False, False, 0)
        footer.pack_start(self._catalog_retry_btn, False, False, 0)
        self._catalog_footer = footer
        self.rows_box.pack_start(footer, False, False, 0)
        self._sync_catalog_footer(target_type)

        if opts is None:
            self._fetch_filter_options(target_type)
        if not st["items"] and not st["loading"]:
            self._fetch_catalog(target_type, append=False)

    def _sync_catalog_footer(self, target_type, error_msg=None):
        footer = self._catalog_footer
        if footer is None:
            return
        st = self._catalog_state[target_type]
        if error_msg:
            self._catalog_spinner.stop()
            self._catalog_spinner.hide()
            self._catalog_footer_lbl.set_text(f"Could not load more: {error_msg}")
            self._catalog_footer_lbl.show()
            self._catalog_retry_btn.show()
            footer.show()
        elif st["loading"]:
            self._catalog_retry_btn.hide()
            self._catalog_spinner.show()
            self._catalog_spinner.start()
            self._catalog_footer_lbl.set_text("Loading more titles…")
            self._catalog_footer_lbl.show()
            footer.show()
        elif st["items"] and st["page"] >= st["total_pages"]:
            self._catalog_spinner.stop()
            self._catalog_spinner.hide()
            self._catalog_retry_btn.hide()
            self._catalog_footer_lbl.set_text(f"All {len(st['items']):,} titles loaded")
            self._catalog_footer_lbl.show()
            footer.show()
        else:
            self._catalog_spinner.stop()
            self._catalog_spinner.hide()
            self._catalog_retry_btn.hide()
            footer.hide()

    def _apply_catalog_preset(self, target_type, preset_vals):
        st = self._catalog_state[target_type]
        self._catalog_gen += 1
        for k in ("genre", "country", "year", "quality"):
            if k in preset_vals:
                st[k] = preset_vals[k]
        st["page"] = 1
        st["items"] = []
        st["loading"] = False
        self._render_current_tab()

    def _apply_catalog_filter(self, target_type, field, val):
        st = self._catalog_state[target_type]
        if st[field] == val:
            return
        self._catalog_gen += 1
        st[field] = val
        st["page"] = 1
        st["items"] = []
        st["loading"] = False
        self._render_current_tab()

    def _fetch_filter_options(self, target_type):
        fetcher = (
            self.client.movie_filter_options
            if target_type == "movie"
            else self.client.series_filter_options
        )

        def ok(data):
            if isinstance(data, dict):
                self._filter_options[target_type] = data
                expected_tab = "movie" if self._active_tab == "movies" else "tv_series"
                if (
                    not self._is_searching
                    and not self._active_collection_slug
                    and self._active_tab in ("movies", "tv")
                    and expected_tab == target_type
                ):
                    self._render_current_tab()

        self.run_bg(fetcher, ok, lambda _m: None)

    def _fetch_catalog(self, target_type, append=False):
        st = self._catalog_state[target_type]
        if st["loading"]:
            return
        st["loading"] = True
        next_page = (st["page"] + 1) if append else 1
        self._catalog_gen += 1
        gen = self._catalog_gen
        self._sync_catalog_footer(target_type)
        if self._catalog_status_lbl is not None and not append:
            self._catalog_status_lbl.set_text("Loading…")

        def run():
            if target_type == "movie":
                return self.client.movies(
                    page=next_page,
                    limit=24,
                    sort=st["sort"],
                    genre=st["genre"] or None,
                    country=st["country"] or None,
                    year=st["year"] or None,
                    quality=st["quality"] or None,
                )
            return self.client.series_list(
                page=next_page,
                limit=24,
                sort=st["sort"],
                genre=st["genre"] or None,
                country=st["country"] or None,
                year=st["year"] or None,
            )

        def ok(res):
            if gen != self._catalog_gen:
                return
            st["loading"] = False
            rows = (res.get("data") or []) if isinstance(res, dict) else []
            pag = (res.get("pagination") or {}) if isinstance(res, dict) else {}
            st["page"] = int(pag.get("page") or next_page)
            st["total_pages"] = int(pag.get("totalPages") or 1)
            st["total"] = int(pag.get("total") or len(rows))
            if append:
                existing_keys = {_item_key(it) for it in st["items"]}
                new_rows = [it for it in rows if _item_key(it) not in existing_keys]
                st["items"] = list(st["items"]) + new_rows
            else:
                new_rows = list(rows)
                st["items"] = list(rows)
            expected_tab = "movie" if self._active_tab == "movies" else "tv_series"
            if (
                self._is_searching
                or self._active_collection_slug
                or expected_tab != target_type
                or self._catalog_flow is None
            ):
                return
            if not append:
                _clear_box(self._catalog_flow)
                for item in st["items"]:
                    card = self._make_poster_card(item)
                    if card:
                        self._catalog_flow.add(card)
            else:
                for item in new_rows:
                    card = self._make_poster_card(item)
                    if card:
                        self._catalog_flow.add(card)
            self._catalog_flow.show_all()
            if self._catalog_status_lbl is not None:
                self._catalog_status_lbl.set_text(f"{st['total']:,} titles")
            self._sync_catalog_footer(target_type)
            GLib.idle_add(self._maybe_autoload_more)

        def err(msg):
            if gen != self._catalog_gen:
                return
            st["loading"] = False
            if self._catalog_status_lbl is not None and not append:
                self._catalog_status_lbl.set_text(f"Catalog unavailable: {msg}")
            self._sync_catalog_footer(target_type, error_msg=msg)

        self.run_bg(run, ok, err)

    def _render_popular(self):
        _clear_box(self.rows_box)
        sections = self._get_sections()
        self._hero_container = None
        self._add_page_heading(
            "New & Popular", subtitle="What everyone is watching right now"
        )

        # Quick filter chips for New & Popular (All / Movies / TV Shows / Anime / 2026 / 2025)
        pop_bar = Gtk.Box(spacing=8)
        pop_bar.set_margin_start(48)
        pop_bar.set_margin_end(48)
        pop_bar.set_margin_bottom(10)
        for pkey, plbl in (
            ("all", "All"),
            ("movie", "Movies"),
            ("tv_series", "TV Shows"),
            ("anime", "Anime"),
            ("2026", "2026"),
            ("2025", "2025"),
        ):
            pbtn = Gtk.Button(label=plbl)
            pbtn.get_style_context().add_class("mood-chip")
            if self._popular_filter == pkey:
                pbtn.get_style_context().add_class("active")
            pbtn.connect("clicked", self._set_popular_filter, pkey)
            pop_bar.pack_start(pbtn, False, False, 0)
        self.rows_box.pack_start(pop_bar, False, False, 0)

        def _matches_popular(it):
            flt = self._popular_filter
            if flt == "all":
                return True
            ct, c = _unwrap_item(it)
            if not c:
                return False
            if flt in ("movie", "tv_series"):
                return ct == flt
            if flt == "anime":
                country = str(c.get("country") or "").upper()
                lang = str(c.get("originalLanguage") or "").lower()
                genres = [
                    str((g.get("slug") or g.get("name") or "")).lower()
                    for g in (c.get("genres") or [])
                    if isinstance(g, dict)
                ]
                return country == "JP" or lang == "ja" or any("anim" in g for g in genres)
            yr = imaging.format_year(c.get("releaseDate") or c.get("firstAirDate"))
            return yr == flt

        used_indices = set()
        top10_idx = self._find_top10_section_index(sections)

        def render_matching(
            predicate, fallback_title=None, as_top10=False, as_episodes=False
        ):
            for idx, section in enumerate(sections):
                if idx in used_indices:
                    continue
                if not predicate(idx, section):
                    continue
                raw_items = section.get("data") or []
                items = (
                    raw_items
                    if (as_episodes and self._popular_filter in ("all", "tv_series"))
                    else [it for it in raw_items if _matches_popular(it)]
                )
                if not items:
                    continue
                used_indices.add(idx)
                title = (
                    (section.get("title") or "").strip()
                    or fallback_title
                    or _section_title(section)
                )
                if as_top10 and self._popular_filter == "all":
                    cards = [
                        self._make_top10_card(it, rank)
                        for rank, it in enumerate(items[:10], start=1)
                    ]
                    display_title = (
                        title if "top 10" in title.lower() else f"Top 10 · {title}"
                    )
                    self._add_carousel(
                        display_title,
                        [c for c in cards if c],
                        top_margin=18,
                        spacing=18,
                    )
                elif as_episodes:
                    cards = [self._make_episode_card(it) for it in items]
                    self._add_carousel(title, [c for c in cards if c], top_margin=20)
                else:
                    cards = [self._make_landscape_card(it) for it in items]
                    self._add_carousel(title, [c for c in cards if c], top_margin=20)

        render_matching(
            lambda _i, s: s.get("type") == "tmdb_trending",
            fallback_title="Trending Globally",
        )
        if top10_idx >= 0:
            render_matching(lambda i, _s: i == top10_idx, as_top10=True)
        render_matching(
            lambda _i, s: s.get("type") == "latest_episodes",
            fallback_title="Recently Added Episodes",
            as_episodes=True,
        )
        render_matching(
            lambda _i, s: s.get("type") == "latest_movies",
            fallback_title="Recently Added Movies",
        )
        render_matching(
            lambda _i, s: s.get("type") == "latest_series",
            fallback_title="Recently Added Series",
        )

        if not used_indices:
            self._show_empty("Nothing matching this filter in New & Popular right now.")

        self.rows_box.show_all()

    def _set_popular_filter(self, _btn, flt):
        if self._popular_filter == flt:
            return
        self._popular_filter = flt
        self._render_popular()

    # --- Universes & Collections (Disney+-style Brand Hubs) --------------

    def _render_universes(self):
        _clear_box(self.rows_box)
        self._hero_container = None
        self._browse_gen += 1
        gen = self._browse_gen

        hdr = Gtk.Box(spacing=12)
        hdr.get_style_context().add_class("row-header")
        hdr.set_margin_start(48)
        hdr.set_margin_end(48)
        hdr.set_margin_top(26)
        hdr.set_margin_bottom(14)

        tl = Gtk.Label(label="Universes & Franchises", xalign=0)
        tl.get_style_context().add_class("billboard-title")
        hdr.pack_start(tl, False, False, 0)

        self._universes_count_lbl = Gtk.Label(label="", xalign=0)
        self._universes_count_lbl.get_style_context().add_class("row-explore")
        self._universes_count_lbl.set_valign(Gtk.Align.END)
        self._universes_count_lbl.set_margin_bottom(8)
        hdr.pack_start(self._universes_count_lbl, False, False, 4)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        hdr.pack_start(spacer, True, True, 0)

        filter_entry = Gtk.Entry()
        filter_entry.get_style_context().add_class("search")
        filter_entry.set_placeholder_text("Filter collections…")
        filter_entry.set_size_request(260, -1)
        filter_entry.set_valign(Gtk.Align.CENTER)
        filter_entry.set_text(self._collection_filter)
        filter_entry.set_icon_from_icon_name(
            Gtk.EntryIconPosition.PRIMARY, "edit-find-symbolic"
        )
        filter_entry.set_icon_from_icon_name(
            Gtk.EntryIconPosition.SECONDARY, "edit-clear-symbolic"
        )

        def on_filter_changed(entry):
            self._collection_filter = entry.get_text()
            self._populate_universes_flow()

        def on_filter_icon(entry, pos, _ev):
            if pos == Gtk.EntryIconPosition.SECONDARY:
                entry.set_text("")

        filter_entry.connect("changed", on_filter_changed)
        filter_entry.connect("icon-press", on_filter_icon)
        hdr.pack_start(filter_entry, False, False, 0)
        self.rows_box.pack_start(hdr, False, False, 0)

        if self._collections_data is None:
            load_box = Gtk.Box(spacing=10)
            load_box.set_halign(Gtk.Align.CENTER)
            load_box.set_margin_top(64)
            sp = Gtk.Spinner()
            sp.start()
            lbl = Gtk.Label(label="Loading universes & franchises…")
            lbl.get_style_context().add_class("muted")
            load_box.pack_start(sp, False, False, 0)
            load_box.pack_start(lbl, False, False, 0)
            self.rows_box.pack_start(load_box, False, False, 0)
            self.rows_box.show_all()

            if not self._collections_loading:
                self._collections_loading = True

                def ok(data):
                    self._collections_loading = False
                    cols = (data.get("collections") or []) if isinstance(data, dict) else []
                    self._collections_data = list(cols)
                    if (
                        gen == self._browse_gen
                        and self._active_tab == "universes"
                        and not self._is_searching
                        and not self._active_collection_slug
                    ):
                        self._render_universes()

                def err(msg):
                    self._collections_loading = False
                    if (
                        gen == self._browse_gen
                        and self._active_tab == "universes"
                        and not self._is_searching
                        and not self._active_collection_slug
                    ):
                        self._show_error(
                            f"Could not load collections: {msg}",
                            lambda: self._render_universes(),
                        )

                self.run_bg(self.client.collections, ok, err)
            return

        flow = Gtk.FlowBox()
        flow.set_valign(Gtk.Align.START)
        flow.set_halign(Gtk.Align.FILL)
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_homogeneous(True)
        flow.set_column_spacing(16)
        flow.set_row_spacing(18)
        flow.set_min_children_per_line(2)
        flow.set_max_children_per_line(5)
        flow.set_margin_start(44)
        flow.set_margin_end(44)
        self._universes_flow = flow
        self.rows_box.pack_start(flow, True, True, 0)

        self._populate_universes_flow()
        self.rows_box.show_all()

    def _populate_universes_flow(self):
        flow = self._universes_flow
        if not _widget_alive(flow):
            return
        _clear_box(flow)
        cols = self._collections_data or []
        q = (self._collection_filter or "").strip().lower()
        if q:
            matched = [
                c
                for c in cols
                if q in (c.get("title") or "").lower()
                or q in (c.get("description") or "").lower()
                or q in (c.get("kind") or "").lower()
            ]
        else:
            matched = list(cols)
        if _widget_alive(self._universes_count_lbl):
            if q:
                self._universes_count_lbl.set_text(
                    f"{len(matched)} of {len(cols)} collections"
                )
            else:
                self._universes_count_lbl.set_text(f"{len(cols)} collections")
        for col in matched:
            card = self._make_hub_card(col)
            if card:
                flow.add(card)
        flow.show_all()

    def _render_collection_detail(self, slug, data):
        _clear_box(self.rows_box)
        self._hero_container = None
        if not isinstance(data, dict):
            self._show_empty("Collection details are unavailable.")
            self.rows_box.show_all()
            return

        col = data.get("collection") or {}
        sections = data.get("sections") or []
        title = col.get("title") or slug.replace("-", " ").title()
        desc = (col.get("description") or "").strip()
        kind = (col.get("kind") or "collection").upper()
        backdrop = col.get("backdropPath") or col.get("posterPath")
        item_count = col.get("itemCount")
        y1 = imaging.format_year(col.get("firstReleaseDate"))
        y2 = imaging.format_year(col.get("lastReleaseDate"))

        overlay = Gtk.Overlay()
        overlay.get_style_context().add_class("skeleton-box")
        overlay.set_size_request(-1, COLLECTION_HERO_H)
        overlay.set_hexpand(True)

        bg_scroller = Gtk.ScrolledWindow()
        bg_scroller.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
        bg_scroller.set_propagate_natural_width(False)
        bg_scroller.set_size_request(-1, COLLECTION_HERO_H)
        bg_scroller.set_hexpand(True)

        bg_img = Gtk.Image()
        bg_img.set_size_request(-1, COLLECTION_HERO_H)
        bg_img.set_halign(Gtk.Align.FILL)
        bg_img.set_valign(Gtk.Align.FILL)
        bg_scroller.add(bg_img)
        overlay.add(bg_scroller)

        gen = self._browse_gen

        def on_bg(pix):
            if gen == self._browse_gen and pix is not None and _widget_alive(bg_img):
                bg_img.set_from_pixbuf(pix)

        imaging.load_backdrop_billboard(
            backdrop,
            COLLECTION_HERO_W,
            COLLECTION_HERO_H,
            on_bg,
            size=imaging.TMDB_BACKDROP,
            left_scrim=True,
            bottom_scrim=True,
            widget=bg_img,
        )

        # Back button in top-left corner of saga hero.
        back_btn = Gtk.Button(label="← Back")
        back_btn.get_style_context().add_class("nf-info")
        back_btn.set_valign(Gtk.Align.START)
        back_btn.set_halign(Gtk.Align.START)
        back_btn.set_margin_start(48)
        back_btn.set_margin_top(22)
        back_btn.connect(
            "clicked",
            lambda _b: self._on_tab_clicked(None, self._collection_return_tab or "universes"),
        )
        overlay.add_overlay(back_btn)

        info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        info_box.set_valign(Gtk.Align.END)
        info_box.set_halign(Gtk.Align.START)
        info_box.set_margin_start(48)
        info_box.set_margin_bottom(28)
        info_box.set_margin_end(48)

        meta_top = Gtk.Box(spacing=10)
        kind_lbl = Gtk.Label(label=kind, xalign=0)
        kind_lbl.get_style_context().add_class("hub-kind")
        meta_top.pack_start(kind_lbl, False, False, 0)
        if y1 and y2 and y1 != y2:
            yr_lbl = Gtk.Label(label=f"{y1}–{y2}", xalign=0)
            yr_lbl.get_style_context().add_class("meta-text")
            meta_top.pack_start(yr_lbl, False, False, 0)
        elif y1:
            yr_lbl = Gtk.Label(label=y1, xalign=0)
            yr_lbl.get_style_context().add_class("meta-text")
            meta_top.pack_start(yr_lbl, False, False, 0)
        if item_count:
            cnt_lbl = Gtk.Label(
                label=f"{item_count} title{'s' if item_count != 1 else ''}", xalign=0
            )
            cnt_lbl.get_style_context().add_class("meta-text")
            meta_top.pack_start(cnt_lbl, False, False, 0)
        info_box.pack_start(meta_top, False, False, 0)

        t_lbl = Gtk.Label(label=title, xalign=0)
        t_lbl.get_style_context().add_class("detail-hero-title")
        t_lbl.set_line_wrap(True)
        t_lbl.set_max_width_chars(38)
        info_box.pack_start(t_lbl, False, False, 0)

        if desc:
            d_lbl = Gtk.Label(label=desc, xalign=0)
            d_lbl.get_style_context().add_class("billboard-overview")
            d_lbl.set_line_wrap(True)
            d_lbl.set_max_width_chars(72)
            d_lbl.set_lines(3)
            d_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            info_box.pack_start(d_lbl, False, False, 0)

        overlay.add_overlay(info_box)
        self.rows_box.pack_start(overlay, False, False, 0)

        rendered_any = False
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            items = sec.get("items") or []
            if not items:
                continue
            rendered_any = True
            sec_title = (sec.get("title") or "").strip() or title
            sec_desc = (sec.get("description") or "").strip()

            hdr = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            hdr.set_margin_start(48)
            hdr.set_margin_end(48)
            hdr.set_margin_top(26)
            hdr.set_margin_bottom(12)

            title_row = Gtk.Box(spacing=10)
            st_lbl = Gtk.Label(label=sec_title, xalign=0)
            st_lbl.get_style_context().add_class("row-title")
            title_row.pack_start(st_lbl, False, False, 0)
            sc_lbl = Gtk.Label(
                label=f"{len(items)} title{'s' if len(items) != 1 else ''}", xalign=0
            )
            sc_lbl.get_style_context().add_class("row-explore")
            sc_lbl.set_valign(Gtk.Align.CENTER)
            title_row.pack_start(sc_lbl, False, False, 0)
            hdr.pack_start(title_row, False, False, 0)

            if sec_desc:
                sd_lbl = Gtk.Label(label=sec_desc, xalign=0)
                sd_lbl.get_style_context().add_class("subtle")
                sd_lbl.set_line_wrap(True)
                sd_lbl.set_max_width_chars(88)
                hdr.pack_start(sd_lbl, False, False, 0)

            self.rows_box.pack_start(hdr, False, False, 0)

            flow = self._make_flowbox()
            for item in items:
                card = self._make_poster_card(item)
                if card:
                    flow.add(card)
            self.rows_box.pack_start(flow, True, True, 0)

        if not rendered_any:
            self._show_empty("No titles listed in this collection yet.")

        self.rows_box.show_all()

    # --- Library Hub (To Watch / Bookmarks / History / Missing) ----------

    def _render_library(self):
        _clear_box(self.rows_box)
        self._hero_container = None
        self._add_page_heading("Library", subtitle="Your watchlist, bookmarks, history & requests")

        wishlist_items = store.list_wishlist() or []
        bookmarks_all = store.list_bookmarks() or []
        history_items = store.list_recent_watched(limit=40) or []
        missing_items = store.list_missing_requests() or []
        counts = {
            "wishlist": len(wishlist_items),
            "bookmarks": len(bookmarks_all),
            "history": len(history_items),
            "missing": len(missing_items),
        }

        tab_bar = Gtk.Box(spacing=8)
        tab_bar.set_margin_start(48)
        tab_bar.set_margin_end(48)
        tab_bar.set_margin_top(6)
        tab_bar.set_margin_bottom(18)

        for key, label in LIB_TABS:
            btn_lbl = f"{label} ({counts[key]})" if counts[key] > 0 else label
            tbtn = Gtk.Button(label=btn_lbl)
            tbtn.get_style_context().add_class("lib-tab")
            if self._lib_tab == key:
                tbtn.get_style_context().add_class("active")
            tbtn.connect("clicked", self._set_lib_tab, key)
            tab_bar.pack_start(tbtn, False, False, 0)

        self.rows_box.pack_start(tab_bar, False, False, 0)

        if self._lib_tab == "wishlist":
            self._render_lib_wishlist(wishlist_items)
        elif self._lib_tab == "bookmarks":
            self._render_lib_bookmarks()
        elif self._lib_tab == "history":
            self._render_lib_history(history_items)
        elif self._lib_tab == "missing":
            self._render_lib_missing(missing_items)
        else:
            self._render_lib_wishlist(wishlist_items)

        self.rows_box.show_all()

    def _set_lib_tab(self, _btn, key):
        self._lib_tab = key
        self._render_library()

    def _render_lib_wishlist(self, items):
        if not items:
            self._show_empty(
                "Your To Watch list is empty. Click + on any title to save it here.",
                cta_label="Browse Home",
                cta_cb=lambda: self._on_tab_clicked(None, "home"),
            )
            return

        flow = self._make_flowbox()
        for item in items:
            meta = _build_item_meta(item)
            if not meta:
                continue

            def _rm(m=meta):
                if store.is_in_wishlist(m["contentType"], m["id"]):
                    store.toggle_wishlist(m)
                self._render_library()

            card = self._make_poster_card(
                item,
                show_remove=True,
                remove_tooltip="Remove from To Watch",
                on_remove_cb=_rm,
            )
            if card:
                flow.add(card)
        self.rows_box.pack_start(flow, True, True, 0)

    def _render_lib_bookmarks(self):
        folders = store.list_bookmark_folders() or []
        if self._bookmark_folder and self._bookmark_folder not in folders:
            self._bookmark_folder = None

        fbar = Gtk.Box(spacing=8)
        fbar.set_margin_start(48)
        fbar.set_margin_end(48)
        fbar.set_margin_bottom(16)

        fscroll = Gtk.ScrolledWindow()
        fscroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        fscroll.set_propagate_natural_height(True)
        fscroll.set_hexpand(True)

        pills_box = Gtk.Box(spacing=6)
        all_btn = Gtk.Button(label="All")
        all_btn.get_style_context().add_class("pill")
        if self._bookmark_folder is None:
            all_btn.get_style_context().add_class("active")
        all_btn.connect("clicked", lambda _b: self._set_bookmark_folder(None))
        pills_box.pack_start(all_btn, False, False, 0)

        for fname in folders:
            fbtn = Gtk.Button(label=str(fname))
            fbtn.get_style_context().add_class("pill")
            if self._bookmark_folder == fname:
                fbtn.get_style_context().add_class("active")
            fbtn.connect("clicked", lambda _b, n=fname: self._set_bookmark_folder(n))
            pills_box.pack_start(fbtn, False, False, 0)

        fscroll.add(pills_box)
        fbar.pack_start(fscroll, True, True, 0)

        new_entry = Gtk.Entry()
        new_entry.get_style_context().add_class("search")
        new_entry.set_placeholder_text("New folder…")
        new_entry.set_size_request(150, -1)

        def on_add_folder(_w=None):
            name = new_entry.get_text().strip()
            if not name:
                return
            store.add_bookmark_folder(name)
            self._bookmark_folder = name
            self._render_library()

        new_entry.connect("activate", on_add_folder)
        add_btn = Gtk.Button(label="+ New Folder")
        add_btn.get_style_context().add_class("pill")
        add_btn.connect("clicked", on_add_folder)
        fbar.pack_start(new_entry, False, False, 0)
        fbar.pack_start(add_btn, False, False, 0)

        self.rows_box.pack_start(fbar, False, False, 0)

        items = store.list_bookmarks(folder=self._bookmark_folder) or []
        if not items:
            folder_desc = (
                f'in "{self._bookmark_folder}"' if self._bookmark_folder else "yet"
            )
            self._show_empty(
                f"No bookmarked titles {folder_desc}. Click ☆ on any title to bookmark it."
            )
        else:
            flow = self._make_flowbox()
            for item in items:
                meta = _build_item_meta(item)
                if not meta:
                    continue

                def _rm(m=meta):
                    store.remove_bookmark(m["contentType"], m["id"])
                    self._render_library()

                card = self._make_poster_card(
                    item,
                    show_remove=True,
                    remove_tooltip="Remove bookmark",
                    on_remove_cb=_rm,
                )
                if card:
                    flow.add(card)
            self.rows_box.pack_start(flow, True, True, 0)

        # Saved Scene Moments section.
        scenes = store.list_scene_bookmarks(limit=50) or []
        if scenes:
            hdr = Gtk.Box(spacing=10)
            hdr.set_margin_start(48)
            hdr.set_margin_end(48)
            hdr.set_margin_top(28)
            hdr.set_margin_bottom(12)
            st = Gtk.Label(label="Saved Scene Moments", xalign=0)
            st.get_style_context().add_class("row-title")
            hdr.pack_start(st, False, False, 0)
            sc = Gtk.Label(label=f"{len(scenes)} saved", xalign=0)
            sc.get_style_context().add_class("row-explore")
            sc.set_valign(Gtk.Align.CENTER)
            hdr.pack_start(sc, False, False, 0)
            self.rows_box.pack_start(hdr, False, False, 0)

            sflow = Gtk.FlowBox()
            sflow.set_valign(Gtk.Align.START)
            sflow.set_halign(Gtk.Align.FILL)
            sflow.set_selection_mode(Gtk.SelectionMode.NONE)
            sflow.set_column_spacing(10)
            sflow.set_row_spacing(10)
            sflow.set_min_children_per_line(2)
            sflow.set_max_children_per_line(4)
            sflow.set_margin_start(48)
            sflow.set_margin_end(48)
            sflow.set_margin_bottom(16)

            for scene in scenes:
                if not isinstance(scene, dict):
                    continue
                scene_id = scene.get("sceneId") or scene.get("id")
                s_title = scene.get("title") or "Untitled"
                pos = float(scene.get("position") or scene.get("timestamp") or 0)
                note = (scene.get("note") or scene.get("label") or "").strip()
                s_ct = scene.get("contentType") or "movie"
                s_cid = scene.get("contentId") if scene.get("contentId") is not None else scene.get("mediaId")
                if s_cid is None:
                    s_cid = scene.get("id")

                row_box = Gtk.Box(spacing=6)
                chip_txt = f"★ {s_title} · {imaging.fmt_time(pos)}"
                if note:
                    chip_txt = f"{chip_txt} — {note}"
                chip_btn = Gtk.Button(label=chip_txt)
                chip_btn.get_style_context().add_class("scene-chip")
                chip_btn.set_tooltip_text(f"Jump to {imaging.fmt_time(pos)} in {s_title}")
                lbl_child = chip_btn.get_child()
                if isinstance(lbl_child, Gtk.Label):
                    lbl_child.set_ellipsize(Pango.EllipsizeMode.END)
                    lbl_child.set_max_width_chars(38)

                def on_jump(_b, sc_obj=scene):
                    meta = store.scene_to_play_meta(sc_obj)
                    s_ct = meta.get("contentType") or sc_obj.get("contentType") or "movie"
                    s_cid = (
                        sc_obj.get("contentId")
                        if sc_obj.get("contentId") is not None
                        else sc_obj.get("id")
                    )
                    s_title = meta.get("title") or sc_obj.get("title") or "Untitled"
                    s_pos = float(sc_obj.get("position") or sc_obj.get("timestamp") or 0)
                    self.on_play(s_ct, s_cid, s_title, meta, resume_at=s_pos)

                chip_btn.connect("clicked", on_jump)
                row_box.pack_start(chip_btn, True, True, 0)

                rm_btn = Gtk.Button(label="×")
                rm_btn.get_style_context().add_class("remove-btn")
                rm_btn.set_valign(Gtk.Align.CENTER)
                rm_btn.set_tooltip_text("Remove scene bookmark")

                def on_rm_scene(_b, sid=scene_id):
                    if sid is not None:
                        store.remove_scene_bookmark(sid)
                    self._render_library()

                rm_btn.connect("clicked", on_rm_scene)
                row_box.pack_start(rm_btn, False, False, 0)
                sflow.add(row_box)

            self.rows_box.pack_start(sflow, False, False, 0)

    def _set_bookmark_folder(self, folder):
        self._bookmark_folder = folder
        self._render_library()

    def _render_lib_history(self, items):
        hbar = Gtk.Box(spacing=10)
        hbar.set_margin_start(48)
        hbar.set_margin_end(48)
        hbar.set_margin_bottom(14)

        lbl = Gtk.Label(
            label=f"{len(items)} recently watched title{'s' if len(items) != 1 else ''}",
            xalign=0,
        )
        lbl.get_style_context().add_class("subtle")
        hbar.pack_start(lbl, False, False, 0)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        hbar.pack_start(spacer, True, True, 0)

        if items:
            clear_btn = Gtk.Button(label="Clear History")
            clear_btn.get_style_context().add_class("pill")

            def on_clear(_b):
                store.clear_recent_watched()
                self._render_library()

            clear_btn.connect("clicked", on_clear)
            hbar.pack_start(clear_btn, False, False, 0)

        self.rows_box.pack_start(hbar, False, False, 0)

        if not items:
            self._show_empty(
                "No watch history yet. Titles you watch will appear here.",
                cta_label="Browse Home",
                cta_cb=lambda: self._on_tab_clicked(None, "home"),
            )
            return

        flow = self._make_flowbox()
        for item in items:
            meta = _build_item_meta(item)
            if not meta:
                continue

            def _rm(m=meta):
                store.remove_recent_watched(m["contentType"], m["slug"] or m["id"])
                self._render_library()

            card = self._make_poster_card(
                item,
                show_remove=True,
                remove_tooltip="Remove from History",
                on_remove_cb=_rm,
            )
            if card:
                flow.add(card)
        self.rows_box.pack_start(flow, True, True, 0)

    def _render_lib_missing(self, requests):
        # Add Request form card (.callout-card)
        form_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        form_card.get_style_context().add_class("callout-card")
        form_card.set_margin_start(48)
        form_card.set_margin_end(48)
        form_card.set_margin_bottom(18)

        ftitle = Gtk.Label(label="Missing / Request List", xalign=0)
        ftitle.get_style_context().add_class("row-title")
        form_card.pack_start(ftitle, False, False, 0)

        form_row = Gtk.Box(spacing=10)
        title_entry = Gtk.Entry()
        title_entry.get_style_context().add_class("search")
        title_entry.set_placeholder_text("Movie or series title not on IDLIX…")
        title_entry.set_hexpand(True)
        form_row.pack_start(title_entry, True, True, 0)

        type_box = Gtk.Box(spacing=4)
        mv_btn = Gtk.Button(label="Movie")
        tv_btn = Gtk.Button(label="TV Series")
        mv_btn.get_style_context().add_class("pill")
        tv_btn.get_style_context().add_class("pill")

        def sync_type_btns():
            if self._missing_type == "movie":
                mv_btn.get_style_context().add_class("active")
                tv_btn.get_style_context().remove_class("active")
            else:
                tv_btn.get_style_context().add_class("active")
                mv_btn.get_style_context().remove_class("active")

        sync_type_btns()

        def set_type(t):
            self._missing_type = t
            sync_type_btns()

        mv_btn.connect("clicked", lambda _b: set_type("movie"))
        tv_btn.connect("clicked", lambda _b: set_type("tv_series"))
        type_box.pack_start(mv_btn, False, False, 0)
        type_box.pack_start(tv_btn, False, False, 0)
        form_row.pack_start(type_box, False, False, 0)

        year_entry = Gtk.Entry()
        year_entry.get_style_context().add_class("search")
        year_entry.set_placeholder_text("Year")
        year_entry.set_size_request(80, -1)
        form_row.pack_start(year_entry, False, False, 0)

        note_entry = Gtk.Entry()
        note_entry.get_style_context().add_class("search")
        note_entry.set_placeholder_text("Director / reason (optional)")
        note_entry.set_size_request(200, -1)
        form_row.pack_start(note_entry, False, False, 0)

        def on_add(_w=None):
            t = title_entry.get_text().strip()
            if not t:
                title_entry.grab_focus()
                return
            store.add_missing_request(
                t,
                content_type=self._missing_type,
                year=year_entry.get_text().strip(),
                note=note_entry.get_text().strip(),
            )
            self._missing_status_msg = f'Added "{t}" to your Missing list.'
            self._render_library()

        title_entry.connect("activate", on_add)
        add_btn = Gtk.Button(label="+ Add Request")
        add_btn.get_style_context().add_class("nf-play")
        add_btn.connect("clicked", on_add)
        form_row.pack_start(add_btn, False, False, 0)

        form_card.pack_start(form_row, False, False, 0)
        self.rows_box.pack_start(form_card, False, False, 0)

        # Action bar with bulk availability check.
        abar = Gtk.Box(spacing=10)
        abar.set_margin_start(48)
        abar.set_margin_end(48)
        abar.set_margin_bottom(14)

        found_n = sum(1 for r in requests if (r.get("status") or "").lower() == "found")
        wait_n = len(requests) - found_n
        sum_lbl = Gtk.Label(
            label=f"{len(requests)} request{'s' if len(requests) != 1 else ''} · {found_n} available · {wait_n} waiting",
            xalign=0,
        )
        sum_lbl.get_style_context().add_class("subtle")
        abar.pack_start(sum_lbl, False, False, 0)

        if self._missing_status_msg:
            msg_lbl = Gtk.Label(label=self._missing_status_msg, xalign=0)
            msg_lbl.get_style_context().add_class("match-score")
            abar.pack_start(msg_lbl, False, False, 8)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        abar.pack_start(spacer, True, True, 0)

        if requests:
            check_lbl = (
                "Checking IDLIX…"
                if self._missing_checking
                else "↻ Check Availability on IDLIX"
            )
            check_all_btn = Gtk.Button(label=check_lbl)
            check_all_btn.get_style_context().add_class("pill")
            check_all_btn.set_sensitive(not self._missing_checking)
            check_all_btn.connect("clicked", lambda _b: self._check_missing_requests(requests))
            abar.pack_start(check_all_btn, False, False, 0)

        self.rows_box.pack_start(abar, False, False, 0)

        if not requests:
            self._show_empty(
                "No missing titles saved yet. Add a movie or series you can't find on IDLIX, "
                "and check back anytime to see if it gets uploaded!"
            )
            return

        list_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        list_col.set_margin_start(48)
        list_col.set_margin_end(48)
        list_col.set_margin_bottom(24)

        for req in requests:
            if not isinstance(req, dict):
                continue
            list_col.pack_start(self._make_request_card(req), False, False, 0)

        self.rows_box.pack_start(list_col, False, False, 0)

    def _make_request_card(self, req):
        req_id = req.get("id")
        title = req.get("title") or ""
        ct = req.get("contentType") or "movie"
        year = str(req.get("year") or "").strip()
        note = str(req.get("note") or "").strip()
        status = (req.get("status") or "waiting").lower()
        is_found = status == "found"

        card = Gtk.Box(spacing=14)
        card.get_style_context().add_class("request-card")

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        left.set_hexpand(True)

        top_row = Gtk.Box(spacing=10)
        t_lbl = Gtk.Label(label=title, xalign=0)
        t_lbl.get_style_context().add_class("ep-title")
        t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        top_row.pack_start(t_lbl, False, False, 0)

        badge = Gtk.Label(label="Available Now!" if is_found else "Waiting")
        badge.get_style_context().add_class("badge-found" if is_found else "badge-waiting")
        badge.set_valign(Gtk.Align.CENTER)
        top_row.pack_start(badge, False, False, 0)
        left.pack_start(top_row, False, False, 0)

        meta_parts = ["TV Series" if ct == "tv_series" else "Movie"]
        if year:
            meta_parts.append(year)
        if note:
            meta_parts.append(note)
        meta_lbl = Gtk.Label(label=" · ".join(meta_parts), xalign=0)
        meta_lbl.get_style_context().add_class("subtle")
        meta_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        left.pack_start(meta_lbl, False, False, 0)

        card.pack_start(left, True, True, 0)

        right = Gtk.Box(spacing=8)
        right.set_valign(Gtk.Align.CENTER)

        matched_slug = req.get("matchedSlug")
        matched_title = req.get("matchedTitle") or title
        matched_type = req.get("matchedType") or ct
        matched_poster = req.get("matchedPoster")
        if not matched_slug:
            matched_obj = req.get("matchedItem") or req.get("matched_item")
            if isinstance(matched_obj, dict):
                matched_slug = matched_obj.get("slug")
                matched_title = matched_obj.get("title") or matched_title
                matched_type = matched_obj.get("contentType") or matched_type
                matched_poster = matched_obj.get("posterPath") or matched_poster

        if is_found and matched_slug:
            matched_meta = {
                "contentType": matched_type,
                "id": matched_slug,
                "slug": matched_slug,
                "title": matched_title,
                "posterPath": matched_poster,
            }
            open_btn = Gtk.Button(label="Open Title →")
            open_btn.get_style_context().add_class("nf-play")
            open_btn.connect(
                "clicked",
                lambda _b, c=matched_type, s=matched_slug, t=matched_title, m=matched_meta: self._open_detail(
                    c, s, s, t, m
                ),
            )
            right.pack_start(open_btn, False, False, 0)

        chk_btn = Gtk.Button(label="Check")
        chk_btn.get_style_context().add_class("pill")
        chk_btn.set_sensitive(not self._missing_checking)
        chk_btn.connect("clicked", lambda _b, r=req: self._check_missing_requests([r]))
        right.pack_start(chk_btn, False, False, 0)

        rm_btn = Gtk.Button(label="×")
        rm_btn.get_style_context().add_class("remove-btn")
        rm_btn.set_tooltip_text("Remove request")

        def on_rm(_b, rid=req_id):
            if rid is not None:
                store.remove_missing_request(rid)
            self._render_library()

        rm_btn.connect("clicked", on_rm)
        right.pack_start(rm_btn, False, False, 0)

        card.pack_start(right, False, False, 0)
        return card

    def _check_missing_requests(self, targets):
        targets = [r for r in (targets or []) if isinstance(r, dict) and r.get("title")]
        if not targets or self._missing_checking:
            return
        self._missing_checking = True
        self._missing_status_msg = "Checking availability on IDLIX…"
        if self._active_tab == "library" and self._lib_tab == "missing":
            self._render_library()

        def run():
            found_count = 0
            checked_count = 0
            for req in targets:
                if len(targets) > 1 and (req.get("status") or "").lower() == "found":
                    continue
                checked_count += 1
                try:
                    res = self.client.search(req["title"])
                    results = (res.get("results") or []) if isinstance(res, dict) else []
                    match = _find_best_search_match(req, results)
                    if match is not None:
                        store.update_missing_status(req["id"], "found", matched_item=match)
                        found_count += 1
                    else:
                        store.update_missing_status(req["id"], "waiting", matched_item=None)
                except Exception:
                    continue
            return found_count, checked_count

        def ok(result):
            self._missing_checking = False
            found_count, checked_count = result
            if checked_count == 0:
                self._missing_status_msg = "All requests are already marked available."
            elif found_count > 0:
                self._missing_status_msg = (
                    f"Found {found_count} newly available title{'s' if found_count != 1 else ''}!"
                )
            else:
                self._missing_status_msg = (
                    f"Checked {checked_count} title{'s' if checked_count != 1 else ''} — still waiting."
                )
            if (
                self._active_tab == "library"
                and self._lib_tab == "missing"
                and not self._is_searching
                and not self._active_collection_slug
            ):
                self._render_library()

        def err(msg):
            self._missing_checking = False
            self._missing_status_msg = f"Check failed: {msg}"
            if (
                self._active_tab == "library"
                and self._lib_tab == "missing"
                and not self._is_searching
                and not self._active_collection_slug
            ):
                self._render_library()

        self.run_bg(run, ok, err)

    # --- search view -----------------------------------------------------

    def _make_missing_callout(self, query):
        card = Gtk.Box(spacing=14)
        card.get_style_context().add_class("callout-card")
        card.set_margin_start(48)
        card.set_margin_end(48)
        card.set_margin_top(22)
        card.set_margin_bottom(10)

        msg_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        msg_box.set_hexpand(True)
        heading = Gtk.Label(label=f'Can\'t find "{query}" on IDLIX?', xalign=0)
        heading.get_style_context().add_class("ep-title")
        sub = Gtk.Label(
            label="Save it to your Missing / Request list and check availability anytime.",
            xalign=0,
        )
        sub.get_style_context().add_class("subtle")
        msg_box.pack_start(heading, False, False, 0)
        msg_box.pack_start(sub, False, False, 0)
        card.pack_start(msg_box, True, True, 0)

        btn_box = Gtk.Box(spacing=8)
        btn_box.set_valign(Gtk.Align.CENTER)

        existing = store.list_missing_requests() or []
        norm_q = _norm_title(query)
        already = any(_norm_title(r.get("title") or "") == norm_q for r in existing)

        save_btn = Gtk.Button(
            label="✓ Saved to Missing List" if already else "+ Save to Missing / Request List"
        )
        save_btn.get_style_context().add_class("pill" if already else "nf-play")
        save_btn.set_sensitive(not already)

        view_btn = Gtk.Button(label="View Missing List")
        view_btn.get_style_context().add_class("pill")
        view_btn.set_no_show_all(True)
        if already:
            view_btn.show()
        view_btn.connect("clicked", lambda _b: self._open_library_tab("missing"))

        def on_save(_b):
            default_ct = "tv_series" if self._active_tab == "tv" else "movie"
            store.add_missing_request(query, content_type=default_ct)
            save_btn.set_label("✓ Saved to Missing List")
            save_btn.get_style_context().remove_class("nf-play")
            save_btn.get_style_context().add_class("pill")
            save_btn.set_sensitive(False)
            view_btn.show()

        save_btn.connect("clicked", on_save)
        btn_box.pack_start(save_btn, False, False, 0)
        btn_box.pack_start(view_btn, False, False, 0)
        card.pack_start(btn_box, False, False, 0)
        return card

    def _render_search(self):
        _clear_box(self.rows_box)
        self._hero_container = None

        filtered = [
            it
            for it in self._search_results
            if self._search_filter == "all"
            or _unwrap_item(it)[0] == self._search_filter
        ]

        header = Gtk.Box(spacing=10)
        header.set_margin_start(48)
        header.set_margin_end(48)
        header.set_margin_top(24)
        header.set_margin_bottom(14)

        title = Gtk.Label(
            label=f'Search results for "{self._search_query}"', xalign=0
        )
        title.get_style_context().add_class("row-title")
        title.set_ellipsize(Pango.EllipsizeMode.END)
        header.pack_start(title, False, False, 0)

        count_lbl = Gtk.Label(
            label=f"{len(filtered)} result{'s' if len(filtered) != 1 else ''}"
        )
        count_lbl.get_style_context().add_class("row-explore")
        count_lbl.set_valign(Gtk.Align.CENTER)
        header.pack_start(count_lbl, False, False, 4)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        header.pack_start(spacer, True, True, 0)

        for key, label in (("all", "All"), ("movie", "Movies"), ("tv_series", "TV Shows")):
            pill = Gtk.Button(label=label)
            pill.get_style_context().add_class("pill")
            if self._search_filter == key:
                pill.get_style_context().add_class("active")
            pill.connect("clicked", self._set_search_filter, key)
            header.pack_start(pill, False, False, 0)

        back_btn = Gtk.Button(label="Back to Browse")
        back_btn.get_style_context().add_class("pill")
        back_btn.connect("clicked", lambda _b: self.clear_search())
        header.pack_start(back_btn, False, False, 6)

        self.rows_box.pack_start(header, False, False, 0)

        # In-place container for Recent + Trending search chips (avoids full page rebuild).
        self._trending_search_container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=0
        )
        self.rows_box.pack_start(self._trending_search_container, False, False, 0)
        self._populate_search_chips()

        if self._trending_queries is None:

            def _on_trending(data):
                queries = (data.get("trending") or []) if isinstance(data, dict) else []
                self._trending_queries = [str(q) for q in queries[:10] if q]
                if self._is_searching and self._trending_queries:
                    self._populate_search_chips()

            self.run_bg(self.client.search_trending, _on_trending, lambda _m: None)

        if not filtered:
            self._show_empty(f'No matching titles found for "{self._search_query}".')
            self.rows_box.pack_start(
                self._make_missing_callout(self._search_query), False, False, 0
            )
            self.rows_box.show_all()
            return

        flow = self._make_flowbox()
        for item in filtered:
            card = self._make_poster_card(item)
            if card:
                flow.add(card)
        self.rows_box.pack_start(flow, True, True, 0)
        self.rows_box.pack_start(
            self._make_missing_callout(self._search_query), False, False, 0
        )
        self.rows_box.show_all()

    def _populate_search_chips(self):
        container = self._trending_search_container
        if not _widget_alive(container):
            return
        _clear_box(container)
        recent = store.list_search_history(limit=8) or []
        trending = self._trending_queries or []
        if not recent and not trending:
            container.hide()
            return

        tscroll = Gtk.ScrolledWindow()
        tscroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        tscroll.set_propagate_natural_height(True)
        tscroll.set_margin_start(48)
        tscroll.set_margin_end(48)
        tscroll.set_margin_bottom(12)
        tbar = Gtk.Box(spacing=6)

        if recent:
            rlbl = Gtk.Label(label="Recent:")
            rlbl.get_style_context().add_class("trending-label")
            tbar.pack_start(rlbl, False, False, 2)
            for q in recent[:6]:
                qbtn = Gtk.Button(label=q)
                qbtn.get_style_context().add_class("pill")
                qbtn.connect("clicked", self._run_trending_query, q)
                tbar.pack_start(qbtn, False, False, 0)

        if trending:
            tlbl = Gtk.Label(label="Trending:")
            tlbl.get_style_context().add_class("trending-label")
            if recent:
                tlbl.set_margin_start(10)
            tbar.pack_start(tlbl, False, False, 2)
            for q in trending[:8]:
                qbtn = Gtk.Button(label=q)
                qbtn.get_style_context().add_class("pill")
                qbtn.connect("clicked", self._run_trending_query, q)
                tbar.pack_start(qbtn, False, False, 0)

        tscroll.add(tbar)
        container.pack_start(tscroll, False, False, 0)
        container.show_all()

    def _run_trending_query(self, _btn, query):
        self.search_for(query)

    def _set_search_filter(self, _btn, flt):
        self._search_filter = flt
        self._render_search()

    # --- billboard hero --------------------------------------------------

    def _mount_billboard(self):
        if not self._featured_items:
            self._hero_container = None
            return
        if self._featured_idx >= len(self._featured_items):
            self._featured_idx = 0
        self._hero_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._populate_billboard()
        self.rows_box.pack_start(self._hero_container, False, False, 0)

    def _populate_billboard(self):
        if not self._hero_container or not self._featured_items:
            return
        self._hero_gen += 1
        gen = self._hero_gen
        _clear_box(self._hero_container)

        item = self._featured_items[self._featured_idx]
        ct, content = _unwrap_item(item)
        if not content:
            return
        meta = _build_item_meta(item)
        title = meta["title"]
        overview = meta["overview"]
        backdrop_path = meta["backdropPath"] or meta["posterPath"]
        logo_path = meta["logoPath"]
        slug = meta["slug"]
        cid = meta["id"]
        has_video = meta["hasVideo"]

        overlay = Gtk.Overlay()
        overlay.get_style_context().add_class("skeleton-box")
        overlay.set_size_request(-1, BILLBOARD_HEIGHT)
        overlay.set_hexpand(True)

        bg_scroller = Gtk.ScrolledWindow()
        bg_scroller.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
        bg_scroller.set_propagate_natural_width(False)
        bg_scroller.set_size_request(-1, BILLBOARD_HEIGHT)
        bg_scroller.set_hexpand(True)

        bg_img = Gtk.Image()
        bg_img.set_size_request(-1, BILLBOARD_HEIGHT)
        bg_img.set_halign(Gtk.Align.FILL)
        bg_img.set_valign(Gtk.Align.FILL)
        bg_scroller.add(bg_img)
        overlay.add(bg_scroller)

        def on_bg(pix):
            if gen == self._hero_gen and pix is not None and _widget_alive(bg_img):
                bg_img.set_from_pixbuf(pix)

        imaging.load_backdrop_billboard(
            backdrop_path,
            BILLBOARD_WIDTH,
            BILLBOARD_HEIGHT,
            on_bg,
            size=imaging.TMDB_BACKDROP,
            left_scrim=True,
            bottom_scrim=True,
            widget=bg_img,
        )

        info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        info_box.set_valign(Gtk.Align.END)
        info_box.set_halign(Gtk.Align.START)
        info_box.set_margin_start(48)
        info_box.set_margin_bottom(36)
        info_box.set_margin_end(48)

        # Kicker: crimson I + tracked S E R I E S / F I L M
        kicker_row = Gtk.Box(spacing=8)
        kicker_row.set_halign(Gtk.Align.START)
        monogram = Gtk.Label(label="I")
        monogram.get_style_context().add_class("billboard-monogram")
        kicker_text = "S E R I E S" if ct == "tv_series" else "F I L M"
        kicker = Gtk.Label(label=kicker_text, xalign=0)
        kicker.get_style_context().add_class("billboard-kicker")
        kicker_row.pack_start(monogram, False, False, 0)
        kicker_row.pack_start(kicker, False, False, 0)
        info_box.pack_start(kicker_row, False, False, 0)

        # Logo slot with fallback title label until PNG logo loads.
        title_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        title_slot.set_halign(Gtk.Align.START)
        fallback_lbl = Gtk.Label(label=title, xalign=0)
        fallback_lbl.get_style_context().add_class("billboard-title")
        fallback_lbl.set_line_wrap(True)
        fallback_lbl.set_lines(2)
        fallback_lbl.set_max_width_chars(28)
        fallback_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        title_slot.pack_start(fallback_lbl, False, False, 0)
        info_box.pack_start(title_slot, False, False, 0)

        if logo_path:

            def on_logo(pix):
                if gen != self._hero_gen or pix is None or not _widget_alive(title_slot):
                    return
                _clear_box(title_slot)
                logo_img = Gtk.Image.new_from_pixbuf(pix)
                logo_img.set_halign(Gtk.Align.START)
                title_slot.pack_start(logo_img, False, False, 0)
                title_slot.show_all()

            imaging.load_logo(
                logo_path,
                380,
                110,
                on_logo,
                size=imaging.TMDB_LOGO,
                widget=title_slot,
            )

        # Metadata row: match %, year, runtime/seasons, quality box, genres
        meta_row = Gtk.Box(spacing=8)
        meta_row.set_halign(Gtk.Align.START)

        match_txt = imaging.format_match_pct(content.get("voteAverage"))
        if match_txt:
            ml = Gtk.Label(label=match_txt)
            ml.get_style_context().add_class("match-score")
            meta_row.pack_start(ml, False, False, 0)

        year = imaging.format_year(
            content.get("releaseDate") or content.get("firstAirDate")
        )
        if year:
            yl = Gtk.Label(label=year)
            yl.get_style_context().add_class("meta-text")
            meta_row.pack_start(yl, False, False, 0)

        if ct == "tv_series" and content.get("numberOfSeasons"):
            try:
                ns = int(content["numberOfSeasons"])
                sl = Gtk.Label(label=f"{ns} Season{'s' if ns != 1 else ''}")
                sl.get_style_context().add_class("meta-text")
                meta_row.pack_start(sl, False, False, 0)
            except Exception:
                pass
        elif content.get("runtime"):
            rt = imaging.format_runtime(content.get("runtime"))
            if rt:
                rl = Gtk.Label(label=rt)
                rl.get_style_context().add_class("meta-text")
                meta_row.pack_start(rl, False, False, 0)

        quality = imaging.short_quality(content.get("quality"))
        if quality:
            qb = Gtk.Label(label=quality)
            qb.get_style_context().add_class("maturity-box")
            meta_row.pack_start(qb, False, False, 0)

        genres = []
        for g in (content.get("genres") or [])[:3]:
            gname = g.get("name") if isinstance(g, dict) else str(g)
            if gname:
                genres.append(gname)
        for i, gname in enumerate(genres):
            if i > 0:
                dot = Gtk.Label(label="•")
                dot.get_style_context().add_class("genre-dot")
                meta_row.pack_start(dot, False, False, 0)
            gl = Gtk.Label(label=gname)
            gl.get_style_context().add_class("meta-text")
            meta_row.pack_start(gl, False, False, 0)

        if meta_row.get_children():
            info_box.pack_start(meta_row, False, False, 0)

        if overview:
            ov = Gtk.Label(label=overview, xalign=0)
            ov.get_style_context().add_class("billboard-overview")
            ov.set_line_wrap(True)
            ov.set_max_width_chars(58)
            ov.set_lines(3)
            ov.set_ellipsize(Pango.EllipsizeMode.END)
            info_box.pack_start(ov, False, False, 2)

        # CTA buttons row
        btn_row = Gtk.Box(spacing=10)
        btn_row.set_margin_top(6)

        resume_ep = _find_series_resume_entry(slug) if ct == "tv_series" else None
        if has_video is False:
            play_btn = Gtk.Button(label="Coming Soon")
            play_btn.get_style_context().add_class("nf-play")
            play_btn.set_sensitive(False)
        elif resume_ep is not None:
            snum = resume_ep.get("seasonNumber")
            enum = resume_ep.get("episodeNumber")
            if snum is not None and enum is not None:
                play_lbl = f"▶  Continue S{snum} E{enum}"
            else:
                play_lbl = "▶  Continue"
            play_btn = Gtk.Button(label=play_lbl)
            play_btn.get_style_context().add_class("nf-play")
            play_btn.connect(
                "clicked",
                lambda _b, ep=resume_ep: self.on_play(
                    "episode",
                    ep.get("id"),
                    ep.get("title") or title,
                    ep,
                    resume_at=float(ep.get("position") or 0),
                ),
            )
        else:
            play_btn = Gtk.Button(label="▶  Play")
            play_btn.get_style_context().add_class("nf-play")
            play_btn.connect(
                "clicked", lambda _b: self._on_billboard_play(ct, slug, cid, title, meta)
            )
        btn_row.pack_start(play_btn, False, False, 0)

        info_btn = Gtk.Button(label="ⓘ  More Info")
        info_btn.get_style_context().add_class("nf-info")
        info_btn.connect(
            "clicked", lambda _b: self._open_detail(ct, slug, cid, title, meta)
        )
        btn_row.pack_start(info_btn, False, False, 0)

        in_list = store.is_in_wishlist(ct, cid)
        wl_btn = Gtk.Button(label="✓" if in_list else "+")
        wl_btn.get_style_context().add_class("nf-circle")
        if in_list:
            wl_btn.get_style_context().add_class("active")
        wl_btn.set_tooltip_text("In To Watch" if in_list else "Add to To Watch")
        wl_btn.set_valign(Gtk.Align.CENTER)

        def on_toggle_wl(_b):
            store.toggle_wishlist(meta)
            now_in = store.is_in_wishlist(ct, cid)
            wl_btn.set_label("✓" if now_in else "+")
            ctx = wl_btn.get_style_context()
            if now_in:
                ctx.add_class("active")
            else:
                ctx.remove_class("active")
            wl_btn.set_tooltip_text("In To Watch" if now_in else "Add to To Watch")

        wl_btn.connect("clicked", on_toggle_wl)
        btn_row.pack_start(wl_btn, False, False, 0)

        bm_btn = Gtk.MenuButton()
        bm_btn.get_style_context().add_class("nf-circle")
        bm_btn.set_valign(Gtk.Align.CENTER)
        bm_lbl = Gtk.Label()
        bm_btn.add(bm_lbl)

        def sync_bm_btn():
            entry = store.get_bookmark(ct, cid)
            now_bm = entry is not None
            bm_lbl.set_text("★" if now_bm else "☆")
            ctx = bm_btn.get_style_context()
            if now_bm:
                ctx.add_class("bookmarked")
                folder_name = entry.get("folder") or "Favorites"
                bm_btn.set_tooltip_text(f"Bookmarked in {folder_name}")
            else:
                ctx.remove_class("bookmarked")
                bm_btn.set_tooltip_text("Bookmark to folder")

        bm_pop = Gtk.Popover.new(bm_btn)
        bm_pop.get_style_context().add_class("filter-popover")
        bm_pop.set_position(Gtk.PositionType.TOP)
        bm_pop_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        bm_pop_box.set_margin_top(6)
        bm_pop_box.set_margin_bottom(6)
        bm_pop_box.set_margin_start(6)
        bm_pop_box.set_margin_end(6)
        bm_pop.add(bm_pop_box)

        def populate_bm_popover():
            _clear_box(bm_pop_box)
            existing = store.get_bookmark(ct, cid)
            active_folder = (existing.get("folder") or "Favorites") if existing else None
            for fname in store.list_bookmark_folders() or []:
                fbtn = Gtk.Button()
                fbtn.set_relief(Gtk.ReliefStyle.NONE)
                fbtn.get_style_context().add_class("popover-item")
                is_cur = existing is not None and fname == active_folder
                if is_cur:
                    fbtn.get_style_context().add_class("active")
                frow = Gtk.Box(spacing=8)
                fl = Gtk.Label(label=str(fname), xalign=0)
                frow.pack_start(fl, True, True, 0)
                if is_cur:
                    frow.pack_start(Gtk.Label(label="✓"), False, False, 0)
                fbtn.add(frow)

                def on_pick_folder(_b, folder=fname):
                    store.set_bookmark_folder(meta, folder=folder)
                    sync_bm_btn()
                    bm_pop.popdown()

                fbtn.connect("clicked", on_pick_folder)
                bm_pop_box.pack_start(fbtn, False, False, 0)

            if existing is not None:
                bm_pop_box.pack_start(
                    Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL),
                    False,
                    False,
                    4,
                )
                rm_fbtn = Gtk.Button()
                rm_fbtn.set_relief(Gtk.ReliefStyle.NONE)
                rm_fbtn.get_style_context().add_class("popover-item")
                rm_fbtn.add(Gtk.Label(label="Remove Bookmark", xalign=0))

                def on_rm_bm(_b):
                    store.remove_bookmark(ct, cid)
                    sync_bm_btn()
                    bm_pop.popdown()

                rm_fbtn.connect("clicked", on_rm_bm)
                bm_pop_box.pack_start(rm_fbtn, False, False, 0)

            bm_pop_box.show_all()

        bm_pop.connect("show", lambda _p: populate_bm_popover())
        bm_btn.set_popover(bm_pop)
        sync_bm_btn()
        btn_row.pack_start(bm_btn, False, False, 0)

        if has_video is False:
            soon_lbl = Gtk.Label(label="COMING SOON")
            soon_lbl.get_style_context().add_class("badge-soon")
            soon_lbl.set_valign(Gtk.Align.CENTER)
            btn_row.pack_start(soon_lbl, False, False, 4)

        info_box.pack_start(btn_row, False, False, 0)
        overlay.add_overlay(info_box)

        # Bottom-right carousel controls (prev / dashes / next)
        if len(self._featured_items) > 1:
            nav_box = Gtk.Box(spacing=6)
            nav_box.set_valign(Gtk.Align.END)
            nav_box.set_halign(Gtk.Align.END)
            nav_box.set_margin_end(48)
            nav_box.set_margin_bottom(32)

            prev_btn = Gtk.Button(label="‹")
            prev_btn.get_style_context().add_class("nf-circle")
            prev_btn.set_tooltip_text("Previous featured title")
            prev_btn.connect("clicked", lambda _b: self._step_hero(-1))
            nav_box.pack_start(prev_btn, False, False, 4)

            dashes = Gtk.Box(spacing=4)
            dashes.set_valign(Gtk.Align.CENTER)
            for i, feat in enumerate(self._featured_items):
                dash = Gtk.Button()
                dash.get_style_context().add_class("billboard-dash")
                if i == self._featured_idx:
                    dash.get_style_context().add_class("active")
                feat_meta = _build_item_meta(feat)
                if feat_meta and feat_meta.get("title"):
                    dash.set_tooltip_text(feat_meta["title"])
                dash.set_valign(Gtk.Align.CENTER)
                dash.connect("clicked", lambda _b, idx=i: self._set_hero(idx))
                dashes.pack_start(dash, False, False, 0)
            nav_box.pack_start(dashes, False, False, 0)

            next_btn = Gtk.Button(label="›")
            next_btn.get_style_context().add_class("nf-circle")
            next_btn.set_tooltip_text("Next featured title")
            next_btn.connect("clicked", lambda _b: self._step_hero(1))
            nav_box.pack_start(next_btn, False, False, 4)

            overlay.add_overlay(nav_box)

        self._hero_container.pack_start(overlay, False, False, 0)
        self._hero_container.show_all()

    def _step_hero(self, delta):
        if not self._featured_items:
            return
        self._featured_idx = (self._featured_idx + delta) % len(self._featured_items)
        self._populate_billboard()

    def _set_hero(self, idx):
        if not self._featured_items:
            return
        self._featured_idx = max(0, min(len(self._featured_items) - 1, idx))
        self._populate_billboard()

    def _on_billboard_play(self, ct, slug, cid, title, meta):
        if ct == "movie" and meta.get("hasVideo", True) and cid is not None and cid != slug:
            self.on_play("movie", cid, title, meta)
        elif ct == "tv_series" and slug:
            self.on_open_series(slug)
        elif ct == "movie" and slug:
            self.on_open_movie(slug)
        elif cid is not None:
            self.on_play(ct, cid, title, meta)

    def _open_detail(self, ct, slug, cid, title, meta=None):
        if ct == "tv_series" and slug:
            self.on_open_series(slug)
        elif ct == "movie" and slug:
            self.on_open_movie(slug)
        elif ct == "episode" and cid is not None:
            self.on_play("episode", cid, title, meta)
        elif ct == "movie" and cid is not None:
            self.on_play("movie", cid, title, meta)

    # --- layout helpers --------------------------------------------------

    def _add_page_heading(self, title, subtitle=""):
        hdr = Gtk.Box(spacing=10)
        hdr.get_style_context().add_class("row-header")
        hdr.set_margin_start(48)
        hdr.set_margin_end(48)
        hdr.set_margin_top(26)
        hdr.set_margin_bottom(8)

        tl = Gtk.Label(label=title, xalign=0)
        tl.get_style_context().add_class("billboard-title")
        hdr.pack_start(tl, False, False, 0)

        if subtitle:
            sl = Gtk.Label(label=subtitle, xalign=0)
            sl.get_style_context().add_class("row-explore")
            sl.set_valign(Gtk.Align.END)
            sl.set_margin_bottom(6)
            hdr.pack_start(sl, False, False, 6)

        self.rows_box.pack_start(hdr, False, False, 0)

    def _add_carousel(
        self, title, cards, top_margin=18, subtitle="", spacing=12, action_widget=None
    ):
        self._add_carousel_into(
            self.rows_box,
            title,
            cards,
            top_margin=top_margin,
            subtitle=subtitle,
            spacing=spacing,
            action_widget=action_widget,
        )

    def _add_carousel_into(
        self,
        parent,
        title,
        cards,
        top_margin=18,
        subtitle="",
        spacing=12,
        action_widget=None,
    ):
        cards = [c for c in cards if c is not None]
        if not cards:
            return

        header = Gtk.Box(spacing=10)
        header.get_style_context().add_class("row-header")
        header.set_margin_start(48)
        header.set_margin_end(48)
        header.set_margin_top(top_margin)
        header.set_margin_bottom(8)

        tl = Gtk.Label(label=title, xalign=0)
        tl.get_style_context().add_class("row-title")
        header.pack_start(tl, False, False, 0)

        if subtitle:
            sl = Gtk.Label(label=subtitle, xalign=0)
            sl.get_style_context().add_class("row-explore")
            sl.set_valign(Gtk.Align.CENTER)
            header.pack_start(sl, False, False, 2)

        if action_widget is not None:
            sp = Gtk.Box()
            sp.set_hexpand(True)
            header.pack_start(sp, True, True, 0)
            header.pack_start(action_widget, False, False, 0)

        parent.pack_start(header, False, False, 0)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        scroller.set_propagate_natural_height(True)

        row = Gtk.Box(spacing=spacing)
        row.set_margin_start(48)
        row.set_margin_end(48)
        row.set_margin_bottom(6)
        for card in cards:
            row.pack_start(card, False, False, 0)
        scroller.add(row)

        overlay = Gtk.Overlay()
        overlay.add(scroller)

        left_paddle = Gtk.Button(label="‹")
        left_paddle.get_style_context().add_class("edge-paddle")
        left_paddle.set_valign(Gtk.Align.FILL)
        left_paddle.set_halign(Gtk.Align.START)
        left_paddle.set_size_request(44, -1)
        left_paddle.set_tooltip_text("Scroll left")
        left_paddle.set_no_show_all(True)
        left_paddle.hide()
        left_paddle.connect("clicked", lambda _b: _smooth_scroll(scroller, -680))
        overlay.add_overlay(left_paddle)

        right_paddle = Gtk.Button(label="›")
        right_paddle.get_style_context().add_class("edge-paddle")
        right_paddle.set_valign(Gtk.Align.FILL)
        right_paddle.set_halign(Gtk.Align.END)
        right_paddle.set_size_request(44, -1)
        right_paddle.set_tooltip_text("Scroll right")
        right_paddle.set_no_show_all(True)
        right_paddle.hide()
        right_paddle.connect("clicked", lambda _b: _smooth_scroll(scroller, 680))
        overlay.add_overlay(right_paddle)

        hadj = scroller.get_hadjustment()

        def sync_paddles(*_args):
            if not _widget_alive(scroller) or hadj is None:
                return False
            val = hadj.get_value()
            page_sz = hadj.get_page_size()
            upper = hadj.get_upper()
            if upper <= page_sz + 2:
                left_paddle.hide()
                right_paddle.hide()
                return False
            if val <= 2:
                left_paddle.hide()
            else:
                left_paddle.show()
            if val + page_sz >= upper - 2:
                right_paddle.hide()
            else:
                right_paddle.show()
            return False

        if hadj is not None:
            hadj.connect("changed", sync_paddles)
            hadj.connect("value-changed", sync_paddles)
        GLib.idle_add(sync_paddles)

        parent.pack_start(overlay, False, False, 0)

    def _make_flowbox(self):
        flow = Gtk.FlowBox()
        flow.set_valign(Gtk.Align.START)
        flow.set_halign(Gtk.Align.FILL)
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_homogeneous(True)
        flow.set_column_spacing(16)
        flow.set_row_spacing(22)
        flow.set_min_children_per_line(3)
        flow.set_max_children_per_line(8)
        flow.set_margin_start(44)
        flow.set_margin_end(44)
        return flow

    def _add_grid_section(self, title, items, subtitle="", top_margin=24):
        header = Gtk.Box(spacing=10)
        header.get_style_context().add_class("row-header")
        header.set_margin_start(48)
        header.set_margin_end(48)
        header.set_margin_top(top_margin)
        header.set_margin_bottom(12)

        tl = Gtk.Label(label=title, xalign=0)
        tl.get_style_context().add_class("row-title")
        header.pack_start(tl, False, False, 0)

        if subtitle:
            sl = Gtk.Label(label=subtitle, xalign=0)
            sl.get_style_context().add_class("row-explore")
            sl.set_valign(Gtk.Align.CENTER)
            header.pack_start(sl, False, False, 2)

        self.rows_box.pack_start(header, False, False, 0)

        flow = self._make_flowbox()
        for item in items:
            card = self._make_poster_card(item)
            if card:
                flow.add(card)
        self.rows_box.pack_start(flow, True, True, 0)

    def _show_empty(self, message, cta_label=None, cta_cb=None):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_halign(Gtk.Align.CENTER)
        box.set_margin_top(72)
        box.set_margin_bottom(48)

        lbl = Gtk.Label(label=message)
        lbl.get_style_context().add_class("muted")
        lbl.set_justify(Gtk.Justification.CENTER)
        lbl.set_line_wrap(True)
        lbl.set_max_width_chars(56)
        box.pack_start(lbl, False, False, 0)

        if cta_label and cta_cb:
            btn = Gtk.Button(label=cta_label)
            btn.get_style_context().add_class("nf-play")
            btn.set_halign(Gtk.Align.CENTER)
            btn.connect("clicked", lambda _b: cta_cb())
            box.pack_start(btn, False, False, 4)

        self.rows_box.pack_start(box, False, False, 0)

    # --- cards -----------------------------------------------------------

    def _make_hub_card(self, col):
        if not isinstance(col, dict):
            return None
        slug = col.get("slug")
        title = (col.get("title") or "").strip()
        if not slug or not title:
            return None
        kind = (col.get("kind") or "collection").upper()
        thumb = col.get("backdropPath") or col.get("posterPath")
        img_size = imaging.TMDB_STILL if col.get("backdropPath") else imaging.TMDB_POSTER
        count = col.get("itemCount")

        overlay = Gtk.Overlay()
        overlay.set_size_request(HUB_W, HUB_H)
        overlay.set_halign(Gtk.Align.CENTER)
        overlay.set_hexpand(False)

        image = Gtk.Image()
        image.set_size_request(HUB_W, HUB_H)
        image.get_style_context().add_class("skeleton-box")
        overlay.add(image)

        if count:
            cnt_badge = Gtk.Label(label=f"{count}")
            cnt_badge.get_style_context().add_class("badge-hd")
            cnt_badge.set_valign(Gtk.Align.START)
            cnt_badge.set_halign(Gtk.Align.END)
            cnt_badge.set_margin_top(8)
            cnt_badge.set_margin_end(8)
            overlay.add_overlay(cnt_badge)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text_box.set_valign(Gtk.Align.END)
        text_box.set_halign(Gtk.Align.START)
        text_box.set_margin_start(12)
        text_box.set_margin_end(12)
        text_box.set_margin_bottom(10)

        kind_lbl = Gtk.Label(label=kind, xalign=0)
        kind_lbl.get_style_context().add_class("hub-kind")
        text_box.pack_start(kind_lbl, False, False, 0)

        title_lbl = Gtk.Label(label=title, xalign=0)
        title_lbl.get_style_context().add_class("hub-title")
        title_lbl.set_line_wrap(True)
        title_lbl.set_lines(2)
        title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        title_lbl.set_size_request(HUB_W - 24, -1)
        text_box.pack_start(title_lbl, False, False, 0)

        overlay.add_overlay(text_box)

        btn = Gtk.Button()
        btn.get_style_context().add_class("hub-card")
        btn.set_valign(Gtk.Align.START)
        btn.set_halign(Gtk.Align.CENTER)
        btn.set_hexpand(False)
        btn.add(overlay)
        btn.set_tooltip_text(col.get("description") or title)
        btn.connect("clicked", lambda _b, s=slug: self.open_collection(s))

        imaging.load_card_image(
            thumb,
            HUB_W,
            HUB_H,
            lambda pix: image.set_from_pixbuf(pix) if pix and _widget_alive(image) else None,
            size=img_size,
            radius=8,
            bottom_fade=True,
            widget=image,
        )
        return btn

    def _make_continue_card(self, entry):
        pos = float(entry.get("position") or 0)
        dur = float(entry.get("duration") or 1)
        frac = max(0.0, min(1.0, pos / dur))
        rem = max(0.0, dur - pos)
        title = entry.get("title") or ""
        thumb = (
            entry.get("stillPath")
            or entry.get("backdropPath")
            or entry.get("posterPath")
        )

        outer = Gtk.Overlay()

        btn = Gtk.Button()
        btn.get_style_context().add_class("nf-card")
        btn.set_valign(Gtk.Align.START)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        img_box = Gtk.Overlay()
        img_box.get_style_context().add_class("card-img-box")
        img_box.set_size_request(CONTINUE_W, CONTINUE_H)

        image = Gtk.Image()
        image.set_size_request(CONTINUE_W, CONTINUE_H)
        image.get_style_context().add_class("skeleton-box")
        img_box.add(image)

        time_badge = Gtk.Label(label=_fmt_remaining(rem))
        time_badge.get_style_context().add_class("badge-hd")
        time_badge.set_valign(Gtk.Align.START)
        time_badge.set_halign(Gtk.Align.START)
        time_badge.set_margin_top(7)
        time_badge.set_margin_start(7)
        img_box.add_overlay(time_badge)

        title_ov = Gtk.Label(label=title, xalign=0)
        title_ov.get_style_context().add_class("card-overlay-title")
        title_ov.set_ellipsize(Pango.EllipsizeMode.END)
        title_ov.set_size_request(CONTINUE_W - 18, -1)
        title_ov.set_valign(Gtk.Align.END)
        title_ov.set_halign(Gtk.Align.START)
        title_ov.set_margin_start(9)
        title_ov.set_margin_end(9)
        title_ov.set_margin_bottom(14)
        img_box.add_overlay(title_ov)

        pbar = imaging.make_progress_bar(frac, CONTINUE_W - 16)
        pbar.set_valign(Gtk.Align.END)
        pbar.set_halign(Gtk.Align.CENTER)
        pbar.set_margin_bottom(6)
        img_box.add_overlay(pbar)

        box.pack_start(img_box, False, False, 0)

        sub_parts = []
        if entry.get("seriesTitle"):
            sub_parts.append(entry["seriesTitle"])
        if entry.get("seasonNumber") and entry.get("episodeNumber"):
            sub_parts.append(f"S{entry['seasonNumber']} E{entry['episodeNumber']}")
        sub_parts.append(f"Resume {imaging.fmt_time(pos)}")
        sub_lbl = Gtk.Label(label=" · ".join(sub_parts), xalign=0)
        sub_lbl.get_style_context().add_class("card-sub")
        sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        sub_lbl.set_size_request(CONTINUE_W, -1)
        box.pack_start(sub_lbl, False, False, 0)

        btn.add(box)
        btn.set_tooltip_text(title)

        def on_resume(_b):
            self.on_play(
                entry["contentType"],
                entry["id"],
                title,
                entry,
                resume_at=pos,
            )

        btn.connect("clicked", on_resume)
        outer.add(btn)

        rm = Gtk.Button(label="×")
        rm.get_style_context().add_class("remove-btn")
        rm.set_valign(Gtk.Align.START)
        rm.set_halign(Gtk.Align.END)
        rm.set_margin_top(9)
        rm.set_margin_end(9)
        rm.set_tooltip_text("Remove from Continue Watching")

        def on_remove(_b):
            store.remove_history(entry["contentType"], entry["id"])
            if _widget_alive(self._continue_container):
                self._render_continue_watching()
            else:
                self.refresh_home_rows()

        rm.connect("clicked", on_remove)
        outer.add_overlay(rm)

        size = (
            imaging.TMDB_STILL
            if (entry.get("stillPath") or entry.get("backdropPath"))
            else imaging.TMDB_POSTER
        )
        imaging.load_card_image(
            thumb,
            CONTINUE_W,
            CONTINUE_H,
            lambda pix: image.set_from_pixbuf(pix) if pix and _widget_alive(image) else None,
            size=size,
            radius=6,
            bottom_fade=True,
            widget=image,
        )
        return outer

    def _make_top10_card(self, item, rank):
        ct, content = _unwrap_item(item)
        if not content:
            return None
        meta = _build_item_meta(item)
        title = meta["title"]
        if not title:
            return None
        poster = meta["posterPath"] or meta["stillPath"]
        rating = imaging.format_rating(content.get("voteAverage"))
        year = imaging.format_year(
            content.get("releaseDate") or content.get("firstAirDate")
        )
        has_video = meta["hasVideo"]

        poster_x = TOP10_RANK_W - TOP10_OVERLAP

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        vbox.set_halign(Gtk.Align.CENTER)
        vbox.set_hexpand(False)

        ov = Gtk.Overlay()
        ov.set_size_request(TOP10_TOTAL_W, TOP10_H)
        ov.set_halign(Gtk.Align.CENTER)
        ov.set_hexpand(False)

        ph_pix = imaging.make_top10_placeholder_pixbuf(
            rank,
            rank_w=TOP10_RANK_W,
            poster_w=TOP10_POSTER_W,
            height=TOP10_H,
            overlap=TOP10_OVERLAP,
            radius=7,
        )
        img = Gtk.Image.new_from_pixbuf(ph_pix) if ph_pix is not None else Gtk.Image()
        img.set_size_request(TOP10_TOTAL_W, TOP10_H)
        ov.add(img)

        if has_video is False:
            soon = Gtk.Label(label="SOON")
            soon.get_style_context().add_class("badge-soon")
            soon.set_valign(Gtk.Align.START)
            soon.set_halign(Gtk.Align.END)
            soon.set_margin_top(6)
            soon.set_margin_end(6)
            ov.add_overlay(soon)
        else:
            top_badge = Gtk.Label(label="TOP 10")
            top_badge.get_style_context().add_class("top10-badge")
            top_badge.set_valign(Gtk.Align.START)
            top_badge.set_halign(Gtk.Align.END)
            top_badge.set_margin_top(0)
            top_badge.set_margin_end(0)
            ov.add_overlay(top_badge)

        title_ov = Gtk.Label(label=title, xalign=0)
        title_ov.get_style_context().add_class("card-overlay-title")
        title_ov.set_ellipsize(Pango.EllipsizeMode.END)
        title_ov.set_size_request(TOP10_POSTER_W - 14, -1)
        title_ov.set_valign(Gtk.Align.END)
        title_ov.set_halign(Gtk.Align.START)
        title_ov.set_margin_start(poster_x + 8)
        title_ov.set_margin_end(6)
        title_ov.set_margin_bottom(8)
        ov.add_overlay(title_ov)

        vbox.pack_start(ov, False, False, 0)

        sub_parts = [f"#{rank}"]
        if year:
            sub_parts.append(year)
        if rating:
            sub_parts.append(f"★ {rating}")
        sub_lbl = Gtk.Label(label=" · ".join(sub_parts), xalign=0)
        sub_lbl.get_style_context().add_class("card-sub")
        sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        sub_lbl.set_margin_start(poster_x + 2)
        sub_lbl.set_size_request(TOP10_POSTER_W - 4, -1)
        vbox.pack_start(sub_lbl, False, False, 0)

        btn = Gtk.Button()
        btn.get_style_context().add_class("nf-card")
        btn.get_style_context().add_class("top10-card")
        btn.set_valign(Gtk.Align.START)
        btn.set_halign(Gtk.Align.CENTER)
        btn.set_hexpand(False)
        btn.add(vbox)
        btn.set_tooltip_text(f"#{rank} · {title}")
        btn.connect(
            "clicked",
            lambda _b: self._open_detail(ct, meta["slug"], meta["id"], title, meta),
        )

        imaging.load_top10_card_image(
            poster,
            rank,
            lambda pix: img.set_from_pixbuf(pix) if pix and _widget_alive(img) else None,
            rank_w=TOP10_RANK_W,
            poster_w=TOP10_POSTER_W,
            height=TOP10_H,
            overlap=TOP10_OVERLAP,
            radius=7,
            size=imaging.TMDB_POSTER,
            widget=img,
        )
        return btn

    def _make_landscape_card(self, item):
        ct, content = _unwrap_item(item)
        if not content:
            return None
        meta = _build_item_meta(item)
        title = meta["title"]
        if not title:
            return None
        backdrop = meta["backdropPath"]
        thumb = backdrop or meta["stillPath"] or meta["posterPath"]
        img_size = (
            imaging.TMDB_STILL
            if (backdrop or meta["stillPath"])
            else imaging.TMDB_POSTER
        )

        quality = imaging.short_quality(content.get("quality"))
        rating = imaging.format_rating(content.get("voteAverage"))
        year = imaging.format_year(
            content.get("releaseDate") or content.get("firstAirDate")
        )
        has_video = meta["hasVideo"]

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        img_box = Gtk.Overlay()
        img_box.get_style_context().add_class("card-img-box")
        img_box.set_size_request(LANDSCAPE_W, LANDSCAPE_H)

        image = Gtk.Image()
        image.set_size_request(LANDSCAPE_W, LANDSCAPE_H)
        image.get_style_context().add_class("skeleton-box")
        img_box.add(image)

        if has_video is False:
            soon = Gtk.Label(label="SOON")
            soon.get_style_context().add_class("badge-soon")
            soon.set_valign(Gtk.Align.START)
            soon.set_halign(Gtk.Align.START)
            soon.set_margin_top(7)
            soon.set_margin_start(7)
            img_box.add_overlay(soon)
        elif quality:
            qb = Gtk.Label(label=quality)
            qb.get_style_context().add_class("badge-hd")
            qb.set_valign(Gtk.Align.START)
            qb.set_halign(Gtk.Align.START)
            qb.set_margin_top(7)
            qb.set_margin_start(7)
            img_box.add_overlay(qb)

        if rating:
            rb = Gtk.Label(label=f"★ {rating}")
            rb.get_style_context().add_class("badge-rating")
            rb.set_valign(Gtk.Align.START)
            rb.set_halign(Gtk.Align.END)
            rb.set_margin_top(7)
            rb.set_margin_end(7)
            img_box.add_overlay(rb)

        title_ov = Gtk.Label(label=title, xalign=0)
        title_ov.get_style_context().add_class("card-overlay-title")
        title_ov.set_ellipsize(Pango.EllipsizeMode.END)
        title_ov.set_size_request(LANDSCAPE_W - 18, -1)
        title_ov.set_valign(Gtk.Align.END)
        title_ov.set_halign(Gtk.Align.START)
        title_ov.set_margin_start(9)
        title_ov.set_margin_end(9)
        title_ov.set_margin_bottom(8)
        img_box.add_overlay(title_ov)

        box.pack_start(img_box, False, False, 0)

        sub_parts = []
        if year:
            sub_parts.append(year)
        if ct == "tv_series":
            ns = content.get("numberOfSeasons")
            if ns:
                try:
                    n = int(ns)
                    sub_parts.append(f"{n} Season{'s' if n != 1 else ''}")
                except Exception:
                    sub_parts.append("Series")
            else:
                sub_parts.append("Series")
        else:
            rt = imaging.format_runtime(content.get("runtime"))
            sub_parts.append(rt if rt else "Movie")

        sub_lbl = Gtk.Label(label=" · ".join(sub_parts), xalign=0)
        sub_lbl.get_style_context().add_class("card-sub")
        sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        sub_lbl.set_size_request(LANDSCAPE_W, -1)
        box.pack_start(sub_lbl, False, False, 0)

        btn = Gtk.Button()
        btn.get_style_context().add_class("nf-card")
        btn.set_valign(Gtk.Align.START)
        btn.add(box)
        btn.set_tooltip_text(title)
        btn.connect(
            "clicked",
            lambda _b: self._open_detail(ct, meta["slug"], meta["id"], title, meta),
        )

        imaging.load_card_image(
            thumb,
            LANDSCAPE_W,
            LANDSCAPE_H,
            lambda pix: image.set_from_pixbuf(pix) if pix and _widget_alive(image) else None,
            size=img_size,
            radius=6,
            bottom_fade=True,
            widget=image,
        )
        return btn

    def _make_poster_card(
        self,
        item,
        show_remove=False,
        remove_tooltip="Remove from To Watch",
        on_remove_cb=None,
    ):
        ct, content = _unwrap_item(item)
        if not content:
            return None
        meta = _build_item_meta(item)
        title = meta["title"]
        if not title:
            return None
        poster = meta["posterPath"] or meta["stillPath"] or meta["backdropPath"]
        quality = imaging.short_quality(content.get("quality"))
        rating = imaging.format_rating(content.get("voteAverage"))
        year = imaging.format_year(
            content.get("releaseDate") or content.get("firstAirDate")
        )
        has_video = meta["hasVideo"]

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_halign(Gtk.Align.CENTER)
        box.set_hexpand(False)
        img_box = Gtk.Overlay()
        img_box.get_style_context().add_class("card-img-box")
        img_box.set_size_request(POSTER_W, POSTER_H)
        img_box.set_halign(Gtk.Align.CENTER)
        img_box.set_hexpand(False)

        image = Gtk.Image()
        image.set_size_request(POSTER_W, POSTER_H)
        image.get_style_context().add_class("skeleton-box")
        img_box.add(image)

        if has_video is False:
            soon = Gtk.Label(label="SOON")
            soon.get_style_context().add_class("badge-soon")
            soon.set_valign(Gtk.Align.START)
            soon.set_halign(Gtk.Align.START)
            soon.set_margin_top(6)
            soon.set_margin_start(6)
            img_box.add_overlay(soon)
        elif quality:
            qb = Gtk.Label(label=quality)
            qb.get_style_context().add_class("badge-hd")
            qb.set_valign(Gtk.Align.START)
            qb.set_halign(Gtk.Align.START)
            qb.set_margin_top(6)
            qb.set_margin_start(6)
            img_box.add_overlay(qb)

        if rating:
            rb = Gtk.Label(label=f"★ {rating}")
            rb.get_style_context().add_class("badge-rating")
            rb.set_valign(Gtk.Align.START)
            rb.set_halign(Gtk.Align.END)
            rb.set_margin_top(6)
            rb.set_margin_end(6)
            img_box.add_overlay(rb)

        box.pack_start(img_box, False, False, 0)

        t_lbl = Gtk.Label(label=title, xalign=0)
        t_lbl.get_style_context().add_class("card-title")
        t_lbl.set_line_wrap(True)
        t_lbl.set_lines(2)
        t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        t_lbl.set_size_request(POSTER_W, -1)
        box.pack_start(t_lbl, False, False, 0)

        sub_parts = []
        if year:
            sub_parts.append(year)
        if ct == "tv_series":
            ns = content.get("numberOfSeasons")
            sub_parts.append(f"{ns}S" if ns else "Series")
        else:
            sub_parts.append("Movie")
        sub_lbl = Gtk.Label(label=" · ".join(sub_parts), xalign=0)
        sub_lbl.get_style_context().add_class("card-sub")
        sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        sub_lbl.set_size_request(POSTER_W, -1)
        box.pack_start(sub_lbl, False, False, 0)

        btn = Gtk.Button()
        btn.get_style_context().add_class("nf-card")
        btn.set_valign(Gtk.Align.START)
        btn.set_halign(Gtk.Align.CENTER)
        btn.set_hexpand(False)
        btn.add(box)
        btn.set_tooltip_text(title)
        btn.connect(
            "clicked",
            lambda _b: self._open_detail(ct, meta["slug"], meta["id"], title, meta),
        )

        imaging.load_card_image(
            poster,
            POSTER_W,
            POSTER_H,
            lambda pix: image.set_from_pixbuf(pix) if pix and _widget_alive(image) else None,
            size=imaging.TMDB_POSTER,
            radius=7,
            bottom_fade=False,
            widget=image,
        )

        if not show_remove:
            return btn

        outer = Gtk.Overlay()
        outer.set_valign(Gtk.Align.START)
        outer.set_halign(Gtk.Align.CENTER)
        outer.set_hexpand(False)
        outer.add(btn)

        rm = Gtk.Button(label="×")
        rm.get_style_context().add_class("remove-btn")
        rm.set_valign(Gtk.Align.START)
        rm.set_halign(Gtk.Align.END)
        rm.set_margin_top(8)
        rm.set_margin_end(8)
        rm.set_tooltip_text(remove_tooltip)

        def on_remove(_b):
            if on_remove_cb is not None:
                on_remove_cb()
            else:
                if store.is_in_wishlist(meta["contentType"], meta["id"]):
                    store.toggle_wishlist(meta)
                self._render_library()

        rm.connect("clicked", on_remove)
        outer.add_overlay(rm)
        return outer

    def _make_episode_card(self, item):
        if not isinstance(item, dict):
            return None
        ep_id = item.get("id")
        ep_name = item.get("name") or ""
        ep_num = item.get("episodeNumber")
        series = item.get("series") or {}
        season = item.get("season") or {}
        series_title = series.get("title") or ""
        season_num = season.get("seasonNumber")
        still = (
            item.get("stillPath")
            or series.get("posterPath")
            or series.get("backdropPath")
        )
        if not ep_id or not (ep_name or series_title):
            return None

        if series_title and season_num is not None and ep_num is not None:
            display_title = f"{series_title} · S{season_num} E{ep_num}"
        else:
            display_title = series_title or ep_name

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        img_box = Gtk.Overlay()
        img_box.get_style_context().add_class("card-img-box")
        img_box.set_size_request(LANDSCAPE_W, LANDSCAPE_H)

        image = Gtk.Image()
        image.set_size_request(LANDSCAPE_W, LANDSCAPE_H)
        image.get_style_context().add_class("skeleton-box")
        img_box.add(image)

        if season_num is not None and ep_num is not None:
            ep_badge = Gtk.Label(label=f"S{season_num} E{ep_num}")
            ep_badge.get_style_context().add_class("badge-ep")
            ep_badge.set_valign(Gtk.Align.END)
            ep_badge.set_halign(Gtk.Align.START)
            ep_badge.set_margin_bottom(10)
            ep_badge.set_margin_start(8)
            img_box.add_overlay(ep_badge)

        ep_prog = store.get_progress("episode", ep_id)
        if ep_prog:
            pos = float(ep_prog.get("position") or 0)
            dur = float(ep_prog.get("duration") or 1)
            frac = max(0.0, min(1.0, pos / dur)) if dur > 0 else 0.0
            pbar = imaging.make_progress_bar(frac, LANDSCAPE_W - 16)
            pbar.set_valign(Gtk.Align.END)
            pbar.set_halign(Gtk.Align.CENTER)
            pbar.set_margin_bottom(5)
            img_box.add_overlay(pbar)

        if store.is_watched("episode", ep_id):
            watched_badge = Gtk.Label(label="✓")
            watched_badge.get_style_context().add_class("ep-watched-badge")
            watched_badge.set_valign(Gtk.Align.START)
            watched_badge.set_halign(Gtk.Align.END)
            watched_badge.set_margin_top(7)
            watched_badge.set_margin_end(7)
            watched_badge.set_tooltip_text("Watched")
            img_box.add_overlay(watched_badge)

        box.pack_start(img_box, False, False, 0)

        t_lbl = Gtk.Label(label=series_title or ep_name, xalign=0)
        t_lbl.get_style_context().add_class("card-title")
        t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        t_lbl.set_size_request(LANDSCAPE_W, -1)
        box.pack_start(t_lbl, False, False, 0)

        s_lbl = Gtk.Label(label=ep_name or display_title, xalign=0)
        s_lbl.get_style_context().add_class("card-sub")
        s_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        s_lbl.set_size_request(LANDSCAPE_W, -1)
        box.pack_start(s_lbl, False, False, 0)

        meta = {
            "contentType": "episode",
            "id": ep_id,
            "title": display_title,
            "seriesTitle": series_title,
            "seriesSlug": series.get("slug"),
            "seasonNumber": season_num,
            "episodeNumber": ep_num,
            "stillPath": item.get("stillPath"),
            "posterPath": series.get("posterPath"),
            "backdropPath": series.get("backdropPath"),
        }

        btn = Gtk.Button()
        btn.get_style_context().add_class("nf-card")
        btn.set_valign(Gtk.Align.START)
        btn.add(box)
        btn.set_tooltip_text(
            f"{display_title}\n{ep_name}" if ep_name else display_title
        )
        btn.connect(
            "clicked",
            lambda _b: self.on_play("episode", ep_id, display_title, meta),
        )

        size = imaging.TMDB_STILL if item.get("stillPath") else imaging.TMDB_POSTER
        imaging.load_card_image(
            still,
            LANDSCAPE_W,
            LANDSCAPE_H,
            lambda pix: image.set_from_pixbuf(pix) if pix and _widget_alive(image) else None,
            size=size,
            radius=6,
            bottom_fade=True,
            widget=image,
        )
        return btn
