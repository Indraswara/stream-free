"""Thread-safe Pillow + GdkPixbuf image compositing, caching, and formatting helpers.

Avoids gi-cairo completely so the app runs cleanly without python3-gi-cairo.
"""

import collections
import concurrent.futures
import hashlib
import io
import os
import threading
import time
import urllib.parse
import urllib.request

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib, Gtk

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONT_DIR = os.path.join(APP_DIR, "assets", "fonts")
try:
    from . import store as _store

    _base_cache = getattr(_store, "CACHE_DIR", None) or getattr(_store, "DATA_DIR", None)
    CACHE_DIR = (
        os.path.join(_base_cache, "posters")
        if _base_cache
        else os.path.expanduser("~/.cache/idlix-linux/posters")
    )
except Exception:
    CACHE_DIR = os.path.expanduser("~/.cache/idlix-linux/posters")

MAX_DOWNLOAD_BYTES = 12 * 1024 * 1024  # 12 MiB cap per image download
CACHE_MAX_BYTES = 250 * 1024 * 1024  # 250 MB disk cache limit
_PRUNE_INTERVAL_SEC = 60.0

TMDB_POSTER = "https://image.tmdb.org/t/p/w342"
TMDB_STILL = "https://image.tmdb.org/t/p/w500"
TMDB_LOGO = "https://image.tmdb.org/t/p/w500"
TMDB_BACKDROP = "https://image.tmdb.org/t/p/w1280"

BG_RGB = (20, 20, 20)  # #141414

_IMG_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=8)
_IMG_CACHE = collections.OrderedDict()
_IMG_CACHE_MAX = 320
_IMG_CACHE_LOCK = threading.Lock()
_RANK_CACHE = {}
_RANK_CACHE_LOCK = threading.Lock()
_INFLIGHT = {}
_INFLIGHT_LOCK = threading.Lock()
_PRUNE_LOCK = threading.Lock()
_LAST_PRUNE_TS = 0.0
_PRUNING = False


def get_scale_factor(widget=None):
    """Safely return the widget's HiDPI scale factor (1 or 2+), defaulting to 1."""
    if widget is None:
        return 1
    try:
        sf = int(widget.get_scale_factor())
        return max(1, sf)
    except Exception:
        return 1


# --- formatting helpers ------------------------------------------------------


