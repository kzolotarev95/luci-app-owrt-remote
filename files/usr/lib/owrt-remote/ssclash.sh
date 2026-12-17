#!/bin/sh
# Discovery only: never starts/stops SSClash-Go or changes its settings/network.
# Контракт SSCLASH-GO-INTEGRATION-CONTRACT.md §1–§2.
# Обнаружение установки — ЛЮБОЕ из:
#   (a) подтверждённое имя пакета в инвентаре apk/opkg;
#   (b) пара /etc/init.d/ssclash + исполняемый бинарник из каталога установки.
# Открытый порт 9091 или наличие одного Mihomo НЕ подтверждают установку.
# Статус сервиса — только чтение (ubus); доступность — HTTP-зонд loopback.

SSCLASH_RUNTIME="${OWRT_REMOTE_SSCLASH_RUNTIME:-${TMPDIR:-/tmp}/owrt-remote-ssclash}"
SSCLASH_INIT="${OWRT_REMOTE_SSCLASH_INIT:-/etc/init.d/ssclash}"
SSCLASH_PORT=9091

ssclash_inventory_failed() {
    if [ -s "$SSCLASH_RUNTIME/status" ]; then
        sed 's/"checked":true/"checked":false/' "$SSCLASH_RUNTIME/status"
    else printf '{"checked":false}'; fi
}

# Подтверждённые имена пакетов SSClash-Go. На тестовой VM пакета нет —
# установка скриптом, поэтому на стенде работает путь (b) init+бинарник.
ssclash_package_names() {
    printf '%s\n' ssclash ssclash-go
}

# Каталог установки из init-скрипта (строка ROOT=...), по умолчанию /opt/clash.
ssclash_install_root() {
    sed -n 's/^[[:space:]]*ROOT=[[:space:]]*"\?\([^"[:space:]]*\)"\?.*/\1/p' "$SSCLASH_INIT" 2>/dev/null | head -n 1
}

