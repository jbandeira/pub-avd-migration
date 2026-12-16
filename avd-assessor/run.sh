#!/usr/bin/env bash
# Starts the AVD Migration Assessor on http://127.0.0.1:${PORT:-5001}
set -euo pipefail
cd "$(dirname "$0")"
VENV="${VENV:-$HOME/.local/share/avd-assessor-venv}"
if [ ! -x "$VENV/bin/python" ]; then
  python3 -m venv "$VENV"
fi
"$VENV/bin/pip" install -q -r requirements.txt
exec "$VENV/bin/python" app.py
