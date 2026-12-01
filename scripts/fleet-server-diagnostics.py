#!/usr/bin/env python3
"""Read the TLS transition, Xray startup and reverse ports; never retry it."""
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time

APP = Path('/opt/owrt-remote')
STATE = Path('/var/lib/owrt-remote')
XRAY = Path('/etc/xray/owrt-remote.json')
PATTERNS = {
    'port_in_use': r'address already in use',
    'permission_denied': r'permission denied|operation not permitted',
    'certificate_or_key': r'failed to (?:load|parse|read).*(?:cert|key)|certificate.*(?:invalid|expired|not yet valid)|private key.*(?:fail|invalid)',
    'tls_handshake': r'tls.*(?:handshake|verification).*(?:fail|error)|remote error: tls',
    'config_invalid': r'failed to (?:load|parse).*config|failed to build|invalid config|unknown field',
    'listener_failed': r'failed to listen|failed to start.*(?:listener|inbound)',
    'restart_limit': r'start request repeated too quickly|start-limit-hit',
    'process_failed': r'main process exited|failed with result',
    'reverse_unavailable': r'non existing outtag|failed to get.*reverse|no available.*(?:reverse|connection)',
    'worker_exception':r'traceback \(most recent call last\)|^(?:valueerror|keyerror|typeerror|oserror):',
}


def read(path, limit=4194304):
    if path.is_symlink():
        raise ValueError('Unexpected symlink in transition state')
    with path.open('rb') as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError('Diagnostic file exceeded its size limit')
    return value


def obj(path):
    value = json.loads(read(path))
    if not isinstance(value, dict):
        raise ValueError('Invalid transition state')
    return value


def sha(value):
    return hashlib.sha256(value).hexdigest()


def categories(raw):
    value = raw.decode('utf-8', 'replace').lower()
    return [name for name, pattern in PATTERNS.items() if re.search(pattern, value)]


def service(name):
    result = subprocess.run(['systemctl', 'show', name,
        '--property=ActiveState,SubState,Result,MainPID,ExecMainStatus,User,Group'],
        capture_output=True, timeout=8, check=False)
    values = {}
    for line in result.stdout.decode('ascii', 'replace').splitlines():
        key, separator, value = line.partition('=')
        if separator and key in {'ActiveState', 'SubState', 'Result', 'MainPID', 'ExecMainStatus', 'User', 'Group'}:
            if re.fullmatch('[A-Za-z0-9_.@:-]{0,80}', value):
                values[key] = value
    return values


def listener_ownership(port, expected_pid):
    result = subprocess.run(['ss', '-H', '-ltnp', 'sport = :' + str(int(port))],
                            capture_output=True, timeout=5, check=False)
    if result.returncode:
        return {'port': port, 'confirmed': False}
    output = result.stdout.decode('utf-8', 'replace')
    pids = sorted({int(value) for value in re.findall(r'pid=([0-9]+)', output)})
    services = []
    for pid in pids:
        try:
            cgroup = Path('/proc', str(pid), 'cgroup').read_text()
            services.extend(re.findall(r'/([A-Za-z0-9_.@-]+\.service)(?:/|\s|$)', cgroup))
        except OSError:
            pass
    return {'port': port, 'confirmed': bool(pids) or not output.strip(), 'pids': pids,
            'foreign_listener': any(pid != int(expected_pid or 0) for pid in pids),
            'services': sorted(set(services))}


def tunnel(port, protocol):
    if type(port) is not int or not 1 <= port <= 65535:
        return {'result': 'invalid_port'}
    if protocol == 'http':
        client = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
        try:
            client.request('GET', '/', headers={'Connection': 'close'})
            reply = client.getresponse()
            return {'result': 'responding', 'status': reply.status}
        except ConnectionRefusedError:
            return {'result': 'connection_refused'}
        except (TimeoutError, socket.timeout):
            return {'result': 'timeout'}
        except (OSError, http.client.HTTPException):
            return {'result': 'no_http_reply'}
        finally:
            client.close()
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=3) as stream:
            banner = stream.recv(256)
        return {'result': 'responding' if banner.startswith(b'SSH-2.0-') else 'no_ssh_banner'}
    except ConnectionRefusedError:
        return {'result': 'connection_refused'}
    except (TimeoutError, socket.timeout):
        return {'result': 'timeout'}
    except OSError:
        return {'result': 'connection_failed'}