def fmt_time(seconds):
    seconds = max(0, int(seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_year(date_str):
    if not date_str:
        return ""
    return str(date_str)[:4]


def format_rating(val):
    try:
        num = float(val)
        return f"{num:.1f}" if num > 0 else ""
    except Exception:
        return ""


def format_match_pct(val):
    try:
        num = float(val)
    except Exception:
        return ""
    if num <= 0:
        return ""
    pct = int(round(min(99, max(50, 62 + num * 4))))
    return f"{pct}% Match"


def format_runtime(minutes):
    try:
        m = int(minutes)
    except Exception:
        return ""
    if m <= 0:
        return ""
    h, rem = divmod(m, 60)
    if h > 0:
        return f"{h}h {rem}m" if rem else f"{h}h"
    return f"{rem}m"


def short_quality(q):
    if not q:
        return ""
    s = str(q).strip().upper()
    if s in ("BLURAY", "BLU-RAY", "BDRIP"):
        return "BLU-RAY"
    if len(s) > 8:
        return s[:8]
    return s


def image_url(path, size=TMDB_POSTER):
    if not path:
        return None
    if str(path).startswith(("http://", "https://")):
        return str(path)
    return size + str(path)


# --- cache & lifecycle helpers -----------------------------------------------


def _disk_cache_path(url):
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
    path = urllib.parse.urlparse(url).path
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        ext = ".jpg"
    return os.path.join(CACHE_DIR, digest + ext)


def _cache_get(key):
    with _IMG_CACHE_LOCK:
        pix = _IMG_CACHE.get(key)
        if pix is not None:
            _IMG_CACHE.move_to_end(key)
        return pix


def _cache_put(key, pix):
    if pix is None:
        return
    with _IMG_CACHE_LOCK:
        _IMG_CACHE[key] = pix
        _IMG_CACHE.move_to_end(key)
        while len(_IMG_CACHE) > _IMG_CACHE_MAX:
            _IMG_CACHE.popitem(last=False)


def _widget_alive(widget):
    if widget is None:
        return True
    try:
        return not widget.in_destruction()
    except Exception:
        return False


def shutdown_executor():
    try:
        _IMG_EXECUTOR.shutdown(wait=False, cancel_futures=True)
    except Exception:
        try:
            _IMG_EXECUTOR.shutdown(wait=False)
        except Exception:
            pass


def _has_image_magic(data):
    if not data or len(data) < 4:
        return False
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    if data.startswith(b"BM"):
        return True
    return False


def _is_valid_image_bytes(data):
    if not data or len(data) > MAX_DOWNLOAD_BYTES or not _has_image_magic(data):
        return False
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        return True
    except Exception:
        return False


def _safe_unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _valid_cached_file(path):
    try:
        st = os.stat(path)
    except OSError:
        return False
    if st.st_size <= 0 or st.st_size > MAX_DOWNLOAD_BYTES:
        _safe_unlink(path)
        return False
    try:
        with open(path, "rb") as f:
            head = f.read(16)
        if not _has_image_magic(head):
            _safe_unlink(path)
            return False
        with Image.open(path) as im:
            im.verify()
        return True
    except Exception:
        _safe_unlink(path)
        return False


def _read_capped(resp, max_bytes=MAX_DOWNLOAD_BYTES):
    headers = getattr(resp, "headers", None)
    if headers is not None:
        cl = headers.get("Content-Length")
        if cl:
            try:
                if int(cl) > max_bytes:
                    return None
            except (TypeError, ValueError):
                pass
    chunks = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def get_poster_cache_stats():
    """Return (file_count, total_bytes) for cached poster files on disk."""
    if not os.path.isdir(CACHE_DIR):
        return (0, 0)
    count = 0
    total = 0
    try:
        with os.scandir(CACHE_DIR) as entries:
            for entry in entries:
                if entry.name.endswith(".tmp"):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                        count += 1
                except OSError:
                    continue
    except OSError:
        return (0, 0)
    return (count, total)


def clear_poster_cache():
    """Delete cached poster files from disk and clear in-memory pixbuf cache."""
    removed = 0
    if os.path.isdir(CACHE_DIR):
        try:
            with os.scandir(CACHE_DIR) as entries:
                for entry in entries:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            os.unlink(entry.path)
                            if not entry.name.endswith(".tmp"):
                                removed += 1
                    except OSError:
                        continue
        except OSError:
            pass
    with _IMG_CACHE_LOCK:
        _IMG_CACHE.clear()
    return removed


def _prune_disk_cache():
    global _PRUNING, _LAST_PRUNE_TS
    try:
        if not os.path.isdir(CACHE_DIR):
            return
        files = []
        total = 0
        with os.scandir(CACHE_DIR) as entries:
            for entry in entries:
                if entry.name.endswith(".tmp"):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        st = entry.stat(follow_symlinks=False)
                        files.append((st.st_mtime, st.st_size, entry.path))
                        total += st.st_size
                except OSError:
                    continue
        if total <= CACHE_MAX_BYTES:
            return
        target = int(CACHE_MAX_BYTES * 0.90)
        files.sort(key=lambda item: item[0])
        for _mtime, size, path in files:
            if total <= target:
                break
            try:
                os.unlink(path)
                total -= size
            except OSError:
                continue
    finally:
        with _PRUNE_LOCK:
            _LAST_PRUNE_TS = time.monotonic()
            _PRUNING = False


def _maybe_prune_cache_async():
    global _PRUNING
    now = time.monotonic()
    with _PRUNE_LOCK:
        if _PRUNING or (now - _LAST_PRUNE_TS) < _PRUNE_INTERVAL_SEC:
            return
        _PRUNING = True
    t = threading.Thread(target=_prune_disk_cache, daemon=True)
    t.start()


def _fetch_to_disk(url):
    local = _disk_cache_path(url)
    if _valid_cached_file(local):
        return local

    with _INFLIGHT_LOCK:
        evt = _INFLIGHT.get(url)
        if evt is None:
            evt = threading.Event()
            _INFLIGHT[url] = evt
            is_leader = True
        else:
            is_leader = False

    if not is_leader:
        evt.wait(timeout=30.0)
        return local if _valid_cached_file(local) else None

    try:
        if _valid_cached_file(local):
            return local
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = _read_capped(resp, MAX_DOWNLOAD_BYTES)
        if not data or not _is_valid_image_bytes(data):
            return None
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = f"{local}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, local)
        except Exception:
            _safe_unlink(tmp)
            raise
        _maybe_prune_cache_async()
        return local
    finally:
        with _INFLIGHT_LOCK:
            if _INFLIGHT.get(url) is evt:
                _INFLIGHT.pop(url, None)
        evt.set()


def _deliver(widget, callback, pix):
    def run():
        if _widget_alive(widget):
            callback(pix)
        return False

    GLib.idle_add(run)


# --- Pillow compositors ------------------------------------------------------


def _pil_to_pixbuf(im):
    if im is None:
        return None
    rgba = im if im.mode == "RGBA" else im.convert("RGBA")
    w, h = rgba.size
    if w <= 0 or h <= 0:
        return None
    data = rgba.tobytes()
    return GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(data),
        GdkPixbuf.Colorspace.RGB,
        True,
        8,
        w,
        h,
        w * 4,
    )


def _apply_rounded_corners(im, radius):
    if radius <= 0 or im is None:
        return im
    rgba = im if im.mode == "RGBA" else im.convert("RGBA")
    w, h = rgba.size
    scale = 2
    mask = Image.new("L", (w * scale, h * scale), 0)
    draw = ImageDraw.Draw(mask)
    r = int(min(radius, w / 2, h / 2) * scale)
    draw.rounded_rectangle((0, 0, w * scale - 1, h * scale - 1), radius=r, fill=255)
    mask = mask.resize((w, h), Image.Resampling.LANCZOS)
    alpha = rgba.getchannel("A")
    rgba = rgba.copy()
    rgba.putalpha(ImageChops.multiply(alpha, mask))
    return rgba


def _vertical_gradient(width, height, color_rgb, stops):
    """Build a smooth vertical gradient RGBA image from (pos, alpha_0_255) stops."""
    strip = Image.new("RGBA", (1, height), (0, 0, 0, 0))
    px = strip.load()
    r, g, b = color_rgb
    denom = max(1, height - 1)
    for y in range(height):
        t = y / denom
        a = 0
        for i in range(len(stops) - 1):
            p0, a0 = stops[i]
            p1, a1 = stops[i + 1]
            if t <= p0:
                a = a0
                break
            if t <= p1:
                u = (t - p0) / max(1e-6, p1 - p0)
                a = a0 + (a1 - a0) * u
                break
            a = a1
        px[0, y] = (r, g, b, int(max(0, min(255, round(a)))))
    return strip.resize((width, height), Image.Resampling.NEAREST)


def _horizontal_gradient(width, height, color_rgb, stops):
    """Build a smooth horizontal gradient RGBA image from (pos, alpha_0_255) stops."""
    strip = Image.new("RGBA", (width, 1), (0, 0, 0, 0))
    px = strip.load()
    r, g, b = color_rgb
    denom = max(1, width - 1)
    for x in range(width):
        t = x / denom
        a = 0
        for i in range(len(stops) - 1):
            p0, a0 = stops[i]
            p1, a1 = stops[i + 1]
            if t <= p0:
                a = a0
                break
            if t <= p1:
                u = (t - p0) / max(1e-6, p1 - p0)
                a = a0 + (a1 - a0) * u
                break
            a = a1
        px[x, 0] = (r, g, b, int(max(0, min(255, round(a)))))
    return strip.resize((width, height), Image.Resampling.NEAREST)


def compose_card_image(
    src_im,
    width,
    height,
    size=TMDB_POSTER,
    radius=6,
    bottom_fade=False,
):
    """Pure-Pillow card image compositor (fit, optional bottom fade, rounded corners)."""
    if src_im is None or width <= 0 or height <= 0:
        return None
    is_wide = size in (TMDB_STILL, TMDB_BACKDROP) or width > height
    centering = (0.5, 0.25) if is_wide else (0.5, 0.35)
    im = ImageOps.fit(
        src_im.convert("RGBA"),
        (width, height),
        method=Image.Resampling.LANCZOS,
        centering=centering,
    )
    if bottom_fade:
        # Smooth dark fade over bottom 55% (transparent -> rgba(14,14,14,0.92)).
        fade_stops = [
            (0.0, 0),
            (0.45, 0),
            (0.62, 56),
            (0.78, 138),
            (0.91, 204),
            (1.0, 235),
        ]
        grad = _vertical_gradient(width, height, (14, 14, 14), fade_stops)
        im = Image.alpha_composite(im, grad)
    if radius > 0:
        im = _apply_rounded_corners(im, radius)
    return im


def compose_billboard_image(
    src_im,
    width,
    height,
    left_scrim=True,
    bottom_scrim=True,
):
    """Pure-Pillow seamless Netflix billboard compositor melting into #141414."""
    if src_im is None or width <= 0 or height <= 0:
        return None
    im = ImageOps.fit(
        src_im.convert("RGBA"),
        (width, height),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.22),
    )
    # Subtle top vignette so translucent top navigation stays razor-sharp.
    top_stops = [
        (0.0, 178),
        (0.08, 108),
        (0.16, 40),
        (0.22, 0),
        (1.0, 0),
    ]
    im = Image.alpha_composite(im, _vertical_gradient(width, height, BG_RGB, top_stops))

    if left_scrim:
        # Smooth left-to-right dark gradient across left 58% for title & synopsis legibility.
        left_stops = [
            (0.0, 238),
            (0.14, 212),
            (0.28, 162),
            (0.40, 96),
            (0.50, 36),
            (0.58, 0),
            (1.0, 0),
        ]
        im = Image.alpha_composite(
            im, _horizontal_gradient(width, height, BG_RGB, left_stops)
        )

    if bottom_scrim:
        # Bottom 45% melts seamlessly into 100% solid #141414 with zero sharp edge.
        bottom_stops = [
            (0.0, 0),
            (0.55, 0),
            (0.66, 34),
            (0.76, 98),
            (0.85, 178),
            (0.92, 236),
            (0.96, 255),
            (1.0, 255),
        ]
        im = Image.alpha_composite(
            im, _vertical_gradient(width, height, BG_RGB, bottom_stops)
        )
    return im


