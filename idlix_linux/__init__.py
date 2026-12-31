"""IDLIX for Linux package bootstrap."""

import os

__version__ = "0.7.27"

# Force X11 (via XWayland on Wayland desktops) before GTK/GDK is imported,
# because libmpv wid embedding requires an X11 window ID (get_xid).
if os.environ.get("DISPLAY"):
    os.environ.setdefault("GDK_BACKEND", "x11")