def main():
    os.umask(0o077)
    sys.path.insert(0, str(APP))
    fleet = STATE / 'security-migration'
    state = obj(fleet / 'state.json')
    phase = state.get('phase')
    allowed = {'preparing', 'waiting_access', 'waiting_devices', 'arming', 'activating',
               'trial', 'committing', 'retiring', 'complete', 'failed', 'recovering', 'rolling_back','partial'}
    print(json.dumps({'phase': phase if phase in allowed else 'unknown',
                      'commit_decided': state.get('commit_decided') is True}), flush=True)
    print('SERVICES=' + json.dumps({name: service(name) for name in
                                  ['owrt-remote', 'owrt-remote-xray', 'owrt-remote-fleet']}), flush=True)
    print('VPS_DISK=' + json.dumps({name: {'free_mib': round(shutil.disk_usage(name).free / 1048576, 1)}
                                  for name in ['/', '/var/lib/owrt-remote', '/etc/xray']}), flush=True)
    live_config = obj(XRAY)
    expected_pid = service('owrt-remote-xray').get('MainPID', '0')
    for inbound in live_config.get('inbounds', []):
        if inbound.get('protocol') == 'vless' and type(inbound.get('port')) is int:
            print('PORT_OWNERSHIP=' + json.dumps(listener_ownership(inbound['port'], expected_pid)), flush=True)
    from hub_fleet_entry import Entry
    Entry().verified()
    print('INSTALLED_SIGNED_HUB=ok', flush=True)
    directory = fleet / 'server'
    if not (directory / 'ready.json').is_file():
        recovery = state.get('recovery_id', '')
        if not isinstance(recovery, str) or not re.fullmatch('[a-f0-9]{32}', recovery):
            raise ValueError('No server snapshot available for this attempt')
        directory = fleet / 'attempts' / recovery / 'server'
    ready = obj(directory / 'ready.json')
    if ready.get('campaign') != state.get('id'):
        raise ValueError('Server snapshot belongs to another campaign')
    if ready.get('cohort')!=state.get('cohort'):
        raise ValueError('Server snapshot belongs to another cohort')
    failure=ready.get('activation_failure')
    if isinstance(failure,dict):
        from hub_fleet_driver import ACTIVATION_STAGES
        print('LAST_ACTIVATION_FAILURE='+json.dumps({'step':failure.get('step') if
            failure.get('step') in ACTIVATION_STAGES else 'unknown',
            'at':failure.get('at') if type(failure.get('at')) is int else None}),flush=True)
    names=['future.json','future.env']
    if ready.get('stage')!='retired':names+=['previous.json','previous.env']
    blobs = {name: read(directory / name) for name in names}
    if any(sha(value) != ready.get('files', {}).get(name) for name, value in blobs.items()):
        raise ValueError('Server snapshot checksum mismatch')
    future=json.loads(blobs['future.json'])
    tag=ready.get('tls_tag','owrt-remote-vless')
    tls_inbounds=[n for n in future.get('inbounds',[]) if n.get('tag')==tag]
    if len(tls_inbounds)!=1 or tls_inbounds[0].get('streamSettings',{}).get('security')!='tls':
        raise ValueError('Correlated TLS listener missing')
    tls_inbound=tls_inbounds[0]
    print('TRIAL_TLS_LISTENER='+json.dumps({'port':tls_inbound.get('port'),'security':'tls',
        'parallel':ready.get('parallel') is True,'retains_legacy':ready.get('legacy') is True}),flush=True)
    print('TRIAL_PORT_OWNERSHIP='+json.dumps(listener_ownership(tls_inbound['port'],expected_pid)),flush=True)
    live = read(XRAY)
    env_path = Path('/etc/owrt-remote/hub.env')
    env = read(env_path) if env_path.exists() else b''
    print('SNAPSHOT=' + json.dumps({'stage': ready.get('stage') if ready.get('stage') in
        {'prepared', 'activating', 'trial', 'rolling_back', 'rolled_back', 'retired'} else 'unknown',
        'live_config_matches_previous': sha(live) == ready['files']['previous.json'],
        'live_config_matches_future': sha(live) == sha(blobs['future.json']),
        'live_environment_matches_previous': sha(env) == ready['files']['previous.env'],
        'live_environment_matches_future': sha(env) == sha(blobs['future.env'])}), flush=True)
    from hub_fleet_driver import ServerTransportDriver, tls_context
    inbound = ServerTransportDriver.managed(json.loads(live))
    print('LIVE_XRAY=' + json.dumps({'transport': inbound.get('streamSettings', {}).get('security', 'none'),
                                    'port': inbound.get('port')}), flush=True)
    try:
        tls_context(ready['certificate'], ready['key'], ready['hostname'])
        print('TLS_CERTIFICATE_KEY_CHAIN_AND_NAME=ok', flush=True)
    except Exception as error:
        code = getattr(error, 'verify_code', None)
        print('TLS_CERTIFICATE_CHECK=' + json.dumps({'exception': type(error).__name__,
              'verify_code': code if type(code) is int else None}), flush=True)
    unit = service('owrt-remote-xray')
    pid = unit.get('MainPID', '')
    if re.fullmatch('[1-9][0-9]{0,9}', pid):
        command = read(Path('/proc') / pid / 'cmdline', 65536).rstrip(b'\0').split(b'\0')
        expected = [b'run', b'-config', os.fsencode(XRAY)]
        path_ok = len(command) == 4 and command[1:] == expected
        binary = Path(os.fsdecode(command[0]))
        print('XRAY_PROCESS=' + json.dumps({'expected_config_arguments': path_ok,
            'uses_default_driver_binary': binary.resolve() == Path('/usr/local/bin/xray').resolve(),
            'pid_changed_from_previous': int(pid) != ready.get('previous_process', {}).get('pid')}), flush=True)
        if path_ok and binary.is_absolute() and binary.is_file():
            result = subprocess.run([str(binary), 'run', '-test', '-config', str(directory / 'future.json')],
                                    capture_output=True, timeout=20, check=False)
            print('FUTURE_CONFIG_TEST=' + json.dumps({'rc': result.returncode,
                'categories': categories(result.stdout + result.stderr)}), flush=True)
    journal = subprocess.run(['journalctl', '-u', 'owrt-remote-xray', '-u', 'owrt-remote-fleet',
        '--since=@' + str(int(time.time()) - 3600), '-n', '2000', '--no-pager', '-o', 'json'],
        capture_output=True, timeout=15, check=False)
    counts = {name: 0 for name in PATTERNS}
    for line in journal.stdout.splitlines():
        try:
            message = json.loads(line).get('MESSAGE', '')
        except (ValueError, AttributeError):
            continue
        if isinstance(message, str):
            for name in categories(message.encode()):
                counts[name] += 1
    print('XRAY_JOURNAL_CATEGORIES=' + json.dumps(counts), flush=True)
    connection = sqlite3.connect((STATE / 'hub.db').as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = {row['id']: dict(row) for row in connection.execute('select * from routers')}
    finally:
        connection.close()
    clients = {item.get('id') for listener in live_config.get('inbounds',[]) if listener.get('protocol')=='vless'
               for item in listener.get('settings',{}).get('clients',[])}
    for ident, node in state.get('nodes', {}).items():
        if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}', ident):
            continue
        if node.get('phase') in {'not_installed', 'removed', 'skipped_empty'}:
            continue
        row = rows.get(ident, {})
        try:status=json.loads(row.get('status_json') or '{}')
        except (ValueError,TypeError):status={}
        if not isinstance(status,dict):status={}
        value = {'id': ident, 'phase': node.get('phase'),
                 'deferred':node.get('deferred') is True,'completed':node.get('completed') is True,
                 'saved_port':row.get('vless_port'),
                 'registry_matches_previous': all(row.get(k) == node.get(old) for k, old in
                    [('vless_uuid', 'old_uuid'), ('ssh_vless_uuid', 'old_ssh_uuid')]),
                 'server_accepts_previous_identity': all(node.get(k) in clients for k in ['old_uuid', 'old_ssh_uuid']),
                 'registry_matches_future':all(row.get(k)==node.get(new) for k,new in
                     [('vless_uuid','uuid'),('ssh_vless_uuid','ssh_uuid')]),
                 'server_accepts_future_identity':all(node.get(k) in clients for k in ['uuid','ssh_uuid']),
                 'heartbeat_tls':status.get('transport_security')=='tls',
                 'heartbeat_tls_name_matches':status.get('tls_server_name')==ready.get('hostname'),
                 'heartbeat_security_revision_matches':status.get('agent_security_revision')==1,
                 'heartbeat_xray_running':status.get('xray')=='running',
                 'heartbeat_age_seconds': round(time.time() - row['last_seen']) if row.get('last_seen') else None}
        print('ROUTER=' + json.dumps(value), flush=True)
        if phase in {'failed', 'preparing', 'recovering', 'waiting_access', 'waiting_devices','partial','committing','retiring','complete'}:
            print('TUNNELS=' + json.dumps({'id': ident, 'http': tunnel(row.get('entry_port'), 'http'),
                                          'ssh': tunnel(row.get('ssh_entry_port'), 'ssh')}), flush=True)
    print('FLEET_SERVER_READ_ONLY_OK', flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('FLEET_SERVER_DIAGNOSTIC_FAILED=' + type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
