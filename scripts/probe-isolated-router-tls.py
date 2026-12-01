#!/usr/bin/env python3
"""Temporary TLS reverse pair over pinned SSH; no fleet cutover or live writes."""
import argparse
import copy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

APP=Path('/opt/owrt-remote')
STATE=Path('/var/lib/owrt-remote')
STAGE='arguments'

READ_FUTURE=r'''set -eu
base=/etc/owrt-remote/migration
phase=$(jsonfilter -i "$base/state.json" -e '@.phase')
case "$phase" in prepared|rolled_back) ;;*) exit 1;;esac
sh /usr/lib/owrt-remote/migration.sh working-profile >/dev/null
(cd "$base";sha256sum -c future.sha256 >/dev/null 2>&1)
[ ! -L "$base/future-xray.json" ] && [ "$(wc -c <"$base/future-xray.json")" -le 65536 ]
cat "$base/future-xray.json"
'''

ROUTER_RUN=r'''set -eu
umask 077
scratch=$(mktemp -d /tmp/owrt-isolated-tls.XXXXXX)
child=''
cleanup() {
  if [ -n "$child" ];then kill "$child" 2>/dev/null || true;wait "$child" 2>/dev/null || true;fi
  case "$scratch" in /tmp/owrt-isolated-tls.*) rm -rf "$scratch";;esac
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
cat >"$scratch/config.json"
[ "$(wc -c <"$scratch/config.json")" -le 65536 ] || exit 1
binary=$(uci -q get owrtremote.main.xray_bin)
case "$binary" in /tmp/owrt-xray/xray|/usr/bin/xray|/usr/local/bin/xray) ;; *) exit 1;;esac
[ -x "$binary" ] && [ ! -L "$binary" ] || exit 1
phase=$(jsonfilter -i /etc/owrt-remote/migration/state.json -e '@.phase')
case "$phase" in prepared|rolled_back) ;;*) exit 1;;esac
available=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
case "$available" in ''|*[!0-9]*) exit 1;;esac
[ "$available" -ge 49152 ] || { printf 'PROBE_SKIPPED=insufficient_free_ram\n';exit 0; }
original=$(sha256sum /etc/xray/owrt-remote-client.json);original=${original%% *}
if ! timeout 10 "$binary" run -test -config "$scratch/config.json" >"$scratch/validation" 2>&1;then
  printf 'CLIENT_CONFIG=invalid\n';exit 0
fi
printf 'CLIENT_CONFIG=valid\n'
host=$(jsonfilter -i "$scratch/config.json" -e '@.outbounds[@.tag="vps-interconn"].settings.address')
port=$(jsonfilter -i "$scratch/config.json" -e '@.outbounds[@.tag="vps-interconn"].settings.port')
sni=$(jsonfilter -i "$scratch/config.json" -e '@.outbounds[@.tag="vps-interconn"].streamSettings.tlsSettings.serverName')
device=$(jsonfilter -i "$scratch/config.json" -e '@.outbounds[@.tag="vps-interconn"].streamSettings.sockopt.interface' 2>/dev/null || true)
case "$host" in
  127.0.0.1) ;;
  *)
    set --
    [ -z "$device" ] || set -- --interface "$device"
    curl -q --noproxy '*' --proto '=https' --max-redirs 0 --connect-timeout 3 --max-time 6 \
      "$@" --resolve "$sni:$port:$host" --silent --output /dev/null \
      --write-out 'WAN_TCP_SECONDS=%{time_connect}\nWAN_TLS_SECONDS=%{time_appconnect}\nWAN_VERIFY_RESULT=%{ssl_verify_result}\n' \
      "https://$sni:$port/" >"$scratch/tls.metrics" 2>"$scratch/tls.error" && tls_rc=0 || tls_rc=$?
    printf 'WAN_CURL_RC=%s\n' "$tls_rc"
    cat "$scratch/tls.metrics";;
esac
ulimit -c 0
ulimit -f 256
timeout 30 "$binary" run -config "$scratch/config.json" >"$scratch/events" 2>&1 &
child=$!
ticks=0
while [ "$ticks" -lt 24 ] && kill -0 "$child" 2>/dev/null;do sleep 1;ticks=$((ticks+1));done
kill "$child" 2>/dev/null || true
wait "$child" 2>/dev/null || true
child=''
count() { number=$(grep -Eic "$2" "$scratch/events" 2>/dev/null || true);printf 'CLIENT_%s=%s\n' "$1" "${number:-0}"; }
count CERTIFICATE 'unknown authority|unknown ca|certificate.*(invalid|expired|name)|certificate verify|failed to verify'
count TLS 'tls.*(fail|error)|handshake.*(fail|error)'
count AUTH 'invalid user|invalid.*uuid|invalid.*authentication'
count REFUSED 'connection refused'
count TIMEOUT 'timed out|i/o timeout|context deadline'
count CLOSED 'connection (closed|reset)|unexpected eof'
count ROUTE 'no such device|failed to bind|operation not permitted|not allowed|denied'
current=$(sha256sum /etc/xray/owrt-remote-client.json);current=${current%% *}
if [ "$current" = "$original" ];then printf 'LIVE_ROUTER_CONFIG=unchanged\n';else printf 'LIVE_ROUTER_CONFIG=changed_outside_probe\n';fi
printf 'ISOLATED_ROUTER_PROCESS_REMOVED=yes\n'
'''