def compose_logo_image(src_im, max_width, max_height):
    """Fit transparent PNG title logo with a soft dark drop shadow."""
    if src_im is None or max_width <= 0 or max_height <= 0:
        return None
    im = src_im.convert("RGBA")
    bbox = im.getbbox()
    if bbox is None:
        return None
    im = im.crop(bbox)

    pad = 8
    inner_w = max(1, max_width - pad * 2)
    inner_h = max(1, max_height - pad * 2)
    sw, sh = im.size
    scale = min(inner_w / sw, inner_h / sh)
    nw = max(1, int(round(sw * scale)))
    nh = max(1, int(round(sh * scale)))
    resized = im.resize((nw, nh), Image.Resampling.LANCZOS)

    canvas_w = nw + pad * 2
    canvas_h = nh + pad * 2
    canvas = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))

    # Build soft blurred drop shadow behind opaque logo pixels.
    alpha = resized.getchannel("A")
    shadow_alpha = Image.new("L", (canvas_w, canvas_h), 0)
    shadow_alpha.paste(alpha, (pad, pad + 2))
    shadow_alpha = shadow_alpha.filter(ImageFilter.GaussianBlur(radius=4))
    shadow_alpha = shadow_alpha.point(lambda p: int(p * 0.65))
    shadow = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 255))
    shadow.putalpha(shadow_alpha)

    canvas = Image.alpha_composite(canvas, shadow)
    fg = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    fg.paste(resized, (pad, pad))
    canvas = Image.alpha_composite(canvas, fg)
    return canvas


