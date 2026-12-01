#!/bin/sh
# Read-only diagnostic. Only allowlisted fields go to stdout; no credentials.
set -u
umask 077
scratch=$(mktemp -d /tmp/owrt-panel-tls-diag.XXXXXX) || exit 1
trap 'rm -rf "$scratch"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
field() { jsonfilter -i "$1" -e "$2" 2>/dev/null || true; }
value() { printf '%s=%s\n' "$1" "${2:-unset}"; }
setting() { uci -q get "owrtremote.main.$1" 2>/dev/null || true; }
equal() { if cmp -s "$2" "$3"; then value "$1" yes; else value "$1" no; fi; }
config=$(setting xray_config); config=${config:-/etc/xray/owrt-remote-client.json}
binary=$(setting xray_bin); binary=${binary:-/usr/bin/xray}
value DEVICE_TIME "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
[ ! -r /etc/openwrt_release ] || sed -n "s/^DISTRIB_RELEASE='\([^']*\)'/OPENWRT_RELEASE=\1/p" /etc/openwrt_release
value PANEL_VERSION "$(cat /usr/share/owrt-remote/panel-version 2>/dev/null || true)"
for key in router_id enabled transport_security tls_server_name allow_insecure_transport vps_host vps_port wan_direct wan_interface; do
    value "UCI_$key" "$(setting "$key")"
done
value MIGRATION_PHASE "$(field /etc/owrt-remote/migration/state.json '@.phase')"
value BOOTSTRAP_PHASE "$(field /etc/owrt-remote/bootstrap/state.json '@.phase')"
for key in status installed_version version revision; do
    value "PANEL_UPDATE_$key" "$(field /tmp/owrt-remote-panel-update/status.json "@.$key")"
done
if [ -r /etc/owrt-remote/panel-update-backup/complete ]; then
    value PANEL_BACKUP present
    equal AGENT_MATCHES_BACKUP /usr/sbin/owrt-remote /etc/owrt-remote/panel-update-backup/usr/sbin/owrt-remote
fi
for file in /usr/sbin/owrt-remote /etc/owrt-remote/panel-update-backup/usr/sbin/owrt-remote; do
    if [ -r "$file" ]; then
        if grep -q tlsSettings "$file"; then value "TLS_RENDERER_$file" yes; else value "TLS_RENDERER_$file" no; fi
    fi
done
if [ -x "$binary" ]; then
    timeout 8 "$binary" version >"$scratch/version" 2>&1
    sed -n '/^Xray [0-9]/ {p;q;}' "$scratch/version"
    timeout 12 "$binary" run -test -config "$config" >"$scratch/validation" 2>&1
    value XRAY_CONFIG_TEST_RC "$?"
else value XRAY_BINARY missing; fi
ubus call service list '{"name":"owrt-remote"}' >"$scratch/procd" 2>/dev/null || true
for key in running pid exit_code; do
    value "PROCD_XRAY_$key" "$(field "$scratch/procd" "@[\"owrt-remote\"].instances.xray.$key")"
done
for tag in vps-interconn vps-ssh-interconn; do
    path="@.outbounds[@.tag=\"$tag\"]"
    for part in streamSettings.security streamSettings.tlsSettings.serverName streamSettings.tlsSettings.allowInsecure streamSettings.sockopt.interface streamSettings.sockopt.mark settings.address settings.port; do
        value "CONFIG_${tag}_$part" "$(field "$config" "$path.$part")"
    done
done
redirect=$(field "$config" '@.outbounds[@.tag="router-admin"].settings.redirect')
value ADMIN_REDIRECT "$redirect"
case "$redirect" in
    127.0.0.1:[0-9]*|localhost:[0-9]*)
        curl -q --noproxy '*' --connect-timeout 3 --max-time 5 --silent --output /dev/null \
            --write-out 'LOCAL_ADMIN_HTTP=%{http_code}\n' "http://$redirect/" 2>/dev/null
        value LOCAL_ADMIN_CURL_RC "$?" ;;
esac
host=$(field "$config" '@.outbounds[@.tag="vps-interconn"].settings.address')
port=$(field "$config" '@.outbounds[@.tag="vps-interconn"].settings.port')
sni=$(field "$config" '@.outbounds[@.tag="vps-interconn"].streamSettings.tlsSettings.serverName')
device=$(field "$config" '@.outbounds[@.tag="vps-interconn"].streamSettings.sockopt.interface')
case "$host|$port|$sni|$device" in
    *[!A-Za-z0-9._:\|\[\]-]*) value TLS_PROBE skipped_invalid_endpoint ;;
    *)
        if [ -n "$host" ] && [ -n "$port" ] && [ -n "$sni" ]; then
            set --
            [ -z "$device" ] || set -- --interface "$device"
            curl -q --noproxy '*' --proto '=https' --max-redirs 0 --connect-timeout 5 --max-time 12 \
                "$@" --connect-to "$sni:$port:$host:$port" --silent --output /dev/null \
                --write-out 'TLS_REMOTE_IP=%{remote_ip}\nTLS_TCP_SECONDS=%{time_connect}\nTLS_HANDSHAKE_SECONDS=%{time_appconnect}\nTLS_VERIFY_RESULT=%{ssl_verify_result}\n' \
                "https://$sni:$port/" 2>"$scratch/tls-error"
            value TLS_CURL_RC "$?"
        else value TLS_PROBE skipped_no_tls_endpoint; fi ;;
esac
for endpoint in / /tmp; do
    df -Pk "$endpoint" 2>/dev/null | awk 'END {print "FREE_KIB_" $6 "=" $4}'
done
awk '/^MemAvailable:/ {print "MEM_AVAILABLE_KIB=" $2}' /proc/meminfo
printf 'ROUTER_PANEL_TLS_READ_ONLY_DONE\n'
