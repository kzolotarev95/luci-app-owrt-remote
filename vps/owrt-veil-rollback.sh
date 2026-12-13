#!/bin/sh
# =============================================================================
# OWRT Veil Gateway — rollback конфигурации из резервной копии.
#
# Порядок:
#   1) остановить сервис (если systemd доступен);
#   2) восстановить файлы из архива (текущие сохраняются как *.before-rollback-*);
#   3) поднять сервис заново.
#
# Использование:
#   owrt-veil-rollback.sh BACKUP.tar.gz
# =============================================================================

set -eu

if [ "$#" -lt 1 ]; then
	echo "Usage: $0 BACKUP.tar.gz" >&2
	exit 2
fi

ARCHIVE="$1"
APP="/opt/owrt-veil/owrt-veil-gateway.py"
PYTHON="${OWRT_VEIL_PYTHON:-}"
SERVICE="${OWRT_VEIL_SERVICE:-owrt-veil-gateway}"

if [ -z "$PYTHON" ]; then
	if [ -x "/opt/owrt-veil/venv/bin/python" ]; then
		PYTHON="/opt/owrt-veil/venv/bin/python"
	else
		PYTHON="python3"
	fi
fi

stop_service() {
	if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
		echo "Stopping $SERVICE ..." >&2
		systemctl stop "$SERVICE"
	fi
}

start_service() {
	if command -v systemctl >/dev/null 2>&1; then
		echo "Starting $SERVICE ..." >&2
		systemctl start "$SERVICE"
	fi
}

stop_service
if ! "$PYTHON" "$APP" rollback --file "$ARCHIVE"; then
	echo "rollback failed; сервис остаётся остановленным." >&2
	exit 1
fi
start_service
echo "Rollback завершён." >&2
