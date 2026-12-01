#!/usr/bin/env python3
"""Install the local signed port-check fix through Hub's existing updater."""
import argparse
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

APP=Path('/opt/owrt-remote')
STATE=Path('/var/lib/owrt-remote')


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);sys.modules[name]=module
    spec.loader.exec_module(module)
    return module


def prepare(hub,bundle):
    """Use the installed verifier/key and normal anti-rollback state."""
    verifier=hub.signed_release_module()
    raw=(bundle/'hub-release.json').read_bytes();signature=(bundle/'hub-release.sig').read_bytes()
    info=verifier.verify(raw,signature,APP/'update-public-key.pem')
    files={name:(bundle/name).read_bytes() for name in verifier.FILES}
    verifier.verify_files(info,files)
    manager=hub.HubUpdateManager()
    trusted=hub.hub_update_trust(manager.directory)
    digest=hashlib.sha256(raw).hexdigest()
    if info['sequence']<trusted['sequence'] or (info['sequence']==trusted['sequence'] and digest!=trusted['manifest_sha256']):
        raise ValueError('Local fix is older than the installed signed update')
    manager.candidate=files['owrt-remote-hub.py']
    manager.remote_revision=hashlib.sha256(manager.candidate).hexdigest()
    manager.remote_version=hub.hub_update_version(manager.candidate)
    manager.remote_release=hub.hub_update_release(manager.candidate)
    manager.signed_release=(files,raw,signature,info)
    return manager,files,info


def installed_probe(hub):
    # Run with the same bounded capabilities as the real web service. This
    # exercises permission handling and root ss fallback against real sockets.
    driver=hub.fleet_module('hub_fleet_driver')
    import sqlite3
    with sqlite3.connect('file:'+str(STATE/'hub.db')+'?mode=ro',uri=True) as conn:
        ports={int(row[0]) for row in conn.execute('select distinct vless_port from routers where coalesce(deleted_at,0)=0')}
    pid=int(subprocess.check_output(['systemctl','show','owrt-remote-xray','--property=MainPID','--value'],timeout=5))
    for port in sorted(ports):
        owners=driver.listener_owners(port)
        if owners and owners!={pid}:
            raise ValueError('Hub port is owned by another service: '+str(port))
        print('PORT_CHECK='+json.dumps({'port':port,'ownership_verified':bool(owners),'permission_error':False}),flush=True)
    print('PORT_CHECK_RUNTIME_OK',flush=True)


