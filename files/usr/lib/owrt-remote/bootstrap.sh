#!/bin/sh
# First-agent bridge journal. Called only by the signed, pinned SSH installer.
# It changes the Heartbeat credential, never the working reverse transport.
set -eu
umask 077
ROOT=${OWRT_MIGRATION_ROOT:-}
BASE="$ROOT/etc/owrt-remote/bootstrap"
RUNTIME="$ROOT/tmp/owrt-remote-bootstrap"
CONFIG="$ROOT/etc/config/owrtremote"
XRAY_CONFIG="$ROOT/etc/xray/owrt-remote-client.json"
MIGRATION="$ROOT/usr/lib/owrt-remote/migration.sh"
JOURNAL="$ROOT/etc/owrt-remote/migration/state.json"
UCIBIN=${OWRT_MIGRATION_UCI:-uci}

field() { jsonfilter -i "$1" -e "@.$2" 2>/dev/null; }
digest() { sha256sum "$1" | awk '{print $1}'; }
hex() { [ "${#1}" = "$2" ] && case "$1" in *[!a-f0-9]*) return 1;; esac; }
get() { "$UCIBIN" -c "$ROOT/etc/config" -q get "owrtremote.main.$1"; }
private() {
    [ ! -L "$1" ] || return 1
    mkdir -p "$1" && [ "$(ls -nd "$1" | awk '{print $3}')" = "$(id -u)" ] && chmod 700 "$1"
}
lock() {
    private "$BASE" && private "$RUNTIME" || return 1
    [ ! -L "$RUNTIME/lock" ] || return 1
    exec 9>"$RUNTIME/lock"
    flock -n 9
}
valid() {
    [ -s "$BASE/ready.json" ] && [ ! -L "$BASE/ready.json" ] || return 1
    for name in bridge-uci previous-xray.json xray.gz binary.path binary.sha256 future.json inventory.sha256; do
        [ -f "$BASE/$name" ] && [ ! -L "$BASE/$name" ] || return 1
    done
    (cd "$BASE"; sha256sum -c inventory.sha256 >/dev/null 2>&1) || return 1
    operation=$(field "$BASE/ready.json" operation)
    source_sha=$(field "$BASE/ready.json" source_sha256)
    future_sha=$(field "$BASE/ready.json" future_sha256)
    router_id=$(field "$BASE/ready.json" router_id)
    hex "$operation" 32 && hex "$source_sha" 64 && hex "$future_sha" 64 || return 1
    [ "$router_id" = "$(get router_id)" ] && [ "$(digest "$BASE/future.json")" = "$future_sha" ] || return 1
    binary=$(cat "$BASE/binary.path")
    case "$binary" in /tmp/owrt-xray/xray|/usr/bin/xray|/usr/local/bin/xray) ;; *) return 1;; esac
}
recover() {
    valid || return 1
    # Never overwrite a profile already owned by the two-phase journal.
    [ ! -s "$JOURNAL" ] || return 0
    [ ! -L "$CONFIG" ] && [ ! -L "$XRAY_CONFIG" ] && [ ! -L "$ROOT$binary" ] || return 1
    current=$(digest "$CONFIG")
    [ "$current" = "$source_sha" ] || [ "$current" = "$(digest "$BASE/bridge-uci")" ] || return 1
    if [ ! -x "$ROOT$binary" ] || [ "$(digest "$ROOT$binary")" != "$(cat "$BASE/binary.sha256")" ]; then
        mkdir -p "$(dirname "$ROOT$binary")"
        gzip -dc "$BASE/xray.gz" >"$ROOT$binary.bootstrap-new"
        [ "$(digest "$ROOT$binary.bootstrap-new")" = "$(cat "$BASE/binary.sha256")" ] || return 1
        chmod 755 "$ROOT$binary.bootstrap-new" && mv -f "$ROOT$binary.bootstrap-new" "$ROOT$binary"
    fi
    if [ "$current" != "$(digest "$BASE/bridge-uci")" ]; then
        cp "$BASE/bridge-uci" "$CONFIG.bootstrap-new" && chmod 600 "$CONFIG.bootstrap-new" && mv -f "$CONFIG.bootstrap-new" "$CONFIG"
    fi
    if [ "$(digest "$XRAY_CONFIG")" != "$(digest "$BASE/previous-xray.json")" ]; then return 1; fi
    sync
}
working() {
    valid || return 1
    [ ! -s "$JOURNAL" ] && [ "$(digest "$CONFIG")" = "$(digest "$BASE/bridge-uci")" ] &&
        [ "$(digest "$XRAY_CONFIG")" = "$(digest "$BASE/previous-xray.json")" ] &&
        [ -x "$ROOT$binary" ] && [ "$(digest "$ROOT$binary")" = "$(cat "$BASE/binary.sha256")" ] || return 1
    printf '%s\n' "$XRAY_CONFIG"
}
save() {
    bridge=$1; bridge_sha=$2; future=$3; future_sha=$4
    hex "$bridge_sha" 64 && hex "$future_sha" 64 || return 1
    for file in "$bridge" "$future"; do
        [ -f "$file" ] && [ ! -L "$file" ] && [ "$(wc -c <"$file")" -le 16384 ] || return 1
    done
    [ "$(digest "$bridge")" = "$bridge_sha" ] && [ "$(digest "$future")" = "$future_sha" ] || return 1
    if [ -s "$BASE/ready.json" ]; then
        valid && [ "$(field "$bridge" operation)" = "$operation" ] &&
            [ "$(digest "$future")" = "$future_sha" ]
        return $?
    fi
    [ ! -s "$JOURNAL" ] && [ ! -e "$BASE/clearing.json" ] || return 1
    # Do not silently discard or merge unsaved edits from another LuCI/UCI
    # session when deriving the private bridge profile from its on-disk file.
    pending=$("$UCIBIN" -c "$ROOT/etc/config" changes owrtremote) || return 1
    [ -z "$pending" ] || return 1
    operation=$(field "$bridge" operation); router_id=$(field "$bridge" router_id)
    token=$(field "$bridge" hub_token); hub_url=$(field "$bridge" hub_url)
    hex "$operation" 32 && hex "$token" 64 || return 1
    [ "$(field "$bridge" schema)" = 1 ] && [ "$(field "$future" schema)" = 1 ] &&
        [ "$router_id" = "$(get router_id)" ] && [ "$router_id" = "$(field "$future" router_id)" ] &&
        [ "$operation" = "$(field "$future" operation)" ] && [ "$token" != "$(field "$future" hub_token)" ] &&
        [ "$(field "$bridge" vless_uuid)" = "$(get vless_uuid)" ] &&
        [ "$(field "$bridge" ssh_vless_uuid)" = "$(get ssh_vless_uuid)" ] || return 1
    printf '%s\n' "$router_id" | LC_ALL=C grep -Eq '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$' || return 1
    printf '%s\n' "$hub_url" | LC_ALL=C grep -Eq '^https://[A-Za-z0-9][A-Za-z0-9.-]*(:[0-9]{1,5})?$' || return 1
    [ "$hub_url" = "$(field "$future" hub_url)" ] || return 1
    [ ! -L "$CONFIG" ] && [ ! -L "$XRAY_CONFIG" ] && [ -s "$XRAY_CONFIG" ] || return 1
    binary=$(get xray_bin)
    case "$binary" in /tmp/owrt-xray/xray|/usr/bin/xray|/usr/local/bin/xray) ;; *) return 1;; esac
    [ "$(get xray_config)" = /etc/xray/owrt-remote-client.json ] &&
        [ -x "$ROOT$binary" ] && [ ! -L "$ROOT$binary" ] || return 1
    timeout 10 "$ROOT$binary" version >"$RUNTIME/version" 2>&1 && grep -q '^Xray ' "$RUNTIME/version" || return 1
    security=$(jsonfilter -i "$XRAY_CONFIG" -e '@.outbounds[*].streamSettings.security' | sort -u)
    case "$security" in none|tls) ;; *) return 1;; esac
    available=$(df -Pk "$BASE" | awk 'END {print $4}')
    needed=$(( $(wc -c <"$ROOT$binary") / 1024 + 512 ))
    # Reuse the verified persistent boot copy. Recompressing a 35 MiB running
    # binary on a small CPU is slow and asking for its uncompressed size on
    # Flash wrongly rejects devices which already have a valid boot cache.
    cached=''
    binary_sha=$(digest "$ROOT$binary")
    binary_size=$(wc -c <"$ROOT$binary")
    [ "$binary_size" -gt 0 ] && [ "$binary_size" -le 67108864 ] || return 1
    for candidate in "$ROOT"/overlay/owrt-remote/xray-cache/*."$binary_sha".gz "$ROOT"/etc/owrt-remote/xray-cache/*."$binary_sha".gz; do
        [ -f "$candidate" ] && [ ! -L "$candidate" ] && [ "$(wc -c <"$candidate")" -le 16777216 ] || continue
        timeout 15 gzip -t "$candidate" 2>/dev/null || continue
        [ "$(timeout 15 gzip -dc "$candidate" | head -c "$((binary_size+1))" | sha256sum | awk '{print $1}')" = "$binary_sha" ] || continue
        cached="$candidate"
        needed=$(( $(wc -c <"$candidate") / 1024 + 512 ))
        break
    done
    [ ! -L "$BASE/xray.gz.new" ] || return 1
    rm -f "$BASE/xray.gz.new"
    linked=0
    if [ -n "$cached" ] && ln "$cached" "$BASE/xray.gz.new" 2>/dev/null; then linked=1; needed=512; fi
    [ "$available" -gt "$needed" ] || return 1
    source_sha=$(digest "$CONFIG")
    mkdir -p "$RUNTIME/uci/delta"
    cp "$CONFIG" "$RUNTIME/uci/owrtremote"
    "$UCIBIN" -c "$RUNTIME/uci" -t "$RUNTIME/uci/delta" set "owrtremote.main.hub_token=$token"
    "$UCIBIN" -c "$RUNTIME/uci" -t "$RUNTIME/uci/delta" set "owrtremote.main.hub_url=$hub_url"
    "$UCIBIN" -c "$RUNTIME/uci" -t "$RUNTIME/uci/delta" set "owrtremote.main.transport_security=$security"
    insecure=0; [ "$security" != none ] || insecure=1
    "$UCIBIN" -c "$RUNTIME/uci" -t "$RUNTIME/uci/delta" set "owrtremote.main.allow_insecure_transport=$insecure"
    "$UCIBIN" -c "$RUNTIME/uci" -t "$RUNTIME/uci/delta" commit owrtremote
    cp "$RUNTIME/uci/owrtremote" "$BASE/bridge-uci"
    cp "$XRAY_CONFIG" "$BASE/previous-xray.json"
    cp "$future" "$BASE/future.json"
    printf '%s\n' "$binary_sha" >"$BASE/binary.sha256"
    printf '%s\n' "$binary" >"$BASE/binary.path"
    if [ "$linked" = 1 ]; then :
    elif [ -n "$cached" ]; then cp "$cached" "$BASE/xray.gz.new" || return 1
    else gzip -c "$ROOT$binary" >"$BASE/xray.gz.new" || return 1; fi
    gzip -t "$BASE/xray.gz.new" &&
        [ "$(gzip -dc "$BASE/xray.gz.new" | sha256sum | awk '{print $1}')" = "$(cat "$BASE/binary.sha256")" ] &&
        mv -f "$BASE/xray.gz.new" "$BASE/xray.gz" || return 1
    (cd "$BASE"; sha256sum bridge-uci previous-xray.json future.json xray.gz binary.path binary.sha256 >inventory.sha256)
    printf '{"schema":1,"operation":"%s","router_id":"%s","source_sha256":"%s","future_sha256":"%s"}\n' \
        "$operation" "$router_id" "$source_sha" "$future_sha" >"$BASE/ready.new"
    mv -f "$BASE/ready.new" "$BASE/ready.json"
    sync
}
clear() {
    metadata="$BASE/clearing.json"
    if [ -s "$BASE/ready.json" ]; then metadata="$BASE/ready.json"; fi
    [ -s "$metadata" ] || return 0
    [ -s "$JOURNAL" ] && [ "$(field "$JOURNAL" id)" = "$(field "$metadata" operation)" ] &&
        [ "$(field "$JOURNAL" profile_sha256)" = "$(field "$metadata" future_sha256)" ] || return 1
    if [ "$metadata" != "$BASE/clearing.json" ]; then mv -f "$metadata" "$BASE/clearing.json"; sync; fi
    rm -f "$BASE/bridge-uci" "$BASE/previous-xray.json" "$BASE/future.json" "$BASE/xray.gz" \
        "$BASE/binary.path" "$BASE/binary.sha256" "$BASE/inventory.sha256" "$BASE/ready.new" \
        "$BASE/agent-inventory" "$BASE/agent-signature" "$BASE/agent-public-key.pem"
    rm -f "$BASE/clearing.json"
    rm -f "$RUNTIME/uci/owrtremote" "$RUNTIME/uci/delta/owrtremote" "$RUNTIME/version" "$RUNTIME/agent-inventory"
    sync
}
finish() {
    valid || return 1
    if [ ! -s "$JOURNAL" ]; then
        if [ -e "$BASE/agent-inventory" ]; then
            # Power can fail after replacing the agent but before the other
            # assets. Protocol=1 alone cannot authorize an incomplete install.
            openssl pkeyutl -verify -pubin -inkey "$BASE/agent-public-key.pem" -rawin \
                -in "$BASE/agent-inventory" -sigfile "$BASE/agent-signature" >/dev/null 2>&1 || return 1
            sed '1,3d' "$BASE/agent-inventory" >"$RUNTIME/agent-inventory"
            while read -r hash mode path extra; do
                hex "$hash" 64 && [ -z "$extra" ] || return 1
                case "$path" in ''|/*|*..*|*[!A-Za-z0-9_./-]*) return 1;; esac
                [ ! -L "$ROOT/$path" ] && [ "$(digest "$ROOT/$path")" = "$hash" ] || return 1
            done <"$RUNTIME/agent-inventory"
        fi
        recover && [ "$("$ROOT/usr/sbin/owrt-remote" migration-protocol)" = 1 ] &&
            sh "$MIGRATION" prepare "$BASE/future.json" "$future_sha" || return 1
    fi
    clear
}

install_asset() {
    target="$ROOT/$1"
    [ ! -L "$target" ] && [ ! -L "$target.bootstrap-new" ] || return 1
    mkdir -p "$(dirname "$target")"
    cp "$stage/files/$1" "$target.bootstrap-new" && chmod "$2" "$target.bootstrap-new" &&
        mv -f "$target.bootstrap-new" "$target"
}
release_install_lock() {
    [ "${install_locked:-0}" = 0 ] || { rm -f "$panel_lock/pid"; rmdir "$panel_lock"; }
}
install_bundle() {
    stage=$1
    case "$stage" in "$ROOT"/tmp/owrt-fleet-*) ;; *) return 1;; esac
    [ -d "$stage" ] && [ ! -L "$stage" ] && [ -s "$stage/manifest" ] || return 1
    [ "$(wc -c <"$stage/manifest")" -le 16384 ] &&
        [ "$(sed -n '1p' "$stage/manifest")" = 'OWRT_ROUTER_UPDATE 1' ] || return 1
    openssl pkeyutl -verify -pubin -inkey "$stage/public-key.pem" -rawin \
        -in "$stage/manifest" -sigfile "$stage/manifest.sig" >/dev/null 2>&1 || return 1
    if [ -e "$ROOT/etc/owrt-remote/panel-update-public-key.pem" ]; then
        openssl pkey -pubin -in "$ROOT/etc/owrt-remote/panel-update-public-key.pem" -outform DER -out "$stage/installed-key.der" 2>/dev/null
        openssl pkey -pubin -in "$stage/public-key.pem" -outform DER -out "$stage/staged-key.der" 2>/dev/null
        cmp "$stage/installed-key.der" "$stage/staged-key.der" >/dev/null || return 1
    fi
    sed '1,3d' "$stage/manifest" >"$stage/inventory"
    # paths is the exact allowlist assembled by the verified Hub, not a script.
    [ "$(wc -l <"$stage/paths")" = "$(wc -l <"$stage/inventory")" ] || return 1
    while read -r hash mode path extra; do
        hex "$hash" 64 && [ -z "$extra" ] || return 1
        case "$path" in ''|/*|*..*|*[!A-Za-z0-9_./-]*) return 1;; esac
        case "$mode" in 0644|0755) ;; *) return 1;; esac
        grep -Fxq "$path" "$stage/paths" && [ ! -L "$stage/files/$path" ] &&
            [ "$(digest "$stage/files/$path")" = "$hash" ] || return 1
        case "$path" in *.sh|usr/sbin/owrt-remote|etc/init.d/*|www/cgi-bin/owrt-remote) sh -n "$stage/files/$path";; esac
    done <"$stage/inventory"
    expected=$(cat "$stage/future.sha256"); bridge_hash=$(cat "$stage/bridge.sha256")
    hex "$expected" 64 && hex "$bridge_hash" 64 && [ "$(digest "$stage/future.json")" = "$expected" ] &&
        [ "$(digest "$stage/bridge.json")" = "$bridge_hash" ] || return 1
    [ "$(field "$stage/future.json" router_id)" = "$(get router_id)" ] || return 1
    if [ ! -s "$JOURNAL" ]; then
        [ "$(field "$stage/bridge.json" router_id)" = "$(get router_id)" ] &&
            [ "$(field "$stage/bridge.json" vless_uuid)" = "$(get vless_uuid)" ] &&
            [ "$(field "$stage/bridge.json" ssh_vless_uuid)" = "$(get ssh_vless_uuid)" ] || return 1
    fi
    # Share the existing updater's lock protocol before the first live copy.
    mkdir -p "$ROOT/tmp/owrt-remote-panel-update"
    panel_lock="$ROOT/tmp/owrt-remote-panel-update/lock"
    install_locked=0
    if ! mkdir "$panel_lock" 2>/dev/null; then
        old_pid=$(cat "$panel_lock/pid" 2>/dev/null || true)
        case "$old_pid" in ''|*[!0-9]*) return 1;; esac
        ! kill -0 "$old_pid" 2>/dev/null || return 1
        rm -f "$panel_lock/pid"; rmdir "$panel_lock"; mkdir "$panel_lock"
    fi
    install_locked=1
    printf '%s\n' "$$" >"$panel_lock/pid"
    trap release_install_lock EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    if [ -s "$JOURNAL" ]; then
        # Retrying after a lost SSH reply must not replace an armed/trial agent.
        [ "$(field "$JOURNAL" id)" = "$(field "$stage/future.json" operation)" ] &&
            [ "$(field "$JOURNAL" profile_sha256)" = "$expected" ] || return 1
        while read -r hash mode path extra; do [ "$(digest "$ROOT/$path")" = "$hash" ] || return 1; done <"$stage/inventory"
    else
        install_asset usr/lib/owrt-remote/bootstrap.sh 0644
        install_asset usr/lib/owrt-remote/migration.sh 0644
        install_asset etc/init.d/owrt-remote-migration 0755
        "$ROOT/etc/init.d/owrt-remote-migration" enable
        # Seal a boot-recoverable bridge BEFORE changing UCI or the agent.
        sh "$ROOT/usr/lib/owrt-remote/bootstrap.sh" save "$stage/bridge.json" "$(cat "$stage/bridge.sha256")" "$stage/future.json" "$expected"
        # Persist the signed completeness barrier before replacing the agent.
        # A partial inventory write also blocks finish until a trusted retry.
        cp "$stage/manifest" "$BASE/agent-inventory"
        cp "$stage/manifest.sig" "$BASE/agent-signature"
        cp "$stage/public-key.pem" "$BASE/agent-public-key.pem"
        sync
        sh "$ROOT/usr/lib/owrt-remote/bootstrap.sh" recover
        install_asset usr/sbin/owrt-remote 0755
        while read -r hash mode path extra; do
            case "$path" in usr/lib/owrt-remote/bootstrap.sh|usr/lib/owrt-remote/migration.sh|etc/init.d/owrt-remote-migration|usr/sbin/owrt-remote) continue;; esac
            install_asset "$path" "$mode"
        done <"$stage/inventory"
        mkdir -p "$ROOT/etc/owrt-remote"
        cp "$stage/public-key.pem" "$ROOT/etc/owrt-remote/panel-update-public-key.pem.bootstrap-new"
        chmod 0644 "$ROOT/etc/owrt-remote/panel-update-public-key.pem.bootstrap-new"
        mv -f "$ROOT/etc/owrt-remote/panel-update-public-key.pem.bootstrap-new" "$ROOT/etc/owrt-remote/panel-update-public-key.pem"
        sync
        sh "$ROOT/usr/lib/owrt-remote/bootstrap.sh" finish
    fi
    "$ROOT/etc/init.d/owrt-remote-migration" enable
    # A retry must not run startup recovery against the already polling
    # watchdog's nonblocking lock. Keep that independent instance alive.
    watchdog=$(ubus call service list '{"name":"owrt-remote-migration"}' | jsonfilter -e '@["owrt-remote-migration"].instances.watchdog.running' 2>/dev/null || true)
    [ "$watchdog" = true ] || "$ROOT/etc/init.d/owrt-remote-migration" start
    # Reload only Heartbeat. The running Xray/SSH stream stays untouched.
    pid=$(ubus call service list '{"name":"owrt-remote"}' | jsonfilter -e '@["owrt-remote"].instances.heartbeat.pid' 2>/dev/null || true)
    ubus call service add '{"name":"owrt-remote","instances":{"heartbeat":{"command":["/usr/sbin/owrt-remote","heartbeat-loop"],"env":{"OWRT_REMOTE_SERVICE_LOG":"1"},"respawn":["3600","5","5"],"stdout":false,"stderr":false}}}' >/dev/null
    case "$pid" in ''|*[!0-9]*) ;; *)
        case "$(tr '\000' ' ' <"/proc/$pid/cmdline" 2>/dev/null || true)" in
            *'/usr/sbin/owrt-remote heartbeat-loop'*) kill "$pid" 2>/dev/null || true;;
        esac ;;
    esac
    printf 'OWRT_FLEET_PREPARED\n'
}

case "${1:-}" in
    install) install_bundle "$2" ;;
    save) lock && save "$2" "$3" "$4" "$5" ;;
    recover) lock && recover ;;
    working-profile) working ;;
    finish) lock && finish ;;
    clear) lock && clear ;;
    *) exit 2 ;;
esac
