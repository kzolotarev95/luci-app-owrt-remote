#!/usr/bin/env python3
"""Move server profiles to one TLS port, retaining the old device endpoints.

This root-only local repair does not execute commands on routers. Their keys
remain valid on both endpoints until their UCI port has been changed.
"""
import argparse
import fcntl
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

STATE = Path('/var/lib/owrt-remote')
CONFIG = Path('/etc/xray/owrt-remote.json')
ENV = Path('/etc/owrt-remote/hub.env')
TRANSITION = Path('/etc/owrt-remote/xray-port-transition.json')
POLICY = Path('/opt/owrt-remote/xray-router-port-policy.py')
HOOK = Path('/etc/systemd/system/owrt-remote-xray.service.d/80-port-policy.conf')
BACKUPS = Path('/root')


def run(args, timeout=30):
    value = subprocess.run(args, capture_output=True, timeout=timeout)
    if value.returncode:
        raise OSError('Operation failed: ' + args[0])
    return value.stdout


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError('Refusing symlink: ' + str(path))
    fd, name = tempfile.mkstemp(prefix='.hub-port-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def encode(value):
    return (json.dumps(value, sort_keys=True, indent=2) + '\n').encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def metadata_paths():
    return [STATE/'security-migration/last-working'/name for name in ('xray.json', 'hub.env', 'ready.json')] + [
        STATE/'security-migration/bridge.json', STATE/'security-bridge/ready.json']


def paths():
    return [CONFIG, ENV, TRANSITION, POLICY, HOOK, *metadata_paths()]


def inventory(conn):
    conn.row_factory = sqlite3.Row
    return [dict(row) for row in conn.execute('select * from routers where coalesce(deleted_at,0)=0')]


def identities(rows):
    return {r['id']: [r['vless_uuid'], r['ssh_vless_uuid']] for r in rows}


def firewall_preflight(port):
    # Do not silently override an operator's firewall policy. Fresh installs
    # open 8445 in install-vps.sh; this check covers older installations.
    import shutil
    if shutil.which('ufw'):
        status = run(['env', 'LC_ALL=C', 'ufw', 'status']).decode()
        if 'Status: active' in status and not re.search(r'^'+str(port)+r'/tcp\s+ALLOW(?: IN)?\s+Anywhere(?:\s+#.*)?\s*$', status, re.M):
            raise ValueError('UFW is active: allow 8445/tcp on this VPS, then repeat the fix')


def tls(port, host):
    deadline = time.monotonic()+12
    while True:
        try:
            with socket.create_connection(('127.0.0.1', port), 3) as raw:
                with ssl.create_default_context().wrap_socket(raw, server_hostname=host):
                    return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.25)


def update_metadata(config, env, rows):
    final = STATE/'security-migration/last-working'
    if (final/'ready.json').exists():
        seal = json.loads((final/'ready.json').read_bytes())
        seal['files'] = {'xray.json': sha(config), 'hub.env': sha(env)}
        seal['identities'] = {r['id']: {'uuid': r['vless_uuid'], 'ssh_uuid': r['ssh_vless_uuid']} for r in rows}
        seal['operator_repair'] = 'tls-port-8445'
        atomic(final/'xray.json', config); atomic(final/'hub.env', env)
        atomic(final/'ready.json', encode(seal))
    for path in metadata_paths()[-2:]:
        if path.exists():
            value = json.loads(path.read_bytes())
            value['files']['hub.env']['sha256'] = sha(env)
            atomic(path, encode(value))


def restore_files(backup, plan):
    allowed = {str(p) for p in paths()}
    if {item['path'] for item in plan['files']} != allowed:
        raise ValueError('Backup file inventory differs')
    for item in plan['files']:
        path = Path(item['path'])
        if item['present']:
            data = (backup/item['backup']).read_bytes()
            if sha(data) != item['sha256']:
                raise ValueError('Backup checksum differs')
            atomic(path, data)
        else:
            if path.is_symlink():
                raise ValueError('Refusing symlink restore')
            path.unlink(missing_ok=True)


