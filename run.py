#!/usr/bin/env python3
import locale
import os
import sys

# Must be set before PyGObject/GTK initializes GDK, so X11 XID embedding works on Wayland (XWayland).
if os.environ.get("DISPLAY"):
    os.environ.setdefault("GDK_BACKEND", "x11")
locale.setlocale(locale.LC_ALL, "C")

from idlix_linux.app import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
