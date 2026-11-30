#!/usr/bin/env python3
"""Fixed root entrypoint for the first security transition.

It waits for the still-running v125 updater to finish its rollback-capable
stage. Router preparation is impossible before that installation is durable.
"""
import ast
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def sha(data): return hashlib.sha256(data).hexdigest()


def read(path,maximum=4194304):
    if path.is_symlink(): raise ValueError('Unsafe migration entry file')
    with path.open('rb') as stream: value=stream.read(maximum+1)
    if len(value)>maximum: raise ValueError('Migration entry file exceeded its bound')
    return value


class Entry:
    def __init__(self,app=Path('/opt/owrt-remote'),state=Path('/var/lib/owrt-remote'),run=subprocess.run,health=None):
        self.app,self.state,self.run=Path(app),Path(state),run
        self.directory=self.state/'security-migration'
        self.health=health or self.local_health

    def journal(self):
        path=self.directory/'state.json'
        return json.loads(read(path)) if path.exists() else {}

    def verified(self):
        state=self.journal()
        record=json.loads(read(self.directory/'bridge.json'))
        base=json.loads(read(self.state/'security-bridge/ready.json'))
        if (record.get('schema')!=1 or record.get('stage')!='ready' or base.get('stage')!='ready' or
                record.get('job_id')!=base.get('job_id') or record.get('campaign')!=state.get('id') or
                record.get('target_revision')!=state.get('target_revision') or
                record.get('target_revision')!=sha(read(self.app/'owrt-remote-hub.py'))):
            raise ValueError('Incomplete or mismatched compatibility bridge')
        for name,digest in record.get('helpers',{}).items():
            if not re.fullmatch('[A-Za-z0-9_.-]+',name) or not re.fullmatch('[a-f0-9]{64}',digest):
                raise ValueError('Invalid compatibility helper pin')
            path=self.app/name
            # Production unit is outside /opt. Tests use the recorded absolute
            # path, already sealed by the private installer inventory.
            if name=='owrt-remote-fleet.service': path=Path(record['files'][name]['path'])
            if sha(read(path))!=digest: raise ValueError('Compatibility helper changed')
        key=self.app/'update-public-key.pem'
        if sha(read(key,4096))!=record.get('public_key_sha256'): raise ValueError('Bridge key changed')
        master=record['files']['agent-credentials-v2.key']
        if sha(read(Path(master['path']),4096))!=master['sha256']: raise ValueError('Agent credential master changed')
        environment=record['files']['hub.env']
        if state.get('phase') in {'preparing','waiting_access','waiting_devices','arming'}:
            if sha(read(Path(environment['path']),65536))!=environment['sha256']:
                raise ValueError('Bridge environment changed before activation')
        verifier_path=self.app/'hub_release.py'
        if 'hub_release.py' not in record.get('helpers',{}): raise ValueError('Trusted verifier pin missing')
        spec=importlib.util.spec_from_file_location('owrt_bridge_entry_verifier',verifier_path)
        verifier=importlib.util.module_from_spec(spec); spec.loader.exec_module(verifier)
        manifest=read(self.directory/'release.json',16384)
        info=verifier.verify(manifest,read(self.directory/'release.sig',64),key)
        verifier.verify_files(info,{name:read(self.app/name,maximum) for name,maximum in verifier.FILES.items()})
        if (info['files']['owrt-remote-hub.py']['sha256']!=record['target_revision'] or
                info['sequence']!=record.get('sequence') or sha(manifest)!=record.get('manifest_sha256')):
            raise ValueError('Installed release differs from the migration plan')
        flags={node.targets[0].id:ast.literal_eval(node.value) for node in ast.parse(read(self.app/'owrt-remote-hub.py')).body
               if isinstance(node,ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0],ast.Name)
               and node.targets[0].id in {'HUB_SECURITY_REVISION','HUB_FLEET_MIGRATION_READY'}}
        if flags!={'HUB_SECURITY_REVISION':1,'HUB_FLEET_MIGRATION_READY':True}:
            raise ValueError('Automatic migration is not enabled in this release')
        return state,record

    def maintenance_ready(self,job_id,receipt_digest):
        try:
            _,record=self.verified()
            if record['job_id']!=job_id: return False
            # Legacy receipt authenticates the exact embedded compatibility
            # adapter; its actual maintenance component has a separate signed
            # hash and must also be the installed file.
            source=read(self.app/'owrt-remote-hub.py')
            values={node.targets[0].id:ast.literal_eval(node.value) for node in ast.parse(source).body
                    if isinstance(node,ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0],ast.Name)
                    and node.targets[0].id=='HUB_LOG_MAINTENANCE_SHA256'}
            if values.get('HUB_LOG_MAINTENANCE_SHA256')!=receipt_digest: return False
            return sha(read(self.app/'log-maintenance.py'))==record['maintenance_sha256']
        except (OSError,ValueError,KeyError,TypeError): return False

    def local_health(self,record):
        result=self.run(['systemctl','show','--property=MainPID','--value','owrt-remote'],
                        capture_output=True,timeout=5,check=False)
        pid=result.stdout.decode('ascii').strip()
        if result.returncode or not re.fullmatch('[1-9][0-9]{0,9}',pid) or int(pid)<2: return False
        port=int(os.environ.get('OWRT_REMOTE_PORT','8088'))
        if not 1<=port<=65535: return False
        client=http.client.HTTPConnection('127.0.0.1',port,timeout=2)
        try:
            client.request('GET','/health?panel-update=1&security-migration=1',headers={'Connection':'close'})
            response=client.getresponse(); data=response.read(4097)
            if response.status!=200 or len(data)>4096: return False
            value=json.loads(data)
            return (value.get('ok') is True and value.get('pid')==int(pid) and
                    value.get('revision')==record['target_revision'] and value.get('security_revision')==1 and
                    value.get('migration_id')==record['campaign'])
        finally: client.close()

    def legacy_ready(self,record):
        job=json.loads(read(self.state/'panel-update/job.json',16384))
        if job.get('id')!=record['job_id'] or job.get('revision')!=record['target_revision']:
            raise ValueError('Legacy update belongs to another bridge')
        if job.get('status')=='succeeded': return True
        if job.get('status') not in {'starting','installing','restarting','failed'}:
            raise ValueError('Legacy update cannot be completed')
        # Recover only a dead legacy worker, with the exact signed new Hub
        # actually running and maintenance health verified. A live worker
        # retains sole authority over its own success/rollback decision.
        result=self.run(['systemctl','show','--property=ActiveState','--value',
                         'owrt-remote-panel-update-'+record['job_id']+'.service'],
                        capture_output=True,timeout=5,check=False)
        if result.returncode==0 and result.stdout.decode().strip() in {'active','activating','deactivating'}:
            return False
        if not self.health(record): return False
        # Use the installed, pinned coordinator's fsync implementation.
        path=self.app/'hub_fleet_migration.py'
        spec=importlib.util.spec_from_file_location('owrt_bridge_entry_atomic',path)
        module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        job.update(status='succeeded',updated_at=time.time(),
                   message='Обновление Hub восстановлено после перезапуска. Подготовка роутеров продолжается отдельно.')
        module.atomic(self.state/'panel-update/job.json',json.dumps(job,ensure_ascii=False).encode())
        return True

    def await_ready(self,wait=time.sleep,timeout=300):
        until=time.monotonic()+timeout
        while time.monotonic()<until:
            state=self.journal()
            if not state or state.get('phase') in {'complete','failed'}: return False
            # A reboot before the legacy worker copies the new main file must
            # keep its old Hub and reverse tunnels, not repeatedly execute a
            # new command against an old Python program.
            marker=self.directory/'bridge.json'
            if not marker.exists(): return False
            record=json.loads(read(marker))
            if sha(read(self.app/'owrt-remote-hub.py'))!=record.get('target_revision'): return False
            state,record=self.verified()
            if self.legacy_ready(record) and self.health(record):
                self.seal_trust(record)
                return True
            wait(2)
        raise OSError('Legacy Hub completion is not confirmed')

    def seal_trust(self,record):
        target=self.state/'panel-update/trusted-release.json'
        trusted={'sequence':record['sequence'],'manifest_sha256':record['manifest_sha256']}
        if target.exists():
            previous=json.loads(read(target,4096))
            if previous['sequence']>trusted['sequence'] or previous['sequence']==trusted['sequence'] and previous!=trusted:
                raise ValueError('Confirmed release rollback is forbidden')
        spec=importlib.util.spec_from_file_location('owrt_bridge_trust_atomic',self.app/'hub_fleet_migration.py')
        module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        module.atomic(target,json.dumps(trusted).encode())


def start_service(app,state,run=subprocess.run):
    entry=Entry(app,state,run)
    journal=entry.journal()
    if not journal or journal.get('phase') in {'complete','failed'}: return False
    entry.verified()
    result=run(['systemctl','start','--no-block','owrt-remote-fleet'],capture_output=True,timeout=5,check=False)
    if result.returncode: raise OSError('Independent fleet service did not start')
    return True


def main():
    if os.name!='posix' or os.geteuid()!=0: raise SystemExit('Migration entry requires the Linux root service')
    entry=Entry(state=Path(os.environ.get('OWRT_REMOTE_STATE_DIR','/var/lib/owrt-remote')))
    try:
        if not entry.await_ready(): return
    except (OSError,ValueError,KeyError,TypeError):
        raise SystemExit(78) from None
    os.execv('/opt/owrt-remote/owrt-remote-run.sh',
             ['/opt/owrt-remote/owrt-remote-run.sh','security-migration-worker'])


if __name__=='__main__': main()
