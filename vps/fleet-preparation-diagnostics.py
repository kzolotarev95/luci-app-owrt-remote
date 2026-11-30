#!/usr/bin/env python3
"""Read-only preparation probe using the owner's already confirmed SSH access."""
import argparse
import ast
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sqlite3
import time

ROOT=Path('/opt/owrt-remote');STATE=Path('/var/lib/owrt-remote')
PROBE=r'''set +e
printf 'ROUTER_ID='; uci -q get owrtremote.main.router_id
printf 'OPENWRT_RELEASE='; (. /etc/openwrt_release; printf '%s\n' "$DISTRIB_RELEASE")
for tool in openssl flock timeout curl jsonfilter gzip sha256sum tar; do
  if command -v "$tool" >/dev/null 2>&1; then printf 'TOOL_%s=present\n' "$tool"; else printf 'TOOL_%s=missing\n' "$tool"; fi
done
bin=$(uci -q get owrtremote.main.xray_bin)
case "$bin" in /tmp/owrt-xray/xray|/usr/bin/xray|/usr/local/bin/xray)
  printf 'BINARY_PATH=%s\n' "$bin"
  [ -L "$bin" ] && printf 'BINARY_SYMLINK=yes\n' || printf 'BINARY_SYMLINK=no\n'
  if [ -x "$bin" ]; then
    printf 'BINARY_BYTES='; wc -c <"$bin"
    printf 'BINARY_VERSION='; timeout 10 "$bin" version 2>/dev/null | head -n 1
    digest=$(sha256sum "$bin"); digest=${digest%% *};found=0
    for cache in /overlay/owrt-remote/xray-cache/*."$digest".gz /etc/owrt-remote/xray-cache/*."$digest".gz; do
      [ -f "$cache" ] && [ ! -L "$cache" ] || continue
      found=1;printf 'MATCHING_CACHE_BYTES=';wc -c <"$cache"
      if timeout 15 gzip -t "$cache" 2>/dev/null; then printf 'MATCHING_CACHE_GZIP=ok\n'; else printf 'MATCHING_CACHE_GZIP=failed\n';fi
    done
    printf 'MATCHING_BOOT_CACHE=%s\n' "$found"
  else printf 'BINARY_EXECUTABLE=no\n';fi;;
  *) printf 'BINARY_PATH=unsupported\n';;
esac
config=$(uci -q get owrtremote.main.xray_config)
if [ "$config" = /etc/xray/owrt-remote-client.json ]; then
  printf 'XRAY_CONFIG_PATH=standard\n'
  printf 'TRANSPORT=';jsonfilter -i "$config" -e '@.outbounds[*].streamSettings.security' 2>/dev/null | sort -u
else printf 'XRAY_CONFIG_PATH=nonstandard\n';fi
printf 'UCI_PENDING_LINES=';uci changes owrtremote 2>/dev/null | wc -l
for section in bootstrap migration; do
  for name in ready.json state.json; do
    file=/etc/owrt-remote/$section/$name
    if [ -s "$file" ];then
      printf 'JOURNAL_%s_%s=present\n' "$section" "$name"
      [ "$name" != state.json ] || { printf 'DEVICE_PHASE=';jsonfilter -i "$file" -e '@.phase'; }
    fi
  done
done
printf 'INSTALL_LOCK=';if [ -d /tmp/owrt-remote-panel-update/lock ]; then
  pid=$(cat /tmp/owrt-remote-panel-update/lock/pid 2>/dev/null)
  case "$pid" in ''|*[!0-9]*) printf 'invalid\n';;*) if kill -0 "$pid" 2>/dev/null;then printf 'active\n';else printf 'stale\n';fi;;esac
else printf 'none\n';fi
df -Pk /etc /tmp
printf 'FLEET_ROUTER_READONLY_DONE\n'
'''


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--router-id',default='main')
    args=parser.parse_args()
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}',args.router_id):raise ValueError('Invalid router ID')
    os.umask(0o077);sys.path.insert(0,str(ROOT))
    fleet=STATE/'security-migration'
    state=json.loads((fleet/'state.json').read_bytes());node=state['nodes'].get(args.router_id)
    if not node:raise ValueError('Router is not part of the current migration')
    conn=sqlite3.connect((STATE/'hub.db').as_uri()+'?mode=ro',uri=True);conn.row_factory=sqlite3.Row
    try:row=dict(conn.execute('select * from routers where id=?',(args.router_id,)).fetchone())
    finally:conn.close()
    print(json.dumps({'router_id':args.router_id,'migration_phase':state['phase'],'node_phase':node['phase'],
                      'commit_decided':state['commit_decided']},ensure_ascii=False))
    from hub_fleet_bootstrap import PinnedSSH,Payload
    pin=next(ast.literal_eval(item.value) for item in ast.parse((ROOT/'owrt-remote-hub.py').read_bytes()).body
             if isinstance(item,ast.Assign) and any(isinstance(target,ast.Name) and target.id=='HUB_ROUTER_MANIFEST_SHA256' for target in item.targets))
    payload=Payload.load(fleet/'router-payload',pin,(ROOT/'update-public-key.pem').read_bytes())
    print('SIGNED_LOCAL_ROUTER_PAYLOAD=ok; files='+str(len(payload.files)))
    from cryptography.fernet import Fernet
    access=None
    if (fleet/'access.key').is_file() and (fleet/'access.fernet').is_file():
        access=json.loads(Fernet((fleet/'access.key').read_bytes()).decrypt((fleet/'access.fernet').read_bytes())).get(args.router_id)
        if access and access.get('expires',0)<=time.time():access=None
    if not access:
        print('CONFIRMED_ACCESS=absent_or_expired; enter it in the migration panel');return
    print('CONFIRMED_ACCESS=present; method='+('password' if access.get('password') else 'key'))
    public=access['host_key'].split()[1]
    print('CONFIRMED_HOST_FINGERPRINT=SHA256:'+base64.b64encode(hashlib.sha256(base64.b64decode(public)).digest()).decode().rstrip('='))
    if access.get('password'):
        import tempfile
        runtime=Path('/run/owrt-remote-fleet-diagnostics');runtime.mkdir(mode=0o700,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='exec-check-',dir=runtime) as temporary:
            helper=Path(temporary)/'check.sh';helper.write_bytes(b'#!/bin/sh\nexit 0\n');helper.chmod(0o700)
            try:
                result=subprocess.run([str(helper)],capture_output=True,timeout=3,check=False)
                print('ASKPASS_RUNTIME_EXEC='+('ok' if result.returncode==0 else 'failed'))
            except OSError:print('ASKPASS_RUNTIME_EXEC=denied')
    def run(args,**kwargs):
        helper=kwargs.get('env',{}).get('SSH_ASKPASS')
        marker=None
        if helper:
            helper=Path(helper);marker=helper.with_name('diagnostic-helper-called')
            helper.write_bytes(b'#!/bin/sh\nprintf invoked >"$OWRT_FLEET_DIAG_MARKER"\nexec cat -- "$OWRT_FLEET_PASSWORD_FILE"\n')
            kwargs['env']['OWRT_FLEET_DIAG_MARKER']=str(marker)
        result=subprocess.run(args,**kwargs)
        if marker:print('ASKPASS_INVOKED='+('yes' if marker.is_file() else 'no'))
        if result.returncode:
            error=result.stderr.decode('utf-8','replace').lower()
            reason=('askpass_execution_failed' if 'ssh_askpass' in error and ('exec(' in error or 'not found' in error) else
                    'authentication_rejected' if 'permission denied' in error else
                    'host_key_rejected' if 'host key verification failed' in error or 'identification has changed' in error else
                    'ssh_algorithm_mismatch' if 'no matching' in error or 'no mutual' in error else
                    'connection_failed' if 'refused' in error or 'timed out' in error else 'remote_probe_failed')
            print('PINNED_SSH_RESULT='+reason+'; rc='+str(result.returncode))
        return result
    client=PinnedSSH(row,node,access,Path('/run/owrt-remote-fleet-diagnostics'),run=run)
    with client.session() as execute:
        output=execute(PROBE,b'',60)
        if len(output)>16384:raise ValueError('Diagnostic output exceeded its bound')
        print(output.decode('utf-8','replace'))
    print('FLEET_PREPARATION_READONLY_DONE')


if __name__=='__main__':
    try:main()
    except Exception as error:
        print('FLEET_DIAGNOSTIC_FAILED: '+type(error).__name__+': '+str(error)[:200],file=sys.stderr)
        raise SystemExit(1)
