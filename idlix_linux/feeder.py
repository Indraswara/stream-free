"""Local HLS feeder: rewrites upstream playlists and streams segments to libmpv.

The upstream CDN expects the redeem token as a query parameter on every
playlist and segment request, and frequently disguises HLS playlists/segments
with decoy extensions (.json, .webp, .jpg, .png, .css, .js) or fake image
headers. This loopback server:
  - Adds the redeem token strictly on recorded stream origins,
  - Rewrites playlist/segment URLs to clean local paths (.m3u8, .ts, .mp4, .key)
    so FFmpeg never misidentifies video segments as image2/webp,
  - Normalizes decoy Content-Types and strips verified fake image headers
    prepended before MPEG-TS sync packets (0x47),
  - Preserves HTTP Range headers, reuses upstream TLS connections from a
    bounded shared pool, and streams binary segments in chunks.
"""

import http.client
import http.server
import os
import queue
import re
import secrets
import socket
import socketserver
import ssl
import threading
import urllib.parse
import zlib

from . import api, store

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36"
REFERER = api.WEB_ORIGIN.rstrip("/") + "/"
CHUNK_SIZE = 65536
MAX_REDIRECTS = 5
MAX_POOL_PER_ORIGIN = 8
MAX_LOG_BYTES = 512 * 1024
MAX_PLAYLIST_BYTES = 8 * 1024 * 1024
MAX_CAMOUFLAGE_SCAN = 4096
RECOVERY_INTERVAL_MS = 5000
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_URI_RE = re.compile(r'URI="([^"]+)"')
_RES_RE = re.compile(r'RESOLUTION=(\d+)x(\d+)')
_BW_RE = re.compile(r'BANDWIDTH=(\d+)')
_QUALITY_RUNGS = (240, 360, 480, 720, 1080, 1440, 2160)
_MP4_BOXES = (b"ftyp", b"styp", b"moof", b"moov", b"sidx")
_DECOY_CT_PREFIXES = (
    "image/",
    "text/",
    "application/javascript",
    "application/x-javascript",
    "application/json",
    "application/octet-stream",
)
_SSL_CTX = ssl.create_default_context()


def normalize_quality_height(width, height, bandwidth=0):
    """Map widescreen/cinemascope (e.g. 1280x544, 640x272) to standard quality tiers (720, 360)."""
    w = int(width or 0)
    h = int(height or 0)
    if w > 0 or h > 0:
        eff = max(h, int(round(w * 9.0 / 16.0)))
        nearest = min(_QUALITY_RUNGS, key=lambda r: abs(r - eff))
        if abs(nearest - eff) <= max(40, int(nearest * 0.16)):
            return nearest
        return eff
    bw = int(bandwidth or 0)
    if bw >= 5_000_000:
        return 1080
    if bw >= 1_800_000:
        return 720
    if bw >= 900_000:
        return 480
    if bw > 0:
        return 360
    return 0


def find_mpegts_sync_offset(data):
    """Return byte offset of verified 188-byte MPEG-TS packet alignment, or -1.

    Requires at least 3 consecutive 0x47 sync bytes at 188-byte intervals
    (4 when enough bytes are present) so encrypted/random payloads never false-match.
    """
    n = len(data)
    if n < 377:
        return 0 if (n >= 189 and data[0] == 0x47 and data[188] == 0x47) else -1
    if data[0] == 0x47 and data[188] == 0x47 and data[376] == 0x47:
        return 0
    limit = min(MAX_CAMOUFLAGE_SCAN, n - 377)
    pos = 1
    while pos <= limit:
        idx = data.find(0x47, pos, limit + 1)
        if idx < 0:
            break
        if data[idx + 188] == 0x47 and data[idx + 376] == 0x47:
            if idx + 564 >= n or data[idx + 564] == 0x47:
                return idx
        pos = idx + 1
    return -1


def inspect_segment_chunk(first, upstream_ct, allow_strip=True, kind="s"):
    """Determine (normalized_content_type, strip_offset) for a media segment chunk."""
    ct_low = (upstream_ct or "").split(";", 1)[0].strip().lower()
    if kind == "m":
        return "video/mp4", 0
    if len(first) >= 8 and first[4:8] in _MP4_BOXES:
        return "video/mp4", 0
    if allow_strip and first:
        off = find_mpegts_sync_offset(first)
        if off >= 0:
            return "video/mp2t", off
    if not ct_low or any(ct_low.startswith(p) for p in _DECOY_CT_PREFIXES):
        return "video/mp2t", 0
    return upstream_ct, 0


