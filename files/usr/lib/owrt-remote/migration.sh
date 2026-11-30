#!/bin/sh
# Fixed two-phase device transaction. Network responses are DATA, never shell.
# The signed bootstrap installs this helper; per-device data arrives over a
# pinned SSH channel. The independent service survives owrt-remote restarts.
set -eu
umask 077
ROOT=${OWRT_MIGRATION_ROOT:-}
BASE="$ROOT/etc/owrt-remote/migration"
RUNTIME="$ROOT/tmp/owrt-remote-migration"
AGENT="$ROOT/usr/sbin/owrt-remote"
SERVICE="$ROOT/etc/init.d/owrt-remote"
CONFIG="$ROOT/etc/config/owrtremote"
XRAY_CONFIG="$ROOT/etc/xray/owrt-remote-client.json"
STOPPED="$ROOT/etc/owrt-remote/control/stopped"
SELF="$ROOT/usr/lib/owrt-remote/migration.sh"
BOOTSTRAP="$ROOT/usr/lib/owrt-remote/bootstrap.sh"
UCIBIN=${OWRT_MIGRATION_UCI:-uci}
UPTIME=${OWRT_MIGRATION_UPTIME:-/proc/uptime}
BOOT_ID=${OWRT_MIGRATION_BOOT_ID:-/proc/sys/kernel/random/boot_id}

stage_name=initialization
fail() { printf 'Migration: fixed operation failed at %s; review device state before retrying.\n' "$stage_name" >&2; return 1; }
field() { jsonfilter -i "$1" -e "@.$2" 2>/dev/null; }
digest() { sha256sum "$1" | awk '{print $1}'; }
hex() { [ "${#1}" = "$2" ] && case "$1" in *[!a-f0-9]*) return 1;; esac; }
clock() { awk '{print int($1)}' "$UPTIME"; }
phase() { field "$BASE/state.json" phase; }
get() { "$UCIBIN" -c "$ROOT/etc/config" -q get "owrtremote.main.$1"; }

private_dir() {
    [ ! -L "$1" ] || return 1
    mkdir -p "$1" || return 1
    [ "$(ls -nd "$1" | awk '{print $3}')" = "$(id -u)" ] || return 1
    chmod 700 "$1"
}

lock() {
    private_dir "$BASE" && private_dir "$RUNTIME" || return 1
    command -v flock >/dev/null 2>&1 || return 1
    [ ! -L "$RUNTIME/lock" ] && [ ! -d "$RUNTIME/lock" ] || return 1
    # Never unlink this inode: locks are released on process death and cannot
    # be confused by a stale PID, PID reuse or a half-written claim.
    exec 9>"$RUNTIME/lock"
    flock -n 9 || return 1
    trap 'exit 1' INT TERM
}

save() {
    # Persist transitions only. Polling never writes the Flash journal.
    printf '{"schema":1,"id":"%s","router_id":"%s","profile_sha256":"%s","phase":"%s","intentional_stop":%s,"boot":"%s","deadline":%s}\n' \
        "$operation" "$router_id" "$profile_sha" "$1" "$intentional_stop" "$boot" "$deadline" >"$BASE/state.new" || return 1
    chmod 600 "$BASE/state.new" && mv -f "$BASE/state.new" "$BASE/state.json" || return 1
    sync
}

load() {
    [ -s "$BASE/state.json" ] && [ ! -L "$BASE/state.json" ] || return 1
    operation=$(field "$BASE/state.json" id)
    router_id=$(field "$BASE/state.json" router_id)
    profile_sha=$(field "$BASE/state.json" profile_sha256)
    intentional_stop=$(field "$BASE/state.json" intentional_stop)
    boot=$(field "$BASE/state.json" boot)
    deadline=$(field "$BASE/state.json" deadline)
    hex "$operation" 32 && hex "$profile_sha" 64 || return 1
    case "$intentional_stop" in true|false) ;; *) return 1;; esac
    case "$deadline" in ''|*[!0-9]*) return 1;; esac
    [ "${#deadline}" -le 12 ] || return 1
}

