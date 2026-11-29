#!/usr/bin/env bash
# Builds Multi-Torrent-Search-x86_64.AppImage and copies it to ~/AppImages
set -e
cd "$(dirname "$0")"
OUT="Multi-Torrent-Search-x86_64.AppImage"
SHARE=AppDir/usr/share/multi-torrent-search

rm -rf AppDir
mkdir -p "$SHARE"
cp torrent_search.py cf_helper.py engine.mjs icon.svg "$SHARE/"
cp icon.svg AppDir/multi-torrent-search.svg

cat > AppDir/AppRun <<'RUN'
#!/bin/bash
HERE="$(dirname "$(readlink -f "$0")")"
exec /usr/bin/python3 "$HERE/usr/share/multi-torrent-search/torrent_search.py" "$@"
RUN
chmod +x AppDir/AppRun "$SHARE"/*.py

cat > AppDir/multi-torrent-search.desktop <<'DESK'
[Desktop Entry]
Type=Application
Name=Multi Torrent Search
Comment=Search many torrent sites at once
Exec=AppRun
Icon=multi-torrent-search
Categories=Network;FileTransfer;
Terminal=false
DESK

if [ ! -x appimagetool ]; then
  echo "Downloading appimagetool…"
  curl -L -o appimagetool https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage
  chmod +x appimagetool
fi

ARCH=x86_64 ./appimagetool AppDir "$OUT" || ARCH=x86_64 ./appimagetool --appimage-extract-and-run AppDir "$OUT"

mkdir -p "$HOME/AppImages"
cp "$OUT" "$HOME/AppImages/"
echo
echo "Done! -> $HOME/AppImages/$OUT"
echo
if /usr/bin/python3 cf_helper.py --check; then
  echo "Site-check popup window: ready."
else
  echo "NOTE: WebKitGTK isn't installed, so Cloudflare check windows can't pop up."
  echo "Everything else works. To add it:  rpm-ostree install webkitgtk6.0   then reboot."
fi
