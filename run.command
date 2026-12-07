#!/bin/bash
# Stamp Remover launcher for macOS / Linux.
# Double-click this file (macOS) or run ./run.command in a terminal.
# Needs only Python 3.9 or newer (macOS includes one): everything else is
# included in this folder, so there is nothing to install.

cd "$(dirname "$0")" || exit 1

stop() {
  echo
  echo "$1"
  read -r -p "Press Enter to close this window." _
  exit 1
}

[ -f app.py ] || stop "Run this from the extracted folder, not from inside the zip."

PY=""
for candidate in python3 python3.13 python3.12 python3.14 python3.15 python3.11 python3.10 python3.9; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -c 'import sys; assert sys.hexversion >= 0x03090000' 2>/dev/null; then
    PY="$candidate"
    break
  fi
done
[ -n "$PY" ] || stop "Python 3.9 or newer is required. Install it from https://www.python.org/downloads/ and run this again."

"$PY" app.py
stop "Stamp Remover has stopped."
