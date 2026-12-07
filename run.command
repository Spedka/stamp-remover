#!/bin/bash
# Stamp Remover launcher for macOS / Linux.
# Double-click this file (macOS) or run ./run.command in a terminal.
# First run sets up a private Python environment in .venv (needs internet);
# later runs start straight away.

cd "$(dirname "$0")" || exit 1

stop() {
  echo
  echo "$1"
  read -r -p "Press Enter to close this window." _
  exit 1
}

[ -f app.py ] || stop "Run this from the extracted folder, not from inside the zip."

# Reuse an existing setup if it still works.
if [ -d .venv ] && ! .venv/bin/python -c 'import sys' >/dev/null 2>&1; then
  echo "The previous setup no longer works (Python was probably reinstalled). Rebuilding it..."
  rm -rf ./.venv
fi

if [ ! -x .venv/bin/python ]; then
  # Any Python 3.9 or newer works. Prefer 3.12 / 3.13, the tested versions.
  PY=""
  for candidate in python3.12 python3.13 python3.14 python3.15 python3.11 python3.10 python3 python3.9; do
    if command -v "$candidate" >/dev/null 2>&1 &&
       "$candidate" -c 'import sys; assert sys.hexversion >= 0x03090000' 2>/dev/null; then
      PY="$candidate"
      break
    fi
  done
  [ -n "$PY" ] || stop "Python 3.9 or newer is required. Install it from https://www.python.org/downloads/ and run this again."
  echo "First run: setting up (this takes a minute or two)..."
  "$PY" -m venv .venv || stop "Could not create the Python environment."
fi

# Install the app's components on first run and whenever requirements.txt changes.
if ! cmp -s requirements.txt .venv/requirements-installed.txt; then
  echo "Installing the components the app needs..."
  .venv/bin/python -m pip install --upgrade pip >/dev/null 2>&1
  .venv/bin/python -m pip install --only-binary=:all: -r requirements.txt ||
    stop "Setup failed - see the messages above. Installing Python 3.12 from https://www.python.org/downloads/ usually fixes this."
  cp requirements.txt .venv/requirements-installed.txt
fi

.venv/bin/python app.py
stop "Stamp Remover has stopped."
