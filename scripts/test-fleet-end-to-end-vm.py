#!/usr/bin/env python3
"""Old v125 -> signed bridge -> two actual OpenWrt VMs -> verified Xray TLS.

Only fresh local QEMU disks and loopback ports are eligible. Hub and Xray run
as real child processes on the host. systemd operations and release download
transport are explicitly adapted by this test; log rotation is a bounded
fixture. No production device, SSH configuration, Git ref or release changes.
"""
import argparse
import ast
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import hashlib
import gzip
import http.client
import http.server
import importlib.util
import io
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest import mock
import urllib.parse
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
REFERENCE='a11ebe4f8a4a2fcf247852fa3a44ed64ecdc310e'
REFERENCE_SHA='fe7ffc0f4b5903fff07e393b0ff752ff9b2b9ca1ce13557954be37c3124e0f87'
LEGACY_FILES={
    'vps/owrt-remote-hub.py':REFERENCE_SHA,
    'files/usr/sbin/owrt-remote':'0a1a5114f55dd84c3d48cd4dfd2b52ccfdf294d57e841017acb04fabc28a1231',
    'files/usr/lib/owrt-remote/wan.sh':'c4e84624536fe1003717ea7bee542453f47ee9922df7b7ff26d8e145b570a0ce',
    'files/usr/lib/owrt-remote/control.sh':'a3c59c84f6e164d1763b2f143a8067f5b03e56419626ae6ae1c7a1d5d4bd69d1',
    'files/usr/lib/owrt-remote/tachyon.sh':'a42f0cd0ae11379bee93d81761a0b70c5ba7c644122c129d89e0152045568c41',
    'files/usr/lib/owrt-remote/retire-logs.sh':'917e82135e3648be3001993d41e81d238cbfc6993e2af26b7aa29b78d4fbc42a',
    'files/etc/init.d/owrt-remote':'6889d407270a954284caecacb6cd6d6552b6bb5c738b3d4aefbd091b2d9e617e'}


def sha(data):return hashlib.sha256(data).hexdigest()
def free_port():
    with socket.socket() as stream:stream.bind(('127.0.0.1',0));return stream.getsockname()[1]
def check(value,message):
    if not value:raise AssertionError(message)