def backup_files(hub,files,info,revision):
    backup=Path('/root')/('owrt-hub-port-check-before-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime())+'-'+secrets.token_hex(4))
    backup.mkdir(mode=0o700)
    paths=[APP/name for name in files]+[STATE/'panel-update'/name for name in ('job.json','release.json','release.sig','trusted-release.json')]
    plan={'sequence':info['sequence'],'previous_revision':hub.HUB_LOADED_REVISION,'revision':revision,'files':[]}
    for index,path in enumerate(paths):
        if path.is_symlink():raise ValueError('Refusing a symlink in the installed Hub')
        item={'path':str(path),'backup':'file-'+str(index),'present':path.exists()}
        if path.exists():
            data=path.read_bytes();saved=backup/item['backup'];saved.write_bytes(data);saved.chmod(0o600)
            item.update(sha256=hashlib.sha256(data).hexdigest(),mode=path.stat().st_mode&0o777)
        if path.parent==APP:item['candidate_sha256']=hashlib.sha256(files[path.name]).hexdigest()
        plan['files'].append(item)
    hub.hub_update_write(backup/'plan.json',json.dumps(plan).encode())
    return backup,plan


def rollback(hub,backup):
    backup=Path(backup).resolve()
    if backup.parent!=Path('/root') or not re.fullmatch(r'owrt-hub-port-check-before-[0-9-]+-[a-f0-9]{8}',backup.name):
        raise ValueError('Use the exact PORT_CHECK_FIX_BACKUP path')
    plan=json.loads((backup/'plan.json').read_bytes())
    directory=STATE/'panel-update'
    if hub.hub_update_trust(directory)['sequence']>=plan['sequence']:
        raise ValueError('The signed update is already confirmed; reverting it requires a new signed sequence')
    job=hub.hub_update_state(directory)
    if job.get('id')!=plan.get('job') or job.get('status')!='failed':
        raise ValueError('Wait for the current update worker to finish; rollback is for unconfirmed failed installation only')
    allowed={str(APP/name) for name in hub.signed_release_module().FILES}|{
        str(directory/name) for name in ('job.json','release.json','release.sig','trusted-release.json')}
    if {item['path'] for item in plan['files']}!=allowed:raise ValueError('Backup inventory differs')
    for item in plan['files']:
        path=Path(item['path'])
        if path.is_symlink():raise ValueError('Refusing a symlink restore')
        if item['present'] and hashlib.sha256((backup/item['backup']).read_bytes()).hexdigest()!=item['sha256']:
            raise ValueError('Backup checksum differs')
        if path.parent==APP and hashlib.sha256(path.read_bytes()).hexdigest() not in {item.get('sha256'),item.get('candidate_sha256')}:
            raise ValueError('Installed code changed after the attempted update')
    subprocess.run(['systemctl','stop','owrt-remote'],check=True,capture_output=True,timeout=30)
    try:
        for item in plan['files']:
            path=Path(item['path'])
            if item['present']:hub.hub_update_write(path,(backup/item['backup']).read_bytes(),item['mode'])
            else:path.unlink(missing_ok=True)
    finally:
        subprocess.run(['systemctl','start','owrt-remote'],check=True,capture_output=True,timeout=30)
    if not hub.hub_update_health('http://127.0.0.1:8088/health',plan['previous_revision']):
        raise ValueError('Previous Hub files restored, but its health has not been confirmed')
    print('PORT_CHECK_FIX_ROLLED_BACK',flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['install','status','probe','rollback'])
    parser.add_argument('--bundle',type=Path)
    parser.add_argument('--backup',type=Path)
    parser.add_argument('--expected-ip',required=True)
    args=parser.parse_args()
    expected=str(ipaddress.IPv4Address(args.expected_ip))
    addresses=subprocess.check_output(['ip','-o','-4','addr','show','scope','global'],timeout=5).decode()
    if os.geteuid()!=0 or not re.search(r'\binet '+re.escape(expected)+r'/',addresses):
        raise ValueError('Wrong VPS or user; root on the requested IPv4 VPS is required')
    os.umask(0o077)
    hub=load('local_port_check_hub',APP/'owrt-remote-hub.py')
    if args.action=='probe':
        installed_probe(hub);return
    if args.action=='status':
        job=hub.hub_update_state(STATE/'panel-update')
        print('PORT_CHECK_FIX_STATUS='+json.dumps({k:job.get(k) for k in ('id','status','revision')}),flush=True)
        return
    if args.action=='rollback':
        rollback(hub,args.backup);return
    manager,files,info=prepare(hub,args.bundle)
    if manager.remote_revision==hub.HUB_LOADED_REVISION:
        if any((APP/name).read_bytes()!=value for name,value in files.items()):
            raise ValueError('Hub revision matches, but a signed component differs; inspect the previous update before repeating')
        print('PORT_CHECK_FIX_ALREADY_INSTALLED; sequence='+str(info['sequence']),flush=True)
        return
    migration=STATE/'security-migration'
    if (migration/'state.json').exists():
        hub.fleet_module('hub_fleet_migration').FleetMigrationCoordinator(migration).block_unsafe_update()
    backup,plan=backup_files(hub,files,info,manager.remote_revision)
    print('PORT_CHECK_FIX_BACKUP='+str(backup),flush=True)
    job=manager.start(manager.remote_revision)
    plan['job']=job['id'];hub.hub_update_write(backup/'plan.json',json.dumps(plan).encode())
    print('PORT_CHECK_FIX_JOB='+job['id'],flush=True)
    deadline=time.monotonic()+365
    while True:
        current=hub.hub_update_state(manager.directory)
        if current.get('id')!=job['id']:
            raise ValueError('The update job changed; inspect Hub update status')
        if current.get('status')=='succeeded':
            print('PORT_CHECK_FIX_INSTALLED='+json.dumps({'sequence':info['sequence'],
                'revision':manager.remote_revision,'backup':str(backup)}),flush=True)
            return
        if current.get('status')=='failed':
            raise ValueError('Signed installation was not confirmed; the normal updater attempted automatic recovery. Check Hub update status')
        if time.monotonic()>=deadline:
            raise ValueError('Update still pending; check Status before repeating')
        time.sleep(1)


if __name__=='__main__':
    try:main()
    except Exception as error:
        print('PORT_CHECK_FIX_FAILED='+type(error).__name__+((': '+str(error)) if isinstance(error,ValueError) else ''),flush=True)
        raise SystemExit(1)
