#!/usr/bin/env python3
"""Local, reversible TLS port repair for one explicitly selected router.

Runs on the affected VPS. It preserves identities and other routers' ports;
the router itself must confirm its new endpoint separately.
"""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import time

ROOT = Path('/var/lib/owrt-remote')
CONFIG = Path('/etc/xray/owrt-remote.json')
ENV = Path('/etc/owrt-remote/hub.env')
HOST = 'bronsvn.developer.li'
BACKUPS = Path('/root')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError('Refusing symlink')
    fd, name = tempfile.mkstemp(prefix='.tls-port-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def run(args):
    result = subprocess.run(args, capture_output=True, timeout=25)
    if result.returncode:
        raise OSError('Fixed operation failed: ' + args[0])
    return result.stdout


def metadata_paths():
    return [ROOT / 'security-migration' / 'last-working' / name for name in ('xray.json', 'hub.env', 'ready.json')] + [
        ROOT / 'security-migration' / 'bridge.json', ROOT / 'security-bridge' / 'ready.json']


def read_rows(connection):
    connection.row_factory = sqlite3.Row
    return [dict(row) for row in connection.execute('select * from routers where coalesce(deleted_at,0)=0')]


def validate_listener(port):
    end = time.monotonic() + 12
    while True:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=3) as raw:
                with ssl.create_default_context().wrap_socket(raw, server_hostname=HOST):
                    return
        except OSError:
            if time.monotonic() >= end:
                raise
            time.sleep(.25)


def apply(args):
    state = json.loads((ROOT / 'security-migration/state.json').read_bytes())
    if state.get('phase') != 'complete':
        raise ValueError('Finish the current migration first')
    pid = run(['systemctl', 'show', 'owrt-remote-xray', '--property=MainPID', '--value']).decode().strip()
    owners = run(['ss', '-H', '-ltnp', 'sport = :' + str(args.port)]).decode()
    if owners.strip() and set(re.findall(r'pid=([0-9]+)', owners)) != {pid}:
        raise ValueError('Target port is owned by another process')
    connection = sqlite3.connect(ROOT / 'hub.db', timeout=15)
    try:
        rows = read_rows(connection)
        selected = next(row for row in rows if row['id'] == args.router_id)
        if selected.get('transport_security') not in ('tls', ''):
            raise ValueError('This repair accepts TLS profiles only')
        old_port = int(selected['vless_port'])
        if old_port == args.port:
            raise ValueError('Router registry already uses the requested port')
        before = CONFIG.read_bytes()
        source = json.loads(before)
        spec = importlib.util.spec_from_file_location('tls_port_policy', Path(__file__).with_name('xray-router-port-policy.py'))
        policy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(policy)
        selected['vless_port'] = args.port
        future = policy.plan(source, rows)
        env_before = ENV.read_bytes()
        lines = [line for line in env_before.decode().splitlines()
                 if line.strip().split('=', 1)[0] != 'OWRT_REMOTE_VLESS_PORT']
        env_after = ('\n'.join(lines + ['OWRT_REMOTE_VLESS_PORT=' + str(args.port)]) + '\n').encode()
        after = (json.dumps(future, ensure_ascii=False, indent=2) + '\n').encode()
        backup = BACKUPS / ('owrt-tls-port-before-' + time.strftime('%Y%m%d-%H%M%S', time.gmtime()) + '-' + secrets.token_hex(4))
        backup.mkdir(mode=0o700)
        for name, data in [('previous.json', before), ('future.json', after), ('previous.env', env_before), ('future.env', env_after)]:
            atomic(backup / name, data)
        run(['/usr/local/bin/xray', 'run', '-test', '-config', str(backup / 'future.json')])
        plan = {'schema': 1, 'router_id': args.router_id, 'old_port': old_port, 'new_port': args.port,
                'uuid': selected['vless_uuid'], 'ssh_uuid': selected['ssh_vless_uuid'], 'stage': 'prepared',
                'config_sha256': digest(before), 'future_sha256': digest(after), 'metadata': []}
        for index, path in enumerate(metadata_paths()):
            item = {'path': str(path), 'present': path.exists(), 'backup': 'metadata-' + str(index)}
            if path.exists():
                atomic(backup / item['backup'], path.read_bytes())
            plan['metadata'].append(item)
        atomic(backup / 'plan.json', json.dumps(plan).encode())
        print('TLS_PORT_BACKUP=' + str(backup), flush=True)
        hub_stopped = False
        try:
            run(['systemctl', 'stop', 'owrt-remote'])
            hub_stopped = True
            connection.execute('begin immediate')
            current = connection.execute('select vless_uuid,ssh_vless_uuid,vless_port from routers where id=? and coalesce(deleted_at,0)=0', (args.router_id,)).fetchone()
            if tuple(current) != (plan['uuid'], plan['ssh_uuid'], old_port) or CONFIG.read_bytes() != before or ENV.read_bytes() != env_before:
                raise ValueError('Profile changed during preflight')
            atomic(CONFIG, after)
            atomic(ENV, env_after)
            connection.execute('update routers set vless_port=? where id=?', (args.port, args.router_id))
            connection.commit()
            plan['stage'] = 'applied'
            atomic(backup / 'plan.json', json.dumps(plan).encode())
            run(['systemctl', 'restart', 'owrt-remote-xray'])
            for port in {int(i['port']) for i in future['inbounds'] if i.get('protocol') == 'vless'}:
                validate_listener(port)
            final = ROOT / 'security-migration/last-working'
            atomic(final / 'xray.json', after)
            atomic(final / 'hub.env', env_after)
            seal = json.loads((final / 'ready.json').read_bytes())
            seal['files'] = {'xray.json': digest(after), 'hub.env': digest(env_after)}
            seal['identities'] = {row['id']: {'uuid': row['vless_uuid'], 'ssh_uuid': row['ssh_vless_uuid']} for row in rows}
            seal['operator_repair'] = 'tls-port'
            atomic(final / 'ready.json', json.dumps(seal).encode())
            for path in metadata_paths()[-2:]:
                value = json.loads(path.read_bytes())
                value['files']['hub.env']['sha256'] = digest(env_after)
                atomic(path, json.dumps(value).encode())
            run(['systemctl', 'start', 'owrt-remote'])
            hub_stopped = False
            plan['stage'] = 'installed'
            atomic(backup / 'plan.json', json.dumps(plan).encode())
            print('TLS_PORT_SERVER_INSTALLED=' + json.dumps({'router_id': args.router_id, 'old_port_retained': old_port,
                  'new_port': args.port, 'new_router_default_port': args.port, 'identities_unchanged': True}), flush=True)
        except BaseException:
            run(['systemctl', 'stop', 'owrt-remote'])
            hub_stopped = True
            connection.rollback()
            atomic(CONFIG, before)
            atomic(ENV, env_before)
            connection.execute('update routers set vless_port=? where id=? and vless_uuid=? and ssh_vless_uuid=?',
                               (old_port, args.router_id, plan['uuid'], plan['ssh_uuid']))
            connection.commit()
            restore_metadata(backup, plan)
            run(['systemctl', 'restart', 'owrt-remote-xray'])
            plan['stage'] = 'rolled_back'
            atomic(backup / 'plan.json', json.dumps(plan).encode())
            raise
        finally:
            if hub_stopped:
                run(['systemctl', 'start', 'owrt-remote'])
    finally:
        connection.close()


