#!/bin/bash
# Build BookDL.app — native macOS shell (WKWebView) for AUTO-BOOK-DOWNLOADER.
# The app owns the plan_server.py lifecycle: starts it if :8007 is free,
# kills it on quit; attaches to an existing server if one is already running.
set -e
cd "$(dirname "$0")"
APP=BookDL.app
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>BookDL</string>
  <key>CFBundleDisplayName</key><string>BookDL</string>
  <key>CFBundleIdentifier</key><string>io.ioo3d.bookdl</string>
  <key>CFBundleExecutable</key><string>BookDL</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
</dict>
</plist>
PLIST
swiftc -O -o "$APP/Contents/MacOS/BookDL" BookDL.swift
echo "built: $(pwd)/$APP"