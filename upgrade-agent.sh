#!/bin/sh
# =============================================================================
# OWRT Remote — миграция роутера со старой версии на 2.0.1-beta.
#
#   Запускать на роутере OpenWrt под root. Скрипт НЕ трогает конфигурацию
#   (/etc/config/owrtremote), ключ панели (/etc/owrt-remote/web.key) и
#   остановочный маркер Xray (/etc/owrt-remote/control/stopped) — он только
#   обновляет файлы агента и переключает источник self-update на публичный
#   репозиторий kzolotarev95.
#
#   Перед заменой делает резервную копию в /etc/owrt-remote/backup/.
#
#   Запуск (файлы качаются с публичного репозитория):
#     sh upgrade-agent.sh
#
#   Или с явным базовым URL:
#     OWRT_INSTALL_BASE=https://... sh upgrade-agent.sh
# =============================================================================

set -eu

OWRT_INSTALL_BASE="${OWRT_INSTALL_BASE:-https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main}"

log()  { printf '%s\n' "$*"; }
warn() { printf '[warn] %s\n' "$*" >&2; }
die()  { printf '[error] %s\n' "$*" >&2; exit 1; }

# ---- 1. Проверки -----------------------------------------------------------
[ "$(id -u)" = 0 ] || die "запускай под root"
[ -r /etc/openwrt_release ] || die "это не OpenWrt: /etc/openwrt_release не найден"
command -v uci >/dev/null 2>&1 || die "не найден uci"
command -v curl >/dev/null 2>&1 || die "не найден curl (установи пакет curl)"
[ -x /usr/sbin/owrt-remote ] || warn "агент /usr/sbin/owrt-remote не найден — обновление продолжит установку файлов"

log "== OWRT Remote: миграция на 2.0.1-beta =="
log "install_base: $OWRT_INSTALL_BASE"

# ---- 2. Резервная копия текущих файлов -------------------------------------
STAMP="$(date +%Y%m%dT%H%M%S)"
BACKUP="/etc/owrt-remote/backup/pre-upgrade-$STAMP"
mkdir -p "$BACKUP"
log "-- резервная копия: $BACKUP --"
# Конфиг и ключи копируем, но при замене не трогаем — только для отката.
cp -p /etc/config/owrtremote "$BACKUP/owrtremote.conf" 2>/dev/null || true
cp -p /etc/owrt-remote/web.key "$BACKUP/web.key" 2>/dev/null || true
while IFS='|' read -r _src dst _mode; do
	case "$_src" in ''|'#'*) continue ;; esac
	if [ -f "$dst" ]; then
		mkdir -p "$BACKUP/files/$(dirname "$dst")"
		cp -p "$dst" "$BACKUP/files/$dst"
	fi
done <<'MANIFEST'
files/usr/sbin/owrt-remote|/usr/sbin/owrt-remote|755
files/etc/init.d/owrt-remote|/etc/init.d/owrt-remote|755
files/etc/hotplug.d/iface/99-owrt-remote|/etc/hotplug.d/iface/99-owrt-remote|755
files/etc/owrt-remote/xray-trusted-catalog|/etc/owrt-remote/xray-trusted-catalog|644
files/etc/owrt-remote/xray-trusted-catalog.sig|/etc/owrt-remote/xray-trusted-catalog.sig|644
files/etc/owrt-remote/xray-update-public-key.pem|/etc/owrt-remote/xray-update-public-key.pem|644
files/usr/lib/owrt-remote/control.sh|/usr/lib/owrt-remote/control.sh|755
files/usr/lib/owrt-remote/tachyon.sh|/usr/lib/owrt-remote/tachyon.sh|755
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
files/usr/lib/owrt-remote/apply-config.sh|/usr/lib/owrt-remote/apply-config.sh|644
files/usr/lib/owrt-remote/migration.sh|/usr/lib/owrt-remote/migration.sh|644
files/usr/lib/owrt-remote/bootstrap.sh|/usr/lib/owrt-remote/bootstrap.sh|644
files/usr/lib/owrt-remote/upgrade.sh|/usr/lib/owrt-remote/upgrade.sh|644
files/etc/init.d/owrt-remote-migration|/etc/init.d/owrt-remote-migration|755
MANIFEST

# ---- 3. Загрузка и замена новых файлов -------------------------------------
install_one() { # install_one <repo-path> <dest> <mode>
	src="$1"; dst="$2"; mode="$3"
	mkdir -p "$(dirname "$dst")"
	log "  fetch $src"
	tmp="$dst.tmp.$$"
	curl -fsSL --retry 3 --retry-delay 2 -o "$tmp" "$OWRT_INSTALL_BASE/$src" \
		|| die "не удалось скачать $OWRT_INSTALL_BASE/$src"
	chmod "$mode" "$tmp"
	mv -f "$tmp" "$dst"
}

log "-- загрузка файлов агента 2.0.1-beta --"
while IFS='|' read -r src dst mode; do
	case "$src" in ''|'#'*) continue ;; esac
	install_one "$src" "$dst" "$mode"
done <<'MANIFEST'
files/usr/sbin/owrt-remote|/usr/sbin/owrt-remote|755
files/etc/init.d/owrt-remote|/etc/init.d/owrt-remote|755
files/etc/hotplug.d/iface/99-owrt-remote|/etc/hotplug.d/iface/99-owrt-remote|755
files/etc/owrt-remote/xray-trusted-catalog|/etc/owrt-remote/xray-trusted-catalog|644
files/etc/owrt-remote/xray-trusted-catalog.sig|/etc/owrt-remote/xray-trusted-catalog.sig|644
files/etc/owrt-remote/xray-update-public-key.pem|/etc/owrt-remote/xray-update-public-key.pem|644
files/usr/lib/owrt-remote/control.sh|/usr/lib/owrt-remote/control.sh|755
files/usr/lib/owrt-remote/tachyon.sh|/usr/lib/owrt-remote/tachyon.sh|755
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
files/usr/lib/owrt-remote/apply-config.sh|/usr/lib/owrt-remote/apply-config.sh|644
files/usr/lib/owrt-remote/migration.sh|/usr/lib/owrt-remote/migration.sh|644
files/usr/lib/owrt-remote/bootstrap.sh|/usr/lib/owrt-remote/bootstrap.sh|644
files/usr/lib/owrt-remote/upgrade.sh|/usr/lib/owrt-remote/upgrade.sh|644
files/etc/init.d/owrt-remote-migration|/etc/init.d/owrt-remote-migration|755
MANIFEST

# ---- 4. Подготовка Xray (новый подписанный каталог) ------------------------
log "-- подготовка Xray --"
owrt-remote prepare-xray || warn "prepare-xray не прошёл; Xray можно доставить позже из панели"

# ---- 5. Перезапуск сервиса и проверка --------------------------------------
log "-- перезапуск сервиса --"
/etc/init.d/owrt-remote enable
/etc/init.d/owrt-remote restart

log "-- heartbeat --"
if owrt-remote heartbeat; then
	log "Heartbeat: OK; роутер на новой версии, источник обновления = kzolotarev95."
else
	warn "первый heartbeat не прошёл (проверь hub_url/token и сеть)"
fi

log ""
log "Миграция завершена."
log "Версия: $(cat /usr/share/owrt-remote/panel-version 2>/dev/null || echo '?')"
log "Резервная копия: $BACKUP"
log "Откат вручную: восстановить файлы из $BACKUP/files и перезапустить /etc/init.d/owrt-remote"
