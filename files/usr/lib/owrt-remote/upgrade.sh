#!/bin/sh
# Shared signed update entry point for web/Android bulk queues.
set -eu
updater=/usr/lib/owrt-remote/panel-update.sh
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
sh "$updater" check >/dev/null
wait_update
case "$status" in
    current|local_newer) printf '%s\n' "$state"; exit 0 ;;
    available) revision=$(printf '%s' "$state" | jsonfilter -e '@.revision') ;;
    *) printf '%s\n' "$state" >&2; exit 1 ;;
esac
sh "$updater" install "$revision" >/dev/null
wait_update
printf '%s\n' "$state"
[ "$status" = succeeded ]
