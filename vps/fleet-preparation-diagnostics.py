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
    binary_size=$(wc -c <"$bin")
    for cache in /overlay/owrt-remote/xray-cache/*."$digest".gz /etc/owrt-remote/xray-cache/*."$digest".gz; do
      [ -f "$cache" ] && [ ! -L "$cache" ] || continue
      found=1;printf 'MATCHING_CACHE_BYTES=';wc -c <"$cache"
      if timeout 15 gzip -t "$cache" 2>/dev/null; then printf 'MATCHING_CACHE_GZIP=ok\n'; else printf 'MATCHING_CACHE_GZIP=failed\n';fi
      started=$(cut -d. -f1 /proc/uptime)
      checked=$(timeout 15 gzip -dc "$cache" 2>/dev/null | head -c "$((binary_size+1))" | sha256sum);checked=${checked%% *}
      if [ "$checked" = "$digest" ];then printf 'MATCHING_CACHE_BINARY=verified\n';else printf 'MATCHING_CACHE_BINARY=not_verified\n';fi
      finished=$(cut -d. -f1 /proc/uptime);printf 'CACHE_VERIFY_SECONDS=%s\n' "$((finished-started))"
      printf 'CACHE_FILESYSTEM_DEVICE=';stat -c '%d' "$cache"
      printf 'SNAPSHOT_FILESYSTEM_DEVICE=';stat -c '%d' /etc/owrt-remote
      case "$cache" in /overlay/*) printf 'CACHE_LOCATION=overlay\n';; /etc/*) printf 'CACHE_LOCATION=etc\n';;esac
      printf 'COPY_REQUIRED_KIB=%s\n' "$(( $(wc -c <"$cache") / 1024 + 512 ))"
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
  for name in xray.gz xray.gz.new;do
    [ ! -f "/etc/owrt-remote/$section/$name" ] || { printf 'SNAPSHOT_%s_%s_BYTES=' "$section" "$name";wc -c <"/etc/owrt-remote/$section/$name"; }
  done
done
printf 'INSTALL_LOCK=';if [ -d /tmp/owrt-remote-panel-update/lock ]; then
  pid=$(cat /tmp/owrt-remote-panel-update/lock/pid 2>/dev/null)
  case "$pid" in ''|*[!0-9]*) printf 'invalid\n';;*) if kill -0 "$pid" 2>/dev/null;then printf 'active\n';else printf 'stale\n';fi;;esac
else printf 'none\n';fi
df -Pk /etc /tmp
printf 'FLEET_ROUTER_READONLY_DONE\n'
'''


def probe(router_id):
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}',router_id):raise ValueError('Invalid router ID')
    os.umask(0o077);sys.path.insert(0,str(ROOT))
    fleet=STATE/'security-migration'
    state=json.loads((fleet/'state.json').read_bytes());node=state['nodes'].get(router_id)
    if not node:raise ValueError('Router is not part of the current migration')
    conn=sqlite3.connect((STATE/'hub.db').as_uri()+'?mode=ro',uri=True);conn.row_factory=sqlite3.Row
    try:row=dict(conn.execute('select * from routers where id=?',(router_id,)).fetchone())
    finally:conn.close()
    print(json.dumps({'router_id':router_id,'migration_phase':state['phase'],'node_phase':node['phase'],
                      'commit_decided':state['commit_decided']},ensure_ascii=False))
    from hub_fleet_bootstrap import PinnedSSH,Payload,ASKPASS_DIRECTORY,ASKPASS_SCRIPT
    pin=next(ast.literal_eval(item.value) for item in ast.parse((ROOT/'owrt-remote-hub.py').read_bytes()).body
             if isinstance(item,ast.Assign) and any(isinstance(target,ast.Name) and target.id=='HUB_ROUTER_MANIFEST_SHA256' for target in item.targets))
    if (fleet/'router-payload').exists():
        payload=Payload.load(fleet/'router-payload',pin,(ROOT/'update-public-key.pem').read_bytes())
        print('SIGNED_LOCAL_ROUTER_PAYLOAD=ok; files='+str(len(payload.files)))
    else:
        print('SIGNED_LOCAL_ROUTER_PAYLOAD=not_cached; SSH diagnostics do not require a download')
    from cryptography.fernet import Fernet
    access=None
    if (fleet/'access.key').is_file() and (fleet/'access.fernet').is_file():
        access=json.loads(Fernet((fleet/'access.key').read_bytes()).decrypt((fleet/'access.fernet').read_bytes())).get(router_id)
        if access and access.get('expires',0)<=time.time():access=None
    if not access:
        print('CONFIRMED_ACCESS=absent_or_expired; enter it in the migration panel');return
    print('CONFIRMED_ACCESS=present; method='+('password' if access.get('password') else 'key'))
    public=access['host_key'].split()[1]
    print('CONFIRMED_HOST_FINGERPRINT=SHA256:'+base64.b64encode(hashlib.sha256(base64.b64decode(public)).digest()).decode().rstrip('='))
    if access.get('password'):
        helper=ASKPASS_DIRECTORY/'ssh-askpass'
        if helper.is_file() and not helper.is_symlink():
            value=helper.read_bytes()
            legacy=b'#!/bin/sh\nprintf invoked >"$OWRT_FLEET_DIAG_MARKER"\nexec cat -- "$OWRT_FLEET_PASSWORD_FILE"\n'
            print('ASKPASS_INSTALLED='+('fixed' if value==ASKPASS_SCRIPT else
                  'legacy_diagnostic_helper' if value==legacy else 'unexpected_requires_review'))
        else:print('ASKPASS_INSTALLED=absent_or_unsafe')
    def run(args,**kwargs):
        result=subprocess.run(args,**kwargs)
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


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--router-id',default='main')
    parser.add_argument('--all-waiting',action='store_true')
    args=parser.parse_args()
    if not args.all_waiting:
        return probe(args.router_id)
    state=json.loads((STATE/'security-migration/state.json').read_bytes())
    nodes=state.get('nodes',{})
    ids=[ident for ident,node in nodes.items() if isinstance(node,dict) and
         node.get('phase')=='waiting_access' and node.get('attempt_started')]
    print('INCOMPLETE_PREPARATIONS='+str(len(ids)))
    for ident in ids[:5]:
        try:probe(ident)
        except Exception as error:
            print('FLEET_DIAGNOSTIC_FAILED: '+type(error).__name__+': '+str(error)[:200],file=sys.stderr)
    if len(ids)>5:print('OUTPUT_LIMIT=5; use --router-id for other nodes')


if __name__=='__main__':
    try:main()
    except Exception as error:
        print('FLEET_DIAGNOSTIC_FAILED: '+type(error).__name__+': '+str(error)[:200],file=sys.stderr)
        raise SystemExit(1)