def restore_rows(conn, plan):
    current = inventory(conn)
    if identities(current) != plan['identities']:
        raise ValueError('Router instances changed; review required')
    for ident, port in plan['previous_ports'].items():
        conn.execute('update routers set vless_port=? where id=?', (port, ident))
    conn.commit()


def snapshot(rows, port, *, mode='profiles'):
    backup = BACKUPS/('owrt-hub-8445-before-'+time.strftime('%Y%m%d-%H%M%S', time.gmtime())+'-'+secrets.token_hex(4))
    backup.mkdir(mode=0o700)
    plan = {'schema': 1, 'mode': mode, 'stage': 'prepared', 'identities': identities(rows),
            'previous_ports': {r['id']: r['vless_port'] for r in rows}, 'target_port': port, 'files': []}
    for index, path in enumerate(paths()):
        if path.is_symlink():
            raise ValueError('Refusing symlink snapshot')
        item = {'path': str(path), 'present': path.exists(), 'backup': 'file-'+str(index)}
        if path.exists():
            data = path.read_bytes(); atomic(backup/item['backup'], data); item['sha256'] = sha(data)
        plan['files'].append(item)
    atomic(backup/'plan.json', encode(plan))
    return backup, plan


def port_environment(before, port):
    lines = [line for line in before.decode().splitlines()
             if line.strip().split('=', 1)[0] != 'OWRT_REMOTE_VLESS_PORT']
    return ('\n'.join(lines+['OWRT_REMOTE_VLESS_PORT='+str(port)])+'\n').encode()


def update_env_metadata(env):
    final = STATE/'security-migration/last-working'
    if (final/'ready.json').exists():
        seal = json.loads((final/'ready.json').read_bytes())
        seal['files']['hub.env'] = sha(env)
        atomic(final/'hub.env', env)
        atomic(final/'ready.json', encode(seal))
    for path in metadata_paths()[-2:]:
        if path.exists():
            value = json.loads(path.read_bytes())
            value['files']['hub.env']['sha256'] = sha(env)
            atomic(path, encode(value))


def verify_hub_default(port, proc=Path('/proc')):
    deadline = time.monotonic()+12
    while True:
        try:
            pid = run(['systemctl', 'show', 'owrt-remote', '--property=MainPID', '--value']).decode().strip()
            if pid.isdecimal() and int(pid) > 1:
                environment = (proc/pid/'environ').read_bytes().split(b'\0')
                if ('OWRT_REMOTE_VLESS_PORT='+str(port)).encode() in environment:
                    return
        except OSError:
            pass
        if time.monotonic() >= deadline:
            raise ValueError('Hub did not confirm the new default port')
        time.sleep(.25)


def install_empty(args, conn, policy):
    # An empty Hub needs a default for the first card, not dummy identities or
    # a fabricated TLS listener. Keep its existing Xray and operator config.
    policy.check_ports({'inbounds': [{'port': args.port}]})
    before = ENV.read_bytes() if ENV.exists() else b''
    after = port_environment(before, args.port)
    backup, plan = snapshot([], args.port, mode='defaults_only')
    print('HUB_8445_BACKUP='+str(backup), flush=True)
    stopped = False; mutated = False
    try:
        run(['systemctl', 'stop', 'owrt-remote']); stopped = True
        conn.execute('begin immediate')
        if inventory(conn) or (ENV.read_bytes() if ENV.exists() else b'') != before:
            raise ValueError('Configuration changed during preflight')
        mutated = True
        atomic(ENV, after)
        update_env_metadata(after)
        conn.commit()
        run(['systemctl', 'start', 'owrt-remote'])
        verify_hub_default(args.port)
        stopped = False
        plan['stage'] = 'installed'
        plan['installed_hashes'] = {str(p): sha(p.read_bytes()) for p in paths() if p.exists()}
        atomic(backup/'plan.json', encode(plan))
        print('HUB_8445_SERVER_READY='+json.dumps({'port': args.port, 'profiles': 0,
            'defaults_only': True, 'keys_unchanged': True, 'xray_config_unchanged': True,
            'tls_listener_verified': False, 'device_port_change_required': []}), flush=True)
    except BaseException:
        if mutated:
            run(['systemctl', 'stop', 'owrt-remote']); stopped = True
        conn.rollback()
        if mutated:
            restore_files(backup, plan)
        plan['stage'] = 'rolled_back'; atomic(backup/'plan.json', encode(plan))
        raise
    finally:
        if stopped:
            run(['systemctl', 'start', 'owrt-remote'])