validate_profile() {
    profile=$1
    [ -f "$profile" ] && [ ! -L "$profile" ] && [ "$(wc -c <"$profile")" -le 16384 ] || return 1
    [ "$(field "$profile" schema)" = 1 ] || return 1
    operation=$(field "$profile" operation)
    router_id=$(field "$profile" router_id)
    hub_url=$(field "$profile" hub_url)
    hub_token=$(field "$profile" hub_token)
    vps_host=$(field "$profile" vps_host)
    vps_port=$(field "$profile" vps_port)
    vless_uuid=$(field "$profile" vless_uuid)
    ssh_vless_uuid=$(field "$profile" ssh_vless_uuid)
    tls_server_name=$(field "$profile" tls_server_name)
    for value in "$operation" "$router_id" "$hub_url" "$hub_token" "$vps_host" "$vps_port" "$vless_uuid" "$ssh_vless_uuid" "$tls_server_name"; do
        [ -n "$value" ] && [ "$(printf '%s' "$value" | LC_ALL=C tr -d '\001-\040\177')" = "$value" ] || return 1
    done
    hex "$operation" 32 && hex "$hub_token" 64 || return 1
    printf '%s\n' "$router_id" | LC_ALL=C grep -Eq '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$' || return 1
    [ "$router_id" = "$(get router_id)" ] || return 1
    printf '%s\n' "$hub_url" | LC_ALL=C grep -Eq '^https://[A-Za-z0-9][A-Za-z0-9.-]*(:[0-9]{1,5})?$' || return 1
    printf '%s\n' "$vps_host" | LC_ALL=C grep -Eq '^([A-Za-z0-9][A-Za-z0-9.:-]{0,252}|\[[a-fA-F0-9:]+\])$' || return 1
    printf '%s\n' "$tls_server_name" | LC_ALL=C grep -Eq '^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$' || return 1
    case "$vps_port" in ''|*[!0-9]*) return 1;; esac
    [ "${#vps_port}" -le 5 ] && [ "$vps_port" -ge 1 ] && [ "$vps_port" -le 65535 ] || return 1
    for value in "$vless_uuid" "$ssh_vless_uuid"; do
        printf '%s\n' "$value" | LC_ALL=C grep -Eq '^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$' || return 1
    done
    [ "$vless_uuid" != "$ssh_vless_uuid" ] || return 1
    binary=$(get xray_bin)
    case "$binary" in /tmp/owrt-xray/xray|/usr/bin/xray|/usr/local/bin/xray) ;; *) return 1;; esac
    [ "$(get xray_config)" = /etc/xray/owrt-remote-client.json ] || return 1
    [ -x "$ROOT$binary" ] && [ ! -L "$ROOT$binary" ] || return 1
    [ "$("$AGENT" migration-protocol)" = 1 ] || return 1
}

preview() {
    # UCI's configuration and delta directories are both private. No live UCI
    # value, service, binary or boot cache changes during this validation.
    rm -f "$RUNTIME/uci/owrtremote" "$RUNTIME/uci/delta/owrtremote"
    mkdir -p "$RUNTIME/uci/delta" || return 1
    cp "$CONFIG" "$RUNTIME/uci/owrtremote" || return 1
    for key in hub_url hub_token vps_host vps_port vless_uuid ssh_vless_uuid tls_server_name; do
        value=$(field "$BASE/profile.json" "$key") || return 1
        "$UCIBIN" -c "$RUNTIME/uci" -t "$RUNTIME/uci/delta" set "owrtremote.main.$key=$value" || return 1
    done
    "$UCIBIN" -c "$RUNTIME/uci" -t "$RUNTIME/uci/delta" set owrtremote.main.transport_security=tls &&
    "$UCIBIN" -c "$RUNTIME/uci" -t "$RUNTIME/uci/delta" set owrtremote.main.allow_insecure_transport=0 &&
    "$UCIBIN" -c "$RUNTIME/uci" -t "$RUNTIME/uci/delta" commit owrtremote || return 1
    OWRT_REMOTE_CONFIG_DIR="$RUNTIME/uci" OWRT_REMOTE_CONFIG_DELTA="$RUNTIME/uci/delta" OWRT_REMOTE_WAN_HELPER="$ROOT/usr/lib/owrt-remote/wan.sh" \
        "$AGENT" render-client --preview >"$RUNTIME/future.json" 2>"$RUNTIME/preview.error" || return 1
    timeout 20 "$ROOT$binary" -test -config "$RUNTIME/future.json" >"$RUNTIME/validation" 2>&1 || return 1
    cp "$RUNTIME/uci/owrtremote" "$BASE/future-uci.new" && mv -f "$BASE/future-uci.new" "$BASE/future-uci" &&
    cp "$RUNTIME/future.json" "$BASE/future-xray.new" && mv -f "$BASE/future-xray.new" "$BASE/future-xray.json"
}