# Путь бинарника: буквальный абсолютный PROG=... иначе $ROOT/bin/ssclash.
ssclash_binary_path() {
    local prog root
    prog="$(sed -n 's/^[[:space:]]*PROG=[[:space:]]*"\?\([^"[:space:]]*\)"\?.*/\1/p' "$SSCLASH_INIT" 2>/dev/null | head -n 1)"
    case "$prog" in
        /*) printf '%s\n' "$prog"; return 0 ;;
    esac
    root="$(ssclash_install_root)"
    case "$root" in
        /*) printf '%s\n' "$root/bin/ssclash"; return 0 ;;
    esac
    printf '%s\n' /opt/clash/bin/ssclash
}

# Версия бинарника (опционально). Вывод: "ssclash v8.2.0" -> "8.2.0".
ssclash_binary_version() {
    local binary result
    binary="$(ssclash_binary_path)" || return 0
    [ -x "$binary" ] || return 0
    if command -v timeout >/dev/null 2>&1; then
        result="$(timeout 3 "$binary" version 2>/dev/null)" || return 0
    elif command -v busybox >/dev/null 2>&1 && busybox timeout 1 true >/dev/null 2>&1; then
        result="$(busybox timeout 3 "$binary" version 2>/dev/null)" || return 0
    else return 0; fi
    printf '%s\n' "$result" | LC_ALL=C awk '
        NR == 1 && $1 == "ssclash" && $2 ~ /^v?[0-9]+\.[0-9]+\.[0-9]+([.+~_-][a-zA-Z0-9.+~_-]+)?$/ && length($2) <= 80 {
            sub(/^v/, "", $2); print $2
        }'
}

ssclash_json() (
    local dir binary package service available code rc inventory_failed pair_ok now last stamp
    umask 077
    ulimit -f 64
    mkdir -p "$SSCLASH_RUNTIME" || { printf '{"checked":false}'; return; }
    binary="$(ssclash_binary_path)"
    stamp="$(stat -c '%n:%s:%Y:%i' "$SSCLASH_INIT" "$binary" 2>/dev/null)"
    [ -n "$stamp" ] || stamp="$(ls -ln "$SSCLASH_INIT" "$binary" 2>/dev/null)"
    if [ "${1:-}" != force ] && [ -s "$SSCLASH_RUNTIME/status" ] &&
            [ "$(cat "$SSCLASH_RUNTIME/stamp" 2>/dev/null)" = "$stamp" ]; then
        now="$(cut -d. -f1 /proc/uptime)"
        last="$(cat "$SSCLASH_RUNTIME/updated" 2>/dev/null)"
        case "$last" in ''|*[!0-9]*) ;; *)
            if [ "$now" -ge "$last" ] && [ $((now-last)) -lt 30 ]; then cat "$SSCLASH_RUNTIME/status"; return; fi ;;
        esac
    fi
    dir="$(mktemp -d "$SSCLASH_RUNTIME/probe.XXXXXX")" || { printf '{"checked":false}'; return; }
    trap 'rm -f "$dir/inventory" "$dir/json"; rmdir "$dir" 2>/dev/null || true' EXIT
    trap 'exit 1' INT TERM

    package=''; inventory_failed=0
    if command -v apk >/dev/null 2>&1; then
        if apk info >"$dir/inventory" 2>/dev/null; then
            for pkg in $(ssclash_package_names); do
                if grep -qx "$pkg" "$dir/inventory"; then package="$pkg"; break; fi
            done
        else
            inventory_failed=1
        fi
    elif command -v opkg >/dev/null 2>&1; then
        if opkg list-installed >"$dir/inventory" 2>/dev/null; then
            for pkg in $(ssclash_package_names); do
                if awk -v wanted="$pkg" '$1 == wanted {found=1} END {exit !found}' "$dir/inventory"; then
                    package="$pkg"; break
                fi
            done
        else
            inventory_failed=1
        fi
    fi

    # Штатная скриптовая установка: init-скрипт + исполняемый бинарник.
    pair_ok=0
    if [ -f "$SSCLASH_INIT" ] && [ -x "$binary" ]; then
        pair_ok=1
    fi

    if [ -n "$package" ] || [ "$pair_ok" = 1 ]; then
        service=unknown
        rc="$(ubus call service list '{"name":"ssclash"}' 2>/dev/null |
            jsonfilter -e '@["ssclash"].instances.*.running' 2>/dev/null)"
        case "$rc" in
            true) service=running ;;
            '') service=unknown ;;
            *) service=stopped ;;
        esac
        available=false
        code="$(curl -q -s --noproxy '*' --connect-timeout 1 --max-time 3 -o /dev/null \
            -w '%{http_code}' "http://127.0.0.1:$SSCLASH_PORT/" 2>/dev/null)"
        case "$code" in 2??|3??|401|403) available=true ;; esac
        version="$(ssclash_binary_version)"
        case "$version" in ''|*[!0-9a-zA-Z.+~_-]*) version='' ;; esac
        printf '{"checked":true,"installed":true,"service":"%s","available":%s,"port":%s,"version":%s}\n' \
            "$service" "$available" "$SSCLASH_PORT" "$(json_string "$version")" >"$dir/json"
    elif [ "$inventory_failed" = 1 ]; then
        # Инвентарь нечитаем и пары init+бинарник нет — установку не подтвердить.
        ssclash_inventory_failed >"$dir/json"
    else
        printf '{"checked":true,"installed":false,"service":"unknown","available":false,"port":%s,"version":""}\n' \
            "$SSCLASH_PORT" >"$dir/json"
    fi

    cat "$dir/json"
    mv -f "$dir/json" "$SSCLASH_RUNTIME/status"
    printf '%s\n' "$stamp" >"$SSCLASH_RUNTIME/stamp"
    cut -d. -f1 /proc/uptime >"$SSCLASH_RUNTIME/updated"
)