def _is_playlist_hint(url, content_type):
    ct = (content_type or "").lower()
    if "mpegurl" in ct or "x-mpegurl" in ct:
        return True
    path = urllib.parse.urlparse(url).path.lower()
    return path.endswith(".m3u8") or path.endswith(".m3u")


def _extract_raw_param(query, name):
    for part in (query or "").split("&"):
        if not part:
            continue
        k, sep, v = part.partition("=")
        if sep and k == name:
            return v
    return ""


def _append_token_params(url, raw_token):
    """Append t & pm query params without re-encoding existing signed params."""
    if not raw_token:
        return url
    parsed = urllib.parse.urlparse(url)
    existing_keys = {
        part.partition("=")[0] for part in parsed.query.split("&") if part
    }
    if "t" in existing_keys:
        return url
    extra = f"t={raw_token}&pm=browser"
    new_query = f"{parsed.query}&{extra}" if parsed.query else extra
    return urllib.parse.urlunparse(parsed._replace(query=new_query))


def _read_bounded(resp, limit=MAX_PLAYLIST_BYTES, prefix=b""):
    chunks = [prefix] if prefix else []
    total = len(prefix)
    while total < limit:
        chunk = resp.read(min(CHUNK_SIZE, limit - total + 1))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            raise ValueError(f"Response exceeds {limit} bytes limit")
    return b"".join(chunks)


def _gunzip_bounded(raw, limit=MAX_PLAYLIST_BYTES):
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = decomp.decompress(raw, limit + 1)
    if len(out) > limit or decomp.unconsumed_tail:
        raise ValueError(f"Decompressed payload exceeds {limit} bytes limit")
    tail = decomp.flush(limit - len(out) + 1)
    if len(out) + len(tail) > limit:
        raise ValueError(f"Decompressed payload exceeds {limit} bytes limit")
    return out + tail