restore_binary() {
    expected=$(cat "$BASE/binary.sha256") || return 1
    hex "$expected" 64 || return 1
    if [ -x "$ROOT$binary" ] && [ "$(digest "$ROOT$binary")" = "$expected" ]; then return 0; fi
    mkdir -p "$(dirname "$ROOT$binary")" || return 1
    gzip -dc "$BASE/xray.gz" >"$ROOT$binary.migration-new" || return 1
    [ "$(digest "$ROOT$binary.migration-new")" = "$expected" ] || return 1
    chmod 755 "$ROOT$binary.migration-new" && mv -f "$ROOT$binary.migration-new" "$ROOT$binary"
}

replace_config() {
    [ ! -L "$CONFIG" ] && [ ! -L "$XRAY_CONFIG" ] || return 1
    cp "$1" "$CONFIG.migration-new" && chmod 600 "$CONFIG.migration-new" && mv -f "$CONFIG.migration-new" "$CONFIG" &&
    cp "$2" "$XRAY_CONFIG.migration-new" && chmod 600 "$XRAY_CONFIG.migration-new" && mv -f "$XRAY_CONFIG.migration-new" "$XRAY_CONFIG" || return 1
    sync
}

restart() { timeout 25 "$SERVICE" restart >"$RUNTIME/restart.error" 2>&1; }

apply_future() {
    valid_snapshot && restore_binary && replace_config "$BASE/future-uci" "$BASE/future-xray.json" && restart
}

restore_previous() {
    save rollback_pending || return 1
    valid_previous && restore_binary && replace_config "$BASE/previous-uci" "$BASE/previous-xray.json" || return 1
    if [ "$intentional_stop" = true ]; then mkdir -p "$(dirname "$STOPPED")" && touch "$STOPPED" || return 1; fi
    { [ "${1:-}" = boot ] || restart; } && save rolled_back
}

prepare() {
    stage_name=dependencies
    for tool in timeout flock curl jsonfilter gzip sha256sum; do command -v "$tool" >/dev/null 2>&1 || return 1; done
    stage_name=profile-check
    source=$1; expected=$2
    hex "$expected" 64 && [ "$(digest "$source")" = "$expected" ] || return 1
    if [ -s "$BASE/state.json" ] && [ "$(phase)" != retired ]; then
        load
        [ "$expected" = "$profile_sha" ] && [ "$(digest "$BASE/profile.json")" = "$expected" ]
        return $?
    fi
    validate_profile "$source" || return 1
    [ "$vless_uuid" != "$(get vless_uuid)" ] && [ "$ssh_vless_uuid" != "$(get ssh_vless_uuid)" ] &&
    [ "$hub_token" != "$(get hub_token)" ] || return 1
    stage_name=binary-check
    timeout 10 "$ROOT$binary" version >"$RUNTIME/version" 2>&1 && grep -q '^Xray ' "$RUNTIME/version" || return 1
    [ -s "$CONFIG" ] && [ -s "$XRAY_CONFIG" ] || return 1
    available=$(df -Pk "$BASE" | awk 'END {print $4}')
    reusable="$ROOT/etc/owrt-remote/bootstrap/xray.gz"
    reuse=0
    if [ -f "$reusable" ] && [ ! -L "$reusable" ] &&
       [ -r "$BOOTSTRAP" ] && sh "$BOOTSTRAP" working-profile >/dev/null 2>&1; then reuse=1; fi
    needed=$(( $(wc -c <"$ROOT$binary") / 1024 + 256 ))
    [ "$reuse" = 0 ] || needed=256
    [ "$available" -gt "$needed" ] || return 1
    stage_name=snapshot
    cp "$source" "$BASE/profile.new" && [ "$(digest "$BASE/profile.new")" = "$expected" ] &&
    mv -f "$BASE/profile.new" "$BASE/profile.json" || return 1
    profile_sha=$expected
    cp "$CONFIG" "$BASE/previous-uci" && cp "$XRAY_CONFIG" "$BASE/previous-xray.json" || return 1
    digest "$ROOT$binary" >"$BASE/binary.sha256"
    printf '%s\n' "$binary" >"$BASE/binary.path"
    [ ! -L "$BASE/xray.gz.new" ] || return 1
    rm -f "$BASE/xray.gz.new"
    if [ "$reuse" = 1 ]; then ln "$reusable" "$BASE/xray.gz.new" || return 1
    else gzip -c "$ROOT$binary" >"$BASE/xray.gz.new" || return 1; fi
    gzip -t "$BASE/xray.gz.new" &&
    [ "$(gzip -dc "$BASE/xray.gz.new" | sha256sum | awk '{print $1}')" = "$(cat "$BASE/binary.sha256")" ] &&
    mv -f "$BASE/xray.gz.new" "$BASE/xray.gz" || return 1
    stage_name=preview
    preview || return 1
    (cd "$BASE"; sha256sum previous-uci previous-xray.json xray.gz binary.path binary.sha256 >previous.sha256 &&
        sha256sum future-uci future-xray.json >future.sha256) || return 1
    intentional_stop=false; [ ! -e "$STOPPED" ] || intentional_stop=true
    boot=$(cat "$BOOT_ID"); deadline=0
    stage_name=prepared-journal
    save prepared
}