def read(path,limit=4194304):
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError('Unsafe diagnostic state path')
    with path.open('rb') as stream:value=stream.read(limit+1)
    if len(value)>limit:raise ValueError('Diagnostic size exceeded')
    return value


def obj(path):
    value=json.loads(read(path))
    if not isinstance(value,dict):raise ValueError('Invalid diagnostic object')
    return value


def sha(value):return hashlib.sha256(value).hexdigest()


def free_port():
    with socket.socket() as stream:
        stream.bind(('127.0.0.1',0));return stream.getsockname()[1]


def configurations(server,client,node,ports,identities,wan=False,unbound=False,full=False):
    """Create an independent pair; existing/future fleet UUIDs are not reused."""
    server=copy.deepcopy(server);client=copy.deepcopy(client)
    managed=selected_tls_listener(server,node)
    if managed.get('streamSettings',{}).get('security')!='tls':raise ValueError('Verified TLS snapshot required')
    managed.update(listen='0.0.0.0' if wan else '127.0.0.1',port=ports['tls'])
    old_to_probe={node['uuid']:identities['http'],node['ssh_uuid']:identities['ssh']}
    selected=[]
    for value in managed['settings']['clients']:
        if value.get('id') in old_to_probe:
            value['id']=old_to_probe[value['id']];selected.append(value)
        elif full:
            value['id']=str(uuid.uuid4())
    if len(selected)!=2:raise ValueError('Exactly two correlated reverse identities required')
    if not full:managed['settings']['clients']=selected
    for key in ('fallbacks',):managed['settings'].pop(key,None)
    tags={'entry-'+node['id']:ports['http'],'ssh-'+node['id']:ports['ssh']}
    inbound=[managed]
    for tag,port in tags.items():
        matches=[value for value in server['inbounds'] if value.get('tag')==tag]
        if len(matches)!=1 or matches[0].get('listen')!='127.0.0.1':raise ValueError('Expected private reverse entry')
        matches[0]['port']=port;inbound.append(matches[0])
    server['inbounds']=inbound
    if not full:
        server['routing']['rules']=[rule for rule in server['routing']['rules'] if
                                  any(tag in tags for tag in rule.get('inboundTag',[]))]
    server['log']={'loglevel':'warning','access':'none','error':''}
    count=0
    if client.get('inbounds'):raise ValueError('Unexpected client listeners')
    for value in client['outbounds']:
        if value.get('protocol')!='vless':continue
        settings=value['settings'];old=settings.get('id')
        if old not in old_to_probe:raise ValueError('Client identity does not match the frozen future profile')
        if not wan:settings['address']='127.0.0.1'
        settings.update(port=ports['tls'] if wan else ports['remote'],id=old_to_probe[old])
        stream=value.get('streamSettings',{})
        tls=stream.get('tlsSettings',{})
        if stream.get('security')!='tls' or tls.get('allowInsecure') is not False or not tls.get('serverName'):
            raise ValueError('Strict client TLS verification required')
        # SSH remote forwarding is deliberately on loopback: this diagnostic
        # isolates Xray/TLS compatibility from WAN marks and packet filtering.
        if not wan or unbound:stream.pop('sockopt',None)
        count+=1
    if count!=2:raise ValueError('Expected two reverse client outbounds')
    client['log']={'loglevel':'warning','access':'none','error':''}
    return server,client


