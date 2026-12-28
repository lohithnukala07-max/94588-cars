#!/bin/bash
# Double-click this file to start 94588 Cars on your Mac.
# It runs a local server at http://127.0.0.1:9458 and opens your browser.
cd "$(dirname "$0")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 was not found. Install it from https://www.python.org/downloads/ and run this file again."
  read -r -p "Press Return to close..."
  exit 1
fi

PORT="${PORT:-9458}"
echo "Starting 94588 Cars on port ${PORT}..."
exec python3 server.py --port "${PORT}" --open
