#!/usr/bin/env python3
"""Install the signed local v126 update through Hub's existing updater."""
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
BACKUPS=Path('/root')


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
    manager.directory.mkdir(mode=0o700,parents=True,exist_ok=True)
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


def ensure_password_storage_dependency():
    runtime=APP/'venv/bin/python'
    if not runtime.is_file(): runtime=Path('/usr/bin/python3')
    check=subprocess.run([str(runtime),'-c','from cryptography.fernet import Fernet'],capture_output=True,timeout=15)
    if check.returncode:
        command=([str(runtime),'-m','pip','install','cryptography'] if 'venv' in runtime.parts
                 else ['apt-get','install','-y','python3-cryptography'])
        result=subprocess.run(command,capture_output=True,timeout=180)
        if result.returncode or subprocess.run([str(runtime),'-c','from cryptography.fernet import Fernet'],capture_output=True,timeout=15).returncode:
            raise ValueError('Cannot install cryptography for encrypted SSH password storage; Hub code was not changed')
    print('FILE_MANAGER_PASSWORD_STORAGE_READY',flush=True)


def installed_probe(hub):
    # Run with the same bounded capabilities as the real web service. This
    # exercises permission handling and root ss fallback against real sockets.
    driver=(getattr(hub,'signed_component',None) or hub.fleet_module)('hub_fleet_driver')
    if hasattr(hub, 'check_reverse_firewall'):
        hub.check_reverse_firewall(json.loads(Path('/etc/xray/owrt-remote.json').read_bytes()))
    import sqlite3
    with sqlite3.connect('file:'+str(STATE/'hub.db')+'?mode=ro',uri=True) as conn:
        ports={int(row[0]) for row in conn.execute('select distinct vless_port from routers where coalesce(deleted_at,0)=0')}
    pid=int(subprocess.check_output(['systemctl','show','owrt-remote-xray','--property=MainPID','--value'],timeout=5))
    for port in sorted(ports):
        owners=driver.listener_owners(port)
        if owners and owners!={pid}:
            raise ValueError('Hub port is owned by another service: '+str(port))
        print('PORT_CHECK='+json.dumps({'port':port,'ownership_verified':bool(owners),'permission_error':False}),flush=True)
    print('V126_RUNTIME_OK',flush=True)


def backup_files(hub,files,info,revision):
    backup=BACKUPS/('owrt-hub-v126-before-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime())+'-'+secrets.token_hex(4))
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
    if backup.parent!=BACKUPS.resolve() or not re.fullmatch(r'owrt-hub-v126-before-[0-9-]+-[a-f0-9]{8}',backup.name):
        raise ValueError('Use the exact V126_HUB_BACKUP path')
    plan=json.loads((backup/'plan.json').read_bytes())
    directory=STATE/'panel-update'
    trust=hub.hub_update_trust(directory)
    if trust['sequence']>plan['sequence']:
        raise ValueError('A newer signed update is installed; this backup cannot replace it')
    job=hub.hub_update_state(directory)
    if job.get('id')!=plan.get('job') or job.get('status') not in ('failed','succeeded'):
        raise ValueError('Wait for the matching update worker to finish before local rollback')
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
            # An explicit local code rollback never lowers the signed-update
            # floor. The same reviewed v126 bundle can still be reinstalled.
            if path==directory/'trusted-release.json' and trust['sequence']>=plan['sequence']:
                continue
            if item['present']:hub.hub_update_write(path,(backup/item['backup']).read_bytes(),item['mode'])
            else:path.unlink(missing_ok=True)
    finally:
        subprocess.run(['systemctl','start','owrt-remote'],check=True,capture_output=True,timeout=30)
    if not hub.hub_update_health('http://127.0.0.1:8088/health',plan['previous_revision']):
        raise ValueError('Previous Hub files restored, but its health has not been confirmed')
    print('V126_HUB_ROLLED_BACK',flush=True)


def require_tls_profiles(rows,current):
    for row in rows:
        if row.get('transport_security')=='none':
            raise ValueError('An existing router still uses cleartext; its settings were preserved')
        for key in ('vless_uuid','ssh_vless_uuid'):
            matches=[i for i in current.get('inbounds',[]) if i.get('protocol')=='vless'
                     and i.get('port')==row['vless_port'] and any(c.get('id')==row[key]
                         for c in i.get('settings',{}).get('clients',[]))]
            # A previously failed CFG reload can leave a new TLS card absent
            # from the live config. Installing the control fix must allow it.
            if any(i.get('streamSettings',{}).get('security')!='tls' for i in matches):
                raise ValueError('An existing router has a cleartext server profile; its settings were preserved')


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
        print('V126_HUB_STATUS='+json.dumps({k:job.get(k) for k in ('id','status','revision')}),flush=True)
        return
    if args.action=='rollback':
        rollback(hub,args.backup);return
    import sqlite3
    config_path=Path('/etc/xray/owrt-remote.json')
    current=json.loads(config_path.read_bytes()) if config_path.exists() else {'inbounds':[]}
    with sqlite3.connect('file:'+str(STATE/'hub.db')+'?mode=ro',uri=True) as conn:
        conn.row_factory=sqlite3.Row
        rows=[dict(r) for r in conn.execute('select * from routers where coalesce(deleted_at,0)=0')]
    require_tls_profiles(rows,current)
    manager,files,info=prepare(hub,args.bundle)
    if info['sequence']>=1260006: ensure_password_storage_dependency()
    if manager.remote_revision==hub.HUB_LOADED_REVISION:
        if any((APP/name).read_bytes()!=value for name,value in files.items()):
            raise ValueError('Hub revision matches, but a signed component differs; inspect the previous update before repeating')
        if info['sequence']>=1260015:
            subprocess.run([str(APP/'owrt-remote-run.sh'),'reverse-firewall','--apply'],check=True,timeout=60)
        print('V126_HUB_ALREADY_INSTALLED; sequence='+str(info['sequence']),flush=True)
        return
    migration=STATE/'security-migration'
    if (migration/'state.json').exists():
        (getattr(hub,'signed_component',None) or hub.fleet_module)('hub_fleet_migration').FleetMigrationCoordinator(migration).block_unsafe_update()
    backup,plan=backup_files(hub,files,info,manager.remote_revision)
    print('V126_HUB_BACKUP='+str(backup),flush=True)
    job=manager.start(manager.remote_revision)
    plan['job']=job['id'];hub.hub_update_write(backup/'plan.json',json.dumps(plan).encode())
    print('V126_HUB_JOB='+job['id'],flush=True)
    deadline=time.monotonic()+365
    while True:
        current=hub.hub_update_state(manager.directory)
        if current.get('id')!=job['id']:
            raise ValueError('The update job changed; inspect Hub update status')
        if current.get('status')=='succeeded':
            if info['sequence']>=1260015:
                # The installed source has already passed signature and health
                # checks. Root provisioning changes only missing Hub UFW rules.
                subprocess.run([str(APP/'owrt-remote-run.sh'),'reverse-firewall','--apply'],check=True,timeout=60)
            # v126 has no transition worker. Retire the old unit only after
            # the signed update and its health have been confirmed.
            subprocess.run(['systemctl','disable','--now','owrt-remote-fleet.service'],capture_output=True,timeout=30)
            print('V126_HUB_INSTALLED='+json.dumps({'sequence':info['sequence'],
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
        print('V126_HUB_FAILED='+type(error).__name__+((': '+str(error)) if isinstance(error,ValueError) else ''),flush=True)
        raise SystemExit(1)
