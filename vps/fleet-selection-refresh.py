#!/usr/bin/env python3
"""Signed local refresh of a preparing campaign, preserving prepared agents.

No router transfer, UUID/profile regeneration, Xray restart or environment
changes. A durable snapshot restores a failed refresh of the signed Hub only.
"""
import argparse
import ast
import copy
from contextlib import ExitStack
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

FILES={'owrt-remote-hub.py','mobile_api.py','log-maintenance.py','router-models.json','hub_import.py',
       'hub_fleet_migration.py','hub_fleet_api.py','hub_fleet_driver.py','hub_fleet_bootstrap.py'}
ASSETS=FILES|{'hub-release.json','hub-release.sig','update-public-key.pem','fleet-selection-refresh.py'}


def sha(data):return hashlib.sha256(data).hexdigest()


def read(path,limit=4194304):
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):raise ValueError('Unsafe refresh path')
    with path.open('rb') as stream:data=stream.read(limit+1)
    if not data or len(data)>limit:raise ValueError('Refresh asset size exceeded')
    return data


def module(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    value=importlib.util.module_from_spec(spec);spec.loader.exec_module(value);return value


def verify(directory,app):
    key=app/'update-public-key.pem'
    raw=read(directory/'manifest.json',16384)
    result=subprocess.run(['openssl','pkeyutl','-verify','-pubin','-inkey',str(key),'-rawin',
        '-in',str(directory/'manifest.json'),'-sigfile',str(directory/'manifest.sig')],capture_output=True,timeout=10)
    if result.returncode:raise ValueError('Refresh signature did not verify')
    info=json.loads(raw)
    if info.get('schema')!=1 or set(info.get('files',{}))!=ASSETS:raise ValueError('Unexpected refresh inventory')
    for name,digest in info['files'].items():
        if sha(read(directory/name))!=digest:raise ValueError('Refresh checksum mismatch')
    if read(key,4096)!=read(directory/'update-public-key.pem',4096):raise ValueError('Project trust key changed')
    verifier=module('refresh_release_verifier',app/'hub_release.py')
    release=verifier.verify(read(directory/'hub-release.json',16384),read(directory/'hub-release.sig',64),key)
    verifier.verify_files(release,{name:read(directory/name) for name in FILES})
    return release


def flags(source):
    return {node.targets[0].id:ast.literal_eval(node.value) for node in ast.parse(source).body
            if isinstance(node,ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0],ast.Name)
            and node.targets[0].id in {'HUB_ROUTER_MANIFEST_SHA256','HUB_FLEET_MIGRATION_READY','HUB_SECURITY_REVISION'}}


