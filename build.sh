#!/bin/zsh
# Builds dist/Deye Monitor.app (menu bar only, credentials from .env bundled inside)
set -e
cd "$(dirname "$0")"

[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q rumps requests pycryptodome pyinstaller pillow
[ -f icon.icns ] || .venv/bin/python make_icon.py

rm -rf build dist
.venv/bin/pyinstaller --noconfirm --windowed \
  --name "Deye Monitor" \
  --osx-bundle-identifier com.local.deyemonitor \
  --add-data ".env:." \
  --icon icon.icns \
  app.py

# Hide Dock icon: menu bar app only
/usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" "dist/Deye Monitor.app/Contents/Info.plist"
# macOS asks for Local Network access only if the app explains why; without it LAN requests fail with "No route to host"
/usr/libexec/PlistBuddy -c "Add :NSLocalNetworkUsageDescription string 'Читає дані з логера інвертора Deye у локальній мережі.'" "dist/Deye Monitor.app/Contents/Info.plist"
codesign --force --deep --sign - "dist/Deye Monitor.app"

echo "Done: dist/Deye Monitor.app"
