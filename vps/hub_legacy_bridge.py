#!/usr/bin/env python3
"""One-time adapter for the published v125 updater's install/run/rollback ABI.

This is NOT log retention policy. That policy remains a separate signed asset.
The old updater invokes this adapter before replacing its main Python file.
No router is contacted and the live reverse configuration is never rewritten.
"""
import argparse
import ast
import base64
from contextlib import closing,contextmanager
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path,PurePosixPath
import re
import secrets
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zlib

# BEGIN GENERATED BRIDGE TRUST
PUBLIC_KEY = '-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAMrBj2CihCoPqFMEHoxmLDXUdvKkhwW2hB4lJN/hyhF0=\n-----END PUBLIC KEY-----\n'
HELPERS = {'hub_release.py': '69d7d18cadd6d6961f2bf65e896be8ba3c1e373bc27f2135ddcc0e1067848dc5', 'hub_extensions.py': '8261f4ededf6701e64a013137b3c3e20d5d2fe9f58d8f7645034f2e0ddc85bac', 'hub_fleet_entry.py': '2c820813b4e27342e3ae33bcef7c54f3649e8a35041ff6daf80db3ce1c58a27e', 'owrt-remote-run.sh': '053bbaa95e624b662fec49d1ceebc6042122f2f6a49ea20ca88070c2da1116c7', 'owrt-remote-fleet.service': '61395f6481e8e2ecdb0c1ce796708e9388b2a8ba460d56f57338b64ad38ff3e9'}
# END GENERATED BRIDGE TRUST

SOURCE='https://github.com/kzolotarev95/luci-app-owrt-remote/releases/latest/download/'
RAW='https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/'
FILES={'owrt-remote-hub.py':4194304,'mobile_api.py':131072,'log-maintenance.py':131072,
       'router-models.json':4194304,'hub_import.py':32768,'hub_fleet_migration.py':131072,
       'hub_fleet_api.py':65536,'hub_fleet_driver.py':131072,'hub_fleet_bootstrap.py':131072}


def sha(data): return hashlib.sha256(data).hexdigest()


def safe_target(path):
    path=Path(path)
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError('Bridge target through a symlink requires review')
    return path


def atomic(path,data,mode=0o600):
    path=safe_target(path); path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    if path.is_symlink(): raise ValueError('Unsafe bridge target')
    fd,temp=tempfile.mkstemp(prefix='.'+path.name+'-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as stream: stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.chmod(temp,mode); os.replace(temp,path)
        if os.name!='nt':
            directory=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
            try: os.fsync(directory)
            finally: os.close(directory)
    finally: Path(temp).unlink(missing_ok=True)


def read_json(path,limit=4194304):
    if path.is_symlink(): raise ValueError('Unsafe bridge state')
    with path.open('rb') as stream: data=stream.read(limit+1)
    if len(data)>limit: raise ValueError('Bridge state exceeded its bounds')
    value=json.loads(data)
    if not isinstance(value,dict): raise ValueError('Invalid bridge state')
    return value


def assignments(data,names):
    return {node.targets[0].id:ast.literal_eval(node.value) for node in ast.parse(data).body
            if isinstance(node,ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0],ast.Name)
            and node.targets[0].id in names}


