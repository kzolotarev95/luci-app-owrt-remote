"""Server transport transaction for the fleet coordinator.

This component changes only the managed VLESS transport and planned client
identities. Provisioning the first signed device agent is a separate operation;
successful SSH or systemctl exits never substitute for authenticated receipts
and actual reverse HTTP/SSH I/O.
"""
import copy
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import time
import urllib.parse


def sha(data): return hashlib.sha256(data).hexdigest()


def tls_context(cert,key,hostname,ca_file=None):
    """Validate key, hostname, expiry and chain with an in-memory handshake.

    Production uses the system CA store. ca_file is for a separately supplied
    test root; it is never taken from an HTTP request or a device receipt.
    """
    server=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.minimum_version=ssl.TLSVersion.TLSv1_2
    server.load_cert_chain(cert,key)
    client=ssl.create_default_context(cafile=ca_file)
    client.minimum_version=ssl.TLSVersion.TLSv1_2
    si,so,ci,co=(ssl.MemoryBIO() for _ in range(4))
    left=server.wrap_bio(si,so,server_side=True)
    right=client.wrap_bio(ci,co,server_side=False,server_hostname=hostname)
    done=[False,False]
    for _ in range(16):
        for index,peer in enumerate((right,left)):
            if done[index]: continue
            try: peer.do_handshake(); done[index]=True
            except ssl.SSLWantReadError: pass
        for source,target in ((so,ci),(co,si)):
            if source.pending: target.write(source.read())
        if all(done): return client
    raise ValueError('TLS certificate handshake did not complete')


