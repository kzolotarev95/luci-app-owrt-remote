#!/bin/sh
# =============================================================================
# OWRT Hub — совместимый вход для старых команд установки.
#
# Вся установка живёт в vps/install.sh (единый установщик). Этот файл оставлен
# ради уже опубликованных команд, README, подсказок в панели Hub и внешних
# инструкций: он только переводит прежний контракт аргументов в переменные
# install.sh и запускает его. Второй реализации установки здесь нет и быть не
# должно.
#
#   Прежний вызов:
#     curl -fsSL ".../vps/install-vps.sh" | sudo sh -s -- 1.2.3.4
#
#   Прежние переменные:
#     VPS_HOST          -> OWRT_REMOTE_DOMAIN
#     AUTO_HTTPS=0      -> HTTPS не включается (установщик оставляет HTTP)
#     HUB_LOGIN,
#     HUB_PASSWORD,
#     RESET_LOGIN       -> передаются как есть
#     OWRT_REMOTE_*     -> передаются как есть (TLS_MODE, XRAY_MODE, порты)
#
#   Подкоманды прежнего файла не менялись: install (по умолчанию), configure,
#   preflight. Дополнительно пробрасывается `veil` (установка/обновление
#   Veil Gateway на существующем VPS) и `migrate` (догоняющая миграция
#   селектора версий на существующем VPS) — всё уходит в install.sh без изменений.
# =============================================================================

set -u

RAW_BASE="${RAW_URL:-https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main}"
SUBCOMMAND="install"

info() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

case "${1:-}" in
	''|install|configure|preflight|veil|migrate) ;;
	-*) die "неизвестный аргумент: $1. Использование: $0 [install|configure|preflight|veil|migrate] [IP_ИЛИ_ДОМЕН]" ;;
	*)
		# Прежний контракт: первый позиционный аргумент — адрес панели.
		if [ -z "${VPS_HOST:-}" ]; then VPS_HOST="$1"; fi
		;;
esac

case "${2:-}" in
	''|install|configure|preflight|veil|migrate) ;;
	*) die "неизвестный аргумент: $2" ;;
esac

if [ "${1:-}" = "install" ] || [ "${1:-}" = "configure" ] || [ "${1:-}" = "preflight" ] || [ "${1:-}" = "veil" ] || [ "${1:-}" = "migrate" ]; then
	SUBCOMMAND="$1"
	if [ -n "${2:-}" ] && [ -z "${VPS_HOST:-}" ]; then VPS_HOST="$2"; fi
fi

if [ -z "${OWRT_REMOTE_DOMAIN:-}" ] && [ -n "${VPS_HOST:-}" ]; then
	OWRT_REMOTE_DOMAIN="$VPS_HOST"
	export OWRT_REMOTE_DOMAIN
fi

if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
	die "нужен curl или wget, чтобы получить vps/install.sh"
fi

tmp="$(mktemp /tmp/owrt-remote-install.XXXXXX.sh)" || die "не удалось создать временный файл"
cleanup() { rm -f "$tmp"; }
trap cleanup EXIT INT TERM

info "OWRT Hub: загружаю единый установщик vps/install.sh..."
if command -v curl >/dev/null 2>&1; then
	curl -fsSL -o "$tmp" "$RAW_BASE/vps/install.sh?v=$(date +%s)" || die "не удалось загрузить vps/install.sh"
else
	wget -q -O "$tmp" "$RAW_BASE/vps/install.sh?v=$(date +%s)" || die "не удалось загрузить vps/install.sh"
fi
[ -s "$tmp" ] || die "vps/install.sh загрузился пустым"

sh "$tmp" "$SUBCOMMAND"
status=$?
cleanup
trap - EXIT
exit "$status"
