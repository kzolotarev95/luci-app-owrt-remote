#!/bin/sh
# =============================================================================
# OWRT Veil Gateway — backup конфигурации и состояния.
#
# Создаёт .tar.gz с консистентной копией SQLite-реестра (veil.db), публичным
# ключом hub.pub, приватным ключом hub.key (СЕКРЕТ) и, при наличии,
# /etc/owrt-veil/gateway.env. Архив получает права 0600.
#
# Использование:
#   owrt-veil-backup.sh [OUTPUT.tar.gz]
#
# По умолчанию файл кладётся в каталог состояния шлюза.
# =============================================================================

set -eu

APP="/opt/owrt-veil/owrt-veil-gateway.py"
PYTHON="${OWRT_VEIL_PYTHON:-}"
OUT="${1:-}"

if [ -z "$PYTHON" ]; then
	if [ -x "/opt/owrt-veil/venv/bin/python" ]; then
		PYTHON="/opt/owrt-veil/venv/bin/python"
	else
		PYTHON="python3"
	fi
fi

if [ -n "$OUT" ]; then
	exec "$PYTHON" "$APP" backup --out "$OUT"
else
	exec "$PYTHON" "$APP" backup
fi