valid_previous() { (cd "$BASE"; sha256sum -c previous.sha256 >/dev/null 2>&1); }
valid_snapshot() {
    [ "$(digest "$BASE/profile.json")" = "$profile_sha" ] && valid_previous &&
    (cd "$BASE"; sha256sum -c future.sha256 >/dev/null 2>&1)
}

recover() {
    load || return 1
    if [ "$(phase)" = retired ]; then retire_cleanup; return; fi
    binary=$(cat "$BASE/binary.path")
    valid_previous || return 1
    case "$(phase)" in
        trial)
            if [ "$boot" != "$(cat "$BOOT_ID")" ] || [ "$(clock)" -ge "$deadline" ]; then restore_previous "${1:-}"; fi ;;
        rollback_pending) restore_previous "${1:-}" ;;
        commit_pending)
            valid_snapshot && restore_binary && replace_config "$BASE/future-uci" "$BASE/future-xray.json" &&
            { [ "${1:-}" = boot ] || restart; } && save committed ;;
        prepared|armed) valid_snapshot && restore_binary ;;
        rolled_back|committed) restore_binary ;;
        *) return 1 ;;
    esac
}

step() {
    [ -s "$BASE/state.json" ] || return 0
    [ "$(phase)" != retired ] || { retire_cleanup; return; }
    recover || return 1
    [ "$(digest "$BASE/profile.json")" = "$profile_sha" ] || return 1
    state=$(phase)
    hub_url=$(field "$BASE/profile.json" hub_url)
    token=$(field "$BASE/profile.json" hub_token)
    hex "$token" 64 || return 1
    printf 'header = "Authorization: Bearer %s"\n' "$token" >"$RUNTIME/request.cfg"
    printf '{"schema":1,"router_id":"%s","id":"%s","phase":"%s","profile_sha256":"%s","intentional_stop":%s}\n' \
        "$router_id" "$operation" "$state" "$profile_sha" "$intentional_stop" >"$RUNTIME/request.json"
    mkdir -p "$RUNTIME/read-delta"
    target=$(OWRT_REMOTE_CONFIG_DIR="$ROOT/etc/config" OWRT_REMOTE_CONFIG_DELTA="$RUNTIME/read-delta" \
        timeout 8 "$AGENT" migration-http-target "$hub_url/api/agent/migration") || return 0
    set --
    [ -z "$target" ] || set -- --interface "${target%%|*}" --resolve "${target#*|}"
    # No redirects, no insecure TLS, no token in process arguments or logs.
    curl -q --config "$RUNTIME/request.cfg" --noproxy '*' --proto '=https' --max-redirs 0 \
        "$@" --silent --show-error --fail --connect-timeout 3 --max-time 8 --max-filesize 8192 \
        --header 'Content-Type: application/json' --data-binary "@$RUNTIME/request.json" \
        --output "$RUNTIME/response.json" "$hub_url/api/agent/migration" 2>"$RUNTIME/http.error" || return 0
    [ "$(field "$RUNTIME/response.json" id)" = "$operation" ] &&
    [ "$(field "$RUNTIME/response.json" profile_sha256)" = "$profile_sha" ] || return 1
    action=$(field "$RUNTIME/response.json" action)
    case "$action" in
        wait) return 0 ;;
        arm)
            [ "$state" != prepared ] || { [ "$(digest "$CONFIG")" = "$(digest "$BASE/previous-uci")" ] && save armed; } ;;
        go)
            [ "$state" = armed ] || return 0
            [ "$(field "$RUNTIME/response.json" rollback_after)" = 150 ] || return 1
            [ "$(digest "$CONFIG")" = "$(digest "$BASE/previous-uci")" ] || return 1
            boot=$(cat "$BOOT_ID"); deadline=$(( $(clock) + 150 ))
            save trial || return 1
            apply_future || { restore_previous; return 1; } ;;
        rollback)
            case "$state" in prepared|armed|trial) restore_previous;; rolled_back) return 0;; *) return 1;; esac ;;
        commit)
            case "$state" in
                armed|trial|rolled_back)
                    save commit_pending && apply_future && save committed ;;
                committed) return 0 ;;
                *) return 1 ;;
            esac ;;
        retire)
            [ "$state" = committed ] || return 1
            save retired || return 1
            retire_cleanup ;;
        *) return 1 ;;
    esac
}

