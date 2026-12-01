#!/bin/sh
# Temporary TCP segmentation comparison for the Hub TLS listener only.
set -eu
[ "$(id -u)" = 0 ] || { echo 'Run on the VPS as root';exit 1; }
command -v systemctl >/dev/null && command -v systemd-run >/dev/null && command -v nft >/dev/null && command -v flock >/dev/null || {
    echo 'MSS_PROBE_STOPPED=required_vps_tools_missing';exit 1;
}
ip -o -4 addr show scope global | grep -Fq '132.243.19.232/' || {
    echo 'MSS_PROBE_STOPPED=wrong_vps';exit 1;
}
python3 - <<'PY'
import json,re,subprocess
from pathlib import Path
pid=subprocess.check_output(['systemctl','show','owrt-remote-xray','--property=MainPID','--value'],text=True).strip()
assert pid.isdecimal() and int(pid)>1,'Hub Xray is not running'
owners=subprocess.check_output(['ss','-H','-ltnp','sport = :8444'],text=True)
assert set(re.findall(r'pid=([0-9]+)',owners))=={pid},'TLS port has another owner'
config=json.loads(Path('/etc/xray/owrt-remote.json').read_bytes())
listeners=[i for i in config.get('inbounds',[]) if i.get('port')==8444]
assert len(listeners)==1 and listeners[0].get('protocol')=='vless' and listeners[0].get('streamSettings',{}).get('security')=='tls','Expected Hub TLS listener on 8444'
print('HUB_TLS_PORT_OWNER=verified')
PY
umask 077
exec 9>/run/lock/owrt-hub-mss-probe.lock
flock -n 9 || { echo 'MSS_PROBE_STOPPED=another_probe_starting';exit 1; }
# Cancel this probe's earlier timers before renewing its five-minute window.
# Otherwise an earlier timer could delete the replacement rules prematurely.
old_units=$(systemctl list-units --all --type=timer --type=service --plain --no-legend 'owrt-hub-mss-cleanup-*' | awk '{print $1}')
for old_unit in $old_units; do
    case "$old_unit" in
        owrt-hub-mss-cleanup-*.timer|owrt-hub-mss-cleanup-*.service)
            systemctl stop "$old_unit" ;;
        *) echo 'MSS_PROBE_STOPPED=unexpected_cleanup_unit';exit 1 ;;
    esac
done
if nft list table inet owrt_hub_mss_probe >/dev/null 2>&1;then
    nft delete table inet owrt_hub_mss_probe
    echo 'MSS_PREVIOUS_PROBE=removed'
fi
unit=owrt-hub-mss-cleanup-$(date +%s)-$$
nft_binary=$(command -v nft)
systemd-run --quiet --collect --unit="$unit" --on-active=300s \
    "$(command -v flock)" /run/lock/owrt-hub-mss-probe.lock \
    "$nft_binary" delete table inet owrt_hub_mss_probe
if ! nft -f - <<'NFT'
table inet owrt_hub_mss_probe {
 chain syn_in {
  type filter hook prerouting priority mangle; policy accept;
  tcp dport 8444 tcp flags & (syn | rst) == syn tcp option maxseg size set 1200
 }
 chain syn_out {
  type filter hook output priority mangle; policy accept;
  tcp sport 8444 tcp flags & (syn | rst) == syn tcp option maxseg size set 1200
 }
}
NFT
then
    echo 'MSS_PROBE_FAILED=rules_not_applied';exit 1
fi
echo 'MSS_PROBE_ACTIVE=1200; port=8444; automatic_removal=5_minutes'
echo 'No UCI, keys, router profiles or Xray configuration changed.'
echo 'Repeat the physical-router TLS test now; existing TCP connections keep their negotiated MSS.'
echo 'Manual cleanup: nft delete table inet owrt_hub_mss_probe'
nft list table inet owrt_hub_mss_probe
