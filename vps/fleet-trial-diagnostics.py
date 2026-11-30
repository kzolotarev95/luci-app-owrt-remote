#!/usr/bin/env python3
"""Read a failed TLS trial and selected routers without restarting anything.

No App object, worker tick, key rotation, agent installation or trial retry.
SSH uses the previously confirmed host key and the private temporary vault.
Only fixed classifications are printed; raw logs/configuration never leave it.
"""
import argparse
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse

APP=Path('/opt/owrt-remote');STATE=Path('/var/lib/owrt-remote')
PROBE=r'''set +e
umask 077
scratch=$(mktemp -d /tmp/owrt-fleet-trial-read.XXXXXX) || exit 1
case "$scratch" in /tmp/owrt-fleet-trial-read.*) ;; *) exit 1;; esac
trap 'rm -rf -- "$scratch"' EXIT HUP INT TERM
cat >"$scratch/server-chain.pem"
safe() { case "$2" in ''|*[!A-Za-z0-9._~:+/-]*) printf '%s=unknown\n' "$1";; *) printf '%s=%s\n' "$1" "$2";; esac; }
printf 'DEVICE_TIME_EPOCH=';date +%s
safe OPENWRT_RELEASE "$(sed -n "s/^DISTRIB_RELEASE='\([^']*\)'/\1/p" /etc/openwrt_release)"
base=/etc/owrt-remote/migration
runtime=/tmp/owrt-remote-migration
safe DEVICE_PHASE "$(jsonfilter -i "$base/state.json" -e '@.phase' 2>/dev/null)"
safe LIVE_TRANSPORT "$(uci -q get owrtremote.main.transport_security)"
safe LIVE_SERVER_NAME "$(uci -q get owrtremote.main.tls_server_name)"
safe XRAY_PROCD_RUNNING "$(ubus call service list '{"name":"owrt-remote"}' 2>/dev/null | jsonfilter -e '@["owrt-remote"].instances.xray.running' 2>/dev/null)"
for name in profile.json previous-uci previous-xray.json future-uci future-xray.json; do
  if [ -s "$base/$name" ]; then printf 'FILE_%s=present\n' "$name"; else printf 'FILE_%s=missing\n' "$name"; fi
done
host=$(jsonfilter -i "$base/profile.json" -e '@.vps_host' 2>/dev/null)
port=$(jsonfilter -i "$base/profile.json" -e '@.vps_port' 2>/dev/null)
sni=$(jsonfilter -i "$base/profile.json" -e '@.tls_server_name' 2>/dev/null)
safe FUTURE_HOST "$host";safe FUTURE_PORT "$port";safe FUTURE_SERVER_NAME "$sni"
safe FUTURE_TRANSPORT "$(jsonfilter -i "$base/future-xray.json" -e '@.outbounds[*].streamSettings.security' 2>/dev/null | sort -u | head -n 1)"
for selected in previous future; do
  case "$selected" in previous) prefix=PREVIOUS;;future) prefix=FUTURE;;esac
  jsonfilter -i "$base/$selected-xray.json" -e '@.outbounds[*].settings.address' 2>/dev/null | sort -u | head -n 4 | while read -r address; do
    safe "${prefix}_CONFIG_ADDRESS" "$address"
  done
  jsonfilter -i "$base/$selected-xray.json" -e '@.outbounds[*].streamSettings.sockopt.interface' 2>/dev/null | sort -u | head -n 4 | while read -r device; do
    safe "${prefix}_BOUND_INTERFACE" "$device"
  done
done
printf 'UCI_PENDING_LINES=';uci changes owrtremote 2>/dev/null | wc -l
mkdir -p "$scratch/future-config" "$scratch/future-delta" "$scratch/previous-config" "$scratch/previous-delta"
for selected in previous future;do
  cp "$base/$selected-uci" "$scratch/$selected-config/owrtremote" || continue
  value=$(uci -c "$scratch/$selected-config" -t "$scratch/$selected-delta" -q get owrtremote.main.hub_token)
  digest=$(printf '%s' "$value" | sha256sum | awk '{print $1}')
  printf '__PRIVATE_%s_UCI_TOKEN_SHA256=%s\n' "$selected" "$digest"
done
value=$(jsonfilter -i "$base/profile.json" -e '@.hub_token' 2>/dev/null)
printf '__PRIVATE_PROFILE_TOKEN_SHA256=';printf '%s' "$value" | sha256sum | awk '{print $1}'
value=$(uci -q get owrtremote.main.hub_token)
printf '__PRIVATE_LIVE_TOKEN_SHA256=';printf '%s' "$value" | sha256sum | awk '{print $1}'
value='';digest=''
if command -v openssl >/dev/null 2>&1 && [ -s /etc/ssl/cert.pem ]; then
  if timeout 8 openssl verify -purpose sslserver -verify_hostname "$sni" -CAfile /etc/ssl/cert.pem \
      -untrusted "$scratch/server-chain.pem" "$scratch/server-chain.pem" >"$scratch/cert.error" 2>&1; then
    printf 'SERVER_CERT_TRUST=ok\n'
  else
    reason=verification_failed
    if grep -Eqi 'expired|not yet valid' "$scratch/cert.error"; then reason=certificate_or_clock;
    elif grep -Eqi 'hostname mismatch' "$scratch/cert.error"; then reason=hostname_mismatch;
    elif grep -Eqi 'issuer|self.signed|unable to verify' "$scratch/cert.error"; then reason=issuer_not_trusted;fi
    printf 'SERVER_CERT_TRUST=%s\n' "$reason"
  fi
else printf 'SERVER_CERT_TRUST=openssl_or_ca_bundle_missing\n';fi
case "$host" in ''|[!A-Za-z0-9]*|*[!A-Za-z0-9.:-]*) printf 'FUTURE_TCP=invalid_destination\n';;
*)
  case "$port" in ''|*[!0-9]*) port=0;;esac
  if [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then printf 'FUTURE_TCP=invalid_port\n'
  elif command -v curl >/dev/null 2>&1; then
    # VLESS need not answer an HTTP probe. remote_ip/time_connect establish
    # TCP reachability independently of curl's final application exit code.
    curl -q --noproxy '*' --proto '=http' --max-redirs 0 --connect-timeout 3 --max-time 4 \
      --silent --output /dev/null --write-out 'TCP_REMOTE_IP=%{remote_ip}\nTCP_CONNECT_SECONDS=%{time_connect}\n' \
      "http://$host:$port/" >"$scratch/tcp.metrics" 2>"$scratch/tcp.error"
    printf 'TCP_CURL_RC=%s\n' "$?"
    while IFS='=' read -r label value;do case "$label" in TCP_REMOTE_IP|TCP_CONNECT_SECONDS) safe "$label" "$value";;esac;done <"$scratch/tcp.metrics"
  else printf 'FUTURE_TCP=curl_missing\n';fi;;
esac
logread 2>/dev/null | tail -n 500 >"$scratch/system-log"
for file in "$runtime/http.error" "$runtime/restart.error" "$runtime/validation"; do
  [ ! -f "$file" ] || tail -c 16384 "$file" >>"$scratch/system-log"
done
count() { value=$(grep -Eic "$2" "$scratch/system-log" 2>/dev/null);printf 'EVENT_%s=%s\n' "$1" "${value:-0}"; }
count TLS_CA 'unknown authority|unknown ca|unable to get.*issuer|certificate verify failed'
count TLS_NAME 'certificate.*valid for|hostname mismatch|certificate.*name'
count TLS_CLOCK 'certificate.*expired|certificate.*not yet valid'
count TLS_HANDSHAKE 'TLS handshake|handshake failure|remote error: tls'
count CONNECTION_REFUSED 'connection refused'
count TIMEOUT 'i/o timeout|context deadline|connection timed out'
count AUTH 'invalid user|invalid.*uuid|invalid.*authentication'
count CONFIG 'failed to load|failed to start|failed to parse|invalid config'
printf 'ROUTER_TRIAL_READONLY_DONE\n'
'''


