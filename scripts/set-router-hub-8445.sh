#!/bin/sh
# Apply only after the VPS has accepted this router's existing identities on 8445.
set -eu
[ -r /etc/openwrt_release ] && command -v uci >/dev/null || { echo 'STOP: OpenWrt required'; exit 1; }
[ -x /etc/init.d/owrt-remote ] || { echo 'STOP: Hub agent is missing'; exit 1; }
[ "$(uci -q get owrtremote.main.transport_security)" = tls ] || { echo 'STOP: TLS profile required'; exit 1; }
[ -z "$(uci -q changes owrtremote)" ] || { echo 'STOP: unsaved owrtremote changes'; exit 1; }
old="$(uci -q get owrtremote.main.vps_port)"
case "$old" in ''|*[!0-9]*) echo 'STOP: invalid current port'; exit 1;; esac
if [ "$old" = 8445 ]; then echo 'ROUTER_PORT=8445; already configured'; exit 0; fi
umask 077
backup="/root/owrt-hub-8445-before-$(date +%Y%m%d-%H%M%S)-$$"
mkdir "$backup"
cp -p /etc/config/owrtremote "$backup/owrtremote"
if [ -r /etc/xray/owrt-remote-client.json ]; then cp -p /etc/xray/owrt-remote-client.json "$backup/xray.json"; fi
echo "ROUTER_8445_BACKUP=$backup"
applied=0
restore_on_failure() {
    code=$?
    trap - EXIT HUP INT TERM
    if [ "$applied" = 0 ]; then
        cp -p "$backup/owrtremote" /etc/config/owrtremote
        if [ -f "$backup/xray.json" ]; then cp -p "$backup/xray.json" /etc/xray/owrt-remote-client.json; fi
        /etc/init.d/owrt-remote restart || true
        echo 'ROUTER_PORT_CHANGE_FAILED; previous settings restored'
    fi
    exit "$code"
}
trap restore_on_failure EXIT
trap 'exit 1' HUP INT TERM
uci set owrtremote.main.vps_port=8445
uci commit owrtremote
/etc/init.d/owrt-remote restart
applied=1
printf 'ROUTER_PORT=8445; keys and TLS preserved; verify admin and SSH through Hub\n'
printf 'ROLLBACK: cp -p %s/owrtremote /etc/config/owrtremote && /etc/init.d/owrt-remote restart\n' "$backup"