retire_cleanup() {
    [ ! -r "$BOOTSTRAP" ] || sh "$BOOTSTRAP" clear || return 1
    rm -f "$BASE/profile.json" "$BASE/previous-uci" "$BASE/previous-xray.json" "$BASE/future-uci" \
        "$BASE/future-xray.json" "$BASE/xray.gz" "$BASE/binary.path" "$BASE/binary.sha256" "$BASE/previous.sha256" "$BASE/future.sha256" \
        "$BASE/profile.new" "$BASE/future-uci.new" "$BASE/future-xray.new" "$BASE/xray.gz.new"
    rm -f "$RUNTIME/request.cfg" "$RUNTIME/request.json" "$RUNTIME/response.json"
    rm -f "$RUNTIME/uci/owrtremote" "$RUNTIME/uci/delta/owrtremote" "$RUNTIME/future.json" \
        "$RUNTIME/preview.error" "$RUNTIME/restart.error"
    sync
}

retire_stop() {
    # Fixed service only; the second name exists solely in isolated VM roots.
    service_name=${1:-owrt-remote-migration}
    case "$service_name" in
        owrt-remote-migration) init="$ROOT/etc/init.d/owrt-remote-migration" ;;
        owrt-migration-fixture) [ -n "$ROOT" ] || return 1; init=/etc/init.d/owrt-migration-fixture ;;
        *) return 1 ;;
    esac
    load && [ "$(phase)" = retired ] && retire_cleanup || return 1
    listing=$(ubus call service list "{\"name\":\"$service_name\"}" 2>/dev/null) || return 1
    command=$(printf '%s' "$listing" | jsonfilter -e "@[\"$service_name\"].instances.watchdog.command[1]" 2>/dev/null || true)
    # Never stop an unrelated service installed under the same name.
    [ -z "$command" ] || [ "$command" = "$SELF" ] || return 1
    [ ! -x "$init" ] || "$init" disable || return 1
    sync
    [ -n "$command" ] || return 0
    # Remove the procd registration, not just the PID: respawn must not bring
    # the retired polling loop back. Cleanup is durable before SIGTERM.
    ubus call service delete "{\"name\":\"$service_name\"}" >/dev/null 2>&1
}

working_profile() {
    if [ ! -s "$BASE/state.json" ] && [ -r "$BOOTSTRAP" ]; then sh "$BOOTSTRAP" working-profile; return; fi
    load || return 1
    case "$(phase)" in
        prepared|armed|rollback_pending|rolled_back) selected=previous ;;
        trial|commit_pending|committed) selected=future ;;
        *) return 1 ;;
    esac
    binary=$(cat "$BASE/binary.path")
    if [ "$selected" = previous ]; then valid_previous || return 1
    else valid_snapshot || return 1; fi
    [ "$(digest "$CONFIG")" = "$(digest "$BASE/$selected-uci")" ] &&
    [ "$(digest "$XRAY_CONFIG")" = "$(digest "$BASE/$selected-xray.json")" ] &&
    [ "$(digest "$ROOT$binary")" = "$(cat "$BASE/binary.sha256")" ] || return 1
    printf '%s\n' "$XRAY_CONFIG"
}

case "${1:-}" in
    status) [ ! -s "$BASE/state.json" ] || cat "$BASE/state.json" ;;
    working-profile) working_profile ;;
    prepare) lock && prepare "$2" "$3" || fail ;;
    step) lock && step || fail ;;
    recover) lock && recover "${2:-}" || fail ;;
    retire-stop) lock && retire_stop "${2:-owrt-remote-migration}" || fail ;;
    loop)
        while :; do
            if [ -s "$BASE/state.json" ] && [ "$(phase)" = retired ]; then
                sh "$SELF" retire-stop "${2:-owrt-remote-migration}" >/dev/null 2>&1 && exit 0
            else sh "$SELF" step >/dev/null 2>&1 || true; fi
            sleep 3
        done ;;
    *) exit 2 ;;
esac