def install(args):
    migration = STATE/'security-migration/state.json'
    if migration.exists() and json.loads(migration.read_bytes()).get('phase') != 'complete':
        raise ValueError('Finish or recover the existing TLS migration first')
    firewall_preflight(args.port)
    conn = sqlite3.connect(STATE/'hub.db', timeout=15)
    try:
        rows = inventory(conn)
        spec = importlib.util.spec_from_file_location('hub_port_policy', Path(__file__).with_name('xray-router-port-policy.py'))
        policy = importlib.util.module_from_spec(spec); spec.loader.exec_module(policy)
        if not rows:
            return install_empty(args, conn, policy)
        before = CONFIG.read_bytes(); config = json.loads(before)
        env_before = ENV.read_bytes()
        env_values = dict(line.strip().split('=', 1) for line in env_before.decode().splitlines()
                          if '=' in line and not line.lstrip().startswith('#'))
        host = (env_values.get('OWRT_REMOTE_REVERSE_TLS_SERVER_NAME') or
                urlsplit(env_values.get('OWRT_REMOTE_PUBLIC_URL', '')).hostname or '').strip('\"\'')
        if not host or re.search(r'[^A-Za-z0-9.-]', host):
            raise ValueError('Expected the configured TLS server name')
        # First validate uniqueness and uniform TLS policy before introducing aliases.
        previous_transition = json.loads(TRANSITION.read_bytes()) if TRANSITION.exists() else {}
        policy.plan(config, rows, previous_transition)
        previous_sources = previous_transition.get('source_ports', {})
        source_ports = {r['id']: previous_sources.get(r['id'], int(r['vless_port'])) for r in rows}
        source_ports = {key: port for key, port in source_ports.items() if port != args.port}
        transition = {'target_port': args.port, 'router_ids': sorted(source_ports),
                      'legacy_ports': sorted(set(source_ports.values())), 'source_ports': source_ports}
        desired = [dict(r, vless_port=args.port) for r in rows]
        future = policy.plan(config, desired, transition)
        known = {r[k] for r in rows for k in ('vless_uuid', 'ssh_vless_uuid') if r[k]}
        clients = {u['id'] for i in future['inbounds'] if str(i.get('tag', '')).startswith('owrt-remote-vless')
                   for u in i.get('settings', {}).get('clients', [])}
        if clients != known:
            raise ValueError('Managed clients differ from active router inventory')
        # Do not skip ownership checks for compatibility ports during installation.
        policy.check_ports(future)
        after = encode(future)
        env_after = port_environment(env_before, args.port)
        backup, plan = snapshot(rows, args.port)
        atomic(backup/'candidate.json', after)
        run(['/usr/local/bin/xray', 'run', '-test', '-config', str(backup/'candidate.json')])
        atomic(backup/'plan.json', encode(plan))
        print('HUB_8445_BACKUP='+str(backup), flush=True)
        stopped = False; mutated = False
        try:
            run(['systemctl', 'stop', 'owrt-remote']); stopped = True
            conn.execute('begin immediate')
            current = inventory(conn)
            if (identities(current) != identities(rows) or
                    {r['id']: r['vless_port'] for r in current} != plan['previous_ports'] or
                    CONFIG.read_bytes() != before or ENV.read_bytes() != env_before):
                raise ValueError('Configuration changed during preflight')
            mutated = True
            atomic(TRANSITION, encode(transition))
            atomic(POLICY, Path(__file__).with_name('xray-router-port-policy.py').read_bytes())
            atomic(HOOK, b'[Service]\nExecStartPre=/usr/bin/python3 /opt/owrt-remote/xray-router-port-policy.py\n')
            atomic(CONFIG, after); atomic(ENV, env_after)
            for row in rows:
                conn.execute('update routers set vless_port=? where id=?', (args.port, row['id']))
            conn.commit()
            run(['systemctl', 'daemon-reload'])
            run(['systemctl', 'restart', 'owrt-remote-xray'])
            for port in {int(i['port']) for i in future['inbounds'] if i.get('protocol') == 'vless'}:
                tls(port, host)
            update_metadata(CONFIG.read_bytes(), env_after, desired)
            run(['systemctl', 'start', 'owrt-remote']); stopped = False
            plan['stage'] = 'installed'
            plan['installed_hashes'] = {str(p): sha(p.read_bytes()) for p in paths() if p.exists()}
            atomic(backup/'plan.json', encode(plan))
            print('HUB_8445_SERVER_READY='+json.dumps({'port': args.port, 'profiles': len(rows),
                'keys_unchanged': True, 'legacy_ports_retained': transition['legacy_ports'],
                'device_port_change_required': sorted(source_ports)}), flush=True)
        except BaseException:
            run(['systemctl', 'stop', 'owrt-remote']); stopped = True
            conn.rollback()
            if mutated:
                restore_files(backup, plan); restore_rows(conn, plan)
                run(['systemctl', 'daemon-reload']); run(['systemctl', 'restart', 'owrt-remote-xray'])
            plan['stage'] = 'rolled_back'; atomic(backup/'plan.json', encode(plan))
            raise
        finally:
            if stopped:
                run(['systemctl', 'start', 'owrt-remote'])
    finally:
        conn.close()