def public_fixture_error(raw):
    lines=[line.strip() for line in raw.decode('utf-8','replace').splitlines()
           if 'failed to start:' in line.lower() or 'failed to load config' in line.lower()]
    value=' '.join(lines)[:2400]
    value=re.sub(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', '<uuid>',value)
    value=re.sub(r'[A-Za-z0-9_+/=-]{24,}', '<redacted>',value)
    value=re.sub(r'https?://\S+', '<url>',value)
    return value[:800]


def module(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    value=importlib.util.module_from_spec(spec);sys.modules[name]=value;spec.loader.exec_module(value)
    return value


class HTTPSLoopback(http.client.HTTPSConnection):
    def connect(self):
        raw=socket.create_connection(('127.0.0.1',self.port),timeout=self.timeout)
        self.sock=self._context.wrap_socket(raw,server_hostname='hub.test')


class Router:
    def __init__(self,harness,index):
        self.harness=harness;self.index=index;self.ident='node-'+str(index)
        self.directory=harness.work/('router-'+str(index));self.directory.mkdir()
        self.disk=self.directory/'router.img';shutil.copyfile(harness.args.image,self.disk)
        self.port=free_port();self.vm=None;self.host_key=''
        self.qlog=(self.directory/'qemu.log').open('wb')
        self.key=self.directory/'client-key'
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding,PrivateFormat,NoEncryption,PublicFormat
        private=Ed25519PrivateKey.generate()
        self.key.write_bytes(private.private_bytes(Encoding.PEM,PrivateFormat.OpenSSH,NoEncryption()))
        self.key.chmod(0o600)
        self.public=private.public_key().public_bytes(Encoding.OpenSSH,PublicFormat.OpenSSH)
        if os.name=='nt':
            owner=subprocess.check_output(['whoami'],text=True).strip()
            subprocess.run(['icacls',str(self.key),'/inheritance:r','/grant:r',owner+':F','SYSTEM:F'],check=True,capture_output=True,timeout=10)
        self.ssh_config=self.directory/'ssh_config';self.ssh_config.write_bytes(b'')

    def command(self,command,check_result=True,timeout=90,input=None):
        args=['ssh','-T','-F',str(self.ssh_config),'-p',str(self.port),'-i',str(self.key),
              '-o','IdentitiesOnly=yes','-o','BatchMode=yes','-o','ConnectTimeout=4',
              '-o','StrictHostKeyChecking=accept-new','-o','UserKnownHostsFile='+str(self.directory/'known_hosts'),
              'root@127.0.0.1',command]
        try:result=subprocess.run(args,input=input,capture_output=True,timeout=timeout)
        except subprocess.TimeoutExpired:
            if check_result:raise
            return subprocess.CompletedProcess(args,255,b'',b'Fixture SSH not ready')
        if check_result and result.returncode:
            (self.harness.output/('router-'+str(self.index)+'-failure.log')).write_bytes(result.stderr+result.stdout)
            # Only fixed categories leave the private fixture log. No command,
            # bootstrap configuration, UUID, password or credential is emitted.
            detail=(result.stderr+result.stdout).decode('utf-8','replace').lower()
            categories=[name for name,terms in {
                'missing_file':('not found','no such file'),
                'space':('no space left','out of memory'),
                'permission':('permission denied',),
                'ssh_disconnected':('connection reset','connection closed','broken pipe'),
                'checksum':('checksum','sha256'),
                'xray_prepare':('prepare xray','prepare-xray','failed to prepare'),
                'configuration':('configuration error','failed to load config'),
                'start':('failed to start','not running')}.items() if any(term in detail for term in terms)]
            self.harness.event('router_fixture_step_failed',router=self.ident,rc=result.returncode,
                               categories=categories,configuration_error=public_fixture_error(result.stderr+result.stdout))
            raise AssertionError('Router '+self.ident+' fixed test step failed; see its private fixture log')
        return result

    def start(self):
        flags={'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {}
        self.vm=subprocess.Popen([str(self.harness.args.qemu),'-display','none','-monitor','none',
            '-serial','file:'+str(self.directory/'console.log'),'-accel','tcg','-cpu','max','-m','384','-smp','1',
            '-drive','file='+str(self.disk)+',format=raw','-device','virtio-net-pci,netdev=lan','-netdev',
            f'user,id=lan,net=192.168.1.0/24,host=192.168.1.2,dhcpstart=192.168.1.100,hostfwd=tcp:127.0.0.1:{self.port}-192.168.1.1:22'],
            stdin=subprocess.DEVNULL,stdout=self.qlog,stderr=self.qlog,**flags)
        self.harness.event('router_boot_started',router=self.ident)

    def wait_boot(self):
        until=time.monotonic()+180
        while time.monotonic()<until:
            check(self.vm.poll() is None,'Disposable QEMU stopped before boot')
            if self.command('true',False,8).returncode==0:
                self.harness.event('router_booted',router=self.ident);return
            time.sleep(2)
        raise AssertionError('Disposable OpenWrt did not boot')

    def kill(self):
        if self.vm and self.vm.poll() is None:self.vm.kill();self.vm.wait(timeout=15)
        self.harness.event('router_power_off',router=self.ident)

    def close(self):
        self.kill();self.qlog.close()

    def phase(self):
        result=self.command("jsonfilter -i /etc/owrt-remote/migration/state.json -e '@.phase'",False,15)
        return result.stdout.decode().strip()

    def bootstrap(self,row):
        payload=io.BytesIO()
        def add(archive,name,data,mode=0o600):
            info=tarfile.TarInfo(name);info.size=len(data);info.mode=mode;archive.addfile(info,io.BytesIO(data))
        with tarfile.open(fileobj=payload,mode='w') as archive:
            for path in ('usr/sbin/owrt-remote','usr/lib/owrt-remote/wan.sh','usr/lib/owrt-remote/control.sh',
                         'usr/lib/owrt-remote/tachyon.sh','usr/lib/owrt-remote/retire-logs.sh','etc/init.d/owrt-remote'):
                data=self.harness.git_file('files/'+path)
                add(archive,path,data,0o755 if path in ('usr/sbin/owrt-remote','etc/init.d/owrt-remote') else 0o644)
            # The normal startup path restores the binary from its verified
            # persistent cache; no second uncompressed transfer is needed.
            add(archive,'etc/owrt-remote/xray-cache/xray-x86_64.'+sha(self.harness.linux_xray)+'.gz',
                gzip.compress(self.harness.linux_xray,mtime=0),0o600)
            add(archive,'etc/xray/owrt-remote-client.json',json.dumps(self.harness.old.make_router_xray_config(row)).encode())
            config=["config remote 'main'"]
            values={'enabled':'1','router_id':row['id'],'router_name':row['name'],'hub_url':self.harness.public_url,
                'hub_token':self.harness.old_shared,'vps_host':row['vps_host'],'vps_host_mode':'manual','vps_port':row['vless_port'],
                'vless_uuid':row['vless_uuid'],'ssh_vless_uuid':row['ssh_vless_uuid'],'reverse_tag':row['reverse_tag'],
                'ssh_reverse_tag':row['ssh_reverse_tag'],'xray_bin':'/tmp/owrt-xray/xray',
                'xray_config':'/etc/xray/owrt-remote-client.json','wan_direct':'0','heartbeat_interval':'10',
                'custom_owner_setting':'Keep this value'}
            for name,value in values.items():config.append(' option '+name+' '+shlex.quote(str(value)))
            add(archive,'etc/config/owrtremote',('\n'.join(config)+'\n').encode())
            add(archive,'etc/dropbear/authorized_keys',self.public+b'\n',0o600)
            add(archive,'tmp/fleet-ca.pem',self.harness.ca.read_bytes())
            add(archive,'etc/owrt-remote/xray-cache/owner-sentinel',b'preserve existing owner data\n')
        result=self.command('tar -xf - -C /',input=payload.getvalue(),timeout=60)
        # A stock OpenWrt LAN has no default gateway/DNS. This is only the
        # disposable QEMU network; production bootstrap never changes either.
        self.command("ip route replace default via 192.168.1.2 dev br-lan; printf 'nameserver 192.168.1.3\\n' >/tmp/resolv.conf")
        dependencies=self.command("if ! command -v openssl >/dev/null || ! command -v curl >/dev/null || ! command -v flock >/dev/null || ! command -v timeout >/dev/null; then if command -v apk >/dev/null; then apk update && apk add openssl-util curl flock coreutils-timeout ca-bundle jsonfilter; elif command -v opkg >/dev/null; then opkg update && opkg install openssl-util curl flock coreutils-timeout ca-bundle jsonfilter; else exit 1; fi; fi",False,240)
        (self.harness.output/(self.ident+'-package-prepare.log')).write_bytes(dependencies.stdout+dependencies.stderr)
        check(dependencies.returncode==0,'Router package prerequisites failed; see '+self.ident+'-package-prepare.log')
        self.command("set -e; cat /tmp/fleet-ca.pem >>/etc/ssl/cert.pem; printf '\\n192.168.1.2 hub.test\\n' >>/etc/hosts; chmod 600 /etc/config/owrtremote; /etc/init.d/owrt-remote enable; /usr/sbin/owrt-remote prepare-xray; /etc/init.d/owrt-remote start",timeout=150)
        self.host_key=' '.join(self.command("dropbearkey -y -f /etc/dropbear/dropbear_ed25519_host_key | sed -n '/^ssh-ed25519 /p'").stdout.decode().split()[:2])
        check(self.host_key.startswith('ssh-ed25519 '),'VM host key not found')
        self.harness.event('legacy_router_started',router=self.ident)


class Harness:
    def __init__(self,args,work,output):
        self.args,self.work,self.output=args,work,output
        self.trace=(output/'events.jsonl').open('w',encoding='utf-8')
        self.appdir=work/'opt/owrt-remote';self.appdir.mkdir(parents=True)
        self.state=work/'var/lib/owrt-remote';self.state.mkdir(parents=True)
        self.config=work/'etc/xray/owrt-remote.json';self.config.parent.mkdir(parents=True)
        self.env=work/'etc/owrt-remote/hub.env';self.env.parent.mkdir(parents=True)
        self.health_port,self.tls_port,self.vless_port=free_port(),free_port(),free_port()
        self.public_url='https://hub.test:'+str(self.tls_port)
        self.hub_process=None;self.xray_process=None;self.hub_generation=0;self.xray_generation=0
        self.gate=None;self.assets=None;self.routers=[];self.worker=None
        self.worker_stop=threading.Event();self.worker_errors=[]
        self.drop_commit=threading.Event();self.commit_dropped=threading.Event()
        self.old_shared='fixture-old-shared-not-a-real-secret'
        self.router_payload=None;self.new=None;self.app=None
        self.git_env=dict(os.environ);self.git_env['GIT_CONFIG_COUNT']='0'
        self.hub_log=(output/'hub-processes.log').open('wb');self.xray_log=(output/'xray-processes.log').open('wb')
        with zipfile.ZipFile(args.linux_xray_archive) as archive:self.linux_xray=archive.read('xray')
        from cryptography.hazmat.primitives import serialization
        self.signing=serialization.load_pem_private_key(args.key.read_bytes(),password=None)
        self.public=self.signing.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
        check(self.public==(ROOT/'vps/update-public-key.pem').read_bytes().replace(b'\r\n',b'\n'),'Signing key differs from the already reviewed project public key')
        from tests.test_fleet_driver import certificates
        cert,key,ca=certificates(work);self.ca=ca
        self.cert=work/'etc/letsencrypt/live/hub.test/fullchain.pem';self.cert.parent.mkdir(parents=True)
        self.cert.write_bytes(cert.read_bytes())
        self.tls_key=self.cert.with_name('privkey.pem');self.tls_key.write_bytes(key.read_bytes())
        self.saved_environment=dict(os.environ)
        os.environ.update(OWRT_REMOTE_STATE_DIR=str(self.state),OWRT_REMOTE_PUBLIC_URL=self.public_url,
            OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT='1',OWRT_REMOTE_PORT=str(self.health_port),
            OWRT_REMOTE_XRAY_CONFIG=str(self.config),
            OWRT_REMOTE_VLESS_PORT=str(self.vless_port),
            OWRT_REMOTE_REVERSE_TLS_CERT=self.cert.as_posix(),OWRT_REMOTE_REVERSE_TLS_KEY=self.tls_key.as_posix(),
            OWRT_REMOTE_REVERSE_TLS_SERVER_NAME='hub.test')
        old_source=self.git_file('vps/owrt-remote-hub.py')
        check(sha(old_source)==REFERENCE_SHA,'The pinned published v125 reference changed')
        (self.appdir/'owrt-remote-hub.py').write_bytes(old_source)
        self.old=module('fleet_e2e_published_hub',self.appdir/'owrt-remote-hub.py')
        self.old.write_json_private(self.old.AUTH_FILE,{'username':'owner','password_hash':self.old.password_digest('fixture-only-owner-password')})
        self.old_shared=self.old.agent_token()
        self.owner_cookie=self.old.make_hub_session('owner','127.0.0.1','fleet-e2e')[0]
        (self.appdir/'mobile_api.py').write_bytes(b'# previous mobile helper\n')
        (self.appdir/'log-maintenance.py').write_bytes(b'# previous maintenance fixture\n')
        self.env.write_bytes(('OWRT_REMOTE_PUBLIC_URL='+self.public_url+'\nOWRT_REMOTE_PORT='+str(self.health_port)+'\n').encode())
        self.old_app=self.old.App(self.state/'hub.db',self.old.session_token(),self.old_shared,self.public_url)
        with self.old_app.conn() as conn:
            for i in (1,2):
                self.old.upsert_router(conn,{'id':'node-'+str(i),'name':'Preserve name '+str(i),'vps_host':'192.168.1.2',
                    'vless_port':self.vless_port,'entry_port':free_port(),'ssh_entry_port':free_port()})
            conn.execute("update routers set notes='Preserve notes',group_id='owner-group'")
            self.original_rows=[dict(row) for row in self.old.list_router_rows(conn)]
        self.config.write_bytes((json.dumps(self.old.make_server_xray_config(self.original_rows,listen_host='127.0.0.1',listen_port=self.vless_port))+'\n').encode())
        self.original_config=self.config.read_bytes()
        self.routers=[Router(self,i) for i in (1,2)]
        self.bridge_module=module('fleet_e2e_bridge',ROOT/'vps/hub_legacy_bridge.py')
        self.entry_module=module('fleet_e2e_entry',ROOT/'vps/hub_fleet_entry.py')
        self.driver_module=module('fleet_e2e_driver',ROOT/'vps/hub_fleet_driver.py')
        self.bootstrap_module=module('fleet_e2e_bootstrap',ROOT/'vps/hub_fleet_bootstrap.py')
        self.prepare_release()

    def git_file(self,path):
        fixture=ROOT/'tests/fixtures/published-v125'/path
        data=(fixture.read_bytes() if fixture.exists() else
              subprocess.check_output(['git','show',REFERENCE+':'+path],cwd=ROOT,env=self.git_env,timeout=15))
        check(path in LEGACY_FILES and sha(data)==LEGACY_FILES[path],'Published v125 fixture checksum mismatch: '+path)
        return data

    def event(self,name,**data):
        value={'time':time.time(),'event':name,**data}
        self.trace.write(json.dumps(value,ensure_ascii=False)+'\n');self.trace.flush()
        print(name,*(str(data[key]) for key in ('router','phase') if key in data),flush=True)

    def prepare_release(self):
        self.payload={name:(ROOT/'vps'/name).read_bytes().replace(b'\r\n',b'\n') for name in self.bridge_module.FILES}
        self.payload['owrt-remote-hub.py']=self.payload['owrt-remote-hub.py'].replace(b'HUB_FLEET_MIGRATION_READY = False',b'HUB_FLEET_MIGRATION_READY = True',1)
        self.helpers={name:(ROOT/'vps'/name).read_bytes().replace(b'\r\n',b'\n') for name in self.bridge_module.HELPERS}
        self.pins={name:sha(data) for name,data in self.helpers.items()}
        check(self.pins==self.bridge_module.HELPERS,'Bridge helper pins are stale')
        candidate=self.payload['owrt-remote-hub.py']
        sequence=int(self.old.hub_update_version(candidate)[1:])*10000+self.old.hub_update_release(candidate)
        self.info={'schema':1,'sequence':sequence,'source_revision':REFERENCE,
            'files':{name:{'size':len(data),'sha256':sha(data)} for name,data in self.payload.items()}}
        self.manifest=json.dumps(self.info,sort_keys=True).encode();self.signature=self.signing.sign(self.manifest)
        (self.output/'tested-release.json').write_bytes(self.manifest)
        (self.output/'tested-release.sig').write_bytes(self.signature)
        self.router_payload=self.bootstrap_module.Payload((ROOT/'router-update.manifest').read_bytes(),
            (ROOT/'router-update.manifest.sig').read_bytes(),
            {name:(ROOT/'files'/name).read_bytes() if name.endswith('.sig') else (ROOT/'files'/name).read_bytes().replace(b'\r\n',b'\n') for name in self.bootstrap_module.FILES},
            self.public,sha((ROOT/'router-update.manifest').read_bytes()))
        self.signing=None  # Never deliver a signing key to a child or guest.

    def fetch(self,url,limit):
        name=url.rsplit('/',1)[-1]
        if url==self.bridge_module.SOURCE+'hub-release.json':data=self.manifest
        elif url==self.bridge_module.SOURCE+'hub-release.sig':data=self.signature
        elif url==self.bridge_module.SOURCE+name and name in self.payload:data=self.payload[name]
        elif url==self.bridge_module.RAW+REFERENCE+'/vps/'+name and name in self.helpers:data=self.helpers[name]
        else:raise ValueError('Fixture release URL is outside its exact inventory')
        check(len(data)<=limit,'Fixture asset exceeds its real production bound')
        return data

    def start_hub(self):
        self.stop_process('hub_process')
        env=dict(os.environ)
        for line in self.env.read_text().splitlines():
            parts=shlex.split(line)
            if len(parts)==1 and '=' in parts[0]:
                name,value=parts[0].split('=',1);env[name]=value
        # root=/tmp fixture paths are the real host absolute paths for these
        # process tests. They never select /opt or /var/lib of the host.
        env['OWRT_REMOTE_STATE_DIR']=str(self.state)
        env['OWRT_REMOTE_PUBLIC_URL']=self.public_url;env['OWRT_REMOTE_PORT']=str(self.health_port)
        env['SSL_CERT_FILE']=str(self.ca)
        # Published code can reload its reverse config after first heartbeat.
        # Keep that path inside the disposable root, with the fixture port.
        env['OWRT_REMOTE_XRAY_CONFIG']=str(self.config)
        self.hub_process=subprocess.Popen([sys.executable,str(self.appdir/'owrt-remote-hub.py'),'serve','--host','127.0.0.1',
            '--port',str(self.health_port),'--public-url',self.public_url],env=env,stdout=self.hub_log,stderr=self.hub_log)
        self.hub_generation+=1
        until=time.monotonic()+35
        while time.monotonic()<until:
            check(self.hub_process.poll() is None,'Actual Hub process exited; inspect hub-processes.log')
            try:
                health=self.health()
                if health.get('ok') and health.get('revision')==sha((self.appdir/'owrt-remote-hub.py').read_bytes()):
                    self.event('hub_process_started',pid=self.hub_process.pid);return
            except (OSError,ValueError):pass
            time.sleep(.2)
        raise AssertionError('Actual Hub process did not report its expected revision')

    def start_xray(self):
        self.stop_process('xray_process')
        subprocess.run([str(self.args.host_xray),'run','-test','-config',str(self.config)],check=True,capture_output=True,timeout=20)
        flags={'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {}
        self.xray_process=subprocess.Popen([str(self.args.host_xray),'run','-config',str(self.config)],stdout=self.xray_log,stderr=self.xray_log,**flags)
        self.xray_generation+=1
        self.event('xray_process_started',pid=self.xray_process.pid)

    def stop_process(self,attribute):
        process=getattr(self,attribute)
        if process and process.poll() is None:
            process.terminate()
            try:process.wait(timeout=8)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=8)
        setattr(self,attribute,None)

    def health(self):
        conn=http.client.HTTPConnection('127.0.0.1',self.health_port,timeout=3)
        try:
            conn.request('GET','/health?panel-update=1&security-migration=1');response=conn.getresponse()
            return json.loads(response.read(8192))
        finally:conn.close()

    def start_gate(self):
        outer=self
        class Gateway(http.server.BaseHTTPRequestHandler):
            def request(self):
                size=int(self.headers.get('Content-Length','0'));check(0<=size<=65536,'Fixture gateway body exceeded its bound')
                body=self.rfile.read(size) if size else None
                if self.path=='/api/agent/migration' and body and outer.drop_commit.is_set() and outer.app:
                    packet=json.loads(body)
                    if packet.get('router_id')=='node-2' and outer.app.fleet.raw().get('commit_decided'):
                        outer.commit_dropped.set();self.close_connection=True;self.connection.shutdown(socket.SHUT_RDWR);return
                conn=http.client.HTTPConnection('127.0.0.1',outer.health_port,timeout=12)
                try:
                    headers={key:value for key,value in self.headers.items() if key.lower() not in {'connection','transfer-encoding'}}
                    headers.update({'X-Forwarded-Proto':'https','Connection':'close'})
                    conn.request(self.command,self.path,body,headers)
                    response=conn.getresponse();data=response.read(4194305)
                    self.send_response(response.status)
                    for name,value in response.getheaders():
                        if name.lower() not in {'connection','transfer-encoding','content-length'}:self.send_header(name,value)
                    self.send_header('Content-Length',str(len(data)));self.send_header('Connection','close');self.end_headers();self.wfile.write(data)
                except (OSError,http.client.HTTPException):
                    self.close_connection=True
                finally:conn.close()
            do_GET=request;do_POST=request
            def log_message(self,*args):pass
        self.gate=http.server.ThreadingHTTPServer(('127.0.0.1',self.tls_port),Gateway)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(self.cert,self.tls_key)
        self.gate.socket=context.wrap_socket(self.gate.socket,server_side=True)
        threading.Thread(target=self.gate.serve_forever,daemon=True).start()

    def request(self,path,data=None,token=None):
        conn=HTTPSLoopback('hub.test',self.tls_port,timeout=15,context=ssl.create_default_context(cafile=self.ca))
        try:
            headers={'Cookie':'owrt_remote_session='+self.owner_cookie,'Origin':self.public_url,'Content-Type':'application/json','Connection':'close'}
            if token is not None:headers['X-Migration-CSRF']=token
            conn.request('GET' if data is None else 'POST',path,None if data is None else json.dumps(data).encode(),headers)
            response=conn.getresponse();body=json.loads(response.read(4194304))
            check(response.status==200 and body.get('ok'),'Fixture owner API failed with status '+str(response.status)+': '+str(body.get('error',''))[:240])
            return body
        finally:conn.close()

    def fixture_run(self,args,**kwargs):
        if args[0] in {'openssl',str(self.args.host_xray)}:return subprocess.run(args,**kwargs)
        if args[0]==sys.executable and len(args)>2 and Path(args[1]).name=='log-maintenance.py':
            if args[2]=='install':
                backup=Path(args[-1]);backup.mkdir(parents=True,exist_ok=True);(backup/'manifest.json').write_text('{"fixture":true}')
                (self.appdir/'log-maintenance.py').write_bytes(Path(args[1]).read_bytes())
            return subprocess.CompletedProcess(args,0,b'OK\n',b'')
        check(args[0]=='systemctl','Fixture runner received an unexpected executable')
        if args[1:4]==['show','--property=Environment','--value']:
            text='OWRT_REMOTE_PUBLIC_URL='+self.public_url+' OWRT_REMOTE_PORT='+str(self.health_port)
            return subprocess.CompletedProcess(args,0,text.encode(),b'')
        if args[1:4]==['show','--property=MainPID','--value']:
            pid=self.hub_process.pid if args[-1]=='owrt-remote' else self.xray_process.pid
            return subprocess.CompletedProcess(args,0,str(pid).encode(),b'')
        if args[1:4]==['show','--property=LoadState','--value']:return subprocess.CompletedProcess(args,0,b'loaded\n',b'')
        if args[1:4]==['show','--property=ActiveState','--value']:return subprocess.CompletedProcess(args,0,b'active\n',b'')
        if args[1:3]==['restart','owrt-remote']:self.start_hub()
        elif args[1:3]==['restart','owrt-remote-xray']:self.start_xray()
        else:check(args[1] in {'daemon-reload','enable','disable','stop','is-active','is-enabled','start'},'Unexpected fixed service operation')
        return subprocess.CompletedProcess(args,0,b'',b'')

    def migrate_hub(self):
        directory=self.state/'panel-update';directory.mkdir(exist_ok=True)
        job={'id':'b'*32,'status':'starting','revision':sha(self.payload['owrt-remote-hub.py']),
             'previous_revision':sha((self.appdir/'owrt-remote-hub.py').read_bytes()),'started_at':time.time(),
             'health_url':'http://127.0.0.1:'+str(self.health_port)+'/health','version':'v125'}
        self.old.hub_update_state(directory,job);(directory/'candidate.py').write_bytes(self.payload['owrt-remote-hub.py'])
        self.backup=directory/('log-maintenance-'+job['id'])/'backup'
        result_file=self.work/'maintenance-result.json';result_file.write_text(json.dumps({'ok':True,'day':self.old.dt.date.today().isoformat()}))
        def command(args,deadline):
            check(time.monotonic()<deadline,'Published updater exceeded its deadline')
            if args[0]==sys.executable:
                script=Path(args[1]);check(script.read_bytes()==(ROOT/'vps/hub_legacy_bridge.py').read_bytes().replace(b'\r\n',b'\n'),'Unexpected compatibility adapter')
                adapter=module('fleet_e2e_extracted_adapter',script)
                instance=adapter.Bridge(root=self.work,fetch=self.fetch,run=self.fixture_run,public_key=self.public,helpers=self.pins,ca_file=str(self.ca))
                if args[2]=='install':instance.install(self.backup)
                elif args[2]=='run':instance.run_maintenance()
                elif args[2]=='rollback':instance.rollback(self.backup)
                else:raise AssertionError('Unexpected adapter action')
            else:check(args in (['systemctl','is-active','logrotate.timer'],['systemctl','is-enabled','logrotate.timer']),'Unexpected timer query')
        with (mock.patch.object(self.old,'hub_log_maintenance_command',side_effect=command),
              mock.patch.object(self.old,'HUB_LOG_MAINTENANCE_RESULT',result_file),
              mock.patch.object(self.old,'subprocess',SimpleNamespace(run=self.fixture_run)),
              mock.patch.object(self.old,'shutil',SimpleNamespace(which=lambda _:True)),
              mock.patch.object(self.old,'hub_update_lock',return_value=nullcontext())):
            code=self.old.run_hub_update_worker(job['id'],directory,self.appdir/'owrt-remote-hub.py')
        final=self.old.hub_update_state(directory)
        check(code==0 and final['status']=='succeeded','Published updater did not finish the signed bridge')
        check(self.config.read_bytes()==self.original_config,'Old updater rewrote the live reverse configuration')
        self.event('published_updater_completed')
        self.new=module('fleet_e2e_installed_hub',self.appdir/'owrt-remote-hub.py')
        self.app=self.new.App(self.state/'hub.db',self.new.session_token(),self.new.agent_token(),self.public_url)
        entry=self.entry_module.Entry(self.appdir,self.state,self.fixture_run,health=lambda record:
            self.health().get('revision')==record['target_revision'] and self.health().get('pid')==self.hub_process.pid)
        check(entry.await_ready(timeout=10),'Signed compatibility entry did not allow the completed installation')
        self.event('compatibility_barrier_passed')

    def streams(self,row):
        conn=http.client.HTTPConnection('127.0.0.1',row['entry_port'],timeout=2)
        try:
            conn.request('GET','/');response=conn.getresponse()
            if not 200<=response.status<500:return False
            with socket.create_connection(('127.0.0.1',row['ssh_entry_port']),timeout=2) as stream:
                return stream.recv(256).startswith(b'SSH-2.0-')
        except (OSError,http.client.HTTPException):return False
        finally:conn.close()

    def wait(self,predicate,message,timeout=90,allow_failed=False):
        until=time.monotonic()+timeout
        while time.monotonic()<until:
            check(not self.worker_errors,'Root worker exited with an unexpected exception')
            if predicate():return
            if self.app:
                state=self.app.fleet.snapshot()
                progress=(state['phase'],tuple((n['id'],n['phase']) for n in state['nodes']))
                if progress!=getattr(self,'last_progress',None):
                    self.last_progress=progress
                    self.event('fleet_progress',phase=state['phase'],nodes=dict(progress[1]))
                if state['phase']=='failed' and not allow_failed:break
            time.sleep(.3)
        if self.app:
            (self.output/'last-progress.json').write_text(json.dumps(self.app.fleet.snapshot(),ensure_ascii=False,indent=2),encoding='utf-8')
            for router in self.routers:
                if router.vm and router.vm.poll() is None:
                    diagnostic=router.command("ls -la /etc/owrt-remote/bootstrap /etc/owrt-remote/migration 2>/dev/null; df -Pk /etc; cat /tmp/owrt-remote-bootstrap/version /tmp/owrt-remote-migration/preview.error /tmp/owrt-remote-migration/validation /tmp/owrt-remote-migration/restart.error 2>/dev/null; owrt-remote migration-protocol",False,30)
                    (self.output/(router.ident+'-diagnostic.log')).write_bytes(diagnostic.stdout+diagnostic.stderr)
        raise AssertionError(message)

    def run(self):
        if self.args.scenario=='rearm-lock':return self.test_rearm_lock()
        self.start_hub();self.start_gate();self.start_xray()
        for router in self.routers:router.start()
        for router in self.routers:router.wait_boot()
        with ThreadPoolExecutor(max_workers=2) as pool:
            prepared=[pool.submit(router.bootstrap,row) for router,row in zip(self.routers,self.original_rows)]
            for result in prepared:result.result()
        self.wait(lambda:all(self.streams(row) for row in self.original_rows),'Old reverse HTTP/SSH did not work',90)
        self.wait(lambda:all(row['last_seen'] for row in self.inventory(self.old_app,self.old)),'Old shared heartbeats were not received',45)
        # First legacy heartbeat legitimately renders its canonical config.
        # Freeze the actual working bytes after that pre-update operation.
        self.original_config=self.config.read_bytes()
        self.start_xray()
        self.wait(lambda:all(self.streams(row) for row in self.original_rows),'Legacy canonical config did not restore its streams',45)
        self.event('legacy_fleet_online')
        if self.args.scenario=='selection':
            with self.old_app.conn() as conn:
                for i in range(3,7):
                    self.old.upsert_router(conn,{'id':'node-'+str(i),'name':'Empty card '+str(i),
                        'vps_host':'192.168.1.2','vless_port':self.vless_port,
                        'entry_port':free_port(),'ssh_entry_port':free_port()})
                    conn.execute('update routers set last_seen=1 where id=?',('node-'+str(i),))
                self.original_rows=[dict(row) for row in self.old.list_router_rows(conn)]
            self.config.write_bytes((json.dumps(self.old.make_server_xray_config(self.original_rows,
                listen_host='127.0.0.1',listen_port=self.vless_port))+'\n').encode())
            self.original_config=self.config.read_bytes();self.start_xray()
        self.routers[1].kill()
        self.migrate_hub()
        state=self.request('/api/security-migration')
        for router in self.routers:
            self.request('/api/security-migration/access',{'router_id':router.ident,'password':'','host_key':router.host_key},state['csrf'])
        keys={router.ident:router.key for router in self.routers}
        def transport(row,node,access,directory):
            def run(args,**kwargs):
                result=subprocess.run(args,**kwargs)
                if result.returncode:
                    # Only this disposable fixture's private diagnostic log.
                    # Production transport still hides profile/password output.
                    (self.output/(row['id']+'-ssh-operation.log')).write_bytes(result.stderr+result.stdout)
                return result
            return self.bootstrap_module.PinnedSSH(row,node,access,directory,identity_file=keys[row['id']],run=run)
        provisioner=self.bootstrap_module.AgentProvisioner(self.app,self.router_payload,transport=transport,runtime=self.work/'run/owrt-remote-fleet')
        driver=self.driver_module.FleetDriver(self.app,self.new,payload=self.router_payload,provisioner=provisioner,
            config=self.config,environment=self.env,binary=str(self.args.host_xray),run=self.fixture_run,ca_file=str(self.ca),
            process_probe=lambda:{'pid':self.xray_process.pid,'start':str(self.xray_generation)})
        self.driver=driver
        # Preserve only fixture diagnostics; production intentionally avoids
        # reflecting command/profile output into the public progress API.
        preflight=driver.preflight
        def checked_preflight(state):
            try:return preflight(state)
            except Exception as error:
                (self.output/'preflight-error.log').write_text(type(error).__name__+': '+str(error),encoding='utf-8')
                raise
        driver.preflight=checked_preflight
        if self.args.scenario in {'rollback','recovery'}:
            activate=driver.activate_trial
            interrupted=[False]
            def interrupt_listener(state):
                activate(state)
                if self.args.scenario=='recovery' and interrupted[0]:return
                interrupted[0]=True
                # Cut the actual TLS endpoint after it passed preflight. The
                # process probe is adapted in this Windows harness; retain its
                # recorded PID so subsequent checks must attempt real TLS I/O.
                self.xray_process.terminate();self.xray_process.wait(timeout=10)
                self.event('tls_listener_interrupted')
            driver.activate_trial=interrupt_listener
        def drive():
            try:self.driver_module.FleetWorker(self.app,self.new,driver).run(self.app.fleet.raw()['id'],self.worker_stop)
            except Exception as error:self.worker_errors.append(type(error).__name__)
        self.worker=threading.Thread(target=drive,daemon=True);self.worker.start()
        self.wait(lambda:self.app.fleet.raw()['nodes']['node-1']['phase']=='prepared' and
            self.app.fleet.raw()['nodes']['node-2']['phase']=='offline','Offline router did not hold the preparation barrier',180)
        check(self.config.read_bytes()==self.original_config,'TLS was enabled before the offline node prepared')
        self.event('offline_node_preserved_old_transport')
        self.start_hub()  # actual process replacement, campaign remains on disk
        self.event('hub_restarted_during_preparation')
        if self.args.scenario in {'complete','selection'}:self.drop_commit.set()
        self.routers[1].start();self.routers[1].wait_boot()
        if self.args.scenario=='selection':
            self.wait(lambda:all(self.app.fleet.raw()['nodes'][key]['phase']=='prepared' for key in ('node-1','node-2')),
                'Both selected agents did not prepare',180)
            before=self.app.fleet.raw()['nodes']
            csrf=self.request('/api/security-migration')['csrf']
            result=self.request('/api/security-migration/selection',
                {'router_ids':['node-1','node-2'],'empty_confirmed':True},csrf)
            check(result['total']==2 and result['skipped']==4,'Selection did not exclude four empty cards')
            after=self.app.fleet.raw()['nodes']
            check(all(before[key]['op']==after[key]['op'] and before[key]['profile_sha256']==after[key]['profile_sha256']
                for key in ('node-1','node-2')),'Selection changed a prepared operation')
            self.event('two_prepared_four_empty_selected')
        if self.args.scenario in {'rollback','recovery'}:
            self.wait(lambda:self.app.fleet.snapshot()['phase']=='failed','TLS failure did not roll back the fleet',240)
            check(not self.app.fleet.raw()['commit_decided'],'TLS failure reached COMMIT')
            self.wait(lambda:all(router.phase()=='rolled_back' for router in self.routers),'Devices did not restore the previous profile',60,allow_failed=True)
            check(self.config.read_bytes()==self.original_config,'Server did not restore the exact previous config')
            self.wait(lambda:all(self.streams(row) for row in self.inventory(self.app,self.new)),'Reverse streams did not recover after TLS failure',60,allow_failed=True)
            rows=self.inventory(self.app,self.new);before={row['id']:row for row in self.original_rows}
            for row in rows:
                check(all(row[name]==before[row['id']][name] for name in ('name','notes','group_id','vless_uuid','ssh_vless_uuid')),'Rollback changed owner data or previous identities')
            self.event('failed_tls_restored_working_connections')
            if self.args.scenario=='recovery':
                # Fixed REARM is executed on real OpenWrt; only the fixture's
                # already pinned SSH identity file differs from production.
                lock_injected=[False]
                def recover_node(row,node,access):
                    packet=json.dumps({'operation':node['op'],'profile_sha256':node['profile_sha256'],
                        'helper_sha256':sha(self.router_payload.files['usr/lib/owrt-remote/migration.sh'])}).encode()
                    contention=node['id']=='node-2' and not lock_injected[0]
                    if contention:
                        router=self.routers[1]
                        router.command('rm -f /tmp/fleet-recovery-lock-ready')
                        holding=threading.Thread(target=lambda:router.command(
                            'exec 9>/tmp/owrt-remote-migration/lock; flock 9; touch /tmp/fleet-recovery-lock-ready; sleep 9'),daemon=True)
                        holding.start()
                        self.wait(lambda:router.command('test -f /tmp/fleet-recovery-lock-ready',check_result=False).returncode==0,
                            'Fixture lock holder did not start',20)
                        lock_injected[0]=True
                    began=time.monotonic()
                    with transport(row,node,access,provisioner.runtime).session() as execute:
                        check(execute(self.bootstrap_module.REARM,packet,90).strip()==b'OWRT_FLEET_REARMED','Real device REARM failed')
                    if contention:
                        holding.join(15)
                        elapsed=time.monotonic()-began
                        check(elapsed>=6,'Recovery did not exercise prolonged lock contention')
                        self.event('recovery_waited_for_router_lock',elapsed_seconds=round(elapsed,1))
                driver.recover_node=recover_node
                self.worker.join(10)
                check(not self.worker.is_alive(),'Failed worker did not stop')
                self.app.fleet.request_recovery(driver)
                self.worker=threading.Thread(target=drive,daemon=True);self.worker.start()
                self.wait(lambda:self.app.fleet.snapshot()['phase']=='preparing','Recovery did not return to preparation',120)
                check(self.app.fleet.raw()['selection_required'],'Recovery did not pause for selection')
                check(self.config.read_bytes()==self.original_config,'Recovery changed the running Xray profile')
                self.event('failed_trial_recovered_and_paused')
                self.drop_commit.set()
                self.app.fleet.set_selection(['node-1','node-2'],True,driver)
            else:
                self.rollback_result();return
        self.wait(lambda:self.commit_dropped.is_set(),'Fleet did not reach durable COMMIT',240)
        check(self.app.fleet.raw()['commit_decided'],'Lost response occurred before durable COMMIT')
        self.event('durable_commit_reply_dropped')
        self.routers[1].kill();self.start_hub()
        self.routers[1].start();self.routers[1].wait_boot()
        self.drop_commit.clear()
        self.wait(lambda:self.app.fleet.snapshot()['phase']=='complete','Fleet did not confirm and retire the TLS profile',180)
        self.wait(lambda:all(router.phase()=='retired' for router in self.routers),'Device temporary journals did not retire',45)
        self.wait(lambda:all(self.streams(row) for row in self.inventory(self.app,self.new)
            if self.args.scenario!='selection' or row['id'] in {'node-1','node-2'}),'Final TLS reverse streams failed',30)
        if self.args.scenario=='selection':
            check(len(self.inventory(self.app,self.new))==6,'Empty cards were deleted')
            check(self.app.fleet.snapshot()['total']==2,'Empty cards affected completion count')
        for router in self.routers:
            router.command("test ! -e /etc/owrt-remote/migration/profile.json; test ! -e /etc/owrt-remote/migration/xray.gz; test ! -e /etc/rc.d/S98owrt-remote-migration; test ! -e /etc/owrt-remote/bootstrap/future.json; test \"$(uci -q get owrtremote.main.custom_owner_setting)\" = 'Keep this value'; test -s /etc/owrt-remote/xray-cache/owner-sentinel")
        rows=self.inventory(self.app,self.new);before={row['id']:row for row in self.original_rows}
        for row in rows:
            check(all(row[name]==before[row['id']][name] for name in ('name','notes','group_id')),'Owner data changed')
            check(row['vless_uuid']!=before[row['id']]['vless_uuid'],'Router UUID did not rotate')
        check(not (self.app.fleet.directory/'access.fernet').exists(),'Temporary access vault remains')
        check(not (self.state/'agent.token').exists(),'Old shared key remains active')
        check(self.health().get('transport_security')=='tls','Running Hub still permits the plaintext transport')
        self.event('fleet_tls_complete',confirmed=self.app.fleet.snapshot()['confirmed'])
        (self.output/'result.json').write_text(json.dumps({'schema':1,'ok':True,'routers':2,
            'actual_openwrt':True,'actual_xray':True,'actual_hub_process_restarts':self.hub_generation,
            'empty_cards_skipped':4 if self.args.scenario=='selection' else 0,
            'recovered_failed_trial':self.args.scenario=='recovery',
            'source_sha256':{name:sha(data) for name,data in self.payload.items()},
            'old_v125_reference':REFERENCE,'limitations':['systemd operations adapted to child processes','release HTTP transport fixture','log rotation fixture'],
            'scenarios':['published_v125_bootstrap','individual_keys_without_shared_token_disclosure','tls_trial_with_legacy_channel_preserved',
                'offline_router_reconnect','agent_restart_and_power_loss_recovery','hub_restart_resumes_migration','fleet_completion_requires_device_acknowledgements']},indent=2)+'\n')
        print('FLEET_END_TO_END_TWO_OPENWRT_REAL_XRAY_OK',flush=True)

    def test_rearm_lock(self):
        """Actual OpenWrt ash/flock, inventories and fixed recovery operation.

        The binary is inert fixture bytes: this isolates recovery journal/lock
        behavior. Real Xray/TLS behavior has the separate recovery scenario.
        """
        import gzip
        import io
        import tarfile
        router=self.routers[0];router.start();router.wait_boot()
        op='a'*32
        profile=b'{"fixture":"not a network profile"}\n'
        config=b"config owrtremote 'main'\n option router_id 'node-1'\n option xray_bin '/tmp/owrt-xray/xray'\n option xray_config '/etc/xray/owrt-remote-client.json'\n"
        xray=b'{"fixture":"previous"}\n';binary=b'fixture-binary-for-checksum-only\n'*8192
        base='etc/owrt-remote/migration/'
        values={'usr/lib/owrt-remote/migration.sh':self.router_payload.files['usr/lib/owrt-remote/migration.sh'],
            'etc/config/owrtremote':config,'etc/xray/owrt-remote-client.json':xray,'tmp/owrt-xray/xray':binary,
            base+'profile.json':profile,base+'previous-uci':config,base+'previous-xray.json':xray,
            base+'future-uci':config+b'# prepared fixture\n',base+'future-xray.json':b'{"fixture":"future"}\n',
            base+'xray.gz':gzip.compress(binary),base+'binary.path':b'/tmp/owrt-xray/xray\n',
            base+'binary.sha256':(sha(binary)+'\n').encode()}
        def inventory(names):return ''.join(sha(values[base+name])+'  '+name+'\n' for name in names).encode()
        values[base+'previous.sha256']=inventory(('previous-uci','previous-xray.json','xray.gz','binary.path','binary.sha256'))
        values[base+'future.sha256']=inventory(('future-uci','future-xray.json'))
        state={'schema':1,'id':op,'router_id':'node-1','profile_sha256':sha(profile),'phase':'rolled_back',
               'intentional_stop':False,'boot':'b'*32,'deadline':0}
        values[base+'state.json']=(json.dumps(state)+'\n').encode()
        stream=io.BytesIO()
        with tarfile.open(fileobj=stream,mode='w') as archive:
            for name,data in values.items():
                info=tarfile.TarInfo(name);info.size=len(data);info.mode=0o600;archive.addfile(info,io.BytesIO(data))
        router.command('mkdir -p /tmp/owrt-remote-migration; tar -xf - -C /; chmod 755 /tmp/owrt-xray/xray; rm -f /etc/owrt-remote/control/stopped',input=stream.getvalue())
        expected=json.dumps({'operation':op,'profile_sha256':sha(profile),
            'helper_sha256':sha(values['usr/lib/owrt-remote/migration.sh'])}).encode()
        for old in (True,False):
            router.command('rm -f /tmp/fleet-recovery-lock-ready')
            outcomes=[]
            holder=threading.Thread(target=lambda:outcomes.append(router.command(
                'exec 9>/tmp/owrt-remote-migration/lock; flock 9; touch /tmp/fleet-recovery-lock-ready; sleep 9')),daemon=True)
            holder.start()
            self.wait(lambda:router.command('test -f /tmp/fleet-recovery-lock-ready',check_result=False).returncode==0,
                      'Recovery fixture lock did not start',20)
            block=self.bootstrap_module.REARM.index('lock_until=')
            end=self.bootstrap_module.REARM.index('\nstage=operation',block)
            script=self.bootstrap_module.REARM[:block]+'flock -w 5 9'+self.bootstrap_module.REARM[end:] if old else self.bootstrap_module.REARM
            began=time.monotonic();result=router.command(script,check_result=False,timeout=90,input=expected)
            elapsed=time.monotonic()-began;holder.join(15)
            check(outcomes and outcomes[0].returncode==0,'Lock holder failed')
            if old:
                check(result.returncode!=0 and b'OWRT_FLEET_REARM_FAILED=lock_timeout' in result.stderr,'Legacy flock failure did not reproduce')
                check(router.phase()=='rolled_back','Failed recovery modified device state')
            else:
                if result.returncode or result.stdout.strip()!=b'OWRT_FLEET_REARMED':
                    (self.output/'rearm-failure.log').write_bytes(result.stderr)
                    raise AssertionError('Updated REARM did not wait and complete')
                check(elapsed>=6 and router.phase()=='prepared','Prolonged lock recovery was not exercised')
                check(router.command('cat /etc/config/owrtremote').stdout==config,'REARM changed the working UCI')
            self.event('rearm_lock_check',legacy_timeout=old,elapsed_seconds=round(elapsed,1))
        (self.output/'result.json').write_text(json.dumps({'ok':True,'actual_openwrt':True,'actual_flock':True,
            'old_flock_w_failure_reproduced':True,'portable_thirty_second_wait_passed':True,
            'working_uci_preserved':True,'limitations':['inert binary fixture','no live Xray/TLS in this focused test']},indent=2)+'\n')
        print('OPENWRT_REARM_LOCK_CONTENTION_OK',flush=True)

    def rollback_result(self):
            (self.output/'result.json').write_text(json.dumps({'schema':1,'ok':True,'routers':2,'actual_openwrt':True,
                'actual_xray':True,'old_v125_reference':REFERENCE,
                'source_sha256':{name:sha(data) for name,data in self.payload.items()},
                'limitations':['systemd operations adapted to child processes','release HTTP transport fixture','log rotation fixture'],
                'scenarios':['failed_tls_probe_restores_working_connection']},indent=2)+'\n')
            print('FLEET_END_TO_END_FAILED_TLS_ROLLBACK_OK',flush=True)

    @staticmethod
    def inventory(app,hub):
        with app.conn() as conn:return [dict(row) for row in hub.list_router_rows(conn)]

    def close(self):
        self.worker_stop.set()
        if self.worker:self.worker.join(timeout=20)
        for router in self.routers:
            try:router.close()
            except OSError:pass
        self.stop_process('hub_process');self.stop_process('xray_process')
        if self.gate:self.gate.shutdown();self.gate.server_close()
        self.hub_log.close();self.xray_log.close();self.trace.close()
        os.environ.clear();os.environ.update(self.saved_environment)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('qemu','image','host-xray','linux-xray-archive','key'):parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--linux-xray-sha256',required=True)
    parser.add_argument('--scenario',choices=('complete','rollback','selection','recovery','rearm-lock'),default='complete')
    args=parser.parse_args()
    for name in ('image','host_xray','linux_xray_archive'):
        path=getattr(args,name).resolve()
        check(path.is_relative_to((ROOT/'.test-output').resolve()),'Only local .test-output device fixtures are eligible')
        setattr(args,name,path)
    args.qemu=args.qemu.resolve()
    check(sha(args.linux_xray_archive.read_bytes())==args.linux_xray_sha256,'Linux Xray fixture checksum mismatch')
    output=ROOT/('.test-output/fleet-end-to-end-vm'+('-'+args.scenario if args.scenario!='complete' else ''));output.mkdir(parents=True,exist_ok=True)
    (output/'result.json').unlink(missing_ok=True)
    subprocess.run([sys.executable,str(ROOT/'scripts/embed-security-bridge.py'),'--check'],check=True,timeout=20)
    with tempfile.TemporaryDirectory(prefix='owrt-fleet-e2e-') as temp:
        harness=None
        try:
            harness=Harness(args,Path(temp).resolve(),output);harness.run()
        finally:
            if harness:harness.close()


if __name__=='__main__':main()