def restore_metadata(backup, plan):
    allowed = set(metadata_paths())
    for item in plan['metadata']:
        path = Path(item['path'])
        if path not in allowed:
            raise ValueError('Invalid metadata restore path')
        if item['present']:
            atomic(path, (backup / item['backup']).read_bytes())
        else:
            path.unlink(missing_ok=True)


def rollback(args):
    backup = Path(args.backup).resolve()
    if backup.parent != BACKUPS.resolve() or not re.fullmatch(r'owrt-tls-port-before-[0-9-]+-[a-f0-9]{8}', backup.name):
        raise ValueError('Invalid backup path')
    plan = json.loads((backup / 'plan.json').read_bytes())
    if digest(CONFIG.read_bytes()) != plan['future_sha256'] or ENV.read_bytes() != (backup / 'future.env').read_bytes():
        raise ValueError('Current configuration changed; rollback requires review')
    connection = sqlite3.connect(ROOT / 'hub.db', timeout=15)
    try:
        connection.execute('begin immediate')
        row = connection.execute('select vless_uuid,ssh_vless_uuid,vless_port from routers where id=?', (plan['router_id'],)).fetchone()
        if row != (plan['uuid'], plan['ssh_uuid'], plan['new_port']):
            raise ValueError('Router instance changed')
        run(['systemctl', 'stop', 'owrt-remote'])
        try:
            atomic(CONFIG, (backup / 'previous.json').read_bytes())
            atomic(ENV, (backup / 'previous.env').read_bytes())
            connection.execute('update routers set vless_port=? where id=?', (plan['old_port'], plan['router_id']))
            connection.commit()
            restore_metadata(backup, plan)
            run(['systemctl', 'restart', 'owrt-remote-xray'])
        finally:
            run(['systemctl', 'start', 'owrt-remote'])
        plan['stage'] = 'rolled_back'
        atomic(backup / 'plan.json', json.dumps(plan).encode())
        print('TLS_PORT_ROLLBACK_OK', flush=True)
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['install', 'rollback'])
    parser.add_argument('--router-id', default='node-3')
    parser.add_argument('--port', type=int, default=8445)
    parser.add_argument('--backup')
    args = parser.parse_args()
    if os.geteuid() != 0 or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}', args.router_id) or not 1024 <= args.port <= 65535:
        raise ValueError('Invalid repair context')
    if '132.243.19.232/' not in run(['ip', '-o', '-4', 'addr', 'show', 'scope', 'global']).decode():
        raise ValueError('Wrong VPS')
    os.umask(0o077)
    with (ROOT / 'security-migration/worker.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        apply(args) if args.action == 'install' else rollback(args)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('TLS_PORT_REPAIR_FAILED=' + type(error).__name__ + (': ' + str(error) if isinstance(error, ValueError) else ''), flush=True)
        raise SystemExit(1)
