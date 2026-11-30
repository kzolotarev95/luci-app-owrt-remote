#!/usr/bin/env python3
"""Restore the known pre-transition Hub only when no device was migrated."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import urllib.request

APP = Path('/opt/owrt-remote')
STATE = Path('/var/lib/owrt-remote')
PREVIOUS = 'fe7ffc0f4b5903fff07e393b0ff752ff9b2b9ca1ce13557954be37c3124e0f87'
INCOMPLETE = 'ec133ddfb5b21d329bda6e1090fec5b06ae229e92afeae8edf814a1438c7f60d'


def checked(path):
    if any(p.is_symlink() for p in [path, *path.parents]):
        raise ValueError('Symbolic link requires manual review')
    return path


def data(path, limit=4194304):
    checked(path)
    with path.open('rb') as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError('File exceeds recovery limit')
    return value


def obj(path):
    value = json.loads(data(path))
    if not isinstance(value, dict):
        raise ValueError('Invalid state object')
    return value


def digest(value):
    return hashlib.sha256(value).hexdigest()


def atomic(path, value, mode):
    checked(path)
    temporary = path.with_name('.' + path.name + '.recovery-' + secrets.token_hex(8))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def recover():
    if os.geteuid() != 0:
        raise ValueError('Run this recovery as root')
    directory = checked(STATE / 'panel-update')
    with checked(directory / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        target = APP / 'owrt-remote-hub.py'
        current = data(target)
        job = obj(directory / 'job.json')
        if digest(current) != INCOMPLETE or job.get('previous_revision') != PREVIOUS:
            raise ValueError('This recovery does not match the installed update')
        if job.get('revision') != INCOMPLETE:
            raise ValueError('Update receipt differs from the incomplete Hub')
        bridge = STATE / 'security-bridge/ready.json'
        if bridge.exists() and obj(bridge).get('stage') != 'rolled_back':
            raise ValueError('Bridge components still active; guarded component recovery is required')
        fleet = STATE / 'security-migration/state.json'
        if fleet.exists():
            state = obj(fleet)
            nodes = state.get('nodes')
            if (state.get('schema') != 1 or state.get('commit_decided') or
                    state.get('phase') not in {'preparing', 'waiting_access', 'waiting_devices', 'failed', 'bridge_reset'} or
                    not isinstance(nodes, dict) or any(not isinstance(n, dict) or n.get('attempt_started') or
                    n.get('phase') not in {'waiting_access', 'queued', 'offline', 'not_installed'} for n in nodes.values())):
                raise ValueError('Device transition has started; legacy recovery is forbidden')
        for path in [STATE / 'agent-credentials-v2.key',
                     Path('/etc/systemd/system/owrt-remote.service.d/security-bridge.conf')]:
            checked(path)
            if path.exists():
                raise ValueError('Protected credentials or bridge service are present; manual review required')
        reverse = obj(Path('/etc/xray/owrt-remote.json'))
        inbound = next((v for v in reverse.get('inbounds', []) if v.get('tag') == 'owrt-remote-vless'), None)
        if not inbound or inbound.get('streamSettings', {}).get('security', 'none') != 'none':
            raise ValueError('Reverse transport already protected or unknown; recovery forbidden')
        previous = data(directory / 'previous.py')
        if digest(previous) != PREVIOUS:
            raise ValueError('Previous Hub is not the exact verified pre-transition build')
        compile(previous, 'verified-previous-hub.py', 'exec', dont_inherit=True)
        snapshot = checked(STATE / ('recovery-incomplete-update-' + time.strftime('%Y%m%d-%H%M%S') + '-' + secrets.token_hex(4)))
        snapshot.mkdir(mode=0o700)
        atomic(snapshot / 'incomplete-hub.py', current, 0o600)
        atomic(snapshot / 'job.json', data(directory / 'job.json'), 0o600)
        atomic(snapshot / 'verified-previous-hub.py', previous, 0o600)
        atomic(target, previous, 0o755)
        job.update(status='failed', updated_at=time.time(), message=
                   'Панель восстановлена после неполной установки. Переключение роутеров не выполнялось. Не повторяйте обновление до исправления комплектации.')
        atomic(directory / 'job.json', json.dumps(job, ensure_ascii=False).encode(), 0o600)
        subprocess.run(['systemctl', 'restart', 'owrt-remote'], check=True, timeout=35)
        print('RECOVERY_BACKUP=' + str(snapshot), flush=True)
        for _ in range(30):
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                        'http://127.0.0.1:8088/health?panel-update=1', timeout=2) as response:
                    health = json.loads(response.read(65536))
                if health.get('ok') is True and health.get('revision') == PREVIOUS:
                    print('HUB_RECOVERED_OK; exact_previous_revision=' + PREVIOUS)
                    return
            except (OSError, ValueError):
                pass
            time.sleep(1)
        raise RuntimeError('Previous Hub restored, but health is not confirmed; inspect systemctl status owrt-remote')


if __name__ == '__main__':
    try:
        recover()
    except Exception as error:
        raise SystemExit('RECOVERY_STOPPED: ' + str(error))
