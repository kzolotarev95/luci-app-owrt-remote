#!/bin/sh
# =============================================================================
# OWRT Remote — установщик агента для конечного пользователя (2.0.1-beta).
#
#   Запускать на роутере OpenWrt под root:
#
#     OWRT_HUB_TOKEN=<токен> OWRT_ROUTER_ID=<id> sh install-agent.sh
#
#   Что указывает конечный пользователь (выдаёт оператор / панель Hub):
#     OWRT_HUB_TOKEN   — токен агента для этого роутера (Bearer для /api/heartbeat).
#     OWRT_ROUTER_ID   — идентификатор роутера, под которым он заведён в Hub.
#                        Важно: токен привязан к id + vless_uuid в Hub, поэтому
#                        id обязан совпадать с тем, что зарегистрировал оператор.
#     OWRT_ROUTER_NAME — (необязательно) человекочитаемое имя для панели.
#                        По умолчанию = OWRT_ROUTER_ID.
#
#   Необязательные:
#     OWRT_HUB_URL      — URL панели Hub. По умолчанию https://hub.example.com
#     OWRT_INSTALL_BASE — базовый URL файлов агента. По умолчанию публичный raw-репозиторий.
#     OWRT_CONFIG_URL   — прямой URL готового конфига (вывод /router/<id>/config),
#                         если оператор размещает его отдельно от Hub.
#     OWRT_CONFIG_FILE  — локальный файл с готовым конфигом (альтернатива URL).
#
#   Сначала получает и проверяет полный конфиг, затем устанавливает агент,
#   поднимает оба процесса watchdog и ждёт подтверждения от Hub.
#
#   Скрипт не содержит секретов: все токены и ключи передаются переменными
#   окружения либо приходят из Hub. Публичный репозиторий:
#     https://github.com/kzolotarev95/luci-app-owrt-remote
# =============================================================================

set -eu

# ---- Параметры -------------------------------------------------------------
OWRT_HUB_URL="${OWRT_HUB_URL:-https://hub.example.com}"
OWRT_INSTALL_BASE="${OWRT_INSTALL_BASE:-https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main}"

OWRT_HUB_TOKEN="${OWRT_HUB_TOKEN:-}"
OWRT_ROUTER_ID="${OWRT_ROUTER_ID:-}"
OWRT_ROUTER_NAME="${OWRT_ROUTER_NAME:-}"
OWRT_CONFIG_URL="${OWRT_CONFIG_URL:-}"
OWRT_CONFIG_FILE="${OWRT_CONFIG_FILE:-}"

log()  { printf '%s\n' "$*"; }
warn() { printf '[warn] %s\n' "$*" >&2; }
die()  { printf '[error] %s\n' "$*" >&2; exit 1; }

# ---- Вспомогательные -------------------------------------------------------
slug() {
	printf '%s' "$1" \
		| tr '[:upper:]' '[:lower:]' \
		| sed 's/[^a-z0-9_-]/-/g; s/-\{2,\}/-/g; s/^-//; s/-$//'
}

# ---- 1. Проверки окружения -------------------------------------------------
[ "$(id -u)" = 0 ] || die "запускай под root"
[ -r /etc/openwrt_release ] || die "это не OpenWrt: /etc/openwrt_release не найден"
command -v uci >/dev/null 2>&1 || die "не найден uci"
command -v curl >/dev/null 2>&1 || die "не найден curl (установи пакет curl)"

[ -n "$OWRT_HUB_TOKEN" ] || die "нет OWRT_HUB_TOKEN (выдаёт оператор / панель Hub)"

[ -n "$OWRT_ROUTER_NAME" ] || OWRT_ROUTER_NAME="${OWRT_ROUTER_ID:-}"
[ -n "$OWRT_ROUTER_ID" ] || OWRT_ROUTER_ID="$(slug "$OWRT_ROUTER_NAME")"
[ -n "$OWRT_ROUTER_ID" ] || die "не удалось определить router_id"
[ -n "$OWRT_ROUTER_NAME" ] || OWRT_ROUTER_NAME="$OWRT_ROUTER_ID"

log "== OWRT Remote: установка агента =="
log "router_id : $OWRT_ROUTER_ID"
log "name      : $OWRT_ROUTER_NAME"
log "hub_url   : $OWRT_HUB_URL"
log "install   : $OWRT_INSTALL_BASE"

case "$OWRT_ROUTER_ID" in
	*[!a-z0-9_-]*) die "недопустимый идентификатор роутера" ;;
esac
umask 077
stage="$(mktemp -d "${TMPDIR:-/tmp}/owrt-agent-install.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
trap 'exit 1' INT TERM
config_file="$stage/config"
if [ -n "$OWRT_CONFIG_FILE" ]; then
	cp "$OWRT_CONFIG_FILE" "$config_file" || die "не удалось прочитать конфиг"
elif [ -n "$OWRT_CONFIG_URL" ]; then
	curl -fsS --connect-timeout 10 --max-time 30 --retry 2 -o "$config_file" "$OWRT_CONFIG_URL" ||
		die "не удалось получить конфиг туннеля"
else
	curl -fsS --connect-timeout 10 --max-time 30 --retry 2 \
		-H "Authorization: Bearer $OWRT_HUB_TOKEN" -G --data-urlencode "id=$OWRT_ROUTER_ID" \
		-o "$config_file" "${OWRT_HUB_URL%/}/api/agent/config" ||
		die "Hub не выдал конфиг. Текущая конфигурация роутера сохранена."
fi

