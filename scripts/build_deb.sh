#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PKG_NAME="idlix-linux"
VERSION="${1:-$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import idlix_linux; print(idlix_linux.__version__)' "$ROOT")}"
ARCH="all"
DIST_DIR="$ROOT/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
chmod 0755 "$STAGE"

mkdir -p \
  "$DIST_DIR" \
  "$STAGE/DEBIAN" \
  "$STAGE/usr/bin" \
  "$STAGE/usr/lib/idlix-linux/idlix_linux" \
  "$STAGE/usr/lib/idlix-linux/assets/fonts" \
  "$STAGE/usr/share/applications" \
  "$STAGE/usr/share/pixmaps"

# Copy Python package (excluding caches).
cp "$ROOT"/idlix_linux/*.py "$STAGE/usr/lib/idlix-linux/idlix_linux/"

# Copy bundled assets (OSC script, fonts, icon).
cp "$ROOT/assets/idlix_osc.lua" "$STAGE/usr/lib/idlix-linux/assets/"
cp "$ROOT/assets/idlix.png" "$STAGE/usr/lib/idlix-linux/assets/"
cp "$ROOT"/assets/fonts/*.ttf "$STAGE/usr/lib/idlix-linux/assets/fonts/"

# Generate multi-resolution hicolor icons from assets/idlix.png.
python3 - "$ROOT/assets/idlix.png" "$STAGE" <<'PY'
import os, sys
from PIL import Image

src = Image.open(sys.argv[1]).convert("RGBA")
stage = sys.argv[2]
for sz in (16, 24, 32, 48, 64, 128, 256):
    out_dir = os.path.join(stage, "usr", "share", "icons", "hicolor", f"{sz}x{sz}", "apps")
    os.makedirs(out_dir, exist_ok=True)
    resized = src.resize((sz, sz), Image.Resampling.LANCZOS)
    resized.save(os.path.join(out_dir, "idlix.png"), "PNG")
src.resize((128, 128), Image.Resampling.LANCZOS).save(
    os.path.join(stage, "usr", "share", "pixmaps", "idlix.png"), "PNG"
)
PY

# Install /usr/bin/idlix launcher.
cat > "$STAGE/usr/bin/idlix" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="/usr/lib/idlix-linux${PYTHONPATH:+:$PYTHONPATH}"
if [ -n "${DISPLAY:-}" ]; then
  export GDK_BACKEND="${GDK_BACKEND:-x11}"
fi
exec python3 -m idlix_linux.app "$@"
EOF
chmod 0755 "$STAGE/usr/bin/idlix"

# Install desktop entry with StartupWMClass matching GLib.set_prgname("idlix").
cat > "$STAGE/usr/share/applications/idlix.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=IDLIX
GenericName=Streaming Player
Comment=IDLIX desktop streaming client powered by libmpv
Exec=/usr/bin/idlix %U
Icon=idlix
Terminal=false
Categories=AudioVideo;Video;Player;TV;
Keywords=movies;series;streaming;video;idlix;
MimeType=x-scheme-handler/idlix;
StartupNotify=true
StartupWMClass=idlix
EOF
chmod 0644 "$STAGE/usr/share/applications/idlix.desktop"

# Compute Installed-Size in KiB.
INSTALLED_KB="$(du -sk "$STAGE/usr" | awk '{print $1}')"

cat > "$STAGE/DEBIAN/control" <<EOF
Package: $PKG_NAME
Version: $VERSION
Section: video
Priority: optional
Architecture: $ARCH
Maintainer: IDLIX Linux <noreply@localhost>
Installed-Size: $INSTALLED_KB
Depends: python3, python3-gi, gir1.2-gtk-3.0, gir1.2-webkit2-4.1, python3-pil, libmpv2, fontconfig, ca-certificates
Recommends: libva2, mesa-va-drivers | intel-media-va-driver, xdg-utils
Description: IDLIX streaming desktop client for Linux
 Native GTK3 + libmpv streaming client for IDLIX with Netflix-inspired
 interface, bundled Plus Jakarta Sans fonts, and custom mpv OSD controls.
EOF

cat > "$STAGE/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
exit 0
EOF
chmod 0755 "$STAGE/DEBIAN/postinst"

cat > "$STAGE/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
exit 0
EOF
chmod 0755 "$STAGE/DEBIAN/postrm"

# Pre-compile Python bytecode for faster cold start.
python3 -m compileall -q "$STAGE/usr/lib/idlix-linux"

# Normalize permissions for clean Debian packaging.
find "$STAGE" -type d -exec chmod 0755 {} +
find "$STAGE/usr/lib" "$STAGE/usr/share" -type f -exec chmod 0644 {} +
chmod 0755 "$STAGE/usr/bin/idlix" "$STAGE/DEBIAN/postinst" "$STAGE/DEBIAN/postrm"
chmod 0644 "$STAGE/DEBIAN/control"

OUT_DEB="$DIST_DIR/${PKG_NAME}_${VERSION}_${ARCH}.deb"
dpkg-deb --root-owner-group --build "$STAGE" "$OUT_DEB"
echo "Built: $OUT_DEB ($(du -h "$OUT_DEB" | awk '{print $1}'))"