def bounded(path,maximum=4194304):
    if path.is_symlink():raise ValueError('Unsafe diagnostic state')
    with path.open('rb') as stream:value=stream.read(maximum+1)
    if len(value)>maximum:raise ValueError('Diagnostic file exceeded its bound')
    return value


def age(value,now):
    try:return round(now-float(value),1) if value else None
    except (ValueError,TypeError):return None


def public_nodes(state,rows,now):
    values=[]
    for ident,node in state.get('nodes',{}).items():
        if node['phase'] in {'not_installed','removed','skipped_empty'}:continue
        row=rows.get(ident,{})
        try:status=json.loads(row.get('status_json') or '{}')
        except (ValueError,TypeError):status={}
        if not isinstance(status,dict):status={}
        values.append({'id':ident,'phase':node['phase'],'receipt_age':age(node.get('last_receipt'),now),
            'trial_applied_acknowledged':bool(node.get('trial_received_at')),
            'proved_during_trial':bool(node.get('verified_at')),'heartbeat_age':age(row.get('last_seen'),now),
            'live_transport':status.get('transport_security') if status.get('transport_security') in {'tls','none'} else 'unknown',
            'live_xray':status.get('xray') if status.get('xray') in {'running','stopped'} else 'unknown'})
    return values


def classify_server_journal(raw,start=None):
    patterns={'heartbeat_401':r'POST /api/heartbeat[^\r\n]*" 401',
              'heartbeat_400':r'POST /api/heartbeat[^\r\n]*" 400',
              'migration_401':r'POST /api/agent/migration[^\r\n]*" 401',
              'tls_error':r'(?i)tls.*(?:fail|error)|(?:fail|error).*tls',
              'invalid_client':r'(?i)invalid user|invalid.*uuid|invalid.*authentication',
              'process_exit':r'(?i)main process exited|failed with result',
              'unit_start':r'(?i)starting.*owrt|started.*owrt'}
    result={key:0 for key in patterns}
    # Successful heartbeat/migration requests are intentionally quiet in Hub.
    # Therefore a zero count here does not prove that no successful POST ran.
    result['heartbeat_200']=0
    result['successful_requests_may_be_suppressed']=True
    timeline={'before_trial':{'ok':0,'unauthorized':0},'first_20s':{'ok':0,'unauthorized':0},
              'after_20s':{'ok':0,'unauthorized':0}}
    for line in raw.decode('utf8','replace').splitlines():
        try:message=json.loads(line).get('MESSAGE','')
        except (ValueError,AttributeError):continue
        if not isinstance(message,str):continue
        for key,pattern in patterns.items():result[key]+=bool(re.search(pattern,message))
        ok=bool(re.search(r'POST /api/heartbeat[^\r\n]*" 200',message))
        denied=bool(re.search(patterns['heartbeat_401'],message))
        result['heartbeat_200']+=ok
        if (ok or denied) and start:
            event=json.loads(line)
            try:seconds=int(event.get('__REALTIME_TIMESTAMP','0'))/1000000-start
            except (ValueError,TypeError):continue
            if seconds<-10:continue
            bucket='before_trial' if seconds<0 else 'first_20s' if seconds<20 else 'after_20s'
            timeline[bucket]['ok']+=ok;timeline[bucket]['unauthorized']+=denied
    if start:result['heartbeat_timeline']=timeline
    return result