# ---- 2. Загрузка файлов агента ---------------------------------------------
install_list="$stage/install-list"
cat >"$install_list" <<'MANIFEST'
files/usr/sbin/owrt-remote|/usr/sbin/owrt-remote|755
files/etc/init.d/owrt-remote|/etc/init.d/owrt-remote|755
files/etc/hotplug.d/iface/99-owrt-remote|/etc/hotplug.d/iface/99-owrt-remote|755
files/etc/owrt-remote/xray-trusted-catalog|/etc/owrt-remote/xray-trusted-catalog|644
files/etc/owrt-remote/xray-trusted-catalog.sig|/etc/owrt-remote/xray-trusted-catalog.sig|644
files/etc/owrt-remote/xray-update-public-key.pem|/etc/owrt-remote/xray-update-public-key.pem|644
files/usr/lib/owrt-remote/apply-config.sh|/usr/lib/owrt-remote/apply-config.sh|644
files/usr/lib/owrt-remote/control.sh|/usr/lib/owrt-remote/control.sh|755
files/usr/lib/owrt-remote/tachyon.sh|/usr/lib/owrt-remote/tachyon.sh|755
files/usr/lib/owrt-remote/ssclash.sh|/usr/lib/owrt-remote/ssclash.sh|755
files/usr/lib/owrt-remote/wan.sh|/usr/lib/owrt-remote/wan.sh|755
files/usr/lib/owrt-remote/verify-xray.sh|/usr/lib/owrt-remote/verify-xray.sh|755
files/usr/lib/owrt-remote/panel-download.sh|/usr/lib/owrt-remote/panel-download.sh|755
files/usr/lib/owrt-remote/panel-update.sh|/usr/lib/owrt-remote/panel-update.sh|755
files/usr/lib/owrt-remote/retire-logs.sh|/usr/lib/owrt-remote/retire-logs.sh|755
files/usr/share/luci/menu.d/luci-app-owrt-remote.json|/usr/share/luci/menu.d/luci-app-owrt-remote.json|644
files/usr/share/owrt-remote/panel-version|/usr/share/owrt-remote/panel-version|644
files/usr/share/rpcd/acl.d/luci-app-owrt-remote.json|/usr/share/rpcd/acl.d/luci-app-owrt-remote.json|644
files/www/cgi-bin/owrt-remote|/www/cgi-bin/owrt-remote|755
files/www/luci-static/resources/owrt_remote_effects.js|/www/luci-static/resources/owrt_remote_effects.js|644
files/www/luci-static/resources/owrt_remote_update.js|/www/luci-static/resources/owrt_remote_update.js|644
files/www/luci-static/resources/view/owrt_remote.js|/www/luci-static/resources/view/owrt_remote.js|644
MANIFEST

log "-- загрузка файлов агента --"
while IFS='|' read -r src dst mode; do
	mkdir -p "$stage/$(dirname "$src")"
	curl -fsS --connect-timeout 10 --max-time 60 --retry 2 -o "$stage/$src" "$OWRT_INSTALL_BASE/$src" ||
		die "не удалось скачать $src; установленные файлы сохранены"
done <"$install_list"
sh "$stage/files/usr/lib/owrt-remote/apply-config.sh" --check "$config_file" "$OWRT_ROUTER_ID" ||
	die "Hub выдал неполный или неподдерживаемый конфиг"
while IFS='|' read -r src dst mode; do
	mkdir -p "$(dirname "$dst")"
	tmp="$(mktemp "$dst.tmp.XXXXXX")"
	cp "$stage/$src" "$tmp" && chmod "$mode" "$tmp" && mv -f "$tmp" "$dst" ||
		die "не удалось установить $src"
done <"$install_list"

# ---- 3. Ключ локальной панели (web.key) ------------------------------------
log "-- ключ панели web.key --"
mkdir -p /etc/owrt-remote
umask 077
if [ ! -s /etc/owrt-remote/web.key ]; then
	tmp="$(mktemp /etc/owrt-remote/.web.key.XXXXXX)"
	dd if=/dev/urandom of="$tmp" bs=32 count=1 2>/dev/null
	[ "$(wc -c <"$tmp")" -eq 32 ] || die "не хватило случайных байт для web.key"
	key="$(sha256sum "$tmp")"; key="${key%% *}"
	printf '%s\n' "$key" >"$tmp"
	chmod 0600 "$tmp"
	mv -f "$tmp" /etc/owrt-remote/web.key
fi
chmod 0600 /etc/owrt-remote/web.key

log "-- подготовка Xray --"
owrt-remote prepare-xray || die "не удалось подготовить Xray"
log "-- применение полного конфига --"
apply_log="$(mktemp "${TMPDIR:-/tmp}/owrt-agent-apply.XXXXXX")"
log "Журнал применения и отката: $apply_log"
# Restarting the reverse tunnel may end the current SSH session. Keep the
# acceptance check and rollback independent of the calling connection.
(
	trap '' HUP
	trap 'rm -rf "$stage"' EXIT
	sh /usr/lib/owrt-remote/apply-config.sh --provision "$config_file" "$OWRT_ROUTER_ID" || exit $?
	printf "%s\n" "Готово: Hub принял Heartbeat, watchdog работает."
) </dev/null >"$apply_log" 2>&1 &
worker=$!
trap - EXIT
if wait "$worker"; then
	cat "$apply_log"
else
	cat "$apply_log" >&2
	die "настройка или подтверждение связи не прошли"
fi
log "Панель Hub: $OWRT_HUB_URL"
