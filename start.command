#!/bin/bash
# CyberLiquidity launcher for macOS: double-click this file in Finder (or run ./start.command).
# The first start creates .venv and installs the pinned dependencies (needs internet once).
# Later starts open the app straight away at http://localhost:8501, and reinstall the
# dependencies only when requirements.txt or pyproject.toml have changed (for example after
# `git pull`): a fingerprint of the two files is kept in .venv/.cyberliquidity-deps.
cd "$(dirname "$0")" || exit 1
set -e

if [ ! -x .venv/bin/python ]; then
  PY=""
  for candidate in python3.13 python3.12 python3.11 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
      PY="$candidate"; break
    fi
  done
  if [ -z "$PY" ]; then
    echo "CyberLiquidity needs Python 3.11 or newer (tested with 3.13)."
    read -n 1 -s -r -p "Press any key to close this window."
    exit 1
  fi
  echo "First start: creating .venv with $PY ..."
  "$PY" -m venv .venv
fi

STAMP=.venv/.cyberliquidity-deps
WANT=$(.venv/bin/python -c 'import hashlib, sys
print(hashlib.sha256(b"".join(open(name, "rb").read() for name in sys.argv[1:])).hexdigest())' requirements.txt pyproject.toml)
HAVE=$(cat "$STAMP" 2>/dev/null || true)

if [ "$WANT" != "$HAVE" ] || [ ! -x .venv/bin/streamlit ]; then
  echo "Installing the pinned dependencies (first start, or they changed since the last start) ..."
  if .venv/bin/python -m pip install --quiet --upgrade pip \
     && .venv/bin/python -m pip install --quiet -r requirements.txt \
     && .venv/bin/python -m pip install --quiet -e .; then
    echo "$WANT" > "$STAMP"
  elif [ -x .venv/bin/streamlit ]; then
    echo ""
    echo "  Could not update the dependencies (no internet connection?)."
    echo "  Starting with the versions already installed; the update is tried again next time."
    echo ""
  else
    echo "Installing the dependencies failed. Connect to the internet and start again."
    read -n 1 -s -r -p "Press any key to close this window."
    exit 1
  fi
fi

echo ""
echo "  CyberLiquidity is starting at  http://localhost:8501"
echo "  Your browser opens automatically. Keep this window open while you use the app;"
echo "  press Ctrl+C here (or close the window) to stop it."
echo ""
exec .venv/bin/streamlit run app/streamlit_app.py