class ServerTransportDriver:
    """Root worker I/O; no shell, no arbitrary service or destination from UI."""
    def __init__(self,app,hub,*,config=None,environment=None,binary=None,
                 run=subprocess.run,clock=time.time,ca_file=None,process_probe=None,
                 hub_status=None):
        self.app,self.hub,self.run,self.clock=app,hub,run,clock
        self.directory=app.fleet.directory/'server'
        self.config=Path(config or os.environ.get('OWRT_REMOTE_XRAY_CONFIG','/etc/xray/owrt-remote.json'))
        self.environment=Path(environment or '/etc/owrt-remote/hub.env')
        self.binary=str(binary or '/usr/local/bin/xray')
        self.ca_file=ca_file
        self.process_probe=process_probe or self.process_snapshot
        self.hub_status=hub_status or self.runtime_status
        self.service=os.environ.get('OWRT_REMOTE_XRAY_SERVICE','owrt-remote-xray')
        self.proof_errors={}
        if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.@-]{0,95}',self.service):
            raise ValueError('Invalid managed Xray service')

    def inventory(self):
        with self.app.conn() as conn: return [dict(row) for row in self.hub.list_router_rows(conn)]

    def atomic(self,path,data):
        # Reuse the journal's fsync+rename implementation, including directory
        # sync. Never truncate a live config or accept a symlink replacement.
        module=self.hub.fleet_module('hub_fleet_migration')
        module.atomic(path,data)

    def command(self,args,timeout):
        result=self.run(args,capture_output=True,timeout=timeout,check=False)
        if result.returncode: raise OSError('Managed Xray operation failed')

    def validate(self,path): self.command([self.binary,'run','-test','-config',str(path)],30)

    def restart(self):
        self.command(['systemctl','restart',self.service],35)
        self.command(['systemctl','is-active','--quiet',self.service],10)

    def process_snapshot(self):
        result=self.run(['systemctl','show','--property=MainPID','--value',self.service],
                        capture_output=True,timeout=10,check=False)
        pid=result.stdout.decode('ascii').strip()
        if result.returncode or not re.fullmatch('[1-9][0-9]{0,9}',pid) or int(pid)<2:
            raise OSError('Managed Xray PID not found')
        proc=Path('/proc')/pid
        args=proc.joinpath('cmdline').read_bytes().rstrip(b'\0').split(b'\0')
        expected=[b'run',b'-config',os.fsencode(str(self.config))]
        if (len(args)!=4 or args[1:]!=expected or
                Path(os.fsdecode(args[0])).resolve()!=Path(self.binary).resolve() or
                proc.joinpath('exe').resolve()!=Path(self.binary).resolve()):
            raise ValueError('Managed service does not run the expected reverse configuration')
        stat=proc.joinpath('stat').read_text()
        start=stat[stat.rfind(')')+1:].split()[19]
        if not start.isdecimal(): raise OSError('Managed Xray start identity unavailable')
        return {'pid':int(pid),'start':start}

    @staticmethod
    def managed(config):
        values=[value for value in config.get('inbounds',[]) if value.get('tag')=='owrt-remote-vless']
        if len(values)!=1 or values[0].get('protocol')!='vless':
            raise ValueError('Expected one managed VLESS inbound')
        stream=values[0].get('streamSettings',{})
        if stream.get('network','tcp')!='tcp' or stream.get('security','none') not in {'none','tls'}:
            raise ValueError('Custom reverse transport requires review')
        return values[0]

    def material(self):
        url=urllib.parse.urlsplit(self.app.public_url)
        host=url.hostname
        if url.scheme!='https' or not host or url.username or url.password:
            raise ValueError('HTTPS Hub hostname required')
        cert=Path(os.environ.get('OWRT_REMOTE_REVERSE_TLS_CERT') or
                  os.environ.get('OWRT_REMOTE_TLS_CERT') or '/etc/owrt-remote/tls/fullchain.pem')
        key=Path(os.environ.get('OWRT_REMOTE_REVERSE_TLS_KEY') or
                 os.environ.get('OWRT_REMOTE_TLS_KEY') or '/etc/owrt-remote/tls/privkey.pem')
        return host,cert,key

    def load(self,state):
        path=self.directory/'ready.json'
        if self.directory.is_symlink() or path.is_symlink(): raise ValueError('Unsafe server snapshot')
        record=json.loads(path.read_bytes())
        if record.get('campaign')!=state['id'] or record.get('revision')!=state['target_revision']:
            raise ValueError('Server snapshot belongs to another migration')
        if set(record.get('files',{}))!={'previous.json','future.json','previous.env','future.env'}:
            raise ValueError('Incomplete server snapshot')
        for name,digest in record['files'].items():
            if record.get('stage')=='retired' and name.startswith('previous.'): continue
            item=self.directory/name
            if item.is_symlink() or sha(item.read_bytes())!=digest: raise ValueError('Damaged server snapshot')
        for ident,node in state['nodes'].items():
            if node['phase']=='not_installed': continue
            expected=record['identities'].get(ident,{})
            if any(expected.get(k)!=node[k] for k in ('old_uuid','old_ssh_uuid','uuid','ssh_uuid')):
                raise ValueError('Server snapshot identity mismatch')
        return record

    def preflight(self,state):
        # No active config, database identity or service changes in preflight.
        if self.config.is_symlink() or self.environment.is_symlink(): raise ValueError('Unsafe live configuration')
        if (self.directory/'ready.json').exists():
            record=self.load(state)
            if sha(self.config.read_bytes())!=record['files']['previous.json']:
                raise ValueError('Live reverse configuration changed after preparation')
            host,cert,key=self.material(); tls_context(cert,key,host,self.ca_file)
            self.validate(self.directory/'future.json')
            return
        self.directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        if self.directory.is_symlink(): raise ValueError('Unsafe snapshot directory')
        if os.name!='nt': os.chmod(self.directory,0o700)
        previous=self.config.read_bytes()
        if not 1<=len(previous)<=4194304: raise ValueError('Reverse config size exceeded')
        current=json.loads(previous); future=copy.deepcopy(current)
        inbound=self.managed(future)
        host,cert,key=self.material()
        tls_context(cert,key,host,self.ca_file)
        clients=inbound.get('settings',{}).get('clients',[])
        identities={}
        rows={row['id']:row for row in self.inventory()}
        known={row.get(key) for row in rows.values() for key in ('vless_uuid','ssh_vless_uuid') if row.get(key)}
        if any(client.get('id') not in known for client in clients):
            # Flipping one listener to TLS also affects an operator's extra
            # peers on that listener. An untracked peer cannot acknowledge the
            # campaign, so preserving its UUID alone would silently break it.
            raise ValueError('Untracked clients on the managed reverse listener require review')
        for ident,node in state['nodes'].items():
            if node['phase']=='not_installed': continue
            row=rows.get(ident)
            if not row or row['vless_uuid']!=node['old_uuid'] or row['ssh_vless_uuid']!=node['old_ssh_uuid']:
                raise ValueError('Registry changed before server preflight')
            identities[ident]={k:node[k] for k in ('old_uuid','old_ssh_uuid','uuid','ssh_uuid')}
            for old,new in ((node['old_uuid'],node['uuid']),(node['old_ssh_uuid'],node['ssh_uuid'])):
                matches=[client for client in clients if client.get('id')==old]
                if not old or len(matches)!=1: raise ValueError('Managed reverse client missing or ambiguous')
                matches[0]['id']=new
            # The probe must target the existing, loopback-only reverse port,
            # not an arbitrary address supplied by a receipt or the browser.
            for tag,port in (('entry-'+ident,row['entry_port']),('ssh-'+ident,row['ssh_entry_port'])):
                ports=[item for item in future.get('inbounds',[]) if item.get('tag')==tag]
                if (not port or len(ports)!=1 or ports[0].get('listen')!='127.0.0.1' or
                        ports[0].get('port')!=int(port) or ports[0].get('protocol') not in {'tunnel','dokodemo-door'}):
                    raise ValueError('Expected managed loopback reverse port')
            if int(row['vless_port'])!=int(inbound.get('port',0)):
                raise ValueError('Device uses another reverse listener')
        stream=inbound.setdefault('streamSettings',{})
        stream['security']='tls'
        tls=stream.setdefault('tlsSettings',{})
        tls['minVersion']='1.2'
        tls['certificates']=[{'certificateFile':str(cert),'keyFile':str(key)}]
        # Retain operator routing, other inbounds and hardening settings.
        env=self.environment.read_bytes() if self.environment.exists() else b''
        replacements={'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT':'0',
                      'OWRT_REMOTE_REVERSE_TLS_CERT':cert.as_posix(),'OWRT_REMOTE_REVERSE_TLS_KEY':key.as_posix(),
                      'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME':host}
        if any(re.search(r'[\x00-\x20\x7f"\'`$\\]',value) for value in replacements.values()):
            raise ValueError('TLS environment value requires administrator review')
        obsolete={'OWRT_REMOTE_AGENT_TOKEN'}
        lines=[line for line in env.decode('utf-8').splitlines()
               if line.strip().split('=',1)[0] not in set(replacements)|obsolete]
        future_env=('\n'.join(lines+[key+'='+value for key,value in replacements.items()])+'\n').encode()
        blobs={'previous.json':previous,'future.json':(json.dumps(future,ensure_ascii=False,indent=2)+'\n').encode(),
               'previous.env':env,'future.env':future_env}
        for name,data in blobs.items(): self.atomic(self.directory/name,data)
        self.validate(self.directory/'future.json')
        record={'schema':1,'campaign':state['id'],'revision':state['target_revision'],
                'identities':identities,'files':{name:sha(data) for name,data in blobs.items()},
                'environment_existed':self.environment.exists(),'hostname':host,
                'certificate':str(cert),'key':str(key),'stage':'prepared',
                'previous_process':self.process_probe()}
        # Last write seals a complete, validated snapshot. An incomplete
        # preflight never becomes an eligible rollback target.
        self.atomic(self.directory/'ready.json',json.dumps(record).encode())

    def stage(self,record,value):
        record['stage']=value
        self.atomic(self.directory/'ready.json',json.dumps(record).encode())

    def assert_live(self,record):
        if self.config.is_symlink() or self.environment.is_symlink(): raise ValueError('Unsafe live configuration')
        if sha(self.config.read_bytes()) not in {record['files']['previous.json'],record['files']['future.json']}:
            raise ValueError('Reverse configuration changed outside the transaction')
        env=self.environment.read_bytes() if self.environment.exists() else b''
        if sha(env) not in {record['files']['previous.env'],record['files']['future.env']}:
            raise ValueError('Hub environment changed outside the transaction')

    def identities(self,record,future):
        # Only credential identities and last_seen change. Preserve names,
        # notes, groups, selected WAN and every unrelated Hub table.
        with self.app.conn() as conn:
            conn.execute('begin immediate')
            for ident,pair in record['identities'].items():
                row=conn.execute('select * from routers where id=? and coalesce(deleted_at,0)=0',(ident,)).fetchone()
                if not row or (row['vless_uuid'],row['ssh_vless_uuid']) not in {
                        (pair['old_uuid'],pair['old_ssh_uuid']),(pair['uuid'],pair['ssh_uuid'])}:
                    raise ValueError('Registry instance changed outside the transaction')
                values=(pair['uuid'],pair['ssh_uuid']) if future else (pair['old_uuid'],pair['old_ssh_uuid'])
                if (row['vless_uuid'],row['ssh_vless_uuid'])!=values:
                    conn.execute('update routers set vless_uuid=?,ssh_vless_uuid=?,last_seen=0,heartbeat_requires_identity=1 where id=?',
                                 (*values,ident))

    def activate_trial(self,state):
        record=self.load(state)
        if self.app.fleet.raw()['commit_decided']: raise ValueError('Trial already committed')
        self.assert_live(record)
        tls_context(record['certificate'],record['key'],record['hostname'],self.ca_file)
        self.validate(self.directory/'future.json')
        self.stage(record,'activating')
        self.atomic(self.environment,(self.directory/'future.env').read_bytes())
        self.identities(record,True)
        self.atomic(self.config,(self.directory/'future.json').read_bytes())
        self.restart()
        record['trial_process']=self.process_probe()
        if record['trial_process']==record['previous_process']:
            raise OSError('Managed Xray was not replaced by the trial process')
        self.stage(record,'trial')
        # This also covers an empty fleet or a fleet whose Xray instances were
        # intentionally stopped: the server must actually accept verified TLS
        # before the coordinator can reach its commit barrier.
        self.wait_listener(record)

    def wait_listener(self,record):
        until=time.monotonic()+15
        while time.monotonic()<until:
            if self.listener(record): return
            time.sleep(.2)
        raise OSError('Managed reverse TLS listener did not become ready')

    def rollback_trial(self,state):
        if self.app.fleet.raw().get('commit_decided') or state.get('commit_decided'):
            raise ValueError('Durable COMMIT forbids server rollback')
        if not (self.directory/'ready.json').exists(): return  # no server changes were eligible
        record=self.load(state)
        if record['stage']=='rolled_back': return
        self.assert_live(record)
        if record['stage']=='prepared': return  # preflight alone changed nothing
        self.validate(self.directory/'previous.json')
        self.stage(record,'rolling_back')
        self.identities(record,False)
        self.atomic(self.config,(self.directory/'previous.json').read_bytes())
        if record['environment_existed']:
            self.atomic(self.environment,(self.directory/'previous.env').read_bytes())
        else: self.environment.unlink(missing_ok=True)
        self.restart()
        self.stage(record,'rolled_back')

    def prove_node(self,row,node,started):
        def rejected(reason):
            self.proof_errors[node['id']]=reason
            return False
        record=self.load(self.app.fleet.raw())
        # Always reread the registry, not a caller's stale pre-cutover row.
        with self.app.conn() as conn:
            row=conn.execute('select * from routers where id=? and coalesce(deleted_at,0)=0',(node['id'],)).fetchone()
            if not row: return rejected('router_missing')
            row=dict(row)
        seen=float(row['last_seen'] or 0)
        if row['vless_uuid']!=node['uuid'] or row['ssh_vless_uuid']!=node['ssh_uuid']:return rejected('identity_epoch')
        if not started<=seen<=self.clock() or self.clock()-seen>=15:return rejected('heartbeat_stale')
        status=json.loads(row['status_json'] or '{}')
        if (status.get('transport_security')!='tls' or status.get('tls_server_name')!=record['hostname'] or
                status.get('agent_security_revision')!=1): return rejected('heartbeat_metadata')
        if not self.listener(record): return rejected('server_tls')
        if node['intentional_stop']:
            if status.get('xray')!='stopped':return rejected('xray_state')
            self.proof_errors[node['id']]='';return True
        if status.get('xray')!='running': return rejected('xray_state')
        # Fresh scoped heartbeat + changed UUIDs establish the identity epoch;
        # these loopback probes establish that both reverse streams work.
        conn=http.client.HTTPConnection('127.0.0.1',int(row['entry_port']),timeout=2)
        stream_stage='router_http'
        try:
            conn.request('GET','/',headers={'Connection':'close'})
            response=conn.getresponse()
            if not 200<=response.status<500: return rejected('router_http')
            stream_stage='router_ssh'
            with socket.create_connection(('127.0.0.1',int(row['ssh_entry_port'])),timeout=2) as stream:
                data=b''
                while len(data)<256 and b'\n' not in data:
                    block=stream.recv(256-len(data))
                    if not block: return rejected('router_ssh')
                    data+=block
                if not re.match(rb'^SSH-2\.0-[^\r\n]+\r?\n',data):return rejected('router_ssh')
                self.proof_errors[node['id']]='';return True
        except (OSError,http.client.HTTPException): return rejected(stream_stage)
        finally: conn.close()

    def listener(self,record):
        """Probe the actual managed TLS listener, not merely certificate files."""
        process=self.process_probe()
        resumed=record.get('trial_process')!=process
        if resumed and not self.app.fleet.raw().get('commit_decided'): return False
        if self.config.is_symlink() or sha(self.config.read_bytes())!=record['files']['future.json']:
            return False
        if self.environment.is_symlink() or sha(self.environment.read_bytes())!=record['files']['future.env']:
            return False
        config=json.loads(self.config.read_bytes())
        inbound=self.managed(config)
        if inbound.get('listen') not in {'0.0.0.0','127.0.0.1','::','::1'}: return False
        target='::1' if inbound['listen'] in {'::','::1'} else '127.0.0.1'
        context=ssl.create_default_context(cafile=self.ca_file)
        context.minimum_version=ssl.TLSVersion.TLSv1_2
        try:
            with socket.create_connection((target,int(inbound['port'])),timeout=2) as stream:
                with context.wrap_socket(stream,server_hostname=record['hostname']) as secured:
                    expected=ssl.PEM_cert_to_DER_cert(Path(record['certificate']).read_text().split('-----END CERTIFICATE-----')[0]+'-----END CERTIFICATE-----\n')
                    if not secrets.compare_digest(secured.getpeercert(binary_form=True),expected): return False
                    if self.process_probe()!=process: return False
                    if resumed:
                        # After durable COMMIT, a host reboot or legitimate
                        # certificate reload must not strand the campaign on
                        # a dead PID. Adopt only a strictly checked process,
                        # exact future files and an actual verified TLS peer.
                        record['trial_process']=process
                        self.atomic(self.directory/'ready.json',json.dumps(record).encode())
                    return True
        except (OSError,ValueError): return False

    def runtime_status(self):
        """Read the independent Hub process, not this worker's environment."""
        result=self.run(['systemctl','show','--property=MainPID','--value','owrt-remote'],
                        capture_output=True,timeout=10,check=False)
        pid=result.stdout.decode('ascii').strip()
        if result.returncode or not re.fullmatch('[1-9][0-9]{0,9}',pid) or int(pid)<2:
            raise OSError('Hub process is not ready')
        port=int(os.environ.get('OWRT_REMOTE_PORT','8088'))
        if not 1<=port<=65535: raise ValueError('Invalid local Hub health port')
        connection=http.client.HTTPConnection('127.0.0.1',port,timeout=2)
        try:
            connection.request('GET','/health?security-migration=1',headers={'Connection':'close'})
            response=connection.getresponse(); body=response.read(4097)
            if response.status!=200 or len(body)>4096: raise ValueError('Invalid Hub health response')
            value=json.loads(body)
            if value.get('pid')!=int(pid): raise ValueError('Hub health belongs to another process')
            return value
        finally: connection.close()

    def runtime_matches(self,state):
        try: value=self.hub_status()
        except (OSError,ValueError,http.client.HTTPException): return False
        return (value.get('ok') is True and value.get('revision')==state['target_revision'] and
                value.get('security_revision')==1 and value.get('transport_security')=='tls' and
                value.get('migration_id')==state['id'] and value.get('legacy_retired') is True)

    def retire(self,state):
        """Commit only the proven TLS profile; never bless an arbitrary .bak."""
        if (not state.get('commit_decided') or state.get('phase') not in {'retiring','complete'} or
                any(node['phase'] not in {'confirmed','configured_stopped','not_installed','removed','skipped_empty'}
                    for node in state['nodes'].values())):
            raise ValueError('Fleet has not confirmed durable COMMIT')
        record=self.load(state)
        if (sha(self.config.read_bytes())!=record['files']['future.json'] or
                sha(self.environment.read_bytes())!=record['files']['future.env'] or not self.listener(record)):
            raise ValueError('Proven TLS configuration changed before retirement')
        rows={row['id']:row for row in self.inventory()}
        for ident,pair in record['identities'].items():
            row=rows.get(ident)
            if not row or (row['vless_uuid'],row['ssh_vless_uuid'])!=(pair['uuid'],pair['ssh_uuid']):
                raise ValueError('Proven router identity changed before retirement')
        if not self.runtime_matches(state):
            if record['stage']=='retired': raise ValueError('Retired Hub runtime requires review')
            self.stage(record,'retiring')  # persist before a restart which may lose its reply
            self.command(['systemctl','restart','owrt-remote'],35)
            until=time.monotonic()+30
            while not self.runtime_matches(state):
                if time.monotonic()>=until: raise OSError('Hub did not confirm the final TLS runtime')
                time.sleep(.2)
        # Seal the exact final profile before forgetting any plaintext-era
        # snapshot. A power loss can repeat this sequence without a downgrade.
        final=self.app.fleet.directory/'last-working'
        if final.is_symlink(): raise ValueError('Unsafe final profile directory')
        self.atomic(final/'xray.json',(self.directory/'future.json').read_bytes())
        self.atomic(final/'hub.env',(self.directory/'future.env').read_bytes())
        self.atomic(final/'ready.json',json.dumps({'schema':1,'campaign':state['id'],
            'revision':state['target_revision'],'transport_security':'tls',
            'files':{'xray.json':record['files']['future.json'],'hub.env':record['files']['future.env']},
            'identities':{ident:{key:pair[key] for key in ('uuid','ssh_uuid')}
                          for ident,pair in record['identities'].items()}}).encode())
        self.stage(record,'retired')
        for name in ('previous.json','previous.env'):
            item=self.directory/name
            if item.is_symlink(): raise ValueError('Unsafe obsolete migration snapshot')
            item.unlink(missing_ok=True)
        # Only our obsolete shared credential; never delete unrelated logs,
        # operator backups, the database, or the new master credential.
        old=self.app.db_path.parent/'agent.token'
        if old.is_symlink(): raise ValueError('Unsafe obsolete agent credential')
        old.unlink(missing_ok=True)
        if os.name!='nt':
            for directory in (self.directory,self.app.db_path.parent):
                fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
                try: os.fsync(fd)
                finally: os.close(fd)