class Feeder:
    def __init__(self, master_url, on_qualities=None, preferred_quality=0):
        self.master_url = master_url
        parsed = urllib.parse.urlparse(master_url)
        self.token = _extract_raw_param(parsed.query, "t")
        master_host = (parsed.hostname or "").lower()
        self._stream_origins = {master_host} if master_host else set()
        self._origins_lock = threading.Lock()
        self.session_token = secrets.token_hex(8)
        self._prefix = f"/g{self.session_token}"
        self._master_path = f"{self._prefix}/master.m3u8"
        self._proxy_path = f"{self._prefix}/f"
        self._routes_lock = threading.Lock()
        self._routes = {}  # id_str -> (absolute_url, inject_token, kind)
        self._routes_rev = {}  # (absolute_url, inject_token, kind) -> path
        self._next_route_id = 0
        self.on_qualities = on_qualities
        self._preferred_quality = max(0, int(preferred_quality or 0))
        self.qualities = []
        self.quality = 0
        self._qualities_reported = False
        self._server = None
        self._thread = None
        self.port = None
        self._closing = threading.Event()
        self._pool = {}  # (scheme, host, port) -> queue.LifoQueue(maxsize=MAX_POOL_PER_ORIGIN)
        self._pool_lock = threading.Lock()
        self._all_conns = set()
        self._conns_lock = threading.Lock()
        self._log_lock = threading.Lock()

    def start(self):
        feeder = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                self._serve(send_body=True)

            def do_HEAD(self):
                self._serve(send_body=False)

            def _serve(self, send_body):
                if feeder._closing.is_set():
                    self.close_connection = True
                    return
                parsed = urllib.parse.urlparse(self.path)
                is_master = parsed.path == feeder._master_path
                inject_token = True
                kind = "s"
                target = ""

                if is_master:
                    target = feeder.master_url
                    kind = "p"
                elif parsed.path == feeder._proxy_path:
                    qs = urllib.parse.parse_qs(parsed.query)
                    target = qs.get("u", [""])[0]
                    if qs.get("nt", ["0"])[0] == "1":
                        inject_token = False
                        kind = "sub"
                elif parsed.path.startswith(feeder._prefix + "/"):
                    rest = parsed.path[len(feeder._prefix) + 1 :]
                    parts = rest.split("/", 1)
                    if len(parts) == 2:
                        route_kind, leaf = parts
                        rid = leaf.split(".", 1)[0]
                        entry = feeder._resolve_route(rid)
                        if entry is not None:
                            target, inject_token, kind = entry
                        else:
                            self._send_simple(404, b"Unknown resource")
                            return
                    else:
                        self._send_simple(404, b"Not found")
                        return
                else:
                    self._send_simple(404, b"Not found")
                    return

                if not target:
                    self._send_simple(404, b"Missing target")
                    return
                target_scheme = urllib.parse.urlparse(target).scheme.lower()
                if target_scheme not in ("http", "https"):
                    self._send_simple(400, b"Unsupported scheme")
                    return

                req_headers = {
                    "User-Agent": UA,
                    "Referer": REFERER,
                    "Accept-Encoding": "identity",
                }
                likely_playlist = is_master or kind == "p" or _is_playlist_hint(target, "")
                range_hdr = self.headers.get("Range")
                if range_hdr and not likely_playlist:
                    req_headers["Range"] = range_hdr

                resp = None
                conn = None
                conn_key = None
                final_url = target
                try:
                    resp, final_url, conn, conn_key = feeder._open_upstream(
                        target,
                        method="GET" if send_body else "HEAD",
                        headers=req_headers,
                        inject_token=inject_token,
                    )
                except Exception as exc:
                    feeder._log(f"upstream error for {target[:120]}: {exc}")
                    if not feeder._closing.is_set():
                        self._send_simple(502, b"Upstream fetch failed")
                    else:
                        self.close_connection = True
                    return

                reusable = False
                try:
                    status = resp.status
                    if status >= 400:
                        feeder._log(f"upstream HTTP {status} for {final_url[:120]}")
                    content_type = resp.getheader("Content-Type") or "application/octet-stream"
                    content_enc = (resp.getheader("Content-Encoding") or "").lower()
                    is_playlist = is_master or kind == "p" or _is_playlist_hint(final_url, content_type)

                    if not send_body:
                        out_ct = content_type
                        if is_playlist:
                            out_ct = "application/vnd.apple.mpegurl"
                        elif kind in ("s", "m"):
                            out_ct, _ = inspect_segment_chunk(
                                b"", content_type, allow_strip=False, kind=kind
                            )
                        self.send_response(status)
                        self.send_header("Content-Type", out_ct)
                        cl = resp.getheader("Content-Length")
                        if cl and not is_playlist:
                            self.send_header("Content-Length", cl)
                        for h in ("Accept-Ranges", "Content-Range", "Cache-Control"):
                            v = resp.getheader(h)
                            if v:
                                self.send_header(h, v)
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.close_connection = True
                        resp.read()
                        reusable = True
                        return

                    if is_playlist:
                        raw = _read_bounded(resp, MAX_PLAYLIST_BYTES)
                        reusable = True
                        if content_enc == "gzip" and raw:
                            try:
                                raw = _gunzip_bounded(raw, MAX_PLAYLIST_BYTES)
                            except ValueError:
                                self._send_simple(502, b"Decompressed playlist too large")
                                return
                            except Exception:
                                pass
                        if raw.lstrip().startswith(b"#EXTM3U"):
                            text = raw.decode("utf-8", "replace")
                            if is_master:
                                text = feeder._process_master(text, final_url)
                            else:
                                text = feeder._rewrite(text, final_url)
                            body = text.encode("utf-8")
                            content_type = "application/vnd.apple.mpegurl"
                            out_status = 200 if status == 206 else status
                        else:
                            body = raw
                            out_status = status
                        self.send_response(out_status)
                        self.send_header("Content-Type", content_type)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # Peek first chunk to catch disguised playlists or fake image headers on segments.
                    first = resp.read(CHUNK_SIZE)
                    if content_enc == "gzip" and first:
                        try:
                            raw = _read_bounded(resp, MAX_PLAYLIST_BYTES, prefix=first)
                            reusable = True
                            raw = _gunzip_bounded(raw, MAX_PLAYLIST_BYTES)
                        except ValueError:
                            self._send_simple(502, b"Gzip response too large")
                            return
                        except Exception:
                            raw = first
                        if raw.lstrip().startswith(b"#EXTM3U"):
                            text = raw.decode("utf-8", "replace")
                            text = feeder._rewrite(text, final_url)
                            body = text.encode("utf-8")
                            self.send_response(200 if status == 206 else status)
                            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        out_ct = content_type
                        if kind in ("s", "m"):
                            allow_strip = not bool(range_hdr)
                            out_ct, strip_off = inspect_segment_chunk(
                                raw, content_type, allow_strip=allow_strip, kind=kind
                            )
                            if strip_off > 0:
                                raw = raw[strip_off:]
                        self.send_response(200 if status == 206 else status)
                        self.send_header("Content-Type", out_ct)
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return

                    if first.lstrip().startswith(b"#EXTM3U"):
                        raw = _read_bounded(resp, MAX_PLAYLIST_BYTES, prefix=first)
                        reusable = True
                        text = raw.decode("utf-8", "replace")
                        if is_master:
                            text = feeder._process_master(text, final_url)
                        else:
                            text = feeder._rewrite(text, final_url)
                        body = text.encode("utf-8")
                        self.send_response(200 if status == 206 else status)
                        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    # Binary segment / subtitle / key: normalize decoy headers & strip fake TS prefix.
                    out_ct = content_type
                    strip_off = 0
                    if kind in ("s", "m"):
                        allow_strip = (not range_hdr) or range_hdr.strip().lower().startswith("bytes=0-")
                        out_ct, strip_off = inspect_segment_chunk(
                            first, content_type, allow_strip=allow_strip, kind=kind
                        )
                        if strip_off > 0:
                            first = first[strip_off:]

                    self.send_response(status)
                    self.send_header("Content-Type", out_ct)
                    cl = resp.getheader("Content-Length")
                    use_close = cl is None
                    if cl is not None:
                        try:
                            adj_cl = max(0, int(cl) - strip_off)
                            self.send_header("Content-Length", str(adj_cl))
                        except ValueError:
                            self.send_header("Content-Length", cl)
                    else:
                        self.send_header("Connection", "close")
                        self.close_connection = True
                    for h in ("Accept-Ranges", "Content-Range", "Cache-Control"):
                        if strip_off > 0 and h == "Content-Range":
                            continue
                        v = resp.getheader(h)
                        if v:
                            self.send_header(h, v)
                    self.end_headers()
                    if first:
                        self.wfile.write(first)
                    eof = False
                    while not feeder._closing.is_set():
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            eof = True
                            break
                        self.wfile.write(chunk)
                    if eof and not use_close and (resp.getheader("Connection") or "").lower() != "close":
                        reusable = True
                    if use_close:
                        self.close_connection = True
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True
                    reusable = False
                except Exception:
                    self.close_connection = True
                    reusable = False
                finally:
                    try:
                        resp.close()
                    except Exception:
                        pass
                    if conn is not None:
                        if reusable and conn_key is not None and not feeder._closing.is_set():
                            feeder._release_conn(conn_key, conn)
                        else:
                            feeder._drop_conn(conn)

            def _send_simple(self, code, body):
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                self.close_connection = True

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True
            request_queue_size = 32

            def handle_error(self, request, client_address):
                # Suppress noisy tracebacks when libmpv drops connections on seek/stop.
                pass

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def stop(self):
        self._closing.set()
        srv = self._server
        self._server = None
        if srv is not None:
            def _shutdown():
                try:
                    srv.shutdown()
                    srv.server_close()
                except Exception:
                    pass
            threading.Thread(target=_shutdown, daemon=True).start()
        with self._pool_lock:
            queues = list(self._pool.values())
            self._pool.clear()
        for q in queues:
            while True:
                try:
                    c = q.get_nowait()
                except queue.Empty:
                    break
                try:
                    c.close()
                except Exception:
                    pass
        with self._conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}{self._master_path}"

    def set_quality(self, height):
        try:
            self.quality = max(0, int(height or 0))
        except Exception:
            self.quality = 0

    def proxy_url(self, absolute_url, inject_token=False):
        """Return a local feeder URL that fetches absolute_url with headers.

        External subtitles default to inject_token=False so the stream token is
        never leaked to third-party subtitle hosts.
        """
        ext = ".vtt"
        low_path = urllib.parse.urlparse(absolute_url).path.lower()
        for candidate in (".vtt", ".srt", ".ass", ".ssa", ".sub"):
            if low_path.endswith(candidate):
                ext = candidate
                break
        return self._register_route(
            absolute_url, inject_token=inject_token, kind="sub", ext=ext
        )

    def _register_route(self, absolute_url, inject_token=True, kind="s", ext=".ts"):
        key = (absolute_url, bool(inject_token), kind)
        with self._routes_lock:
            existing = self._routes_rev.get(key)
            if existing is not None:
                return f"http://127.0.0.1:{self.port}{existing}"
            self._next_route_id += 1
            rid = str(self._next_route_id)
            path = f"{self._prefix}/{kind}/{rid}{ext}"
            self._routes[rid] = (absolute_url, bool(inject_token), kind)
            self._routes_rev[key] = path
        return f"http://127.0.0.1:{self.port}{path}"

    def _resolve_route(self, rid):
        with self._routes_lock:
            return self._routes.get(rid)

    def _is_stream_origin(self, hostname):
        if not hostname:
            return False
        host = hostname.lower()
        with self._origins_lock:
            return host in self._stream_origins

    def _record_stream_origin(self, absolute_url):
        host = (urllib.parse.urlparse(absolute_url).hostname or "").lower()
        if host:
            with self._origins_lock:
                self._stream_origins.add(host)

    def _make_conn(self, scheme, host, port):
        if scheme == "https":
            conn = http.client.HTTPSConnection(
                host, port or 443, timeout=20, context=_SSL_CTX
            )
        else:
            conn = http.client.HTTPConnection(host, port or 80, timeout=20)
        with self._conns_lock:
            self._all_conns.add(conn)
        return conn

    def _acquire_conn(self, key):
        with self._pool_lock:
            q = self._pool.get(key)
        if q is not None:
            try:
                return q.get_nowait()
            except queue.Empty:
                pass
        return self._make_conn(*key)

    def _release_conn(self, key, conn):
        if conn is None or self._closing.is_set():
            self._drop_conn(conn)
            return
        with self._pool_lock:
            q = self._pool.get(key)
            if q is None:
                q = queue.LifoQueue(maxsize=MAX_POOL_PER_ORIGIN)
                self._pool[key] = q
        try:
            q.put_nowait(conn)
        except queue.Full:
            self._drop_conn(conn)

    def _drop_conn(self, conn):
        if conn is None:
            return
        try:
            conn.close()
        except Exception:
            pass
        with self._conns_lock:
            self._all_conns.discard(conn)

    def _open_upstream(self, url, method="GET", headers=None, inject_token=True):
        current = url
        hdrs = dict(headers or {})
        hdrs.setdefault("Connection", "keep-alive")
        for _ in range(MAX_REDIRECTS + 1):
            parsed_cur = urllib.parse.urlparse(current)
            if parsed_cur.scheme.lower() not in ("http", "https"):
                raise ValueError("Unsupported redirect scheme")
            allow_token = inject_token and self._is_stream_origin(parsed_cur.hostname)
            final = _append_token_params(current, self.token) if allow_token else current
            parsed = urllib.parse.urlparse(final)
            key = (parsed.scheme.lower(), parsed.hostname, parsed.port)
            target_path = parsed.path or "/"
            if parsed.query:
                target_path += "?" + parsed.query

            resp = None
            conn = None
            for attempt in range(3):
                conn = self._acquire_conn(key) if attempt == 0 else self._make_conn(*key)
                try:
                    conn.request(method, target_path, headers=hdrs)
                    resp = conn.getresponse()
                    break
                except (
                    http.client.HTTPException,
                    socket.timeout,
                    ConnectionError,
                    OSError,
                ):
                    self._drop_conn(conn)
                    conn = None
                    if attempt == 2 or self._closing.is_set():
                        raise

            if resp.status in _REDIRECT_CODES:
                loc = resp.getheader("Location")
                resp.read()
                resp.close()
                self._release_conn(key, conn)
                if not loc:
                    raise http.client.HTTPException("Redirect without Location")
                next_url = urllib.parse.urljoin(final, loc)
                if allow_token:
                    self._record_stream_origin(next_url)
                current = next_url
                continue
            return resp, final, conn, key

        raise http.client.HTTPException("Too many redirects")

    def _log(self, msg):
        with self._log_lock:
            try:
                os.makedirs(store.CACHE_DIR, exist_ok=True)
                path = os.path.join(store.CACHE_DIR, "feeder.log")
                if os.path.exists(path) and os.path.getsize(path) >= MAX_LOG_BYTES:
                    os.replace(path, path + ".old")
                with open(path, "a", encoding="utf-8") as f:
                    f.write(msg + "\n")
            except Exception:
                pass

    def _local(self, absolute_url, inject_token=True, kind="s", ext=".ts"):
        return self._register_route(
            absolute_url, inject_token=inject_token, kind=kind, ext=ext
        )

    def _choose_default_quality(self, parsed_q):
        if self._preferred_quality > 0:
            under = [q for q in parsed_q if q <= self._preferred_quality]
            return under[-1] if under else parsed_q[0]
        return parsed_q[-1]

    def _process_master(self, text, base):
        lines = text.splitlines()
        heights = set()
        variants = []
        i = 0
        while i < len(lines):
            line = lines[i].strip()
            if line.startswith("#EXT-X-STREAM-INF:"):
                m = _RES_RE.search(line)
                bm = _BW_RE.search(line)
                w = int(m.group(1)) if m else 0
                raw_h = int(m.group(2)) if m else 0
                bw = int(bm.group(1)) if bm else 0
                q = normalize_quality_height(w, raw_h, bw)
                if q > 0:
                    heights.add(q)
                uri_line = lines[i + 1].strip() if i + 1 < len(lines) else ""
                if uri_line and not uri_line.startswith("#"):
                    variants.append((q, bw, lines[i], lines[i + 1]))
                    i += 2
                    continue
            i += 1

        if heights:
            parsed_q = sorted(heights)
            self.qualities = parsed_q
            if self.quality <= 0:
                self.quality = self._choose_default_quality(parsed_q)
            if not self._qualities_reported and callable(self.on_qualities):
                self._qualities_reported = True
                try:
                    self.on_qualities(list(parsed_q), self.quality)
                except TypeError:
                    try:
                        self.on_qualities(list(parsed_q))
                    except Exception:
                        pass
                except Exception:
                    pass

        # Emit only the selected rendition (highest bitrate for that tier) so mpv
        # immediately streams the chosen quality.
        if self.quality > 0 and variants:
            exact = [v for v in variants if v[0] == self.quality]
            if exact:
                best = max(exact, key=lambda v: v[1])
            else:
                best = min(variants, key=lambda v: (abs((v[0] or 0) - self.quality), -v[1]))
            header_lines = []
            j = 0
            while j < len(lines):
                st = lines[j].strip()
                if st.startswith("#EXT-X-STREAM-INF:"):
                    if j + 1 < len(lines) and not lines[j + 1].strip().startswith("#"):
                        j += 2
                        continue
                else:
                    header_lines.append(lines[j])
                j += 1
            header_lines.append(best[2])
            header_lines.append(best[3])
            text = "\n".join(header_lines)

        return self._rewrite(text, base, is_master=True)

    def _rewrite(self, text, base, is_master=False):
        out = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                out.append(line)
                continue
            if stripped.startswith("#"):
                if 'URI="' in line:
                    upper = stripped.upper()
                    if upper.startswith("#EXT-X-KEY") or upper.startswith("#EXT-X-SESSION-KEY"):
                        uri_kind, uri_ext = "k", ".key"
                    elif upper.startswith("#EXT-X-MAP"):
                        uri_kind, uri_ext = "m", ".mp4"
                    else:
                        uri_kind, uri_ext = "p", ".m3u8"

                    def replace_uri(match, uk=uri_kind, ue=uri_ext):
                        raw = match.group(1)
                        absolute = urllib.parse.urljoin(base, raw)
                        self._record_stream_origin(absolute)
                        return f'URI="{self._local(absolute, inject_token=True, kind=uk, ext=ue)}"'

                    line = _URI_RE.sub(replace_uri, line)
                out.append(line)
            else:
                absolute = urllib.parse.urljoin(base, stripped)
                self._record_stream_origin(absolute)
                if is_master:
                    out.append(self._local(absolute, inject_token=True, kind="p", ext=".m3u8"))
                else:
                    out.append(self._local(absolute, inject_token=True, kind="s", ext=".ts"))
        return "\n".join(out)
