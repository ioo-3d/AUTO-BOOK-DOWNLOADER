#!/bin/sh
# run.sh — start the server and open the browser (macOS / Linux)
cd "$(dirname "$0")" || exit 1
PY=python3
command -v python3 >/dev/null 2>&1 || PY=python
"$PY" plan_server.py &
SRV=$!
sleep 2
if command -v open >/dev/null 2>&1; then
  open "http://127.0.0.1:8007/"
elif command -v xdg-open >/dev/null 2>&1; then
  xdg-open "http://127.0.0.1:8007/"
fi
echo "BookDL server on http://127.0.0.1:8007/  (Ctrl-C to stop)"
wait $SRV