def server_journal(state,run=subprocess.run):
    start=state.get('trial_started');end=state.get('deadline')
    if not isinstance(start,(int,float)) or not isinstance(end,(int,float)) or not 0<end-start<=180:
        return {'journal':'trial_times_unavailable'}
    # Bound both the time window and number of rows; emit classifications only.
    value=run(['journalctl','-u','owrt-remote','-u','owrt-remote-xray',
               '--since=@'+str(int(start)-10),'--until=@'+str(int(end)+10),
               '-n','800','--no-pager','-o','json'],capture_output=True,timeout=10,check=False)
    if value.returncode:return {'journal':'unavailable'}
    if len(value.stdout)>4194304:return {'journal':'size_limit'}
    return classify_server_journal(value.stdout,start)


def key_checks(output,node,master):
    values={}
    for line in output.decode('ascii','replace').splitlines():
        match=re.fullmatch(r'__PRIVATE_(previous_UCI|future_UCI|PROFILE|LIVE)_TOKEN_SHA256=([a-f0-9]{64})',line)
        if match:values[match[1]]=match[2]
    expected={}
    for field,label in (('old_uuid','previous_UCI'),('uuid','future_UCI')):
        token=hmac.new(master.encode(),('owrt-agent-v2\0'+node['id']+'\0'+node[field]).encode(),hashlib.sha256).hexdigest()
        expected[label]=hashlib.sha256(token.encode()).hexdigest()
    return {'previous_key_matches_server':values.get('previous_UCI')==expected['previous_UCI'],
        'future_key_matches_server':values.get('future_UCI')==expected['future_UCI'],
        'profile_key_matches_server':values.get('PROFILE')==expected['future_UCI'],
        'live_key_matches_previous':values.get('LIVE')==expected['previous_UCI'],
        'key_check_complete':len(values)==4}


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--server-only',action='store_true');args=parser.parse_args()
    os.umask(0o077);sys.path.insert(0,str(APP))
    fleet=STATE/'security-migration';state=json.loads(bounded(fleet/'state.json'))
    if state.get('phase') not in {'failed','complete'}:
        raise ValueError('Wait until the transition finishes or rolls back before this diagnostic')
    conn=sqlite3.connect((STATE/'hub.db').as_uri()+'?mode=ro',uri=True);conn.row_factory=sqlite3.Row
    try:rows={row['id']:dict(row) for row in conn.execute('select * from routers')}
    finally:conn.close()
    now=time.time();nodes=public_nodes(state,rows,now)
    print(json.dumps({'campaign':state['id'],'phase':state['phase'],'commit_decided':state.get('commit_decided'),
        'trial_window_seconds':state.get('deadline',0)-state.get('trial_started',0),
        'selected':len(nodes),'skipped':sum(n['phase']=='skipped_empty' for n in state['nodes'].values()),
        'routers':nodes},ensure_ascii=False),flush=True)
    from hub_fleet_entry import Entry
    Entry().verified();print('INSTALLED_SIGNED_HUB=ok',flush=True)
    ready=json.loads(bounded(fleet/'server/ready.json'))
    print('SERVER_TRIAL_STAGE='+ready.get('stage','unknown'),flush=True)
    print(json.dumps({'server_trial_events':server_journal(state)},ensure_ascii=False),flush=True)
    certificate=Path(ready['certificate']).read_bytes()
    if not 1<=len(certificate)<=65536 or b'PRIVATE KEY' in certificate:raise ValueError('Expected public certificate chain only')
    future=json.loads(bounded(fleet/'server/future.json'))
    inbound=next(item for item in future['inbounds'] if item.get('tag')=='owrt-remote-vless')
    print(json.dumps({'server_time_epoch':int(now),'future_tls_port':inbound['port'],
        'future_tls_listen':inbound.get('listen'),'future_tls_security':inbound.get('streamSettings',{}).get('security'),
        'future_tls_server_name':ready['hostname']},ensure_ascii=False),flush=True)
    if args.server_only:return
    from cryptography.fernet import Fernet
    from hub_fleet_bootstrap import PinnedSSH
    master=bounded(STATE/'agent-credentials-v2.key',4096).decode('utf8').strip()
    access={}
    if (fleet/'access.key').is_file() and (fleet/'access.fernet').is_file():
        access=json.loads(Fernet(bounded(fleet/'access.key',4096)).decrypt(bounded(fleet/'access.fernet')))
    for item in nodes:
        ident=item['id'];node=state['nodes'][ident];credential=access.get(ident)
        print('ROUTER='+ident,flush=True)
        if not credential or credential.get('expires',0)<=now:
            print('PINNED_SSH=confirmed_access_missing_or_expired',flush=True);continue
        try:
            client=PinnedSSH(rows[ident],node,credential,Path('/run/owrt-remote-fleet-diagnostics'))
            with client.session() as execute:output=execute(PROBE,certificate,70)
            if len(output)>16384:raise ValueError('Router diagnostic output exceeded its bound')
            print(json.dumps(key_checks(output,node,master),ensure_ascii=False),flush=True)
            # Fixed label grammar: unexpected router output is not echoed.
            for line in output.decode('ascii','replace').splitlines():
                if re.fullmatch(r'[A-Z][A-Za-z0-9_.-]*=[A-Za-z0-9._~:+/-]{0,253}',line) or line=='ROUTER_TRIAL_READONLY_DONE':
                    print(line,flush=True)
        except Exception as error:
            print('PINNED_SSH=not_available; category='+type(error).__name__,flush=True)
    print('FLEET_TRIAL_READONLY_DIAGNOSTIC_OK',flush=True)


if __name__=='__main__':
    try:main()
    except Exception as error:
        print('FLEET_TRIAL_DIAGNOSTIC_FAILED: '+type(error).__name__,file=sys.stderr);raise SystemExit(1)
