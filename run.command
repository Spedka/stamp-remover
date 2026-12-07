#!/bin/bash
# Stamp Remover launcher for macOS / Linux.
# Double-click this file (macOS) or run ./run.command in a terminal.
# First run sets up a private Python environment in .venv (needs internet);
# later runs start straight away.

cd "$(dirname "$0")" || exit 1

fail() {
  echo
  echo "$1"
  read -r -p "Press Enter to close this window." _
  exit 1
}

# The pinned libraries have prebuilt packages for Python 3.9 - 3.13.
PY=""
for candidate in python3.12 python3.13 python3.11 python3.10 python3 python3.9; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -c 'import sys; sys.exit(not ((3, 9) <= sys.version_info[:2] <= (3, 13)))' 2>/dev/null; then
    PY="$candidate"
    break
  fi
done
[ -n "$PY" ] || fail "Python 3.9 to 3.13 is required. Install Python 3.12 from https://www.python.org/downloads/ and run this again."

if [ ! -x .venv/bin/python ]; then
  echo "First run: setting up (this takes a minute)..."
  "$PY" -m venv .venv || fail "Could not create the Python environment."
fi

# Install requirements on first run, and again whenever requirements.txt changes.
if ! cmp -s requirements.txt .venv/requirements-installed.txt; then
  .venv/bin/python -m pip install --upgrade pip || fail "Setup failed - see the messages above."
  .venv/bin/python -m pip install -r requirements.txt || fail "Setup failed - see the messages above."
  cp requirements.txt .venv/requirements-installed.txt
fi

exec .venv/bin/python app.py
