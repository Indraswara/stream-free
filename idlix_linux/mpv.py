"""Thin ctypes wrapper around libmpv.so.2."""

import ctypes
import ctypes.util
import locale
import threading

MPV_FORMAT_NONE = 0
MPV_FORMAT_STRING = 1
MPV_FORMAT_FLAG = 3
MPV_FORMAT_INT64 = 4
MPV_FORMAT_DOUBLE = 5

MPV_EVENT_NONE = 0
MPV_EVENT_SHUTDOWN = 1
MPV_EVENT_END_FILE = 7
MPV_EVENT_FILE_LOADED = 8
MPV_EVENT_CLIENT_MESSAGE = 16
MPV_EVENT_PLAYBACK_RESTART = 21

MPV_END_FILE_REASON_EOF = 0
MPV_END_FILE_REASON_STOP = 2
MPV_END_FILE_REASON_QUIT = 3
MPV_END_FILE_REASON_ERROR = 4


class MpvError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class _MpvEvent(ctypes.Structure):
    _fields_ = [
        ("event_id", ctypes.c_int),
        ("error", ctypes.c_int),
        ("reply_userdata", ctypes.c_uint64),
        ("data", ctypes.c_void_p),
    ]


class _MpvEventClientMessage(ctypes.Structure):
    _fields_ = [
        ("num_args", ctypes.c_int),
        ("args", ctypes.POINTER(ctypes.c_char_p)),
    ]


class _MpvEventEndFile(ctypes.Structure):
    _fields_ = [
        ("reason", ctypes.c_int),
        ("error", ctypes.c_int),
        ("playlist_entry_id", ctypes.c_int64),
        ("playlist_insert_id", ctypes.c_int64),
        ("playlist_insert_num_entries", ctypes.c_int),
    ]


def _force_c_numeric_locale():
    """libmpv refuses to start when LC_NUMERIC is not C."""
    try:
        libc_name = ctypes.util.find_library("c") or "libc.so.6"
        libc = ctypes.CDLL(libc_name)
        libc.setlocale.argtypes = [ctypes.c_int, ctypes.c_char_p]
        libc.setlocale.restype = ctypes.c_char_p
        libc.setlocale(locale.LC_NUMERIC, b"C")
    except Exception:
        pass


def _load_libmpv():
    for candidate in (
        "libmpv.so.2",
        "libmpv.so",
        "libmpv.so.1",
        ctypes.util.find_library("mpv"),
    ):
        if not candidate:
            continue
        try:
            return ctypes.CDLL(candidate)
        except OSError:
            continue
    raise OSError("Could not load libmpv (tried libmpv.so.2, libmpv.so, libmpv.so.1)")