def _load_rank_font(pixel_size):
    candidates = (
        os.path.join(FONT_DIR, "PlusJakartaSans-Bold.ttf"),
        os.path.join(FONT_DIR, "PlusJakartaSans-SemiBold.ttf"),
    )
    for fp in candidates:
        if os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, pixel_size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=pixel_size)
    except Exception:
        return ImageFont.load_default()


def _make_top10_rank_pil(rank, width=96, height=214):
    """Render a Netflix-style giant outlined numeral (1..10) as a PIL RGBA image."""
    try:
        r_num = max(1, min(10, int(rank)))
    except Exception:
        r_num = 1

    scale = 2
    cw = max(16, int(width)) * scale
    ch = max(24, int(height)) * scale
    text = str(r_num)

    font_size = int(round(ch * 0.90))
    font = _load_rank_font(font_size)
    stroke_w = max(3, int(round(4.0 * scale)))
    stroke_col = (118, 118, 122, 255)
    fill_col = (16, 16, 18, 255)

    tmp_probe = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    probe_draw = ImageDraw.Draw(tmp_probe)

    if r_num == 10:
        b1 = probe_draw.textbbox((0, 0), "1", font=font, stroke_width=stroke_w)
        b0 = probe_draw.textbbox((0, 0), "0", font=font, stroke_width=stroke_w)
        w1 = max(1, b1[2] - b1[0])
        h1 = max(1, b1[3] - b1[1])
        w0 = max(1, b0[2] - b0[0])
        h0 = max(1, b0[3] - b0[1])
        overlap = int(round(min(w1, w0) * 0.24))
        tw = max(1, w1 + w0 - overlap)
        th = max(h1, h0)
        glyph_pad = stroke_w + 4 * scale
        glyph = Image.new("RGBA", (tw + glyph_pad * 2, th + glyph_pad * 2), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(glyph)
        gdraw.text(
            (glyph_pad + w1 - overlap - b0[0], glyph_pad + (th - h0) - b0[1]),
            "0",
            font=font,
            fill=fill_col,
            stroke_width=stroke_w,
            stroke_fill=stroke_col,
        )
        gdraw.text(
            (glyph_pad - b1[0], glyph_pad + (th - h1) - b1[1]),
            "1",
            font=font,
            fill=fill_col,
            stroke_width=stroke_w,
            stroke_fill=stroke_col,
        )
    else:
        bbox = probe_draw.textbbox((0, 0), text, font=font, stroke_width=stroke_w)
        tw = max(1, bbox[2] - bbox[0])
        th = max(1, bbox[3] - bbox[1])
        glyph_pad = stroke_w + 4 * scale
        glyph = Image.new("RGBA", (tw + glyph_pad * 2, th + glyph_pad * 2), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(glyph)
        gdraw.text(
            (glyph_pad - bbox[0], glyph_pad - bbox[1]),
            text,
            font=font,
            fill=fill_col,
            stroke_width=stroke_w,
            stroke_fill=stroke_col,
        )

    gbbox = glyph.getbbox()
    if gbbox is not None:
        glyph = glyph.crop(gbbox)

    gw, gh = glyph.size
    target_h = int(round(ch * 0.84))
    scale_h = target_h / max(1, gh)
    draw_h = max(1, int(round(gh * scale_h)))
    draw_w = max(1, int(round(gw * scale_h)))

    max_w = cw - 4 * scale
    if draw_w > max_w:
        min_squeeze = 0.50 if r_num == 10 else 0.64
        squeeze = max(min_squeeze, max_w / draw_w)
        draw_w = max(1, int(round(draw_w * squeeze)))
        if draw_w > max_w:
            fit_scale = max_w / draw_w
            draw_w = max(1, int(round(draw_w * fit_scale)))
            draw_h = max(1, int(round(draw_h * fit_scale)))

    glyph = glyph.resize((draw_w, draw_h), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    x = max(0, cw - draw_w - int(round(2 * scale)))
    y = max(0, ch - draw_h - int(round(4 * scale)))
    canvas.alpha_composite(glyph, (x, y))
    return canvas.resize((max(16, int(width)), max(24, int(height))), Image.Resampling.LANCZOS)


def make_top10_rank_pixbuf(rank, width=82, height=195):
    """Render a Netflix-style giant outlined numeral (1..10) at 2x supersampling."""
    try:
        r_num = max(1, min(10, int(rank)))
    except Exception:
        r_num = 1
    key = (r_num, int(width), int(height))
    with _RANK_CACHE_LOCK:
        cached = _RANK_CACHE.get(key)
        if cached is not None:
            return cached

    final = _make_top10_rank_pil(r_num, width=width, height=height)
    pix = _pil_to_pixbuf(final)
    if pix is not None:
        with _RANK_CACHE_LOCK:
            _RANK_CACHE[key] = pix
    return pix


def compose_top10_card(poster_src, rank, rank_w=92, poster_w=148, height=218, overlap=20, radius=7):
    """Composite a true Netflix Top 10 card: giant numeral tucked behind an overlapping poster with shadow."""
    total_w = rank_w + poster_w - overlap
    canvas = Image.new("RGBA", (total_w, height), (0, 0, 0, 0))

    rank_img = _make_top10_rank_pil(rank, width=rank_w, height=height)
    canvas.alpha_composite(rank_img, (0, 0))

    poster_x = rank_w - overlap

    # Soft shadow cast by the poster onto the overlapping right edge of the rank numeral.
    shadow = Image.new("RGBA", (total_w, height), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sdraw.rounded_rectangle(
        (poster_x - 3, 4, poster_x + poster_w - 2, height - 2),
        radius=radius,
        fill=(0, 0, 0, 210),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=7))
    canvas = Image.alpha_composite(canvas, shadow)

    if poster_src is not None:
        poster = compose_card_image(
            poster_src, poster_w, height, radius=radius, bottom_fade=True
        )
    else:
        placeholder = Image.new("RGBA", (poster_w, height), (34, 34, 38, 255))
        poster = _apply_rounded_corners(placeholder, radius)

    canvas.alpha_composite(poster, (poster_x, 0))
    return canvas


def make_top10_placeholder_pixbuf(rank, rank_w=92, poster_w=148, height=218, overlap=20, radius=7):
    key = ("top10-ph", int(rank), int(rank_w), int(poster_w), int(height), int(overlap), int(radius))
    with _RANK_CACHE_LOCK:
        cached = _RANK_CACHE.get(key)
        if cached is not None:
            return cached
    pil_img = compose_top10_card(None, rank, rank_w=rank_w, poster_w=poster_w, height=height, overlap=overlap, radius=radius)
    pix = _pil_to_pixbuf(pil_img)
    if pix is not None:
        with _RANK_CACHE_LOCK:
            _RANK_CACHE[key] = pix
    return pix


def load_top10_card_image(
    path,
    rank,
    callback,
    rank_w=92,
    poster_w=148,
    height=218,
    overlap=20,
    radius=7,
    size=TMDB_POSTER,
    widget=None,
):
    url = image_url(path, size)
    if not url:
        callback(None)
        return
    key = ("top10-card", url, int(rank), int(rank_w), int(poster_w), int(height), int(overlap), int(radius))
    cached = _cache_get(key)
    if cached is not None:
        callback(cached)
        return

    def work():
        pix = None
        try:
            local = _fetch_to_disk(url)
            if local:
                with Image.open(local) as src:
                    composed = compose_top10_card(
                        src,
                        rank,
                        rank_w=rank_w,
                        poster_w=poster_w,
                        height=height,
                        overlap=overlap,
                        radius=radius,
                    )
                pix = _pil_to_pixbuf(composed)
                if pix is not None:
                    _cache_put(key, pix)
        except Exception:
            pix = None

        def deliver():
            if _widget_alive(widget):
                callback(pix)
            return False

        GLib.idle_add(deliver)

    _IMG_EXECUTOR.submit(work)


# --- async image loaders -----------------------------------------------------


def load_card_image(
    path,
    width,
    height,
    callback,
    size=TMDB_POSTER,
    radius=6,
    bottom_fade=False,
    widget=None,
):
    url = image_url(path, size)
    if not url:
        callback(None)
        return
    key = ("card", url, int(width), int(height), int(radius), bool(bottom_fade))
    cached = _cache_get(key)
    if cached is not None:
        callback(cached)
        return

    def work():
        pix = None
        try:
            local = _fetch_to_disk(url)
            if local:
                with Image.open(local) as src:
                    composed = compose_card_image(
                        src,
                        int(width),
                        int(height),
                        size=size,
                        radius=int(radius),
                        bottom_fade=bool(bottom_fade),
                    )
                pix = _pil_to_pixbuf(composed)
                if pix is not None:
                    _cache_put(key, pix)
        except Exception:
            pix = None
        _deliver(widget, callback, pix)

    _IMG_EXECUTOR.submit(work)


def load_backdrop_billboard(
    path,
    width,
    height,
    callback,
    size=TMDB_BACKDROP,
    left_scrim=True,
    bottom_scrim=True,
    widget=None,
):
    url = image_url(path, size)
    if not url:
        callback(None)
        return
    key = (
        "billboard",
        url,
        int(width),
        int(height),
        bool(left_scrim),
        bool(bottom_scrim),
    )
    cached = _cache_get(key)
    if cached is not None:
        callback(cached)
        return

    def work():
        pix = None
        try:
            local = _fetch_to_disk(url)
            if local:
                with Image.open(local) as src:
                    composed = compose_billboard_image(
                        src,
                        int(width),
                        int(height),
                        left_scrim=bool(left_scrim),
                        bottom_scrim=bool(bottom_scrim),
                    )
                pix = _pil_to_pixbuf(composed)
                if pix is not None:
                    _cache_put(key, pix)
        except Exception:
            pix = None
        _deliver(widget, callback, pix)

    _IMG_EXECUTOR.submit(work)


def load_logo(
    path,
    max_width,
    max_height,
    callback,
    size=TMDB_LOGO,
    widget=None,
):
    url = image_url(path, size)
    if not url:
        callback(None)
        return
    key = ("logo", url, int(max_width), int(max_height))
    cached = _cache_get(key)
    if cached is not None:
        callback(cached)
        return

    def work():
        pix = None
        try:
            local = _fetch_to_disk(url)
            if local:
                with Image.open(local) as src:
                    composed = compose_logo_image(
                        src, int(max_width), int(max_height)
                    )
                pix = _pil_to_pixbuf(composed)
                if pix is not None:
                    _cache_put(key, pix)
        except Exception:
            pix = None
        _deliver(widget, callback, pix)

    _IMG_EXECUTOR.submit(work)


# --- small UI helper ---------------------------------------------------------


def make_progress_bar(fraction, width):
    clamped = max(0.0, min(1.0, float(fraction or 0.0)))
    w = max(1, int(width))
    track = Gtk.Box()
    track.get_style_context().add_class("progress-track")
    track.set_size_request(w, 3)
    fill = Gtk.Box()
    fill.get_style_context().add_class("progress-fill")
    fill_w = 0 if clamped <= 0.0 else max(3, int(round(w * clamped)))
    fill.set_size_request(fill_w, 3)
    fill.set_halign(Gtk.Align.START)
    track.pack_start(fill, False, False, 0)
    return track