def check_streams(ports):
    result={}
    conn=http.client.HTTPConnection('127.0.0.1',ports['http'],timeout=3)
    try:
        conn.request('GET','/',headers={'Connection':'close'})
        result['http_status']=conn.getresponse().status
    except (OSError,http.client.HTTPException) as error:result['http_error']=type(error).__name__
    finally:conn.close()
    try:
        with socket.create_connection(('127.0.0.1',ports['ssh']),timeout=3) as stream:
            result['ssh_banner_ok']=stream.recv(256).startswith(b'SSH-2.0-')
    except OSError as error:result['ssh_error']=type(error).__name__
    return result


def selected_tls_listener(server,node):
    expected={node['uuid'],node['ssh_uuid']}
    matches=[value for value in server.get('inbounds',[]) if value.get('protocol')=='vless' and
             value.get('streamSettings',{}).get('security')=='tls' and expected <=
             {item.get('id') for item in value.get('settings',{}).get('clients',[])}]
    if len(matches)!=1:raise ValueError('Expected one TLS listener with both selected router identities')
    return matches[0]


def campaign_ready(state,node):
    if state.get('commit_decided') or not node:return False
    if state.get('phase')=='preparing':
        return state.get('selection_required') is True and node.get('phase')=='prepared'
    if state.get('phase')=='failed':
        return node.get('phase')=='rolled_back' and all(
            item.get('phase')=='rolled_back' for item in state.get('nodes',{}).values()
            if not item.get('deferred') and not item.get('completed') and
            item.get('phase') not in {'removed','not_installed','skipped_empty'})
    return False


def server_audit(server,node):
    managed=selected_tls_listener(server,node)
    clients=managed.get('settings',{}).get('clients',[])
    identities=[value.get('id') for value in clients]
    tags=[value.get('reverse',{}).get('tag') for value in clients]
    rules=server.get('routing',{}).get('rules',[])
    positions=[i for i,value in enumerate(rules) if 'entry-'+node['id'] in value.get('inboundTag',[])]
    earlier=rules[:min(positions)] if positions else rules
    return {'client_count':len(clients),'duplicate_client_ids':len(identities)-len(set(identities)),
        'duplicate_reverse_tags':len(tags)-len(set(tags)),
        'rules_before_router_without_inbound_filter':sum(not bool(value.get('inboundTag')) for value in earlier),
        'router_http_rules':len(positions),'routing_rule_count':len(rules)}


def forwarded_run(remote_port,tls_port):
    def run(args,**options):
        args=list(args)
        args[1:1]=['-R',f'127.0.0.1:{remote_port}:127.0.0.1:{tls_port}',
                   '-o','ExitOnForwardFailure=yes']
        result=subprocess.run(args,**options)
        if result.returncode:
            error=result.stderr.decode('utf8','replace').lower()
            reason=('remote_forward_unavailable' if 'remote port forwarding failed' in error or
                    'forwarding disabled' in error or 'forwarding failed' in error else
                    'ssh_authentication_rejected' if 'permission denied' in error else
                    'ssh_host_key_rejected' if 'host key verification failed' in error else
                    'ssh_connection_failed' if 'connection closed' in error or 'timed out' in error else
                    'remote_probe_failed')
            print('ISOLATED_SSH_RESULT='+reason,flush=True)
        return result
    return run