class Mpv:
    def __init__(self):
        _force_c_numeric_locale()
        lib = _load_libmpv()
        self.lib = lib

        lib.mpv_create.argtypes = []
        lib.mpv_create.restype = ctypes.c_void_p
        lib.mpv_set_option_string.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        lib.mpv_set_option_string.restype = ctypes.c_int
        lib.mpv_initialize.argtypes = [ctypes.c_void_p]
        lib.mpv_initialize.restype = ctypes.c_int
        lib.mpv_command.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p)]
        lib.mpv_command.restype = ctypes.c_int
        lib.mpv_command_async.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint64,
            ctypes.POINTER(ctypes.c_char_p),
        ]
        lib.mpv_command_async.restype = ctypes.c_int
        lib.mpv_get_property.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        lib.mpv_get_property.restype = ctypes.c_int
        lib.mpv_get_property_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        lib.mpv_get_property_string.restype = ctypes.c_void_p
        lib.mpv_set_property.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        lib.mpv_set_property.restype = ctypes.c_int
        lib.mpv_set_property_string.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        lib.mpv_set_property_string.restype = ctypes.c_int
        lib.mpv_wait_event.argtypes = [ctypes.c_void_p, ctypes.c_double]
        lib.mpv_wait_event.restype = ctypes.POINTER(_MpvEvent)
        lib.mpv_free.argtypes = [ctypes.c_void_p]
        lib.mpv_free.restype = None
        lib.mpv_terminate_destroy.argtypes = [ctypes.c_void_p]
        lib.mpv_terminate_destroy.restype = None
        lib.mpv_error_string.argtypes = [ctypes.c_int]
        lib.mpv_error_string.restype = ctypes.c_char_p

        self._lock = threading.RLock()
        self.handle = lib.mpv_create()
        if not self.handle:
            raise MpvError(-1, "mpv_create returned NULL")

    def error_string(self, code):
        raw = self.lib.mpv_error_string(code)
        return raw.decode("utf-8", "replace") if raw else f"error {code}"

    def set_option(self, name, value):
        if not self.handle:
            return -1
        return self.lib.mpv_set_option_string(
            self.handle, name.encode("utf-8"), str(value).encode("utf-8")
        )

    def initialize(self):
        if not self.handle:
            raise MpvError(-1, "mpv handle is closed")
        rc = self.lib.mpv_initialize(self.handle)
        if rc < 0:
            raise MpvError(rc, f"mpv_initialize failed: {self.error_string(rc)}")
        return rc

    def command(self, *args):
        if not self.handle:
            return -1
        encoded = [str(a).encode("utf-8") for a in args]
        arr = (ctypes.c_char_p * (len(encoded) + 1))(*encoded, None)
        return self.lib.mpv_command(self.handle, arr)

    def command_async(self, *args):
        with self._lock:
            if not self.handle:
                return -1
            encoded = [str(a).encode("utf-8") for a in args]
            arr = (ctypes.c_char_p * (len(encoded) + 1))(*encoded, None)
            return self.lib.mpv_command_async(self.handle, 0, arr)

    def get_double(self, name, default=0.0):
        if not self.handle:
            return default
        buf = ctypes.c_double(0.0)
        rc = self.lib.mpv_get_property(
            self.handle, name.encode("utf-8"), MPV_FORMAT_DOUBLE, ctypes.byref(buf)
        )
        return buf.value if rc == 0 else default

    def set_double(self, name, value):
        if not self.handle:
            return -1
        buf = ctypes.c_double(float(value))
        return self.lib.mpv_set_property(
            self.handle, name.encode("utf-8"), MPV_FORMAT_DOUBLE, ctypes.byref(buf)
        )

    def get_int64(self, name, default=0):
        if not self.handle:
            return default
        buf = ctypes.c_int64(0)
        rc = self.lib.mpv_get_property(
            self.handle, name.encode("utf-8"), MPV_FORMAT_INT64, ctypes.byref(buf)
        )
        return buf.value if rc == 0 else default

    def set_int64(self, name, value):
        if not self.handle:
            return -1
        buf = ctypes.c_int64(int(value))
        return self.lib.mpv_set_property(
            self.handle, name.encode("utf-8"), MPV_FORMAT_INT64, ctypes.byref(buf)
        )

    def get_flag(self, name, default=False):
        if not self.handle:
            return default
        buf = ctypes.c_int(0)
        rc = self.lib.mpv_get_property(
            self.handle, name.encode("utf-8"), MPV_FORMAT_FLAG, ctypes.byref(buf)
        )
        return bool(buf.value) if rc == 0 else default

    def set_flag(self, name, value):
        if not self.handle:
            return -1
        buf = ctypes.c_int(1 if value else 0)
        return self.lib.mpv_set_property(
            self.handle, name.encode("utf-8"), MPV_FORMAT_FLAG, ctypes.byref(buf)
        )

    def get_string(self, name, default=""):
        if not self.handle:
            return default
        ptr = self.lib.mpv_get_property_string(self.handle, name.encode("utf-8"))
        if not ptr:
            return default
        try:
            return ctypes.string_at(ptr).decode("utf-8", "replace")
        finally:
            self.lib.mpv_free(ptr)

    def set_string(self, name, value):
        if not self.handle:
            return -1
        return self.lib.mpv_set_property_string(
            self.handle, name.encode("utf-8"), str(value).encode("utf-8")
        )

    def poll_events(self, max_events=32):
        """Drain pending mpv events non-blockingly.

        Returns a list of (event_id, payload) tuples.
        """
        events = []
        if not self.handle:
            return events
        for _ in range(max_events):
            ev_ptr = self.lib.mpv_wait_event(self.handle, 0.0)
            if not ev_ptr:
                break
            ev = ev_ptr.contents
            eid = ev.event_id
            if eid == MPV_EVENT_NONE:
                break
            payload = None
            if eid == MPV_EVENT_CLIENT_MESSAGE and ev.data:
                msg = ctypes.cast(ev.data, ctypes.POINTER(_MpvEventClientMessage)).contents
                args = []
                for i in range(msg.num_args):
                    raw = msg.args[i]
                    args.append(raw.decode("utf-8", "replace") if raw else "")
                payload = args
            elif eid == MPV_EVENT_END_FILE and ev.data:
                ef = ctypes.cast(ev.data, ctypes.POINTER(_MpvEventEndFile)).contents
                payload = {
                    "reason": ef.reason,
                    "error": ef.error,
                    "error_string": self.error_string(ef.error) if ef.error < 0 else "",
                }
            events.append((eid, payload))
            if eid == MPV_EVENT_SHUTDOWN:
                break
        return events

    def terminate(self):
        with self._lock:
            handle = self.handle
            self.handle = None
        if handle:
            self.lib.mpv_terminate_destroy(handle)
