#!/usr/bin/env python3
"""Owner-invoked, signed local control update through the published v125 worker.

This is not an HTTP endpoint or an alternative unsigned updater. All files are
verified before an install job is created. The first router payload is supplied
offline and verified again by the independent worker before use.
"""
import ast
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from hub_legacy_bridge import Bridge,FILES,HELPERS,PUBLIC_KEY,SOURCE,RAW,atomic,sha,safe_target
from hub_fleet_bootstrap import Payload
import hub_release

BASELINE='fe7ffc0f4b5903fff07e393b0ff752ff9b2b9ca1ce13557954be37c3124e0f87'


def read(path,limit):
    path=Path(path)
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):raise ValueError('Unsafe control bundle path')
    with path.open('rb') as stream:data=stream.read(limit+1)
    if not 1<=len(data)<=limit:raise ValueError('Control asset exceeded its bound')
    return data


def verify_bundle(directory):
    directory=Path(directory)
    public=read(directory/'update-public-key.pem',4096)
    if public!=PUBLIC_KEY.encode():raise ValueError('Control key differs from project trust')
    info=hub_release.verify(read(directory/'hub-release.json',16384),read(directory/'hub-release.sig',64),directory/'update-public-key.pem')
    payload={name:read(directory/name,maximum) for name,maximum in FILES.items()}
    hub_release.verify_files(info,payload)
    for name,digest in HELPERS.items():
        data=read(directory/name,4194304)
        if sha(data)!=digest:raise ValueError('Control helper checksum mismatch')
    values={node.targets[0].id:ast.literal_eval(node.value) for node in ast.parse(payload['owrt-remote-hub.py']).body
            if isinstance(node,ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0],ast.Name)
            and node.targets[0].id in {'HUB_FLEET_MIGRATION_READY','HUB_ROUTER_MANIFEST_SHA256'}}
    if values.get('HUB_FLEET_MIGRATION_READY') is not True:raise ValueError('Control transition is not enabled')
    Payload.load(directory/'router-payload',values['HUB_ROUTER_MANIFEST_SHA256'],public)
    return info,payload


