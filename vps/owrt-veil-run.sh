#!/bin/sh
set -eu

APP="/opt/owrt-veil/owrt-veil-gateway.py"
VENV_PY="/opt/owrt-veil/venv/bin/python"

if [ -x "$VENV_PY" ]; then
	exec "$VENV_PY" "$APP" "$@"
fi

exec "$APP" "$@"