def main():
    import fcntl
    global STAGE
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--router-id',default='main')
    parser.add_argument('--wan',action='store_true')
    parser.add_argument('--unbound',action='store_true')
    parser.add_argument('--full-server',action='store_true');args=parser.parse_args()
    if args.unbound and not args.wan:raise ValueError('Unbound diagnostic requires WAN mode')
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}',args.router_id):raise ValueError('Invalid router ID')
    if os.name!='posix' or os.geteuid()!=0:raise ValueError('Linux root required')
    os.umask(0o077);sys.path.insert(0,str(APP))
    fleet=STATE/'security-migration'
    STAGE='campaign_guard'
    with (fleet/'worker.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        from hub_fleet_entry import Entry
        STAGE='signed_installation'
        state,_=Entry().verified()
        node=state['nodes'].get(args.router_id)
        if not campaign_ready(state,node):raise ValueError('Keep a prepared or fully rolled-back campaign without COMMIT')
        original_phase=state['phase']
        directory=fleet/'server'
        STAGE='server_snapshot'
        if not (directory/'ready.json').exists():
            recovery=state.get('recovery_id','')
            if not re.fullmatch('[a-f0-9]{32}',recovery):raise ValueError('Verified previous attempt required')
            directory=fleet/'attempts'/recovery/'server'
        ready=obj(directory/'ready.json')
        if ready.get('campaign')!=state['id'] or ready.get('stage')!='rolled_back':raise ValueError('Confirmed server rollback required')
        future_data=read(directory/'future.json')
        if sha(future_data)!=ready['files']['future.json']:raise ValueError('Snapshot checksum mismatch')
        print('SERVER_CONFIG_AUDIT='+json.dumps(server_audit(json.loads(future_data),node)),flush=True)
        live_paths=[Path('/etc/xray/owrt-remote.json'),Path('/etc/owrt-remote/hub.env'),fleet/'state.json']
        before={str(path):sha(read(path)) for path in live_paths[:2]}
        if before[str(live_paths[0])]!=ready['files']['previous.json'] or before[str(live_paths[1])]!=ready['files']['previous.env']:
            raise ValueError('Previous live server profile is not restored')
        connection=sqlite3.connect((STATE/'hub.db').as_uri()+'?mode=ro',uri=True);connection.row_factory=sqlite3.Row
        try:row=dict(connection.execute('select * from routers where id=?',(args.router_id,)).fetchone())
        finally:connection.close()
        if row.get('vless_uuid')!=node['old_uuid'] or row.get('ssh_vless_uuid')!=node['old_ssh_uuid']:
            raise ValueError('Previous registry identity required')
        from cryptography.fernet import Fernet
        STAGE='confirmed_ssh_access'
        access=json.loads(Fernet(read(fleet/'access.key',4096)).decrypt(read(fleet/'access.fernet'))).get(args.router_id)
        if not access or access.get('expires',0)<=time.time():raise ValueError('Confirmed router SSH access expired')
        from hub_fleet_bootstrap import PinnedSSH
        from hub_fleet_driver import tls_context
        STAGE='certificate_check'
        tls_context(ready['certificate'],ready['key'],ready['hostname'])
        ports={name:free_port() for name in ('tls','http','ssh')};ports['remote']=49152+secrets.randbelow(14000)
        if args.wan:
            ports['tls']=8444
            with socket.socket() as check:check.bind(('0.0.0.0',8444))
        if len(set(ports.values()))!=4:raise ValueError('Diagnostic port collision; retry before starting')
        identities={name:str(uuid.uuid4()) for name in ('http','ssh')}
        with tempfile.TemporaryDirectory(prefix='owrt-isolated-tls-',dir='/run') as temporary:
            temporary=Path(temporary)
            runner=subprocess.run if args.wan else forwarded_run(ports['remote'],ports['tls'])
            transport=PinnedSSH(row,node,access,temporary/'ssh',run=runner)
            with transport.session() as execute:
                STAGE='read_router_future'
                client=json.loads(execute(READ_FUTURE,b'',25))
                STAGE='temporary_configurations'
                server,client=configurations(json.loads(future_data),client,node,ports,identities,args.wan,args.unbound,args.full_server)
                path=temporary/'server.json';path.write_text(json.dumps(server),encoding='utf-8')
                binary='/usr/local/bin/xray'
                STAGE='temporary_server_validation'
                tested=subprocess.run([binary,'run','-test','-config',str(path)],capture_output=True,timeout=10,check=False)
                if tested.returncode:raise ValueError('Isolated server config validation failed')
                if args.wan and shutil.which('ufw'):
                    ufw=subprocess.run(['ufw','status'],capture_output=True,timeout=5,check=False,env={**os.environ,'LC_ALL':'C'})
                    print('VPS_UFW='+('active' if b'Status: active' in ufw.stdout else
                        'inactive' if b'Status: inactive' in ufw.stdout else 'unknown'),flush=True)
                with (temporary/'events').open('wb') as log:
                    process=subprocess.Popen(['timeout','45',binary,'run','-config',str(path)],stdout=log,stderr=log)
                    try:
                        STAGE='isolated_reverse_streams'
                        print('ISOLATED_PROBE_STARTED='+args.router_id,flush=True)
                        print('PROBE_TRANSPORT='+('direct_wan_tls_port_8444' if args.wan else 'pinned_ssh_forwarded_tls'),flush=True)
                        print('SERVER_CONFIG_SCOPE='+('all_clients_and_all_routing_rules' if args.full_server else 'selected_router_only'),flush=True)
                        if args.wan:print('PROBE_WAN_BINDING='+('removed_in_temporary_config_only' if args.unbound else 'preserved'),flush=True)
                        result={}
                        with ThreadPoolExecutor(max_workers=1) as pool:
                            remote=pool.submit(execute,ROUTER_RUN,json.dumps(client).encode(),45)
                            deadline=time.monotonic()+18
                            while time.monotonic()<deadline and not remote.done():
                                if process.poll() is not None:raise ValueError('Temporary Xray server exited')
                                result=check_streams(ports)
                                if 200<=result.get('http_status',0)<500 and result.get('ssh_banner_ok') is True:break
                                time.sleep(.5)
                            print('ISOLATED_TLS_REVERSE='+json.dumps(result),flush=True)
                            output=remote.result(timeout=30)
                        for line in output.decode('ascii','replace').splitlines():
                            if re.fullmatch(r'[A-Z_]+=[A-Za-z0-9_.]{1,80}',line):print(line,flush=True)
                    finally:
                        process.terminate()
                        try:process.wait(timeout=5)
                        except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
        after={str(path):sha(read(path)) for path in live_paths[:2]}
        STAGE='live_profile_verification'
        current=obj(live_paths[2])
        if before!=after or current.get('phase')!=original_phase or not campaign_ready(current,current['nodes'].get(args.router_id)):
            raise ValueError('Live state changed outside the isolated diagnostic')
        print('LIVE_VPS_PROFILES=unchanged',flush=True)
        print('FLEET_TLS_SWITCH=not_started',flush=True)
        print('TEMPORARY_VPS_PROCESS_REMOVED=yes',flush=True)
        if args.wan:print('TEMPORARY_PORT_8444=closed; firewall_unchanged',flush=True)


if __name__=='__main__':
    try:main()
    except Exception as error:
        # Known fixed classifications only; SSH/JSON errors can contain private data.
        print('ISOLATED_PROBE_FAILED='+type(error).__name__+'; stage='+STAGE,file=sys.stderr)
        raise SystemExit(1)
