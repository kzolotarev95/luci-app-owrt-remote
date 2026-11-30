#!/usr/bin/env python3
"""Classify one rearm failure without changing router/service/campaign state."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

APP=Path('/opt/owrt-remote');STATE=Path('/var/lib/owrt-remote')
PROBE=r'''set +e
umask 077
base=/etc/owrt-remote/migration
run=/tmp/owrt-remote-migration
scratch=$(mktemp -d /tmp/owrt-recovery-read.XXXXXX) || exit 1
trap 'rm -rf "$scratch"' EXIT HUP INT TERM
cat >"$scratch/expected.json"
field() { jsonfilter -i "$1" -e "@.$2" 2>/dev/null; }
digest() { sha256sum "$1" | awk '{print $1}'; }
clock() { awk '{printf "%.0f",$1*1000}' /proc/uptime; }
check() {
  name=$1;shift;start=$(clock)
  "$@" >"$scratch/check.out" 2>"$scratch/check.error";code=$?
  elapsed=$(( $(clock)-start ))
  printf 'CHECK_%s=%s; elapsed_ms=%s\n' "$name" "$code" "$elapsed"
}
equal() { [ "$1" = "$2" ]; }
printf 'DEVICE_PHASE=%s\n' "$(field "$base/state.json" phase)"
check HELPER equal "$(digest /usr/lib/owrt-remote/migration.sh)" "$(field "$scratch/expected.json" helper_sha256)"
check OPERATION equal "$(field "$base/state.json" id)" "$(field "$scratch/expected.json" operation)"
check PROFILE equal "$(digest "$base/profile.json")" "$(field "$scratch/expected.json" profile_sha256)"
check PREVIOUS_UCI equal "$(digest /etc/config/owrtremote)" "$(digest "$base/previous-uci")"
check PREVIOUS_JSON equal "$(digest /etc/xray/owrt-remote-client.json)" "$(digest "$base/previous-xray.json")"
check PREVIOUS_INVENTORY sh -c 'cd /etc/owrt-remote/migration && sha256sum -c previous.sha256'
check FUTURE_INVENTORY sh -c 'cd /etc/owrt-remote/migration && sha256sum -c future.sha256'
check WORKING_PROFILE timeout 90 sh /usr/lib/owrt-remote/migration.sh working-profile
stop=$(field "$base/state.json" intentional_stop)
case "$stop" in true) check STOPPED_MARKER test -e /etc/owrt-remote/control/stopped;;false) check STOPPED_MARKER test ! -e /etc/owrt-remote/control/stopped;;*)printf 'CHECK_STOPPED_MARKER=invalid\n';;esac
printf 'UCI_PENDING_LINES=';uci changes owrtremote 2>/dev/null | wc -l
if [ -L "$run/lock" ] || [ -L "$base/state.json" ];then printf 'RECOVERY_LOCK=unsafe\n'
elif [ -e "$run/lock" ];then
  (exec 9<"$run/lock";deadline=$(( $(awk '{print int($1)}' /proc/uptime)+5 ));
   while ! flock -n 9;do
     [ "$(awk '{print int($1)}' /proc/uptime)" -lt "$deadline" ] || { printf 'RECOVERY_LOCK=busy\n';exit 0; }
     sleep 1
   done;printf 'RECOVERY_LOCK=available\n')
else printf 'RECOVERY_LOCK=missing\n';fi
printf 'FLEET_RECOVERY_ROUTER_READONLY_OK\n'
'''


def ssh_reason(result):
    error=result.stderr.decode('utf8','replace').lower()
    if not result.returncode:return 'connected'
    if 'permission denied' in error:return 'authentication_rejected'
    if 'host key verification failed' in error:return 'host_key_rejected'
    if 'ssh_askpass' in error:return 'askpass_failed'
    if 'connection refused' in error or 'timed out' in error:return 'connection_failed'
    return 'remote_check_failed'


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--router-id',default='main');args=parser.parse_args()
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}',args.router_id):raise ValueError('Invalid router ID')
    os.umask(0o077);sys.path.insert(0,str(APP))
    from hub_fleet_bootstrap import PinnedSSH,Payload
    from cryptography.fernet import Fernet
    fleet=STATE/'security-migration';state=json.loads((fleet/'state.json').read_bytes())
    if state.get('phase') not in {'recovering','failed','preparing'}:raise ValueError('Trial must not be active during this check')
    node=state['nodes'][args.router_id]
    print(json.dumps({'router_id':args.router_id,'campaign_phase':state['phase'],'node_phase':node['phase']},ensure_ascii=False),flush=True)
    conn=sqlite3.connect((STATE/'hub.db').as_uri()+'?mode=ro',uri=True);conn.row_factory=sqlite3.Row
    try:row=dict(conn.execute('select * from routers where id=?',(args.router_id,)).fetchone())
    finally:conn.close()
    access=json.loads(Fernet((fleet/'access.key').read_bytes()).decrypt((fleet/'access.fernet').read_bytes())).get(args.router_id)
    if not access or access['expires']<=time.time():
        print('CONFIRMED_ACCESS=missing_or_expired');return
    print('CONFIRMED_ACCESS=present',flush=True)
    pin=next(ast.literal_eval(item.value) for item in ast.parse((APP/'owrt-remote-hub.py').read_bytes()).body
             if isinstance(item,ast.Assign) and any(isinstance(target,ast.Name) and target.id=='HUB_ROUTER_MANIFEST_SHA256' for target in item.targets))
    payload=Payload.load(fleet/'router-payload',pin,(APP/'update-public-key.pem').read_bytes())
    expected=json.dumps({'operation':node['op'],'profile_sha256':node['profile_sha256'],
                         'helper_sha256':hashlib.sha256(payload.files['usr/lib/owrt-remote/migration.sh']).hexdigest()}).encode()
    def run(command,**options):
        result=subprocess.run(command,**options)
        print('PINNED_SSH='+ssh_reason(result)+'; rc='+str(result.returncode),flush=True)
        return result
    client=PinnedSSH(row,node,access,Path('/run/owrt-remote-fleet-diagnostics'),run=run)
    with client.session() as execute:output=execute(PROBE,expected,145)
    if len(output)>8192:raise ValueError('Diagnostic output exceeded bound')
    for line in output.decode('ascii','replace').splitlines():
        if re.fullmatch(r'(?:CHECK_[A-Z_]+=[0-9]+; elapsed_ms=[0-9]+|[A-Z_]+=[A-Za-z0-9_]+|FLEET_RECOVERY_ROUTER_READONLY_OK)',line):
            print(line,flush=True)


if __name__=='__main__':
    try:main()
    except Exception as error:
        print('RECOVERY_DIAGNOSTIC_FAILED='+type(error).__name__,file=sys.stderr);raise SystemExit(1)
