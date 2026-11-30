#!/usr/bin/env python3
"""Repair noexec /run for the already signed control campaign without replan."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

PROGRAM=Path('/opt/owrt-remote/fleet-ssh')
DROPIN=Path('/etc/systemd/system/owrt-remote-fleet.service.d/askpass.conf')
STATE=Path('/var/lib/owrt-remote')
PASSWORD_HELPER=b'#!/bin/sh\nexec /bin/cat -- "$OWRT_FLEET_PASSWORD_FILE"\n'
WRAPPER=b'''#!/bin/sh
# Only the fleet worker receives this PATH. No credential is stored here.
case "${SSH_ASKPASS:-}" in
  /run/owrt-remote-fleet/ssh-*/askpass.sh)
    SSH_ASKPASS=/opt/owrt-remote/fleet-ssh/ssh-askpass
    export SSH_ASKPASS
    ;;
esac
exec /usr/bin/ssh "$@"
'''
UNIT=b'[Service]\nEnvironment="PATH=/opt/owrt-remote/fleet-ssh:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"\n'
ALLOWED={'fleet-askpass-repair.py','ssh','ssh-askpass','askpass.conf'}


def verify(directory):
    raw=(directory/'manifest.json').read_bytes()
    if len(raw)>16384:raise ValueError('Repair manifest too large')
    result=subprocess.run(['openssl','pkeyutl','-verify','-pubin','-inkey','/opt/owrt-remote/update-public-key.pem',
        '-rawin','-in',str(directory/'manifest.json'),'-sigfile',str(directory/'manifest.sig')],capture_output=True,timeout=10)
    if result.returncode:raise ValueError('Repair signature did not verify')
    info=json.loads(raw)
    if info.get('schema')!=1 or set(info.get('files',{}))!=ALLOWED:raise ValueError('Unexpected repair inventory')
    for name,digest in info['files'].items():
        path=directory/name
        if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
            raise ValueError('Repair asset checksum mismatch')
    if ((directory/'ssh').read_bytes()!=WRAPPER or (directory/'ssh-askpass').read_bytes()!=PASSWORD_HELPER or
            (directory/'askpass.conf').read_bytes()!=UNIT):raise ValueError('Repair must contain only the fixed operation')


def run(args):
    result=subprocess.run(args,capture_output=True,timeout=25,check=False)
    if result.returncode:raise OSError('Fleet service operation failed')


def targets():return {PROGRAM/'ssh':(WRAPPER,0o700),PROGRAM/'ssh-askpass':(PASSWORD_HELPER,0o700),DROPIN:(UNIT,0o644)}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('install','rollback'));parser.add_argument('directory',type=Path)
    args=parser.parse_args();os.umask(0o077)
    if os.name!='posix' or os.geteuid()!=0:raise ValueError('Linux root required')
    verify(args.directory)
    sys.path.insert(0,'/opt/owrt-remote')
    from hub_fleet_entry import Entry
    from hub_fleet_migration import atomic
    import fcntl
    # The coordinator holds this same lock throughout a device operation.
    # Never kill its SSH midway through an install just to change the helper.
    worker_lock=(STATE/'security-migration/worker.lock').open('a+b')
    fcntl.flock(worker_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    entry=Entry();state,record=entry.verified()
    if state.get('commit_decided') or state['phase'] not in {'preparing','waiting_access','waiting_devices'}:
        raise ValueError('Apply only before TLS activation')
    if any(node['phase'] in {'installing','waiting_agent'} for node in state['nodes'].values()):
        raise ValueError('An agent operation is active; wait for it to finish')
    if not Path('/usr/bin/ssh').is_file():raise ValueError('System OpenSSH client missing')
    if (PROGRAM.is_symlink() or DROPIN.is_symlink() or any(parent.is_symlink() for parent in DROPIN.parents)
            or any(parent.is_symlink() for parent in PROGRAM.parents)):
        raise ValueError('Custom repair paths require review')
    backup=Path('/root/owrt-fleet-askpass-before-'+state['id'])
    if args.action=='install':
        if backup.is_symlink():raise ValueError('Unsafe backup')
        backup.mkdir(mode=0o700,exist_ok=True)
        inventory={}
        for path,(data,mode) in targets().items():
            if path.is_symlink():raise ValueError('Custom repair target')
            if path.exists() and path.read_bytes()!=data:raise ValueError('Existing custom helper or drop-in requires review')
            inventory[str(path)]={'absent':not path.exists(),'sha256':hashlib.sha256(data).hexdigest()}
        manifest=backup/'snapshot.json'
        if not manifest.exists():atomic(manifest,json.dumps(inventory).encode())
        run(['systemctl','stop','owrt-remote-fleet'])
        for path,(data,mode) in targets().items():
            path.parent.mkdir(mode=0o700,parents=True,exist_ok=True);atomic(path,data);path.chmod(mode)
        probe=subprocess.run([str(PROGRAM/'ssh-askpass')],env={**os.environ,'OWRT_FLEET_PASSWORD_FILE':'/dev/null'},
                             capture_output=True,timeout=3,check=False)
        if probe.returncode:raise OSError('Program helper could not execute; mount settings were not changed')
        from hub_fleet_migration import FleetMigrationCoordinator
        import time
        coordinator=FleetMigrationCoordinator(STATE/'security-migration')
        access=coordinator.vault.read();requeued=[]
        with coordinator.transaction() as current:
            if current.get('commit_decided') or current['phase'] not in {'preparing','waiting_access','waiting_devices'}:
                raise ValueError('Migration phase changed; retry was not queued')
            for ident,node in current['nodes'].items():
                saved=access.get(ident)
                if (node['phase']=='waiting_access' and node.get('attempt_started') and saved and saved.get('expires',0)>time.time()):
                    node.update(phase='queued',error='');requeued.append(ident)
        run(['systemctl','daemon-reload']);run(['systemctl','start','owrt-remote-fleet'])
        print('FLEET_ASKPASS_NOEXEC_FIX_INSTALLED')
        print('Backup: '+str(backup))
        print('Retry queued: '+(', '.join(requeued) or 'none'))
    else:
        inventory=json.loads((backup/'snapshot.json').read_bytes())
        if set(inventory)!=set(map(str,targets())):raise ValueError('Unexpected recovery targets')
        for path in targets():
            if path.is_symlink() or path.exists() and hashlib.sha256(path.read_bytes()).hexdigest()!=inventory[str(path)]['sha256']:
                raise ValueError('Repair target changed; recovery stopped')
        run(['systemctl','stop','owrt-remote-fleet'])
        for path in targets():
            if inventory[str(path)]['absent']:path.unlink(missing_ok=True)
        run(['systemctl','daemon-reload']);run(['systemctl','start','owrt-remote-fleet'])
        print('FLEET_ASKPASS_REPAIR_ROLLED_BACK')


if __name__=='__main__':
    try:main()
    except Exception as error:print('FLEET_ASKPASS_REPAIR_FAILED: '+str(error)[:200],file=sys.stderr);raise SystemExit(1)