class Bridge:
    def __init__(self,*,root=Path('/'),state='/var/lib/owrt-remote',run=subprocess.run,
                 fetch=None,public_key=None,helpers=None,ca_file=None):
        # Alternate roots/transports are Python-only disposable test fixtures;
        # CLI has no host, URL, command, key, or arbitrary target-path option.
        self.root=Path(root).resolve(); self.run=run; self.ca_file=ca_file
        self.state=self.path(state); self.app=self.path('/opt/owrt-remote')
        self.base=self.state/'security-bridge'; self.fleet=self.state/'security-migration'
        self.env=self.path('/etc/owrt-remote/hub.env'); self.xray=self.path('/etc/xray/owrt-remote.json')
        self.public_key=public_key or PUBLIC_KEY.encode(); self.helpers=dict(HELPERS if helpers is None else helpers)
        self.fetcher=fetch; self.deadline=0

    def path(self,value):
        path=PurePosixPath(str(value).replace('\\','/'))
        if not path.is_absolute() or '..' in path.parts: raise ValueError('Absolute bridge state path required')
        result=self.root.joinpath(*path.parts[1:])
        if not result.is_relative_to(self.root): raise ValueError('Bridge target escaped its test root')
        return result

    @contextmanager
    def lock(self):
        safe_target(self.base)
        self.base.mkdir(parents=True,exist_ok=True,mode=0o700)
        if self.base.is_symlink() or (self.base/'lock').is_symlink(): raise ValueError('Unsafe bridge directory')
        if os.name!='nt': os.chmod(self.base,0o700)
        with (self.base/'lock').open('a+b') as lock:
            if os.name=='nt':
                import msvcrt
                if not lock.tell(): lock.write(b'0'); lock.flush()
                lock.seek(0); msvcrt.locking(lock.fileno(),msvcrt.LK_LOCK,1)
            else:
                import fcntl
                fcntl.flock(lock,fcntl.LOCK_EX)
            try: yield
            finally:
                if os.name=='nt': lock.seek(0); msvcrt.locking(lock.fileno(),msvcrt.LK_UNLCK,1)
                else: fcntl.flock(lock,fcntl.LOCK_UN)

    def command(self,args,timeout=30):
        result=self.run(args,capture_output=True,timeout=timeout,check=False)
        if result.returncode: raise OSError('Verified bridge operation failed')
        return result

    def fetch(self,url,limit):
        if self.fetcher is not None: data=self.fetcher(url,limit)
        else:
            remaining=self.deadline-time.monotonic()
            if remaining<=0: raise OSError('Signed release preparation timed out')
            request=urllib.request.Request(url,headers={'User-Agent':'OWRT-Hub-v125-Bridge/1'})
            with urllib.request.urlopen(request,timeout=min(10,remaining)) as response:
                final=urllib.parse.urlsplit(response.geturl())
                if final.scheme!='https': raise ValueError('HTTPS release required')
                data=response.read(limit+1)
        if not isinstance(data,bytes) or not 1<=len(data)<=limit: raise ValueError('Invalid bridge asset size')
        return data

    def release(self):
        self.deadline=time.monotonic()+75
        manifest=self.fetch(SOURCE+'hub-release.json',16384)
        signature=self.fetch(SOURCE+'hub-release.sig',64)
        if len(signature)!=64: raise ValueError('Invalid release signature size')
        stage=self.base/'source'; stage.mkdir(mode=0o700,exist_ok=True)
        for name,data in (('release.json',manifest),('release.sig',signature),('public-key.pem',self.public_key)):
            atomic(stage/name,data)
        self.command(['openssl','pkeyutl','-verify','-pubin','-inkey',str(stage/'public-key.pem'),
                      '-rawin','-in',str(stage/'release.json'),'-sigfile',str(stage/'release.sig')],10)
        info=json.loads(manifest)
        if (info.get('schema')!=1 or type(info.get('sequence')) is not int or info['sequence']<1 or
                not re.fullmatch('[a-f0-9]{40}',info.get('source_revision','')) or set(info.get('files',{}))!=set(FILES)):
            raise ValueError('Invalid signed bridge release')
        trusted=self.state/'panel-update/trusted-release.json'
        if trusted.exists():
            previous=read_json(trusted,4096)
            if (info['sequence']<previous['sequence'] or info['sequence']==previous['sequence'] and
                    sha(manifest)!=previous['manifest_sha256']): raise ValueError('Release rollback is not allowed')
        payload={}
        for name,limit in FILES.items():
            item=info['files'][name]
            if (type(item.get('size')) is not int or not 1<=item['size']<=limit or
                    not re.fullmatch('[a-f0-9]{64}',item.get('sha256',''))): raise ValueError('Invalid signed asset metadata')
            data=self.fetch(SOURCE+name,limit)
            if len(data)!=item['size'] or sha(data)!=item['sha256']: raise ValueError('Signed asset checksum mismatch')
            payload[name]=data
        for name,digest in self.helpers.items():
            if not re.fullmatch('[A-Za-z0-9_.-]+',name) or not re.fullmatch('[a-f0-9]{64}',digest):
                raise ValueError('Invalid pinned bridge helper')
            data=self.fetch(RAW+info['source_revision']+'/vps/'+name,131072)
            if sha(data)!=digest: raise ValueError('Pinned bridge helper checksum mismatch')
            payload[name]=data
        for name,data in payload.items():
            if name.endswith('.py'): compile(data,name,'exec',dont_inherit=True)
            elif name.endswith('.json'): json.loads(data)
            atomic(stage/name,data)
        return info,payload,stage

    def job(self,backup):
        job=read_json(self.state/'panel-update/job.json',16384)
        if (not re.fullmatch('[a-f0-9]{32}',job.get('id','')) or
                job.get('status') not in {'installing','restarting','failed'} or
                not re.fullmatch('[a-f0-9]{64}',job.get('revision',''))):
            raise ValueError('Confirmed legacy update job required')
        expected=self.state/'panel-update'/('log-maintenance-'+job['id'])/'backup'
        if Path(backup).resolve()!=expected.resolve(): raise ValueError('Backup does not belong to this update')
        return job

    def environment(self):
        if self.env.is_symlink(): raise ValueError('Custom environment symlink requires review')
        data=self.env.read_bytes() if self.env.exists() else b''
        values={}
        for line in data.decode('utf-8').splitlines():
            words=shlex.split(line,comments=True,posix=True)
            if len(words)==1 and '=' in words[0]:
                name,value=words[0].split('=',1); values[name]=value
        # Published v125 puts the HTTPS origin into a systemd drop-in; its
        # separate updater does not inherit the Hub process's environment.
        runtime=self.run(['systemctl','show','--property=Environment','--value','owrt-remote'],
                         capture_output=True,timeout=5,check=False)
        if runtime.returncode==0:
            allowed={'OWRT_REMOTE_PUBLIC_URL','OWRT_REMOTE_REVERSE_TLS_CERT','OWRT_REMOTE_REVERSE_TLS_KEY',
                     'OWRT_REMOTE_TLS_CERT','OWRT_REMOTE_TLS_KEY','OWRT_REMOTE_PORT'}
            for word in shlex.split(runtime.stdout.decode('utf-8'),comments=False,posix=True):
                name,separator,value=word.partition('=')
                if separator and name in allowed: values[name]=value
        origin=values.get('OWRT_REMOTE_PUBLIC_URL') or os.environ.get('OWRT_REMOTE_PUBLIC_URL','')
        url=urllib.parse.urlsplit(origin)
        if (url.scheme!='https' or not url.hostname or url.username or url.password or
                url.path not in ('','/') or url.query or url.fragment or
                not re.fullmatch('[A-Za-z0-9][A-Za-z0-9.-]*',url.hostname)):
            raise ValueError('Configure the HTTPS Hub origin before this update')
        origin='https://'+url.hostname+(':'+str(url.port) if url.port and url.port!=443 else '')
        cert=values.get('OWRT_REMOTE_REVERSE_TLS_CERT') or values.get('OWRT_REMOTE_TLS_CERT')
        key=values.get('OWRT_REMOTE_REVERSE_TLS_KEY') or values.get('OWRT_REMOTE_TLS_KEY')
        cert=cert or '/etc/letsencrypt/live/'+url.hostname+'/fullchain.pem'
        key=key or '/etc/letsencrypt/live/'+url.hostname+'/privkey.pem'
        # The signed driver validates the actual chain/name/key. Certbot's
        # normal symlinks are supported; no TLS verification is disabled.
        port=values.get('OWRT_REMOTE_PORT','8088')
        if not port.isdecimal() or not 1<=int(port)<=65535: raise ValueError('Invalid current Hub health port')
        return data,origin,cert,key,str(int(port))

    @staticmethod
    def module(path,name):
        spec=importlib.util.spec_from_file_location(name,path)
        module=importlib.util.module_from_spec(spec); sys.modules[name]=module; spec.loader.exec_module(module)
        return module

    def targets(self,payload):
        result={name:(self.app/name,data,0o644) for name,data in payload.items() if name!='owrt-remote-hub.py'}
        result['update-public-key.pem']=(self.app/'update-public-key.pem',self.public_key,0o644)
        result['owrt-remote-run.sh']=(self.app/'owrt-remote-run.sh',payload['owrt-remote-run.sh'],0o755)
        result['owrt-remote-fleet.service']=(self.path('/etc/systemd/system/owrt-remote-fleet.service'),
                                              payload['owrt-remote-fleet.service'],0o644)
        return result

    def save(self,record): atomic(self.base/'ready.json',json.dumps(record).encode())

    def registry(self):
        database=self.state/'hub.db'
        if not database.is_file() or database.is_symlink(): raise ValueError('Existing Hub database required')
        with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as conn:
            conn.row_factory=sqlite3.Row
            return [dict(row) for row in conn.execute('select * from routers where coalesce(deleted_at,0)=0')]

    @staticmethod
    def identities(rows):
        return {row['id']:sha(('\0'.join(str(row.get(key) or '') for key in ('id','vless_uuid','ssh_vless_uuid'))).encode())
                for row in rows}

    @staticmethod
    def untouched(state):
        if not state: return True
        return (state.get('schema')==1 and isinstance(state.get('nodes'),dict) and not state.get('commit_decided') and
                state.get('phase') in {'preparing','waiting_access','waiting_devices','failed','bridge_reset'} and
                all(not node.get('attempt_started') and node.get('phase') in
                    {'waiting_access','queued','offline','not_installed'} for node in state['nodes'].values()))

    def install(self,backup):
        with self.lock():
            job=self.job(backup)
            candidate=(self.state/'panel-update/candidate.py').read_bytes()
            if sha(candidate)!=job['revision']: raise ValueError('Confirmed candidate changed')
            current=(self.app/'owrt-remote-hub.py').read_bytes()
            if sha(current)!=job.get('previous_revision'): raise ValueError('Installed Hub changed before bridge preparation')
            prior=read_json(self.base/'ready.json') if (self.base/'ready.json').exists() else None
            if prior and prior.get('stage') in {'preparing','ready'}:
                # Recovery runs before overwriting the authenticated source or
                # snapshot of an interrupted attempt.
                self.rollback(Path(prior['backup']),locked=True)
            elif prior and prior.get('stage')!='rolled_back':
                raise ValueError('Invalid previous bridge state')
            flags=assignments(candidate,{'HUB_SECURITY_REVISION','MIN_PASSWORD_LENGTH','HUB_FLEET_MIGRATION_READY'})
            if flags!={'HUB_SECURITY_REVISION':1,'MIN_PASSWORD_LENGTH':12,'HUB_FLEET_MIGRATION_READY':True}:
                raise ValueError('Automatic fleet transition is not enabled in this candidate')
            info,payload,stage=self.release()
            if payload['owrt-remote-hub.py']!=candidate: raise ValueError('Release does not match the confirmed candidate')
            old_env,origin,cert,key,health_port=self.environment()
            if self.xray.is_symlink(): raise ValueError('Custom reverse configuration requires review')
            reverse=self.xray.read_bytes()
            mobile=assignments(candidate,{'HUB_MOBILE_API_SHA256','HUB_MOBILE_API_BUNDLE'})
            packed=zlib.decompressobj(); data=packed.decompress(base64.b64decode(mobile['HUB_MOBILE_API_BUNDLE'],validate=True),131073)
            if not packed.eof or packed.unused_data or data!=payload['mobile_api.py'] or sha(data)!=mobile['HUB_MOBILE_API_SHA256']:
                raise ValueError('Legacy worker mobile payload differs from the signed release')
            from cryptography.fernet import Fernet  # required before any active change
            Fernet.generate_key()
            driver=self.module(stage/'hub_fleet_driver.py','owrt_bridge_driver')
            driver.tls_context(self.path(cert),self.path(key),urllib.parse.urlsplit(origin).hostname,self.ca_file)
            security=driver.ServerTransportDriver.managed(json.loads(reverse)).get('streamSettings',{}).get('security','none')
            replacements={'OWRT_REMOTE_PUBLIC_URL':origin,'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT':'1' if security=='none' else '0',
                          'OWRT_REMOTE_REVERSE_TLS_CERT':cert,'OWRT_REMOTE_REVERSE_TLS_KEY':key,
                          'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME':urllib.parse.urlsplit(origin).hostname,
                          'OWRT_REMOTE_PORT':health_port,
                          'OWRT_REMOTE_STATE_DIR':'/'+self.state.relative_to(self.root).as_posix()}
            if any(re.search(r'[\x00-\x20\x7f"\'`$\\]',value) for value in replacements.values()):
                raise ValueError('TLS environment value requires manual review')
            lines=[line for line in old_env.decode().splitlines() if line.strip().split('=',1)[0] not in replacements]
            future_env=('\n'.join(lines+[name+'='+value for name,value in replacements.items()])+'\n').encode()
            targets=self.targets(payload); targets['hub.env']=(self.env,future_env,0o600)
            dropin=self.path('/etc/systemd/system/owrt-remote.service.d/security-bridge.conf')
            dropin_data=b'[Service]\nEnvironmentFile=-/etc/owrt-remote/hub.env\n'
            if dropin.exists() and dropin.read_bytes()!=dropin_data:
                raise ValueError('Custom bridge environment drop-in requires review')
            targets['security-bridge.conf']=(dropin,dropin_data,0o644)
            master=self.state/'agent-credentials-v2.key'
            if master.is_symlink(): raise ValueError('Unsafe new agent credential')
            master_data=master.read_bytes() if master.exists() else (secrets.token_urlsafe(32)+'\n').encode()
            targets['agent-credentials-v2.key']=(master,master_data,0o600)
            # Never replace an unrelated administrator-defined service.
            unit=targets['owrt-remote-fleet.service'][0]
            if unit.exists() and unit.read_bytes()!=payload['owrt-remote-fleet.service']:
                raise ValueError('Custom fleet worker service requires review')
            snapshot=self.base/'backup'; snapshot.mkdir(mode=0o700,exist_ok=True)
            record={'schema':1,'stage':'preparing','job_id':job['id'],'target_revision':job['revision'],
                    'previous_revision':job['previous_revision'],'backup':str(Path(backup).resolve()),'files':{},
                    'sequence':info['sequence'],'manifest_sha256':sha((stage/'release.json').read_bytes()),
                    'helpers':self.helpers,'public_key_sha256':sha(self.public_key),
                    'maintenance_sha256':sha(payload['log-maintenance.py']),'reverse_sha256':sha(reverse),
                    'registry':self.identities(self.registry())}
            for name,(path,data,mode) in targets.items():
                safe_target(path)
                previous=path.read_bytes() if path.exists() else None
                if previous is not None: atomic(snapshot/name,previous)
                record['files'][name]={'path':str(path),'previous':sha(previous) if previous is not None else None,
                                       'mode':path.stat().st_mode&0o777 if path.exists() else mode,'sha256':sha(data)}
            self.save(record)  # durable before maintenance or any active copy
            try:
                self.command([sys.executable,str(stage/'log-maintenance.py'),'install','--backup',str(backup)],90)
                for path,data,mode in targets.values(): atomic(path,data,mode)
                if self.xray.read_bytes()!=reverse: raise ValueError('Reverse configuration changed during bridge preparation')
                self.prepare_plan(record,origin,master_data.decode().strip(),stage)
                self.command(['systemctl','daemon-reload'])
                self.command(['systemctl','enable','owrt-remote-fleet'])
                record['stage']='ready'; self.save(record)
                atomic(self.fleet/'bridge.json',json.dumps(record).encode())
            except Exception:
                self.rollback(backup,locked=True)
                raise
            return record

    def prepare_plan(self,record,origin,master,stage):
        migration=self.module(stage/'hub_fleet_migration.py','owrt_bridge_migration')
        api=self.module(stage/'hub_fleet_api.py','owrt_bridge_api')
        coordinator=migration.FleetMigrationCoordinator(self.fleet)
        existing=coordinator.raw()
        if existing:
            if not self.untouched(existing):
                raise ValueError('A device migration is already in progress')
            with coordinator.transaction() as actual: actual['phase']='bridge_reset'
        rows=self.registry()
        if self.identities(rows)!=record['registry']: raise ValueError('Router registry changed during bridge preparation')
        owner=read_json(self.state/'hub-auth.json',1048576).get('username')
        if not isinstance(owner,str) or not owner: raise ValueError('Existing Hub owner required')
        def token(row):
            return hmac.new(master.encode(),('owrt-agent-v2\0'+row['id']+'\0'+row['vless_uuid']).encode(),hashlib.sha256).hexdigest()
        plan=coordinator.create(rows,record['target_revision'],record['job_id'],owner,
                                lambda row,node:api.profile(row,node,token,origin))
        record['campaign']=plan['id']
        for name in ('release.json','release.sig'): atomic(self.fleet/name,(stage/name).read_bytes())
        atomic(self.fleet/'bridge.json',json.dumps(record).encode())

    def rollback(self,backup,locked=False):
        if not locked:
            with self.lock(): return self.rollback(backup,True)
        record=read_json(self.base/'ready.json')
        if record.get('backup')!=str(Path(backup).resolve()): raise ValueError('Mismatched bridge rollback')
        job=read_json(self.state/'panel-update/job.json',16384)
        if job.get('id')==record['job_id'] and job.get('status')=='succeeded':
            raise ValueError('Confirmed Hub installation forbids legacy rollback')
        state=read_json(self.fleet/'state.json') if (self.fleet/'state.json').exists() else {}
        if not self.untouched(state):
            raise ValueError('Device preparation forbids legacy Hub rollback')
        current=self.identities(self.registry())
        if any(current.get(ident)!=value for ident,value in record['registry'].items()):
            raise ValueError('Router credential epoch changed; legacy rollback is forbidden')
        unit=self.run(['systemctl','show','--property=LoadState','--value','owrt-remote-fleet'],
                      capture_output=True,timeout=5,check=False)
        if unit.returncode or unit.stdout.decode().strip() not in {'loaded','not-found'}:
            raise ValueError('Fleet service state requires review before rollback')
        if unit.stdout.decode().strip()=='loaded':
            self.command(['systemctl','stop','owrt-remote-fleet'])
            self.command(['systemctl','disable','owrt-remote-fleet'])
        # Verify all existing bytes before restoring any file. Operator edits
        # are retained for review instead of blindly applying a .bak.
        for name,item in record['files'].items():
            path=safe_target(item['path'])
            current=sha(path.read_bytes()) if path.exists() else None
            if current not in {item['previous'],item['sha256']}: raise ValueError('Bridge target changed outside this update')
            if item['previous'] is not None and sha((self.base/'backup'/name).read_bytes())!=item['previous']:
                raise ValueError('Bridge rollback snapshot is damaged')
        script=self.base/'source/log-maintenance.py'
        if (Path(backup)/'manifest.json').exists():
            if sha(script.read_bytes())!=record['maintenance_sha256']: raise ValueError('Rollback component changed')
            self.command([sys.executable,str(script),'rollback','--backup',str(backup)],45)
        for name,item in record['files'].items():
            path=Path(item['path'])
            if item['previous'] is None: path.unlink(missing_ok=True)
            else: atomic(path,(self.base/'backup'/name).read_bytes(),item['mode'])
        if state:
            state.update(phase='failed',error='Обновление Hub прервано до подготовки роутеров; прежний Hub восстановлен.')
            atomic(self.fleet/'state.json',json.dumps(state).encode())
        self.command(['systemctl','daemon-reload'])
        record['stage']='rolled_back'; self.save(record)

    def run_maintenance(self):
        with self.lock():
            record=read_json(self.base/'ready.json')
            script=self.app/'log-maintenance.py'
            if record.get('stage')!='ready' or sha(script.read_bytes())!=record['maintenance_sha256']:
                raise ValueError('Verified bridge maintenance component missing')
            self.command([sys.executable,str(script),'run'],60)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('install','run','rollback'))
    parser.add_argument('--backup',type=Path)
    args=parser.parse_args()
    if os.name!='posix' or os.geteuid()!=0: raise SystemExit('Bridge requires the Linux root updater')
    bridge=Bridge(state=os.environ.get('OWRT_REMOTE_STATE_DIR','/var/lib/owrt-remote'))
    try:
        if args.action=='install': bridge.install(args.backup)
        elif args.action=='rollback': bridge.rollback(args.backup)
        else: bridge.run_maintenance()
    except Exception:
        raise SystemExit('Переходная установка Hub не завершена; профили роутеров не переключались. Перед повтором нужна проверка закрытого журнала перехода на VPS.') from None


if __name__=='__main__': main()
