#!/bin/sh
# Shared signed update entry point for web/Android bulk queues.
# Refreshes the signed router panel and, independently, the native OWRT Veil
# reserve transport (package install/upgrade). Veil refresh is non-fatal and
# writes its diagnostics to stderr so the JSON status on stdout stays clean.
set -eu
updater=/usr/lib/owrt-remote/panel-update.sh
veil=/usr/lib/owrt-remote/veil.sh
VEIL_HELPER_SHA256='0bf0d67134988d27c4b57fe5555a80ff5504ca81c00d6fd81d29070bc59ad50e'
[ -s "$updater" ] && [ -s /etc/owrt-remote/panel-update-public-key.pem ] || {
    echo 'Сначала нужна доверенная установка защищённого агента и ключа подписи.' >&2; exit 1;
}
wait_update() {
    n=0
    while [ "$n" -lt 240 ]; do
        state=$(sh "$updater" status)
        status=$(printf '%s' "$state" | jsonfilter -e '@.status')
        case "$status" in checking|downloading|installing) sleep 1 ;; *) return 0 ;; esac
        n=$((n+1))
    done
    echo 'Не получен результат подписанного обновления за 240 секунд.' >&2; exit 1
}
report_installed_version() {
    # A matching inventory can skip restarting the running heartbeat loop.
    if ! timeout 20 /usr/sbin/owrt-remote heartbeat >/dev/null 2>&1; then
        printf '%s\n' 'Версия панели не подтверждена через heartbeat. Проверьте связь с Hub.' >&2
    fi
}
refresh_veil() {
    # Optional reserve transport: an unsupported platform, an unpublished
    # artifact or insufficient space must never fail a panel update.
    if [ "$status" = local_newer ]; then
        return 0
    fi
    actual="$(sha256sum "$veil" 2>/dev/null || true)"
    if [ "${actual%% *}" != "$VEIL_HELPER_SHA256" ]; then
        tmp="$(mktemp /tmp/owrt-veil-helper.XXXXXX)" || return 0
        if curl -fsSL --proto '=https' --max-time 25 -o "$tmp" 'https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/files/usr/lib/owrt-remote/veil.sh'; then
            actual="$(sha256sum "$tmp")"
            if [ "${actual%% *}" = "$VEIL_HELPER_SHA256" ] && mv -f "$tmp" "$veil"; then
                chmod 0644 "$veil"
            fi
        fi
        rm -f -- "$tmp"
    fi
    actual="$(sha256sum "$veil" 2>/dev/null || true)"
    if [ "${actual%% *}" = "$VEIL_HELPER_SHA256" ]; then
        sh "$veil" install >&2 || true
    else
        printf '%s\n' 'Veil пропущен: не удалось проверить скрипт установки.' >&2
    fi
}
sh "$updater" check >/dev/null
wait_update
case "$status" in
    current|local_newer) report_installed_version; refresh_veil; printf '%s\n' "$state"; exit 0 ;;
    available) revision=$(printf '%s' "$state" | jsonfilter -e '@.revision') ;;
    *) printf '%s\n' "$state" >&2; exit 1 ;;
esac
sh "$updater" install "$revision" >/dev/null
wait_update
printf '%s\n' "$state"
[ "$status" = succeeded ] || exit 1
report_installed_version
refresh_veil