class Control:
    def __init__(self,directory,*,bridge=None,preflight=None):
        self.directory=Path(directory);self.bridge=bridge or Bridge();self.preflight=preflight

    def fetch(self,url,limit):
        if not hasattr(self,'verified_info'):
            self.verified_info,_=verify_bundle(self.directory)
        info=self.verified_info
        name=url.rsplit('/',1)[-1]
        if (url==SOURCE+name and name in {*FILES,'hub-release.json','hub-release.sig'} or
                url==RAW+info['source_revision']+'/vps/'+name and name in HELPERS):
            return read(self.directory/name,limit)
        raise ValueError('Control update requested an unapproved release asset')

    @contextmanager
    def install_lock(self):
        import fcntl
        directory=self.bridge.state/'panel-update'
        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        lock=directory/'worker.lock'
        if directory.is_symlink() or lock.is_symlink():raise ValueError('Unsafe update lock')
        with lock.open('a+b') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
            try:yield
            finally:fcntl.flock(stream,fcntl.LOCK_UN)

    def prepare(self):
        with self.install_lock():return self.prepare_locked()

    def prepare_locked(self):
        info,payload=verify_bundle(self.directory)
        check=self.preflight
        if check is None:
            spec=importlib.util.spec_from_file_location('fleet_local_preflight',self.directory/'fleet-preflight.py')
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            check=module.inspect
        result=check(self.bridge)
        if result['revision']!=BASELINE:raise ValueError('This control update requires the checked published v125 baseline')
        directory=self.bridge.state/'panel-update'
        job_file=directory/'job.json'
        if job_file.exists() and json.loads(read(job_file,16384)).get('status') not in {'failed','succeeded'}:
            raise ValueError('Another panel update is in progress')
        if (self.bridge.fleet/'state.json').exists():raise ValueError('Existing migration requires status/recovery first')
        # Snapshot the database with SQLite's backup API while the running Hub
        # can still heartbeat. Never copy an inconsistent live WAL database.
        job_id=secrets.token_hex(16)
        backup=self.bridge.path('/root/owrt-fleet-before-'+job_id)
        safe_target(backup);backup.mkdir(mode=0o700,parents=True)
        source=sqlite3.connect((self.bridge.state/'hub.db').resolve().as_uri()+'?mode=ro',uri=True)
        target=sqlite3.connect(backup/'hub.db')
        try:source.backup(target)
        finally:target.close();source.close()
        (backup/'hub.db').chmod(0o600)
        for name in ('hub-auth.json','hub-sessions.json','hub-session.token','agent.token','agent-credentials-v2.key'):
            path=self.bridge.state/name
            if path.exists():atomic(backup/name,read(path,4194304))
        atomic(backup/'xray.json',read(self.bridge.xray,4194304))
        atomic(backup/'hub.env',self.bridge.env.read_bytes() if self.bridge.env.exists() else b'')
        atomic(backup/'baseline.json',json.dumps({'revision':BASELINE,'job_id':job_id,'created_at':time.time()}).encode())
        # The service uses a private persistent copy: it survives SSH closing,
        # Hub restart and VPS reboot. No signing private key is in the bundle.
        persistent=self.bridge.state/'local-fleet-control'/job_id
        safe_target(persistent)
        persistent.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        if persistent.parent.is_symlink():raise ValueError('Unsafe local control directory')
        shutil.copytree(self.directory,persistent);persistent.chmod(0o700)
        atomic(directory/'candidate.py',payload['owrt-remote-hub.py'],0o700)
        job={'id':job_id,'status':'starting','revision':sha(payload['owrt-remote-hub.py']),
             'previous_revision':BASELINE,'started_at':time.time(),'version':'v125',
             'health_url':'http://127.0.0.1:'+str(self.bridge.environment()[4])+'/health'}
        atomic(job_file,json.dumps(job).encode())
        # Fixed unit naming is essential: Entry must see the live legacy
        # worker and cannot assume it died while it still owns rollback.
        unit='owrt-remote-panel-update-'+job_id
        result=self.bridge.run(['systemd-run','--unit='+unit,'--property=Type=exec','--property=UMask=0077',
                '--property=KillMode=control-group','/usr/bin/python3','-B',str(persistent/'hub_fleet_local.py'),'worker',job_id],
                capture_output=True,timeout=15,check=False)
        if result.returncode:
            job.update(status='failed',message='Не удалось запустить контрольное обновление; действующая установка сохранена.')
            atomic(job_file,json.dumps(job,ensure_ascii=False).encode())
            (directory/'candidate.py').unlink(missing_ok=True)
            raise OSError('Control worker could not be started; keep the saved snapshot for review')
        return {'ok':True,'job_id':job_id,'backup':str(backup),'status':'starting',
                'message':'Hub installation started; router preparation waits for confirmed SSH access.'}

    def worker(self,job_id):
        self.verified_info,_=verify_bundle(self.directory)
        if len(job_id)!=32 or any(c not in '0123456789abcdef' for c in job_id):raise ValueError('Invalid control job ID')
        job=json.loads(read(self.bridge.state/'panel-update/job.json',16384))
        if job.get('id')!=job_id:raise ValueError('Control job changed')
        source=read(self.bridge.app/'owrt-remote-hub.py',4194304)
        if sha(source)!=BASELINE:raise ValueError('Control baseline changed before worker start')
        spec=importlib.util.spec_from_file_location('fleet_local_published_v125',self.bridge.app/'owrt-remote-hub.py')
        old=importlib.util.module_from_spec(spec);sys.modules[spec.name]=old;spec.loader.exec_module(old)
        return self.execute(old,job_id)

    def execute(self,old,job_id):
        # The real, immutable old worker owns file replacement, health and
        # rollback. Only its maintenance ABI is served from the verified local
        # bundle rather than GitHub, with the same Bridge checks as a release.
        def maintenance(args,deadline):
            if time.monotonic()>=deadline:raise OSError('Control maintenance deadline expired')
            if args[0]!=sys.executable:
                result=self.bridge.run(args,capture_output=True,timeout=10,check=False)
                if result.returncode:raise OSError('Control maintenance check failed')
                return
            action=args[2]
            bridge=Bridge(root=self.bridge.root,fetch=self.fetch,run=self.bridge.run,
                          public_key=self.bridge.public_key,helpers=self.bridge.helpers,ca_file=self.bridge.ca_file)
            backup=self.bridge.state/'panel-update'/('log-maintenance-'+job_id)/'backup'
            if action=='install':
                # Validated offline payload, exact signed core pin; the driver
                # checks the signature/hashes again before any router transfer.
                destination=self.bridge.fleet/'router-payload'
                if destination.exists():raise ValueError('Previous router payload requires review')
                shutil.copytree(self.directory/'router-payload',destination)
                bridge.install(backup)
            elif action=='run':bridge.run_maintenance()
            elif action=='rollback':bridge.rollback(backup)
            else:raise ValueError('Unexpected control operation')
        old.hub_log_maintenance_command=maintenance
        code=old.run_hub_update_worker(job_id,self.bridge.state/'panel-update',self.bridge.app/'owrt-remote-hub.py')
        if code:raise OSError('Control installation failed; inspect the panel update status and automatic rollback')
        print('SIGNED_LOCAL_FLEET_HUB_INSTALL_OK')

    def status(self):
        result={'ok':True,'job':{},'migration':{}}
        job_file=self.bridge.state/'panel-update/job.json'
        if job_file.exists():
            job=json.loads(read(job_file,16384))
            result['job']={name:job.get(name) for name in ('id','status','revision','message')}
        path=self.bridge.fleet/'state.json'
        if path.exists():
            state=json.loads(read(path,4194304))
            result['migration']={'phase':state['phase'],'commit_decided':state.get('commit_decided',False),
                'nodes':[{'id':node['id'],'phase':node['phase'],'error':node.get('error','')} for node in state['nodes'].values()]}
        return result

    def rollback(self):
        # This is only recovery from an unsuccessful initial installation.
        # Confirmed installations/device attempts are never downgraded.
        with self.install_lock():
            job=json.loads(read(self.bridge.state/'panel-update/job.json',16384))
            if job.get('status')!='failed':raise ValueError('Rollback is limited to a failed initial installation')
            job_id=job.get('id','')
            if len(job_id)!=32 or any(c not in '0123456789abcdef' for c in job_id):raise ValueError('Invalid recovery job')
            previous=read(self.bridge.state/'panel-update/previous.py',4194304)
            if sha(previous)!=BASELINE:raise ValueError('Previous Hub is not the verified control baseline')
            current=self.bridge.app/'owrt-remote-hub.py'
            if sha(read(current,4194304)) not in {BASELINE,job['revision']}:raise ValueError('Hub changed outside the failed update')
            record=json.loads(read(self.bridge.base/'ready.json',4194304))
            if record.get('job_id')!=job_id:raise ValueError('Recovery belongs to another update')
            current_identities=self.bridge.identities(self.bridge.registry())
            if any(current_identities.get(ident)!=value for ident,value in record['registry'].items()):
                raise ValueError('Router credential epoch changed; legacy recovery forbidden')
            if record.get('stage')!='rolled_back':
                self.bridge.rollback(self.bridge.state/'panel-update'/('log-maintenance-'+job_id)/'backup')
            else:
                path=self.bridge.fleet/'state.json'
                state=json.loads(read(path,4194304)) if path.exists() else {}
                if not self.bridge.untouched(state):raise ValueError('Device preparation forbids legacy recovery')
            atomic(current,previous,0o755)
            self.bridge.command(['systemctl','restart','owrt-remote'],35)
            return {'ok':True,'status':'failed_installation_recovered','revision':BASELINE}


def main():
    if os.name!='posix' or os.geteuid()!=0:raise ValueError('Local control installer requires Linux root')
    os.umask(0o077)
    control=Control(Path(__file__).resolve().parent)
    if sys.argv[1:] == ['install']:print(json.dumps(control.prepare(),ensure_ascii=False,indent=2))
    elif sys.argv[1:] == ['status']:print(json.dumps(control.status(),ensure_ascii=False,indent=2))
    elif sys.argv[1:] == ['rollback']:print(json.dumps(control.rollback(),ensure_ascii=False,indent=2))
    elif len(sys.argv)==3 and sys.argv[1]=='worker':control.worker(sys.argv[2])
    else:raise ValueError('Use install or the fixed systemd worker entry')


if __name__=='__main__':
    try:main()
    except Exception as error:
        print('LOCAL_FLEET_CONTROL_FAILED: '+str(error)[:300],file=sys.stderr);raise SystemExit(1)
