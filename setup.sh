#!/bin/sh
# setup.sh — check the environment on a fresh machine (macOS / Linux)
cd "$(dirname "$0")" || exit 1
echo "=== BOOK-DL setup ==="
echo

command -v python3 >/dev/null 2>&1 && echo "[ok] python3" || echo "[!!] python3 missing (macOS: xcode-select --install / Linux: apt install python3)"

if command -v zlib >/dev/null 2>&1 || [ -x "$HOME/.local/bin/zlib" ]; then
  echo "[ok] zlib CLI"
else
  echo "[!!] zlib missing — GitHub release tarball -> ~/.local/bin"
  echo "    https://github.com/heartleo/zlib/releases"
fi

if command -v rclone >/dev/null 2>&1 || [ -x "$HOME/.local/bin/rclone" ]; then
  echo "[ok] rclone"
else
  echo "[!!] rclone missing — https://rclone.org/install/"
fi

echo
echo "=== next steps ==="
echo "  1. zlib login --domain https://z-lib.gd   (your Z-Library account)"
echo "  2. rclone config  (only if Drive sync is wanted)"
echo "  3. ./run.sh       (starts the server + opens the page)"
echo "  4. open http://localhost:8007/settings to set paths + accounts"
echo