class FleetDriver(ServerTransportDriver):
    """Compose signed first-agent preparation with the server transaction."""
    def __init__(self,app,hub,*,payload=None,provisioner=None,**kwargs):
        super().__init__(app,hub,**kwargs)
        self.payload=payload; self.provisioner=provisioner

    def approved_payload(self):
        if self.payload is not None: return self.payload
        # The future compatibility installer must deposit this signed release
        # before starting the worker. No mutable main URL or UI filename enters.
        verifier=self.hub.signed_release_module()
        root=Path(self.hub.__file__).resolve().parent
        info=verifier.verify((self.app.fleet.directory/'release.json').read_bytes(),
                             (self.app.fleet.directory/'release.sig').read_bytes(),root/'update-public-key.pem')
        verifier.verify_files(info,{name:(root/name).read_bytes() for name in verifier.FILES})
        if (info['files']['owrt-remote-hub.py']['sha256']!=self.app.fleet.raw()['target_revision'] or
                not re.fullmatch('[a-f0-9]{40}',info.get('source_revision',''))):
            raise ValueError('Worker release does not match the migration plan')
        payload=self.hub.fleet_module('hub_fleet_bootstrap').Payload
        local=self.app.fleet.directory/'router-payload'
        public=(root/'update-public-key.pem').read_bytes()
        if local.exists() or local.is_symlink():
            # Root-supplied offline payload is still bound by the installed
            # signed core's exact inventory and Ed25519 signature. A corrupt
            # local copy never falls back silently to a different payload.
            self.payload=payload.load(local,self.hub.HUB_ROUTER_MANIFEST_SHA256,public)
        else:
            self.payload=payload.download(info['source_revision'],self.hub.HUB_ROUTER_MANIFEST_SHA256,public)
        return self.payload

    @staticmethod
    def reachable(row):
        # Only eligibility; a banner or successful SSH exit never proves an ACK.
        port=int(row.get('ssh_entry_port') or 0)
        if not 1<=port<=65535: return False
        try:
            with socket.create_connection(('127.0.0.1',port),timeout=2) as stream:
                return stream.recv(256).startswith(b'SSH-')
        except OSError: return False

    def prepare_node(self,row,node,access):
        if self.provisioner is None:
            self.provisioner=self.hub.fleet_module('hub_fleet_bootstrap').AgentProvisioner(self.app,self.approved_payload())
        self.provisioner.prepare_node(row,node,access)

    def check_recovery(self,state):
        if state.get('commit_decided') or state['phase'] not in {'failed','recovering'}:
            raise ValueError('Recovery requires an uncommitted failed trial')
        recovery=state.get('recovery_id','')
        if state['phase']=='recovering' and not self.directory.exists():
            archive=self.app.fleet.directory/'attempts'/recovery/'server'
            if not re.fullmatch('[a-f0-9]{32}',recovery) or not archive.is_dir() or archive.is_symlink():
                raise ValueError('Recovery snapshot missing')
            marker=archive/'ready.json'
            if marker.is_symlink():raise ValueError('Unsafe archived recovery snapshot')
            record=json.loads(marker.read_bytes())
            if record.get('campaign')!=state['id'] or record.get('revision')!=state['target_revision']:
                raise ValueError('Archived recovery belongs to another campaign')
            if set(record.get('files',{}))!={'previous.json','future.json','previous.env','future.env'}:
                raise ValueError('Incomplete archived recovery snapshot')
            for name,digest in record['files'].items():
                file=archive/name
                if file.is_symlink() or sha(file.read_bytes())!=digest:raise ValueError('Archived recovery snapshot changed')
        else:record=self.load(state)
        if (record['stage']!='rolled_back' or sha(self.config.read_bytes())!=record['files']['previous.json'] or
                sha(self.environment.read_bytes())!=record['files']['previous.env']):
            raise ValueError('Exact previous server profile is not restored')
        rows={row['id']:row for row in self.inventory()}
        for ident,pair in record['identities'].items():
            row=rows.get(ident)
            if not row or (row['vless_uuid'],row['ssh_vless_uuid'])!=(pair['old_uuid'],pair['old_ssh_uuid']):
                raise ValueError('Previous router identity is not restored')
            node=state['nodes'].get(ident,{})
            if node.get('phase')=='skipped_empty' and (row.get('last_seen') or 0) not in {0,node.get('excluded_last_seen',0)}:
                raise ValueError('A skipped router reported a new heartbeat')

    def recover_node(self,row,node,access):
        payload=self.approved_payload()
        bootstrap=self.hub.fleet_module('hub_fleet_bootstrap')
        request=json.dumps({'operation':node['op'],'profile_sha256':node['profile_sha256'],
            'helper_sha256':sha(payload.files['usr/lib/owrt-remote/migration.sh'])}).encode()
        transport=bootstrap.PinnedSSH(row,node,access,Path('/run/owrt-remote-fleet'))
        with transport.session() as execute:result=execute(bootstrap.REARM,request,90)
        if result.strip()!=b'OWRT_FLEET_REARMED':raise ValueError('Device recovery was not confirmed')

    def archive_recovered(self,state):
        self.check_recovery(state)
        target=self.app.fleet.directory/'attempts'/state['recovery_id']/'server'
        if not self.directory.exists():return
        if target.exists() or target.is_symlink():raise ValueError('Recovery history already exists')
        target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        if target.parent.is_symlink():raise ValueError('Unsafe recovery history')
        self.directory.rename(target)


class FleetWorker:
    """Independent systemd worker; the HTTP process only persists decisions."""
    def __init__(self,app,hub,driver=None):
        self.app,self.hub=app,hub
        self.driver=driver or FleetDriver(app,hub)

    def run(self,campaign,stop=None):
        import threading
        if not re.fullmatch('[a-f0-9]{32}',campaign): raise ValueError('Invalid migration campaign')
        stop=stop or threading.Event()
        while not stop.is_set():
            state=self.app.fleet.raw()
            if not state or state['id']!=campaign: raise ValueError('Migration campaign changed')
            if state['target_revision']!=self.hub.HUB_LOADED_REVISION:
                raise ValueError('Worker revision does not match the planned release')
            if state['phase'] in {'complete','failed'}: return state['phase']
            try: self.app.fleet.tick(self.driver)
            except Exception:
                # Preserve the durable decision, especially after COMMIT. The
                # next process can retry; never return command/profile stderr.
                with self.app.fleet.transaction() as actual:
                    actual['error']='Фоновая проверка прервана; решение сохранено, выполняется повторная проверка.'
            stop.wait(3)
