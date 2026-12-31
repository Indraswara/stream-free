"""Zero-dependency MPRIS2 D-Bus service using PyGObject Gio.DBusConnection."""

try:
    from gi.repository import Gio, GLib
    _HAS_GIO = True
except Exception:
    Gio = None
    GLib = None
    _HAS_GIO = False

BUS_NAME = "org.mpris.MediaPlayer2.idlix"
OBJ_PATH = "/org/mpris/MediaPlayer2"
ROOT_IFACE = "org.mpris.MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

_INTROSPECTION_XML = """
<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <method name="Seek">
      <arg name="Offset" type="x" direction="in"/>
    </method>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Rate" type="d" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""


class MprisService:
    """Publishes playback state and handles media key / desktop controls."""

    def __init__(
        self,
        on_play_pause=None,
        on_play=None,
        on_pause=None,
        on_stop=None,
        on_next=None,
        on_prev=None,
        on_seek=None,
        on_raise=None,
    ):
        self._on_play_pause = on_play_pause
        self._on_play = on_play
        self._on_pause = on_pause
        self._on_stop = on_stop
        self._on_next = on_next
        self._on_prev = on_prev
        self._on_seek = on_seek
        self._on_raise = on_raise

        self._conn = None
        self._owner_id = 0
        self._reg_ids = []
        self._started = False

        self._title = ""
        self._duration_s = 0.0
        self._position_s = 0.0
        self._playing = False
        self._active = False
        self._can_next = False
        self._can_prev = False

    def start(self):
        if self._started or not _HAS_GIO:
            return
        try:
            self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            node = Gio.DBusNodeInfo.new_for_xml(_INTROSPECTION_XML)
            for iface_name in (ROOT_IFACE, PLAYER_IFACE):
                iface_info = node.lookup_interface(iface_name)
                reg_id = self._conn.register_object(
                    OBJ_PATH,
                    iface_info,
                    self._on_method_call,
                    self._on_get_property,
                    self._on_set_property,
                )
                self._reg_ids.append(reg_id)
            self._owner_id = Gio.bus_own_name_on_connection(
                self._conn,
                BUS_NAME,
                Gio.BusNameOwnerFlags.NONE,
                None,
                None,
            )
            self._started = True
        except Exception:
            self.stop()

    def update(
        self,
        title="",
        duration_s=0.0,
        playing=False,
        can_next=False,
        can_prev=False,
        position_s=None,
    ):
        self._title = str(title or "")
        self._duration_s = max(0.0, float(duration_s or 0.0))
        self._playing = bool(playing)
        self._active = bool(self._title or self._playing or self._duration_s > 0)
        self._can_next = bool(can_next)
        self._can_prev = bool(can_prev)
        if position_s is not None:
            self._position_s = max(0.0, float(position_s))
        self._emit_properties_changed()

    def stop(self):
        self._playing = False
        self._active = False
        self._title = ""
        self._duration_s = 0.0
        self._position_s = 0.0
        self._can_next = False
        self._can_prev = False
        if self._conn is not None:
            for reg_id in self._reg_ids:
                try:
                    self._conn.unregister_object(reg_id)
                except Exception:
                    pass
        self._reg_ids = []
        if self._owner_id and _HAS_GIO:
            try:
                Gio.bus_unown_name(self._owner_id)
            except Exception:
                pass
        self._owner_id = 0
        self._conn = None
        self._started = False

    def _status_str(self):
        if not self._active:
            return "Stopped"
        return "Playing" if self._playing else "Paused"

    def _metadata_variant(self):
        meta = {
            "mpris:trackid": GLib.Variant("o", "/org/mpris/MediaPlayer2/Track/current"),
            "xesam:title": GLib.Variant("s", self._title),
        }
        if self._duration_s > 0:
            meta["mpris:length"] = GLib.Variant("x", int(self._duration_s * 1_000_000))
        return GLib.Variant("a{sv}", meta)

    def _dispatch(self, fn, *args):
        if callable(fn):
            GLib.idle_add(lambda: (fn(*args), False)[1])

    def _on_method_call(
        self, _conn, _sender, _path, iface_name, method_name, params, invocation
    ):
        try:
            if iface_name == ROOT_IFACE:
                if method_name == "Raise":
                    self._dispatch(self._on_raise)
                elif method_name == "Quit":
                    self._dispatch(self._on_stop)
            elif iface_name == PLAYER_IFACE:
                if method_name == "PlayPause":
                    self._dispatch(self._on_play_pause)
                elif method_name == "Play":
                    self._dispatch(self._on_play)
                elif method_name == "Pause":
                    self._dispatch(self._on_pause)
                elif method_name == "Stop":
                    self._dispatch(self._on_stop)
                elif method_name == "Next":
                    self._dispatch(self._on_next)
                elif method_name == "Previous":
                    self._dispatch(self._on_prev)
                elif method_name == "Seek":
                    offset_us = params.unpack()[0]
                    self._dispatch(self._on_seek, float(offset_us) / 1_000_000.0)
            invocation.return_value(None)
        except Exception:
            try:
                invocation.return_value(None)
            except Exception:
                pass

    def _on_get_property(self, _conn, _sender, _path, iface_name, prop_name):
        if not _HAS_GIO:
            return None
        if iface_name == ROOT_IFACE:
            props = {
                "CanQuit": GLib.Variant("b", True),
                "CanRaise": GLib.Variant("b", True),
                "HasTrackList": GLib.Variant("b", False),
                "Identity": GLib.Variant("s", "IDLIX"),
                "DesktopEntry": GLib.Variant("s", "idlix"),
                "SupportedUriSchemes": GLib.Variant("as", []),
                "SupportedMimeTypes": GLib.Variant("as", []),
            }
            return props.get(prop_name)
        if iface_name == PLAYER_IFACE:
            props = {
                "PlaybackStatus": GLib.Variant("s", self._status_str()),
                "Metadata": self._metadata_variant(),
                "Rate": GLib.Variant("d", 1.0),
                "MinimumRate": GLib.Variant("d", 1.0),
                "MaximumRate": GLib.Variant("d", 1.0),
                "Volume": GLib.Variant("d", 1.0),
                "Position": GLib.Variant("x", int(self._position_s * 1_000_000)),
                "CanGoNext": GLib.Variant("b", self._can_next),
                "CanGoPrevious": GLib.Variant("b", self._can_prev),
                "CanPlay": GLib.Variant("b", self._active),
                "CanPause": GLib.Variant("b", self._active),
                "CanSeek": GLib.Variant("b", self._active and self._duration_s > 0),
                "CanControl": GLib.Variant("b", True),
            }
            return props.get(prop_name)
        return None

    def _on_set_property(self, _conn, _sender, _path, _iface, _prop, _val):
        return False

    def _emit_properties_changed(self):
        if not (self._conn and self._started and _HAS_GIO):
            return
        try:
            changed = {
                "PlaybackStatus": GLib.Variant("s", self._status_str()),
                "Metadata": self._metadata_variant(),
                "CanGoNext": GLib.Variant("b", self._can_next),
                "CanGoPrevious": GLib.Variant("b", self._can_prev),
                "CanPlay": GLib.Variant("b", self._active),
                "CanPause": GLib.Variant("b", self._active),
                "CanSeek": GLib.Variant("b", self._active and self._duration_s > 0),
            }
            self._conn.emit_signal(
                None,
                OBJ_PATH,
                PROPS_IFACE,
                "PropertiesChanged",
                GLib.Variant("(sa{sv}as)", (PLAYER_IFACE, changed, [])),
            )
        except Exception:
            pass