class Refresh:
    def __init__(self,app=Path('/opt/owrt-remote'),state=Path('/var/lib/owrt-remote'),
                 backups=Path('/root'),run=subprocess.run,health=None,
                 clock=time.monotonic,wait=time.sleep,health_timeout=60,config=None):
        self.app,self.state,self.backups,self.run=Path(app),Path(state),Path(backups),run
        self.fleet=self.state/'security-migration'
        self.entry=module('refresh_entry',self.app/'hub_fleet_entry.py').Entry(self.app,self.state,run=run,health=health)
        self.atomic=module('refresh_atomic',self.app/'hub_fleet_migration.py').atomic
        self.clock,self.wait,self.health_timeout=clock,wait,health_timeout
        self.config=Path(config or os.environ.get('OWRT_REMOTE_XRAY_CONFIG','/etc/xray/owrt-remote.json'))

    def current(self):
        """A later signed panel update can legitimately outlive its completed bridge."""
        self.code_release=self.fleet/'release.json'
        self.code_signature=self.fleet/'release.sig'
        try:return self.entry.verified()
        except ValueError:
            state=self.entry.journal()
            if state.get('phase')!='complete' or state.get('commit_decided') is not True:raise
        record=json.loads(read(self.fleet/'bridge.json'))
        base=json.loads(read(self.state/'security-bridge/ready.json'))
        if (record.get('schema')!=1 or record.get('stage')!='ready' or base.get('stage')!='ready' or
                not record.get('job_id') or record['job_id']!=base.get('job_id') or
                record.get('campaign')!=state.get('id') or record.get('target_revision')!=state.get('target_revision') or
                base.get('target_revision')!=record.get('target_revision')):
            raise ValueError('Completed bridge metadata requires review')
        # Keep the original trust anchors and fixed helper checks. A stale
        # revision must not become an exception for unsigned operator edits.
        if sha(read(self.app/'update-public-key.pem',4096))!=record.get('public_key_sha256'):
            raise ValueError('Completed bridge trust key changed')
        if 'hub_release.py' not in record.get('helpers',{}):raise ValueError('Trusted verifier pin missing')
        for name,digest in record['helpers'].items():
            if not re.fullmatch('[A-Za-z0-9_.-]+',name) or not re.fullmatch('[a-f0-9]{64}',digest):
                raise ValueError('Invalid completed bridge helper pin')
            path=Path(record['files'][name]['path']) if name=='owrt-remote-fleet.service' else self.app/name
            if sha(read(path))!=digest:raise ValueError('Completed bridge helper changed')
        master=record['files']['agent-credentials-v2.key']
        if sha(read(Path(master['path']),4096))!=master['sha256']:raise ValueError('Agent credential master changed')
        verifier=module('refresh_completed_verifier',self.app/'hub_release.py')
        key=self.app/'update-public-key.pem'
        previous=read(self.fleet/'release.json',16384)
        old=verifier.verify(previous,read(self.fleet/'release.sig',64),key)
        if (old['sequence']!=record['sequence'] or sha(previous)!=record['manifest_sha256'] or
                old['files']['owrt-remote-hub.py']['sha256']!=record['target_revision']):
            raise ValueError('Completed bridge historical signature mismatch')
        path=self.state/'panel-update/release.json';signature=self.state/'panel-update/release.sig'
        raw=read(path,16384);info=verifier.verify(raw,read(signature,64),key)
        verifier.verify_files(info,{name:read(self.app/name) for name in FILES})
        trust=json.loads(read(self.state/'panel-update/trusted-release.json',4096))
        job=json.loads(read(self.state/'panel-update/job.json',16384))
        revision=info['files']['owrt-remote-hub.py']['sha256']
        if (info['sequence']<=old['sequence'] or trust.get('sequence')!=info['sequence'] or
                trust.get('manifest_sha256')!=sha(raw) or job.get('status')!='succeeded' or
                job.get('revision')!=revision or not re.fullmatch('[a-f0-9]{32}',str(job.get('id','')))):
            raise ValueError('Later signed update is not durably confirmed')
        self.eligible(state)
        current=copy.deepcopy(record)
        current.update(job_id=job['id'],target_revision=revision,sequence=info['sequence'],
                       manifest_sha256=sha(raw),maintenance_sha256=info['files']['log-maintenance.py']['sha256'])
        self.code_release,self.code_signature=path,signature
        return state,current

    def wait_health(self,record):
        # Type=simple services can be active before Python binds the HTTP port.
        # A refused connection is a not-ready probe, not an installation failure.
        until=self.clock()+self.health_timeout
        last='not_ready'
        while True:
            try:
                if self.entry.health(record):return
                last='identity_or_health_not_ready'
            except (OSError,http.client.HTTPException,json.JSONDecodeError,subprocess.TimeoutExpired) as error:
                last=type(error).__name__
            remaining=until-self.clock()
            if remaining<=0:
                raise OSError('Hub did not confirm its signed revision within '+str(self.health_timeout)+
                              ' seconds; probe='+last+'; '+self.service_status())
            self.wait(min(.5,remaining))

    def service_status(self):
        # Report only fixed systemd fields, never journal lines or environment.
        try:
            value=self.run(['systemctl','show','owrt-remote','--property=ActiveState,SubState,Result,ExecMainStatus'],
                           capture_output=True,timeout=5,check=False)
            fields=[line for line in value.stdout.decode('ascii',errors='replace').splitlines()
                    if re.fullmatch(r'(?:ActiveState|SubState|Result|ExecMainStatus)=[A-Za-z0-9_-]{1,40}',line)]
            return ', '.join(fields) or 'service_status=unavailable'
        except (OSError,subprocess.TimeoutExpired):return 'service_status=unavailable'

    def command(self,args):
        value=self.run(args,capture_output=True,timeout=35,check=False)
        if value.returncode:raise OSError('Refresh service operation failed: '+args[1])

    def paths(self):
        return ([self.app/name for name in sorted(FILES)]+[self.fleet/name for name in
            ('state.json','bridge.json','release.json','release.sig')]+
            [self.state/'security-bridge/ready.json',self.state/'panel-update/job.json']+
            ([self.fleet/'server/ready.json'] if (self.fleet/'server/ready.json').exists() else []))

    def eligible(self,state):
        if (self.fleet/'delete-router.active').exists():
            raise ValueError('Finish the pending router deletion before refreshing control files')
        if state.get('phase')=='complete' and state.get('commit_decided'):
            if any(n['phase'] not in {'confirmed','configured_stopped','skipped_empty','not_installed','removed'} for n in state['nodes'].values()):
                raise ValueError('Completed campaign has unconfirmed routers')
            config=json.loads(read(self.config))
            listeners=[n for n in config.get('inbounds',[]) if n.get('protocol')=='vless' and
                (n.get('tag')=='owrt-remote-vless' or str(n.get('tag','')).startswith('owrt-remote-vless-port-'))]
            if not listeners or any(n.get('streamSettings',{}).get('security')!='tls' for n in listeners):
                raise ValueError('Completed campaign requires the working TLS listener')
            return
        if state.get('phase')=='partial' and state.get('commit_decided'):
            server=json.loads(read(self.fleet/'server/ready.json'))
            environment=Path(json.loads(read(self.fleet/'bridge.json'))['files']['hub.env']['path'])
            if (server.get('stage')!='retired' or sha(read(self.config))!=server['files']['future.json'] or
                    sha(read(environment))!=server['files']['future.env']):
                raise ValueError('Proven partial cohort profile changed')
            return
        if state.get('phase') in {'failed','recovering'} and not state.get('commit_decided'):
            server=json.loads(read(self.fleet/'server/ready.json'))
            if server.get('stage')!='rolled_back':raise ValueError('Server rollback is not confirmed')
            allowed={'rolled_back','skipped_empty','not_installed','removed'}
            if state['phase']=='recovering':allowed|={'prepared','waiting_agent'}
            if any(n['phase'] not in allowed for n in state['nodes'].values()):
                raise ValueError('All installed agents must confirm rollback before refresh')
            record=json.loads(read(self.fleet/'bridge.json'))
            environment=Path(record['files']['hub.env']['path'])
            if sha(read(self.config))!=server['files']['previous.json'] or sha(read(environment))!=server['files']['previous.env']:
                raise ValueError('Previous server files changed after rollback')
            return
        if (state.get('phase') not in {'preparing','waiting_access','waiting_devices'} or state.get('commit_decided') or
                (self.fleet/'server/ready.json').exists()):raise ValueError('Refresh is limited to preparation before TLS cutover')
        if any(node['phase'] in {'installing','waiting_agent'} for node in state['nodes'].values()):
            raise ValueError('Wait for the active agent preparation to finish')

    def backup(self,state):
        ident=state['id']
        if len(ident)!=32 or any(c not in '0123456789abcdef' for c in ident):raise ValueError('Invalid campaign')
        suffix='-s'+str(self.sequence) if getattr(self,'sequence',1250006)>1250006 else ''
        return self.backups/('owrt-fleet-selection-before-'+ident+suffix)

    def install(self,directory):
        release=verify(directory,self.app)
        self.sequence=release['sequence']
        state,record=self.current();self.eligible(state)
        if not self.entry.legacy_ready(record):raise ValueError('Initial control update is not confirmed')
        revision=release['files']['owrt-remote-hub.py']['sha256']
        if release['sequence']==record['sequence'] and revision==record['target_revision']:
            return {'ok':True,'status':'already_installed','campaign':state['id']}
        if release['sequence']<=record['sequence']:raise ValueError('Signed release sequence must increase')
        current=flags(read(self.app/'owrt-remote-hub.py'));future=flags(read(directory/'owrt-remote-hub.py'))
        if current!=future or future.get('HUB_FLEET_MIGRATION_READY') is not True:
            raise ValueError('Refresh cannot change device payload, protocol or publication policy')
        backup=self.backup(state)
        if backup.exists():raise ValueError('Existing refresh snapshot requires status or recovery first')
        self.atomic(self.fleet/'selection-refresh.active',b'1')
        try:
            self.command(['systemctl','stop','owrt-remote-fleet'])
            self.command(['systemctl','stop','owrt-remote'])
            # Take the snapshot only after handlers stop writing receipts.
            state,record=self.current();self.eligible(state)
            backup.mkdir(parents=True,mode=0o700)
            saved=[]
            for index,path in enumerate(self.paths()):
                data=read(path);name=str(index)+'.bin';self.atomic(backup/name,data)
                saved.append({'path':str(path),'name':name,'sha256':sha(data),'mode':path.stat().st_mode&0o777})
            code_release=read(self.code_release,16384);code_signature=read(self.code_signature,64)
            self.atomic(backup/'code-release.json',code_release);self.atomic(backup/'code-release.sig',code_signature)
            journal={'schema':1,'campaign':state['id'],'status':'installing','files':saved,'revision':revision,
                'code_release_sha256':sha(code_release),'code_signature_sha256':sha(code_signature)}
            self.atomic(backup/'snapshot.json',json.dumps(journal).encode())
            for name in FILES:self.atomic(self.app/name,read(directory/name))
            manifest=read(directory/'hub-release.json',16384)
            self.atomic(self.fleet/'release.json',manifest)
            self.atomic(self.fleet/'release.sig',read(directory/'hub-release.sig',64))
            for path in (self.fleet/'bridge.json',self.state/'security-bridge/ready.json'):
                value=json.loads(read(path));value.update(job_id=record['job_id'],target_revision=revision,sequence=release['sequence'],
                    manifest_sha256=sha(manifest),maintenance_sha256=release['files']['log-maintenance.py']['sha256'])
                for name in FILES:
                    if name in value['files']:value['files'][name]['sha256']=release['files'][name]['sha256']
                self.atomic(path,json.dumps(value).encode())
            state['target_revision']=revision
            # Installing a control fix must never automatically retry the
            # fleet-wide TLS cutover. The owner confirms the selection again.
            state['selection_required']=state['phase']!='complete'
            if state['phase'] in {'preparing','waiting_access','waiting_devices'} and not (self.fleet/'server/ready.json').exists():
                state['parallel_enabled']=True
                state.setdefault('cohort',secrets.token_hex(16))
            self.atomic(self.fleet/'state.json',json.dumps(state,ensure_ascii=False).encode())
            if (self.fleet/'server/ready.json').exists():
                server=json.loads(read(self.fleet/'server/ready.json'));server['revision']=revision
                self.atomic(self.fleet/'server/ready.json',json.dumps(server).encode())
            jobpath=self.state/'panel-update/job.json';job=json.loads(read(jobpath))
            job.update(revision=revision,status='succeeded',message='Управление Hub обновлено. Рабочие подключения роутеров сохранены.')
            self.atomic(jobpath,json.dumps(job,ensure_ascii=False).encode())
            _,newrecord=self.entry.verified()
            self.command(['systemctl','start','owrt-remote'])
            print('Waiting for the signed Hub to start (up to '+str(self.health_timeout)+' seconds)...',flush=True)
            self.wait_health(newrecord)
            # Commit the refresh before advancing the anti-rollback watermark.
            journal['status']='verified';self.atomic(backup/'snapshot.json',json.dumps(journal).encode())
        except Exception:
            if (backup/'snapshot.json').exists():self.restore(backup)
            else:
                (self.fleet/'selection-refresh.active').unlink(missing_ok=True)
                self.command(['systemctl','start','owrt-remote'])
                self.command(['systemctl','start','owrt-remote-fleet'])
            raise
        self.finish(backup)
        return {'ok':True,'status':'installed','campaign':state['id'],'backup':str(backup),
                'prepared_preserved':sum(n['phase']=='prepared' for n in state['nodes'].values())}

    def install_or_resume(self,directory):
        release=verify(directory,self.app)
        self.sequence=release['sequence']
        state=self.entry.journal();backup=self.backup(state)
        if not (backup/'snapshot.json').exists():return self.install(directory)
        journal=json.loads(read(backup/'snapshot.json'))
        if journal['status']=='rolled_back':
            # A normal failed attempt already restored the exact signed files.
            # Keep that snapshot; a retry takes a fresh one with current receipts.
            state,record=self.current();self.eligible(state)
            saved,oldrelease=self.validate_snapshot(backup,journal,state)
            if (record['sequence']!=oldrelease['sequence'] or
                    record['target_revision']!=oldrelease['files']['owrt-remote-hub.py']['sha256']):
                raise ValueError('Installed Hub differs from the restored signed snapshot')
            if backup.parent!=self.backups or backup.is_symlink():raise ValueError('Unsafe previous snapshot')
            archived=backup.with_name(backup.name+'-rolled-back-'+secrets.token_hex(6))
            if archived.exists():raise ValueError('Previous snapshot archive already exists')
            backup.rename(archived)
            print('Previous failed attempt was rolled back. Snapshot preserved: '+str(archived),flush=True)
            result=self.install(directory);result['previous_backup']=str(archived)
            return result
        if journal['status'] in {'verified','complete'}:
            _,record=self.entry.verified()
            if (record['sequence']!=release['sequence'] or record['target_revision']!=
                    release['files']['owrt-remote-hub.py']['sha256']):
                raise ValueError('Completed refresh differs from this signed candidate')
            self.finish(backup)
            return {'ok':True,'status':'complete','backup':str(backup)}
        raise ValueError('Recover the incomplete refresh first with Rollback')

    def finish(self,backup):
        state,record=self.entry.verified()
        self.entry.seal_trust(record)
        journal=json.loads(read(backup/'snapshot.json'));journal['status']='complete'
        self.atomic(backup/'snapshot.json',json.dumps(journal).encode())
        (self.fleet/'selection-refresh.active').unlink(missing_ok=True)
        self.command(['systemctl','start','owrt-remote-fleet'])

    def validate_snapshot(self,backup,journal,state):
        if journal['campaign']!=state['id']:raise ValueError('Snapshot belongs to another campaign')
        expected={str(path) for path in self.paths()}
        if {item['path'] for item in journal['files']}!=expected:raise ValueError('Unexpected snapshot paths')
        for index,item in enumerate(journal['files']):
            if item['name']!=str(index)+'.bin' or sha(read(backup/item['name']))!=item['sha256']:
                raise ValueError('Refresh snapshot is damaged')
        saved={item['path']:read(backup/item['name']) for item in journal['files']}
        verifier=module('refresh_restore_verifier',self.app/'hub_release.py')
        manifest=saved[str(self.fleet/'release.json')];signature=saved[str(self.fleet/'release.sig')]
        if 'code_release_sha256' in journal:
            manifest=read(backup/'code-release.json',16384);signature=read(backup/'code-release.sig',64)
            if sha(manifest)!=journal['code_release_sha256'] or sha(signature)!=journal['code_signature_sha256']:
                raise ValueError('Signed code snapshot changed')
        oldrelease=verifier.verify(manifest,signature,self.app/'update-public-key.pem')
        verifier.verify_files(oldrelease,{name:saved[str(self.app/name)] for name in FILES})
        oldstate=json.loads(saved[str(self.fleet/'state.json')])
        if oldstate['id']!=state['id'] or oldstate.get('commit_decided')!=state.get('commit_decided'):
            raise ValueError('Refresh snapshot cannot change the campaign decision')
        for key,node in state['nodes'].items():
            previous=oldstate['nodes'].get(key,{})
            if any(node.get(field)!=previous.get(field) for field in ('op','uuid','ssh_uuid','profile_sha256')):
                raise ValueError('Prepared device identity changed; recovery requires review')
        return saved,oldrelease

    def restore(self,backup):
        journal=json.loads(read(backup/'snapshot.json'))
        state=json.loads(read(self.fleet/'state.json'));self.eligible(state)
        if journal['status'] in {'verified','complete'}:
            raise ValueError('Verified refresh must finish forward; security downgrade is forbidden')
        saved,_=self.validate_snapshot(backup,journal,state)
        self.command(['systemctl','stop','owrt-remote'])
        for item in journal['files']:
            path=Path(item['path']);self.atomic(path,saved[item['path']]);path.chmod(item['mode'])
        self.current()  # the previous signed Hub, never a legacy .bak
        journal['status']='rolled_back';self.atomic(backup/'snapshot.json',json.dumps(journal).encode())
        (self.fleet/'selection-refresh.active').unlink(missing_ok=True)
        self.command(['systemctl','start','owrt-remote'])
        self.command(['systemctl','start','owrt-remote-fleet'])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('install','rollback','status'))
    parser.add_argument('directory',type=Path);args=parser.parse_args();os.umask(0o077)
    if os.name!='posix' or os.geteuid()!=0:raise ValueError('Linux root required')
    refresh=Refresh();refresh.sequence=verify(args.directory,refresh.app)['sequence']
    import fcntl
    with ExitStack() as stack:
        for path in (refresh.state/'panel-update/worker.lock',refresh.fleet/'worker.lock'):
            if path.is_symlink():raise ValueError('Unsafe refresh lock')
            stream=stack.enter_context(path.open('a+b'))
            until=time.monotonic()+45;announced=False
            while True:
                try:
                    fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB);break
                except BlockingIOError:
                    if time.monotonic()>=until:
                        raise ValueError('A fleet operation is still active. Wait for it to finish, then repeat this command; no files were changed.') from None
                    if not announced:
                        print('Waiting for the active fleet operation to finish (up to 45 seconds)...',flush=True);announced=True
                    time.sleep(.5)
        state=refresh.entry.journal();backup=refresh.backup(state)
        if args.action=='install':result=refresh.install_or_resume(args.directory)
        elif args.action=='rollback':
            refresh.restore(backup);result={'ok':True,'status':'rolled_back','backup':str(backup)}
        else:result={'ok':True,'phase':state.get('phase'),'backup':str(backup),'refresh':
            json.loads(read(backup/'snapshot.json')).get('status') if (backup/'snapshot.json').exists() else 'not_installed'}
        print(json.dumps(result,ensure_ascii=False));print('FLEET_SELECTION_'+args.action.upper()+'_OK')


if __name__=='__main__':
    try:main()
    except (OSError,ValueError,KeyError,TypeError) as error:raise SystemExit('ERROR: '+str(error)) from None