def rollback(args):
    backup = Path(args.backup).resolve()
    if backup.parent != BACKUPS.resolve() or not re.fullmatch(r'owrt-hub-8445-before-[0-9-]+-[a-f0-9]{8}', backup.name):
        raise ValueError('Invalid backup path')
    plan = json.loads((backup/'plan.json').read_bytes())
    if plan.get('stage') != 'installed':
        raise ValueError('Backup is not an installed transition')
    for path in paths():
        expected = plan['installed_hashes'].get(str(path))
        if path.is_symlink() or (sha(path.read_bytes()) if path.exists() else None) != expected:
            raise ValueError('Configuration changed; rollback requires review')
    conn = sqlite3.connect(STATE/'hub.db', timeout=15)
    try:
        if identities(inventory(conn)) != plan['identities']:
            raise ValueError('Router instances changed; rollback requires review')
        run(['systemctl', 'stop', 'owrt-remote'])
        try:
            conn.execute('begin immediate')
            if identities(inventory(conn)) != plan['identities']:
                raise ValueError('Router instances changed during rollback')
            restore_files(backup, plan); restore_rows(conn, plan)
            if plan.get('mode') != 'defaults_only':
                run(['systemctl', 'daemon-reload']); run(['systemctl', 'restart', 'owrt-remote-xray'])
        finally:
            run(['systemctl', 'start', 'owrt-remote'])
        plan['stage'] = 'rolled_back'; atomic(backup/'plan.json', encode(plan))
        print('HUB_8445_SERVER_ROLLED_BACK', flush=True)
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['install', 'rollback'])
    parser.add_argument('--expected-ip', required=True)
    parser.add_argument('--port', type=int, default=8445)
    parser.add_argument('--backup')
    args = parser.parse_args()
    expected = str(ipaddress.IPv4Address(args.expected_ip))
    if os.geteuid() != 0 or args.port != 8445:
        raise ValueError('Root and target port 8445 required')
    addresses = run(['ip', '-o', '-4', 'addr', 'show', 'scope', 'global']).decode()
    if not re.search(r'\binet '+re.escape(expected)+r'/', addresses):
        raise ValueError('Wrong VPS IPv4 address')
    os.umask(0o077)
    # Allow ordinary TERM/INT to take the transaction's rollback path.
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(InterruptedError('Interrupted')))
    lockpath = STATE/'security-migration/worker.lock' if (STATE/'security-migration').exists() else STATE/'tls-port.lock'
    with lockpath.open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        install(args) if args.action == 'install' else rollback(args)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('HUB_8445_FAILED='+type(error).__name__+((': '+str(error)) if isinstance(error, ValueError) else ''), flush=True)
        raise SystemExit(1)
