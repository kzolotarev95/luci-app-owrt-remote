#!/bin/sh
# Temporary Hub-only TCP relay. Does not change UCI, nftables or routes.
set -u
umask 077
scratch='';child=''
cleanup() {
    if [ -n "$child" ];then kill "$child" 2>/dev/null || true;wait "$child" 2>/dev/null || true;fi
    case "$scratch" in /tmp/owrt-hub-bypass.*) rm -rf "$scratch";;esac
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
case "$(uci -q get owrtremote.main.hub_url)" in
    https://bronsvn.developer.li|https://bronsvn.developer.li/) ;;
    *) echo 'PROBE_STOPPED=wrong_hub';exit 1;;
esac
available=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
case "$available" in ''|*[!0-9]*) exit 1;;esac
echo "RAM_AVAILABLE_KIB=$available"
[ "$available" -ge 49152 ] || { echo 'PROBE_SKIPPED=insufficient_free_ram';exit 0; }
binary=$(uci -q get owrtremote.main.xray_bin)
case "$binary" in /tmp/owrt-xray/xray|/usr/bin/xray|/usr/local/bin/xray) ;;
    *) echo 'PROBE_STOPPED=unexpected_binary';exit 1;;esac
[ -x "$binary" ] && [ ! -L "$binary" ] || exit 1
device=$(ubus call network.interface.wan status | jsonfilter -e '@.l3_device')
case "$device" in ''|*[!A-Za-z0-9_.:-]*) echo 'PROBE_STOPPED=wan_device_missing';exit 1;;esac
ip -4 route show table main default dev "$device" | grep -q '^default' || {
    echo 'PROBE_STOPPED=no_physical_wan_default';exit 1;
}
scratch=$(mktemp -d /tmp/owrt-hub-bypass.XXXXXX) || exit 1
original=$(sha256sum /etc/xray/owrt-remote-client.json)
port=41991
if netstat -lnt 2>/dev/null | awk -v port=":$port" '$4 ~ (port "$") {found=1} END {exit !found}';then
    echo 'PROBE_STOPPED=temporary_port_busy';exit 1
fi
cat >"$scratch/config.json" <<JSON
{"log":{"loglevel":"warning","access":"none","error":""},"inbounds":[{"listen":"127.0.0.1","port":$port,"protocol":"http","settings":{}}],"outbounds":[{"protocol":"freedom","settings":{"redirect":"132.243.19.232:8444","finalRules":[{"action":"allow","network":"tcp","port":8444}]},"streamSettings":{"sockopt":{"mark":2097152,"interface":"$device"}}}]}
JSON
timeout 8 "$binary" run -test -config "$scratch/config.json" >"$scratch/validation" 2>&1 || {
    echo 'PROBE_STOPPED=temporary_config_invalid';exit 1;
}
timeout 15 "$binary" run -config "$scratch/config.json" >"$scratch/events" 2>&1 &
child=$!
sleep 1
kill -0 "$child" 2>/dev/null || { echo 'PROBE_STOPPED=temporary_process_failed';exit 1; }
curl -q --noproxy '' --proxy "http://127.0.0.1:$port" --proxytunnel --http1.1 \
    --proto '=https' --connect-timeout 4 --max-time 8 --silent --output /dev/null \
    --write-out 'BYPASS_TCP_SECONDS=%{time_connect}\nBYPASS_TLS_SECONDS=%{time_appconnect}\nBYPASS_VERIFY_RESULT=%{ssl_verify_result}\n' \
    https://bronsvn.developer.li:8444/ >"$scratch/metrics" 2>"$scratch/curl.error"
echo "BYPASS_CURL_RC=$?"
cat "$scratch/metrics"
for pair in 'TLS:certificate|handshake|tls' 'NETWORK:no such device|no route|network is unreachable|connection refused|timed out|i/o timeout';do
    label=${pair%%:*};pattern=${pair#*:}
    number=$(grep -Eic "$pattern" "$scratch/events" 2>/dev/null || true)
    echo "BYPASS_EVENT_$label=${number:-0}"
done
if [ "$original" = "$(sha256sum /etc/xray/owrt-remote-client.json)" ];then
    echo 'WORKING_ROUTER_CONFIG=unchanged'
else echo 'WORKING_ROUTER_CONFIG=changed_outside_probe';fi
echo 'PROBE_FINISHED=temporary_process_will_be_removed'
