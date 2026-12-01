#!/usr/bin/env python3
"""Device journal/watchdog integration in a disposable OpenWrt VM.

Exercises real UCI, ash, jsonfilter, flock, procd and verified HTTPS. --real-api
also uses the actual Hub endpoint, SQLite and durable coordinator. The Xray
binary and Remote restart remain fixtures: this is NOT a live reverse-tunnel
test or evidence that the first fleet bootstrap is complete.
"""
import argparse
import base64
import hashlib
import http.server
import importlib.util
import io
import json
import os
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
import uuid

ROOT=Path(__file__).resolve().parents[1]
CASES=('success','validation','snapshot','future-rot','reply','stopped','commit','watchdog','injection','bootstrap-power','bootstrap-retire','replan')


def free_port():
    with socket.socket() as stream:
        stream.bind(('127.0.0.1',0))
        return stream.getsockname()[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu',required=True)
    parser.add_argument('--image',required=True)
    parser.add_argument('--openssl',default='openssl')
    parser.add_argument('--real-api',action='store_true',help='Also connect the VM watchdog to the real Hub API/SQLite/coordinator; Xray driver remains simulated')
    parser.add_argument('--install-test',action='store_true',help='Also install the signed first-agent payload in the disposable VM real root')
    parser.add_argument('--probe-xray',type=Path,help='Optional real Linux Xray binary for the read-only WAN probe')
    args=parser.parse_args()
    output=ROOT/('.test-output/fleet-api-vm' if args.real_api else '.test-output/router-migration-vm')
    output.mkdir(parents=True,exist_ok=True)
    (output/'result.txt').unlink(missing_ok=True)
    (output/'real-api.txt').unlink(missing_ok=True)
    (output/'bootstrap.txt').unlink(missing_ok=True)
    (output/'installer.txt').unlink(missing_ok=True)
    state_lock=threading.Lock()
    profiles,controls,received={},{},[]
    archive=None; install_archive=None;wan_patch_archive=None
    with tempfile.TemporaryDirectory(prefix='owrt-migration-vm-') as directory:
        work=Path(directory)
        cert,key=work/'cert.pem',work/'key.pem'
        subprocess.run([args.openssl,'req','-x509','-newkey','rsa:2048','-nodes','-days','1',
                        '-keyout',str(key),'-out',str(cert),'-subj','/CN=hub.test',
                        '-addext','subjectAltName=DNS:hub.test,DNS:real-hub.test'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path=='/fixture.tar': data=archive.read_bytes()
                elif self.path=='/cert.pem': data=cert.read_bytes()
                elif self.path=='/bootstrap.tar' and install_archive: data=install_archive
                elif self.path=='/probe-xray' and args.probe_xray: data=args.probe_xray.read_bytes()
                elif self.path=='/wan-patch.tar' and wan_patch_archive:data=wan_patch_archive
                else: self.send_error(404); return
                self.send_response(200); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)

            def do_POST(self):
                if self.path!='/api/agent/migration': self.send_error(404); return
                body=json.loads(self.rfile.read(min(int(self.headers.get('Content-Length',0)),16384)))
                ident=body.get('router_id')
                with state_lock:
                    profile=profiles.get(ident)
                    if not profile or self.headers.get('Authorization')!='Bearer '+profile['hub_token']:
                        self.send_error(401); return
                    received.append(dict(body))
                    mode=dict(controls[ident])
                if mode.get('http_error'): self.send_error(503); return
                if mode.get('redirect'):
                    self.send_response(302); self.send_header('Location','https://other.test/api/agent/migration'); self.send_header('Content-Length','0'); self.end_headers(); return
                action=mode.get('action','wait')
                if action=='auto': action={'prepared':'arm','armed':'go'}.get(body['phase'],'wait')
                result={'id':'0'*32 if mode.get('bad_id') else profile['operation'],
                        'profile_sha256':mode.get('digest',profile['digest']),
                        'action':action,'rollback_after':150}
                data=json.dumps(result).encode()
                self.send_response(200); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)

            def log_message(self,*args): pass

        plain=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        secure=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(cert,key)
        secure.socket=context.wrap_socket(secure.socket,server_side=True)
        threading.Thread(target=plain.serve_forever,daemon=True).start()
        threading.Thread(target=secure.serve_forever,daemon=True).start()
        real_server=None; real_worker=None; real_stop=threading.Event(); real_drop=threading.Event()
        real_errors=[]; real_profile=None
        cases=CASES+('real-api',) if args.real_api else CASES
        if args.install_test: cases+=('bootstrap-install',)
        if args.real_api:
            sys.path.insert(0,str(ROOT))
            from tests import hub_http_fixture as http_fixture
            hub=http_fixture.hub
            real_app=hub.App(work/'real-hub/hub.db','fixture-session','fixture-master','https://real-hub.test')
            with real_app.conn() as conn:
                hub.upsert_router(conn,{'id':'node-real-api','name':'Real API fixture','vps_host':'192.0.2.9',
                    'vless_uuid':'11111111-1111-4111-8111-111111111111',
                    'ssh_vless_uuid':'22222222-2222-4222-8222-222222222222'})
                conn.execute('update routers set last_seen=?',(int(time.time()),))
                rows=[dict(row) for row in hub.list_router_rows(conn)]
            def make_profile(row,node):
                nonlocal real_profile
                real_profile=real_app.fleet_api.profile(row,node,real_app.fleet_token,real_app.public_url)
                return real_profile
            real_app.fleet.create(rows,'a'*64,'b'*32,'fixture-owner',make_profile)
            with real_app.fleet.transaction() as state: state['nodes']['node-real-api']['phase']='waiting_agent'
            class RegistryDriver:
                rollback_calls=0
                def inventory(self):
                    with real_app.conn() as conn: return [dict(row) for row in hub.list_router_rows(conn)]
                def preflight(self,state): pass
                def activate_trial(self,state):
                    with real_app.conn() as conn:
                        for ident,node in state['nodes'].items():
                            conn.execute('update routers set vless_uuid=?,ssh_vless_uuid=? where id=?',
                                         (node['uuid'],node['ssh_uuid'],ident))
                def prove_node(self,row,node,started): return True  # Xray I/O is explicitly simulated.
                def rollback_trial(self,state): self.rollback_calls+=1
                def retire(self,state): pass
            real_driver=RegistryDriver()
            class RealHandler(http_fixture.QuietHandler):
                def do_POST(self):
                    if self.parsed().path=='/api/agent/migration' and real_drop.is_set() and real_app.fleet.raw()['commit_decided']:
                        self.close_connection=True
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    super().do_POST()
            real_server=hub.HubHTTPServer(('127.0.0.1',0),RealHandler)
            real_server.app=real_app; real_server.is_tls=True
            real_server.socket=context.wrap_socket(real_server.socket,server_side=True)
            threading.Thread(target=real_server.serve_forever,daemon=True).start()
            def drive():
                while not real_stop.wait(.1):
                    try: real_app.fleet.tick(real_driver)
                    except Exception as error:
                        real_errors.append(type(error).__name__); return
            real_worker=threading.Thread(target=drive,daemon=True); real_worker.start()
        files=work/'fixtures'; files.mkdir()

        def put(root,name,data,executable=False):
            target=root/name; target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes(data.encode() if isinstance(data,str) else data)
            target.chmod(0o755 if executable else 0o600)

        for name in cases:
            root=files/name
            ident='node-'+name
            profile={'schema':1,'operation':hashlib.sha256(name.encode()).hexdigest()[:32],
                     'router_id':ident,'hub_url':'https://hub.test',
                     'hub_token':hashlib.sha256(('future-test-key-'+name).encode()).hexdigest(),
                     'vps_host':'192.0.2.9','vps_port':8443,
                     'vless_uuid':str(uuid.uuid5(uuid.NAMESPACE_DNS,name+'-future-http')),
                     'ssh_vless_uuid':str(uuid.uuid5(uuid.NAMESPACE_DNS,name+'-future-ssh')),
                     'tls_server_name':'hub.test'}
            if name=='injection': profile['vps_host']='$(touch /tmp/migration-injection-executed)'
            if name=='real-api':
                data=real_profile; profile=json.loads(data)
            else: data=(json.dumps(profile,sort_keys=True)+'\n').encode()
            profiles[ident]=dict(profile,digest=hashlib.sha256(data).hexdigest())
            controls[ident]={'action':'wait'}
            put(root,'input.json',data)
            bridge={'schema':1,'operation':profile['operation'],'router_id':ident,'hub_url':profile['hub_url'],
                    'hub_token':hashlib.sha256(('bridge-test-key-'+name).encode()).hexdigest(),
                    'vless_uuid':'11111111-1111-4111-8111-111111111111',
                    'ssh_vless_uuid':'22222222-2222-4222-8222-222222222222'}
            put(root,'bridge.json',json.dumps(bridge,sort_keys=True)+'\n')
            config="""config remote 'main'
 option enabled '1'
 option router_id '{ident}'
 option router_name 'Keep owner name'
 option hub_url 'https://hub.test'
 option hub_token 'previous-test-key'
 option transport_security 'none'
 option allow_insecure_transport '1'
 option vps_host '192.0.2.9'
 option vps_port '8443'
 option vless_uuid '11111111-1111-4111-8111-111111111111'
 option ssh_vless_uuid '22222222-2222-4222-8222-222222222222'
 option reverse_tag 'reverse-fixture'
 option ssh_reverse_tag 'reverse-fixture-ssh'
 option xray_bin '/tmp/owrt-xray/xray'
 option xray_config '/etc/xray/owrt-remote-client.json'
 option wan_direct '0'
 option wan_interface 'wan'
 option custom_owner_setting 'Keep this too'
""".format(ident=ident)
            put(root,'etc/config/owrtremote',config)
            put(root,'etc/xray/owrt-remote-client.json','{"fixture":"old working JSON","outbounds":[{"streamSettings":{"security":"none"}}]}\n')
            put(root,'uptime','100.00 100.00\n')
            put(root,'etc/owrt-remote/xray-cache/sentinel','existing cache must stay untouched\n')
            for item in ('usr/sbin/owrt-remote','usr/lib/owrt-remote/migration.sh',
                         'usr/lib/owrt-remote/bootstrap.sh',
                         'usr/lib/owrt-remote/wan.sh','usr/lib/owrt-remote/control.sh','usr/lib/owrt-remote/tachyon.sh'):
                put(root,item,(ROOT/'files'/item).read_bytes(),item.endswith('/owrt-remote'))
            put(root,'tmp/owrt-xray/xray',r'''#!/bin/sh
root=${0%/tmp/owrt-xray/xray}
case "$1" in version) printf 'Xray 26.6.27 (fixture, no tunnel)\n'; exit 0;; esac
[ "$1" != run ] || shift
[ ! -e "$root/fail-validation" ] || exit 1
[ "$1" = -test ] && [ "$2" = -config ] || exit 2
jsonfilter -i "$3" -e '@.outbounds[*].streamSettings.security' | grep -q '^tls$'
''',True)
            if name=='replan':
                spec=importlib.util.spec_from_file_location('vm_replan',ROOT/'vps/hub_fleet_bootstrap.py')
                replan_module=importlib.util.module_from_spec(spec);spec.loader.exec_module(replan_module)
                put(root,'replan.sh',replan_module.REPLAN,True)
                marker='sync\ncp "$scratch/state.json"'
                assert marker in replan_module.REPLAN
                put(root,'replan-interrupted.sh',replan_module.REPLAN.replace(marker,'exit 92\ncp "$scratch/state.json"',1),True)
            put(root,'etc/init.d/owrt-remote',r'''#!/bin/sh
root=${0%/etc/init.d/owrt-remote}
case "$1" in
 restart) [ ! -e "$root/fail-restart" ] || exit 1; echo restart >>"$root/restarts";;
 running|enable|disable) exit 0;;
 *) exit 2;;
esac
''',True)
        if args.install_test:
            spec=importlib.util.spec_from_file_location('vm_bootstrap_builder',ROOT/'vps/hub_fleet_bootstrap.py')
            builder=importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
            manifest=(ROOT/'router-update.manifest').read_bytes()
            assets={name:(ROOT/'files'/name).read_bytes() if name.endswith('.sig') else
                    (ROOT/'files'/name).read_bytes().replace(b'\r\n',b'\n') for name in builder.FILES}
            bundle=builder.Payload(manifest,(ROOT/'router-update.manifest.sig').read_bytes(),assets,
                                   (ROOT/'vps/update-public-key.pem').read_bytes(),hashlib.sha256(manifest).hexdigest())
            install_archive=bundle.archive((files/'bootstrap-install/bridge.json').read_bytes(),(files/'bootstrap-install/input.json').read_bytes())
            # Actual old published agent for the legacy Heartbeat process.
            git_env=dict(os.environ)
            count=git_env.get('GIT_CONFIG_COUNT','0')
            if count.isdecimal() and any('GIT_CONFIG_VALUE_'+str(i) not in git_env for i in range(min(int(count),100))):
                git_env['GIT_CONFIG_COUNT']='0'  # Windows omits empty environment values in Python.
            legacy=subprocess.check_output(['git','show','HEAD:files/usr/sbin/owrt-remote'],cwd=ROOT,env=git_env)
            put(files/'bootstrap-install','legacy-agent',legacy,True)
        # Test payload contains only fixtures; executable bits are explicit on
        # Windows as its native filesystem does not preserve POSIX permissions.
        archive=work/'fixture.tar'
        def mode(info):
            info.mode=0o755 if info.isdir() or info.name.endswith(('/usr/sbin/owrt-remote','/etc/init.d/owrt-remote','/tmp/owrt-xray/xray')) else 0o600
            return info
        with tarfile.open(archive,'w') as tar:
            for name in cases: tar.add(files/name,arcname=name,filter=mode)
        disk=work/'router.img'; shutil.copyfile(args.image,disk)
        port=free_port()
        ssh=['ssh','-p',str(port),'-o','BatchMode=yes','-o','ConnectTimeout=3',
             '-o','StrictHostKeyChecking=no','-o','UserKnownHostsFile='+str(output/'known_hosts'),'root@127.0.0.1']
        log=(output/'transactions.log').open('w',encoding='utf-8')
        qlog=(output/'qemu.log').open('wb')
        vm=None
        vm_args=[args.qemu,'-display','none','-monitor','none','-serial','file:'+str(output/'console.log'),
                 '-accel','tcg','-m','256','-smp','1','-drive','file='+str(disk)+',format=raw',
                 '-device','virtio-net-pci,netdev=lan','-netdev',
                 f'user,id=lan,net=192.168.1.0/24,host=192.168.1.2,dhcpstart=192.168.1.100,hostfwd=tcp:127.0.0.1:{port}-192.168.1.1:22']
        def remote(command,check=True,timeout=90):
            result=subprocess.run(ssh+[command],capture_output=True,timeout=timeout)
            text=(result.stdout+result.stderr).decode('utf-8','replace')
            log.write(text+'\n'); log.flush()
            if check and result.returncode: raise AssertionError(f'VM rc={result.returncode}: {command}\n{text}')
            return result
        def start_vm():
            nonlocal vm
            flags={'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {}
            vm=subprocess.Popen(vm_args,stdin=subprocess.DEVNULL,stdout=qlog,stderr=qlog,**flags)
            for _ in range(45):
                if vm.poll() is not None: raise AssertionError('QEMU exited; see qemu.log')
                if remote('true',False,8).returncode==0: return
                time.sleep(2)
            raise AssertionError('VM boot timed out')
        def root(name): return '/etc/owrt-migration-fixtures/'+name
        def env(name): return 'PATH=/tmp/migration-bin:$PATH OWRT_MIGRATION_ROOT='+root(name)+' OWRT_MIGRATION_UPTIME='+root(name)+'/uptime '
        def helper(name,args,check=True):
            result=remote(env(name)+'sh '+root(name)+'/usr/lib/owrt-remote/migration.sh '+args,False)
            if check and result.returncode:
                for diagnostic in ('version','preview.error','validation','http.error','restart.error'):
                    remote('cat '+root(name)+'/tmp/owrt-remote-migration/'+diagnostic,False)
                raise AssertionError(name+': '+result.stderr.decode('utf-8','replace')+'; see transactions.log')
            return result
        def status(name): return json.loads(helper(name,'status').stdout)
        def assert_phase(name,expected):
            value=status(name)
            if value['phase']!=expected:
                for item in ('http.error','response.json','request.json'):
                    remote('cat '+root(name)+'/tmp/owrt-remote-migration/'+item,False)
                raise AssertionError(f'{name}: expected {expected}, got {value["phase"]}; see transactions.log')
            return value
        def prepare(name,check=True):
            return helper(name,'prepare '+root(name)+'/input.json '+profiles['node-'+name]['digest'],check)
        def bootstrap(name,command,check=True):
            return remote(env(name)+'sh '+root(name)+'/usr/lib/owrt-remote/bootstrap.sh '+command,check)
        def bootstrap_save(name):
            bridge=root(name)+'/bridge.json'; future=root(name)+'/input.json'
            return bootstrap(name,'save '+bridge+' '+file_hash(bridge)+' '+future+' '+profiles['node-'+name]['digest'])
        def control(name,action='wait',**kwargs):
            with state_lock: controls['node-'+name]={'action':action,**kwargs}
        def file_hash(path): return remote('sha256sum '+shlex.quote(path)).stdout.decode().split()[0]
        def wait_phase(name,expected,timeout=45):
            until=time.monotonic()+timeout
            while time.monotonic()<until:
                value=status(name)
                if value['phase']==expected: return value
                time.sleep(.4)
            raise AssertionError(f'{name}: expected {expected}, got {value}')
        try:
            print('Booting disposable OpenWrt for device migration tests…',flush=True)
            start_vm()
            remote('uci set network.lan.gateway=192.168.1.2; uci set network.lan.dns=192.168.1.3; uci commit network; /etc/init.d/network reload; sleep 2')
            remote('if ! command -v curl >/dev/null || ! command -v flock >/dev/null || ! command -v timeout >/dev/null || ! command -v openssl >/dev/null; then apk update && apk add curl flock coreutils-timeout jsonfilter openssl-util; fi',timeout=240)
            origin=f'http://192.168.1.2:{plain.server_port}'
            remote(f'set -e; mkdir -p /etc/owrt-migration-fixtures /tmp/migration-bin; curl -fsS --retry 3 --max-time 30 -o /tmp/migration-fixture.tar {origin}/fixture.tar; tar -xf /tmp/migration-fixture.tar -C /etc/owrt-migration-fixtures; curl -fsS --retry 3 --max-time 20 -o /tmp/migration-ca.pem {origin}/cert.pem')
            wrapper=f'#!/bin/sh\nexec /usr/bin/curl --cacert /tmp/migration-ca.pem --connect-to hub.test:443:192.168.1.2:{secure.server_port} "$@"\n'
            if real_server:
                wrapper=wrapper.replace(' "$@"',' --connect-to real-hub.test:443:192.168.1.2:'+str(real_server.server_port)+' "$@"')
            remote('printf %s '+shlex.quote(wrapper)+' >/tmp/migration-bin/curl; chmod 755 /tmp/migration-bin/curl')
            protected={name:{item:file_hash(root(name)+'/'+item) for item in
                       ('etc/config/owrtremote','etc/xray/owrt-remote-client.json','tmp/owrt-xray/xray','etc/owrt-remote/xray-cache/sentinel')} for name in cases}
            def unchanged(name,items=None):
                for item in items or protected[name]: assert file_hash(root(name)+'/'+item)==protected[name][item],(name,item)
            def arm_go(name):
                prepare(name); control(name,'arm'); helper(name,'step')
                assert_phase(name,'armed')
                control(name,'go'); helper(name,'step'); assert_phase(name,'trial')

            print('Testing preparation, TLS trial, duplicate GO and local rollback…',flush=True)
            prepare('replan');unchanged('replan')
            old_profile=profiles['node-replan']
            future={key:value for key,value in old_profile.items() if key!='digest'};future['vps_port']=8444
            data=(json.dumps(future,sort_keys=True)+'\n').encode()
            request=json.dumps({'old_sha256':old_profile['digest'],'profile_sha256':hashlib.sha256(data).hexdigest(),
                                'profile_base64':base64.b64encode(data).decode()})
            command='printf %s '+shlex.quote(request)+' | '+env('replan')+'sh '+root('replan')+'/replan-interrupted.sh'
            assert remote(command,False).returncode==92
            unchanged('replan')
            assert helper('replan','working-profile').returncode==0
            result=remote('printf %s '+shlex.quote(request)+' | '+env('replan')+'sh '+root('replan')+'/replan.sh')
            assert b'OWRT_FLEET_REPLANNED' in result.stdout
            unchanged('replan')
            assert status('replan')['profile_sha256']==hashlib.sha256(data).hexdigest()
            with state_lock:profiles['node-replan']=dict(future,digest=hashlib.sha256(data).hexdigest())
            helper('replan','step');assert_phase('replan','prepared')
            assert '8444' in remote('cat '+root('replan')+'/etc/owrt-remote/migration/future-uci').stdout.decode()
            assert remote('test ! -e '+root('replan')+'/restarts',False).returncode==0
            print('FUTURE_PORT_REPLAN_INTERRUPTION_PRESERVED_WORKING_PROFILE_OK',flush=True)
            if args.probe_xray:
                remote(f'curl -fsS --max-time 30 -o /tmp/wan-probe-xray {origin}/probe-xray; chmod 755 /tmp/wan-probe-xray',timeout=45)
                cfg=root('replan')+'/etc/config'
                remote('uci -c '+cfg+' set owrtremote.main.vps_host=192.168.1.2; uci -c '+cfg+
                    ' set owrtremote.main.transport_security=tls; uci -c '+cfg+' set owrtremote.main.tls_server_name=hub.test; uci -c '+cfg+
                    ' set owrtremote.main.vps_port='+str(secure.server_port)+'; uci -c '+cfg+
                    ' set owrtremote.main.xray_bin=/tmp/wan-probe-xray; uci -c '+cfg+' commit owrtremote')
                config_before=file_hash(cfg+'/owrtremote')
                command='CURL_CA_BUNDLE=/tmp/migration-ca.pem PATH=/tmp/migration-bin:$PATH OWRT_REMOTE_CONFIG_DIR='+cfg+' OWRT_REMOTE_WAN_HELPER='+root('replan')+'/usr/lib/owrt-remote/wan.sh '+root('replan')+'/usr/sbin/owrt-remote wan-check lan'
                report=json.loads(remote(command,timeout=35).stdout)
                assert report['ok'] and report['changed'] is False,report
                assert report['results'][0]['reason']=='tls_verified',report
                assert file_hash(cfg+'/owrtremote')==config_before
                print('REAL_XRAY_WAN_CHECK_TLS_AND_NO_UCI_WRITE_OK',flush=True)
                # Use a fresh fixture signing key and an isolated filesystem:
                # no production signature, router or service is touched.
                from cryptography.hazmat.primitives import serialization
                from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
                patch=work/'wan-patch';patch.mkdir();fixture_key=Ed25519PrivateKey.generate()
                names=('usr/lib/owrt-remote/wan.sh','usr/sbin/owrt-remote','www/cgi-bin/owrt-remote',
                       'usr/share/owrt-remote/panel-version','router-wan-check-patch.sh')
                inventory=['OWRT_WAN_CHECK_PATCH 1250012']
                for name in names:
                    data=b'125 12\n' if name.endswith('panel-version') else (ROOT/('scripts/'+name if name.endswith('-patch.sh') else 'files/'+name)).read_bytes().replace(b'\r\n',b'\n')
                    put(patch,name,data);inventory.append(hashlib.sha256(data).hexdigest()+'  '+name)
                raw=('\n'.join(inventory)+'\n').encode();put(patch,'manifest',raw);put(patch,'manifest.sig',fixture_key.sign(raw))
                put(patch,'fixture-key.pem',fixture_key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
                memory=io.BytesIO()
                with tarfile.open(fileobj=memory,mode='w') as tar:
                    for path in patch.rglob('*'):
                        if path.is_file():tar.add(path,arcname=path.relative_to(patch).as_posix())
                wan_patch_archive=memory.getvalue()
                remote(f'mkdir /tmp/wan-patch;curl -fsS --max-time 20 -o /tmp/wan-patch.tar {origin}/wan-patch.tar;tar -xf /tmp/wan-patch.tar -C /tmp/wan-patch')
                remote('mkdir -p '+root('replan')+'/www/cgi-bin '+root('replan')+'/usr/share/owrt-remote;cp /tmp/wan-patch/www/cgi-bin/owrt-remote '+root('replan')+'/www/cgi-bin/owrt-remote;printf "125 9\\n" >'+root('replan')+'/usr/share/owrt-remote/panel-version;cp /tmp/wan-patch/fixture-key.pem '+root('replan')+'/etc/owrt-remote/panel-update-public-key.pem')
                prefix='OWRT_PATCH_ROOT='+root('replan')+' sh /tmp/wan-patch/router-wan-check-patch.sh '
                assert b'INSTALL_OK' in remote(prefix+'install /tmp/wan-patch').stdout
                assert file_hash(cfg+'/owrtremote')==config_before
                assert b'code_matches=1' in remote(prefix+'status /tmp/wan-patch').stdout
                assert b'ROLLBACK_OK' in remote(prefix+'rollback /tmp/wan-patch').stdout
                assert file_hash(cfg+'/owrtremote')==config_before
                print('SIGNED_ROUTER_WAN_PATCH_INSTALL_STATUS_ROLLBACK_OK',flush=True)
            prepare('success'); unchanged('success')
            assert helper('success','working-profile').stdout.decode().strip()==root('success')+'/etc/xray/owrt-remote-client.json'
            control('success','arm'); helper('success','step'); assert_phase('success','armed')
            control('success','go'); helper('success','step')
            first=assert_phase('success','trial')
            assert helper('success','working-profile').stdout.decode().strip()==root('success')+'/etc/xray/owrt-remote-client.json'
            restarts=file_hash(root('success')+'/restarts')
            helper('success','step'); assert status('success')['deadline']==first['deadline']
            assert file_hash(root('success')+'/restarts')==restarts
            control('success','wait')
            journal=file_hash(root('success')+'/etc/owrt-remote/migration/state.json')
            helper('success','step'); helper('success','step')
            assert file_hash(root('success')+'/etc/owrt-remote/migration/state.json')==journal,'polling wrote Flash'
            remote('printf "251 251\\n" >'+root('success')+'/uptime; rm '+root('success')+'/tmp/owrt-xray/xray')
            helper('success','step'); assert status('success')['phase']=='rolled_back'; unchanged('success')
            control('success','commit'); helper('success','step'); assert status('success')['phase']=='committed'
            assert helper('success','working-profile').stdout.decode().strip()==root('success')+'/etc/xray/owrt-remote-client.json'
            assert 'Keep this too' in remote('cat '+root('success')+'/etc/config/owrtremote').stdout.decode()
            control('success','retire'); helper('success','step'); assert status('success')['phase']=='retired'
            remote('test ! -e '+root('success')+'/etc/owrt-remote/migration/profile.json')
            unchanged('success',['etc/owrt-remote/xray-cache/sentinel'])

            print('Testing invalid config, corrupt snapshot, wrong reply and shell text rejection…',flush=True)
            remote('touch '+root('validation')+'/fail-validation')
            assert prepare('validation',False).returncode!=0; unchanged('validation')
            prepare('snapshot'); remote('printf corrupt >>'+root('snapshot')+'/etc/owrt-remote/migration/future-xray.json')
            assert helper('snapshot','step',False).returncode!=0; unchanged('snapshot')
            # A damaged NEW candidate must not prevent restoring a validated
            # OLD profile at timeout. The two integrity inventories are separate.
            arm_go('future-rot'); control('future-rot','wait')
            remote('printf corrupt >>'+root('future-rot')+'/etc/owrt-remote/migration/future-xray.json; printf "251 251\\n" >'+root('future-rot')+'/uptime')
            helper('future-rot','step'); assert_phase('future-rot','rolled_back'); unchanged('future-rot')
            prepare('reply'); control('reply','arm',bad_id=True)
            assert helper('reply','step',False).returncode!=0 and status('reply')['phase']=='prepared'
            control('reply','arm',digest='0'*64)
            assert helper('reply','step',False).returncode!=0 and status('reply')['phase']=='prepared'
            control('reply','wait',redirect=True)
            assert helper('reply','step',False).returncode!=0; unchanged('reply')
            assert prepare('injection',False).returncode!=0; unchanged('injection')
            remote('test ! -e /tmp/migration-injection-executed')

            print('Testing intentionally stopped Xray and retry of a durable COMMIT…',flush=True)
            remote('mkdir -p '+root('stopped')+'/etc/owrt-remote/control; touch '+root('stopped')+'/etc/owrt-remote/control/stopped')
            arm_go('stopped'); assert status('stopped')['intentional_stop'] is True
            control('stopped','rollback'); helper('stopped','step'); unchanged('stopped')
            remote('test -e '+root('stopped')+'/etc/owrt-remote/control/stopped')
            arm_go('commit'); remote('touch '+root('commit')+'/fail-restart')
            control('commit','commit'); assert helper('commit','step',False).returncode!=0
            assert status('commit')['phase']=='commit_pending'
            remote('rm '+root('commit')+'/fail-restart; printf "999 999\\n" >'+root('commit')+'/uptime')
            control('commit','rollback')
            assert helper('commit','step',False).returncode!=0
            assert status('commit')['phase']=='committed','durable COMMIT was undone'

            print('Testing an independent procd watchdog and hard VM restart…',flush=True)
            prepare('watchdog')
            def install_watchdog(name):
                init=(ROOT/'files/etc/init.d/owrt-remote-migration').read_text()
                init=init.replace('helper=/usr/lib/owrt-remote/migration.sh','helper='+root(name)+'/usr/lib/owrt-remote/migration.sh')
                init=init.replace('state=/etc/owrt-remote/migration/state.json','state='+root(name)+'/etc/owrt-remote/migration/state.json')
                init=init.replace('bootstrap=/usr/lib/owrt-remote/bootstrap.sh','bootstrap='+root(name)+'/usr/lib/owrt-remote/bootstrap.sh')
                init=init.replace('ready=/etc/owrt-remote/bootstrap/ready.json','ready='+root(name)+'/etc/owrt-remote/bootstrap/ready.json')
                init=init.replace('/usr/sbin/owrt-remote migration-protocol',root(name)+'/usr/sbin/owrt-remote migration-protocol')
                init=init.replace('sh "$helper" recover boot',env(name)+'sh "$helper" recover boot')
                init=init.replace('sh "$bootstrap" recover',env(name)+'sh "$bootstrap" recover')
                init=init.replace('sh "$bootstrap" finish',env(name)+'sh "$bootstrap" finish')
                init=init.replace('procd_set_param command /bin/sh "$helper" loop',
                                  'procd_set_param command /bin/sh "$helper" loop owrt-migration-fixture')
                init=init.replace('procd_set_param respawn',
                    'procd_set_param env OWRT_MIGRATION_ROOT='+root(name)+' OWRT_MIGRATION_UPTIME='+root(name)+'/uptime PATH=/tmp/migration-bin:/bin:/sbin:/usr/bin:/usr/sbin\n    procd_set_param respawn')
                remote('printf %s '+shlex.quote(init)+' >/etc/init.d/owrt-migration-fixture; chmod 755 /etc/init.d/owrt-migration-fixture')
            install_watchdog('watchdog')
            control('watchdog','auto'); remote('/etc/init.d/owrt-migration-fixture enable; /etc/init.d/owrt-migration-fixture start')
            wait_phase('watchdog','trial')
            pid_command='ubus call service list '+shlex.quote('{"name":"owrt-migration-fixture"}')+' | jsonfilter -e '+shlex.quote('@["owrt-migration-fixture"].instances.watchdog.pid')
            before=remote(pid_command).stdout.strip(); assert before.isdigit()
            remote(root('watchdog')+'/etc/init.d/owrt-remote restart')
            assert remote(pid_command).stdout.strip()==before,'Remote restart killed independent watchdog'
            control('watchdog','wait')
            remote('rm '+root('watchdog')+'/tmp/owrt-xray/xray; sync')
            vm.kill(); vm.wait(timeout=10); start_vm()
            # /tmp transports vanish on reboot. Recreate the test-only verified
            # TLS mapping; persistent journal/old profile stay on the VM disk.
            remote('mkdir -p /tmp/migration-bin; curl -fsS --retry 3 --max-time 20 -o /tmp/migration-ca.pem '+origin+'/cert.pem')
            remote('printf %s '+shlex.quote(wrapper)+' >/tmp/migration-bin/curl; chmod 755 /tmp/migration-bin/curl')
            wait_phase('watchdog','rolled_back',60); unchanged('watchdog')
            control('watchdog','commit'); wait_phase('watchdog','committed')
            control('watchdog','retire'); wait_phase('watchdog','retired')
            until=time.monotonic()+30
            while time.monotonic()<until:
                if not remote(pid_command,False).stdout.strip(): break
                time.sleep(.2)
            else: raise AssertionError('Retired watchdog is still registered for respawn')
            remote('test ! -e /etc/rc.d/S98owrt-migration-fixture; test ! -e /etc/rc.d/K09owrt-migration-fixture')
            remote('/etc/init.d/owrt-migration-fixture stop; /etc/init.d/owrt-migration-fixture disable')
            if real_server:
                print('Testing real Hub API: lost COMMIT response, VM restart and recovery…',flush=True)
                real_drop.set()
                prepare('real-api'); install_watchdog('real-api')
                remote('/etc/init.d/owrt-migration-fixture enable; /etc/init.d/owrt-migration-fixture start')
                wait_phase('real-api','trial')
                until=time.monotonic()+30
                while not real_app.fleet.raw()['commit_decided'] and time.monotonic()<until: time.sleep(.1)
                assert real_app.fleet.raw()['commit_decided'],real_app.fleet.snapshot()
                assert status('real-api')['phase']=='trial','COMMIT was not dropped'
                remote('rm '+root('real-api')+'/tmp/owrt-xray/xray; sync')
                vm.kill(); vm.wait(timeout=10); start_vm()
                remote('mkdir -p /tmp/migration-bin; curl -fsS --retry 3 --max-time 20 -o /tmp/migration-ca.pem '+origin+'/cert.pem')
                remote('printf %s '+shlex.quote(wrapper)+' >/tmp/migration-bin/curl; chmod 755 /tmp/migration-bin/curl')
                wait_phase('real-api','rolled_back',60); unchanged('real-api')
                # Restart the coordinator object too: no process-local decision
                # or receipt is relied on when the returning agent reconnects.
                real_app.fleet=real_app.fleet.__class__(real_app.fleet.directory)
                real_drop.clear()
                wait_phase('real-api','retired',60)
                until=time.monotonic()+10
                while real_app.fleet.snapshot()['phase']!='complete' and time.monotonic()<until: time.sleep(.1)
                assert real_app.fleet.snapshot()['phase']=='complete'
                assert real_app.fleet.snapshot()['confirmed']==1
                assert real_driver.rollback_calls==0
                assert not real_errors,real_errors
                remote('/etc/init.d/owrt-migration-fixture stop; /etc/init.d/owrt-migration-fixture disable')
                (output/'real-api.txt').write_text('REAL_HUB_API_DEVICE_RECOVERY_OK\n',encoding='utf-8')
                print('REAL_HUB_API_DEVICE_RECOVERY_OK',flush=True)
            print('Testing bridge journal before first agent replacement and power loss…',flush=True)
            name='bootstrap-power'
            bootstrap_save(name); unchanged(name)
            bootstrap(name,'recover')
            bridge_config=remote('cat '+root(name)+'/etc/config/owrtremote').stdout
            assert json.loads(remote('cat '+root(name)+'/bridge.json').stdout)['hub_token'].encode() in bridge_config
            unchanged(name,['etc/xray/owrt-remote-client.json','tmp/owrt-xray/xray','etc/owrt-remote/xray-cache/sentinel'])
            assert helper(name,'working-profile').stdout.decode().strip()==root(name)+'/etc/xray/owrt-remote-client.json'
            remote('cp '+root(name)+'/usr/sbin/owrt-remote '+root(name)+'/new-agent; printf "#!/bin/sh\\nexit 2\\n" >'+root(name)+'/usr/sbin/owrt-remote; chmod 755 '+root(name)+'/usr/sbin/owrt-remote')
            install_watchdog(name)
            remote('/etc/init.d/owrt-migration-fixture enable; rm '+root(name)+'/tmp/owrt-xray/xray; sync')
            vm.kill(); vm.wait(timeout=10); start_vm()
            remote('mkdir -p /tmp/migration-bin; curl -fsS --retry 3 --max-time 20 -o /tmp/migration-ca.pem '+origin+'/cert.pem')
            remote('printf %s '+shlex.quote(wrapper)+' >/tmp/migration-bin/curl; chmod 755 /tmp/migration-bin/curl')
            assert remote('cat '+root(name)+'/etc/config/owrtremote').stdout==bridge_config
            until=time.monotonic()+45
            while time.monotonic()<until:
                if remote('test -x '+root(name)+'/tmp/owrt-xray/xray',False).returncode==0: break
                time.sleep(.3)
            else:
                remote('cat /etc/init.d/owrt-migration-fixture; logread | tail -n 35',False)
                raise AssertionError('Bootstrap boot recovery did not restore the runtime binary')
            unchanged(name,['etc/xray/owrt-remote-client.json','tmp/owrt-xray/xray','etc/owrt-remote/xray-cache/sentinel'])
            remote('cp '+root(name)+'/new-agent '+root(name)+'/usr/sbin/owrt-remote; chmod 755 '+root(name)+'/usr/sbin/owrt-remote')
            # A new protocol marker cannot bless a partial signed asset copy.
            # Missing/incomplete permanent inventory must block preparation.
            remote('printf incomplete >'+root(name)+'/etc/owrt-remote/bootstrap/agent-inventory')
            assert bootstrap(name,'finish',False).returncode!=0
            remote('test ! -e '+root(name)+'/etc/owrt-remote/migration/state.json; rm '+root(name)+'/etc/owrt-remote/bootstrap/agent-inventory')
            bootstrap(name,'finish'); assert_phase(name,'prepared')
            remote('test ! -e '+root(name)+'/etc/owrt-remote/bootstrap/future.json')
            remote('test ! -e '+root(name)+'/tmp/owrt-remote-bootstrap/uci/owrtremote')
            remote('/etc/init.d/owrt-migration-fixture start')
            until=time.monotonic()+15
            while time.monotonic()<until:
                with state_lock: delivered=any(body['router_id']=='node-'+name for body in received)
                if delivered: break
                time.sleep(.2)
            assert delivered,'new watchdog did not acknowledge the bridge preparation'
            remote('/etc/init.d/owrt-migration-fixture stop; /etc/init.d/owrt-migration-fixture disable')
            name='bootstrap-retire'
            bootstrap_save(name); bootstrap(name,'recover')
            remote('cp -R '+root(name)+'/etc/owrt-remote/bootstrap '+root(name)+'/bootstrap-retained')
            bootstrap(name,'finish'); assert_phase(name,'prepared')
            # Simulate death after the durable retired marker but before any
            # staging secrets were removed, including partial bridge cleanup.
            value=status(name); value['phase']='retired'
            remote('printf %s '+shlex.quote(json.dumps(value))+' >'+root(name)+'/etc/owrt-remote/migration/state.json; cp -R '+root(name)+'/bootstrap-retained/. '+root(name)+'/etc/owrt-remote/bootstrap/; mv '+root(name)+'/etc/owrt-remote/bootstrap/ready.json '+root(name)+'/etc/owrt-remote/bootstrap/clearing.json; rm '+root(name)+'/etc/owrt-remote/bootstrap/bridge-uci')
            helper(name,'recover boot')
            for item in ('etc/owrt-remote/bootstrap/future.json','etc/owrt-remote/bootstrap/clearing.json','etc/owrt-remote/migration/profile.json','etc/owrt-remote/migration/xray.gz'):
                remote('test ! -e '+root(name)+'/'+item)
            remote('test ! -e '+root(name)+'/tmp/owrt-remote-migration/uci/owrtremote')
            helper(name,'recover boot')
            unchanged(name,['tmp/owrt-xray/xray','etc/xray/owrt-remote-client.json','etc/owrt-remote/xray-cache/sentinel'])
            (output/'bootstrap.txt').write_text('OPENWRT_BOOTSTRAP_POWER_AND_CLEANUP_OK\n',encoding='utf-8')
            print('OPENWRT_BOOTSTRAP_POWER_AND_CLEANUP_OK',flush=True)
            if args.install_test:
                print('Testing the signed first-agent installer without restarting the running Xray…',flush=True)
                fixture=root('bootstrap-install')
                remote('set -e; mkdir -p /etc/config /etc/xray /tmp/owrt-xray /usr/lib/owrt-remote; cp '+fixture+'/etc/config/owrtremote /etc/config/owrtremote; cp '+fixture+'/etc/xray/owrt-remote-client.json /etc/xray/owrt-remote-client.json; cp '+fixture+'/legacy-agent /usr/sbin/owrt-remote; chmod 755 /usr/sbin/owrt-remote')
                fake=r'''#!/bin/sh
case "$1" in
 version) echo 'Xray 26.6.27 (VM fixture, no reverse tunnel)';;
 help) echo run;;
 run) while :; do sleep 60; done;;
 -test) jsonfilter -i "$3" -e '@.outbounds[*].streamSettings.security' | grep -Eq '^(tls|none)$';;
 *) exit 2;;
esac
'''
                remote('printf %s '+shlex.quote(fake)+' >/tmp/owrt-xray/xray; chmod 755 /tmp/owrt-xray/xray')
                # The normal service receives the same verified test CA/mapping
                # as prefix fixtures. Production verification flags stay intact.
                remote('mv /usr/bin/curl /usr/bin/curl.fixture-original')
                actual_wrapper=wrapper.replace('/usr/bin/curl ','/usr/bin/curl.fixture-original ')
                remote('printf %s '+shlex.quote(actual_wrapper)+' >/usr/bin/curl; chmod 755 /usr/bin/curl')
                command={'name':'owrt-remote','instances':{
                    'xray':{'command':['/tmp/owrt-xray/xray','run','-config','/etc/xray/owrt-remote-client.json'],'respawn':[3600,5,5]},
                    'heartbeat':{'command':['/usr/sbin/owrt-remote','heartbeat-loop'],'respawn':[3600,5,5]}}}
                remote('ubus call service add '+shlex.quote(json.dumps(command)))
                pid_query='ubus call service list '+shlex.quote('{"name":"owrt-remote"}')+' | jsonfilter -e '+shlex.quote('@["owrt-remote"].instances.xray.pid')
                before_pid=remote(pid_query).stdout.strip(); assert before_pid.isdigit()
                old_agent=file_hash('/usr/sbin/owrt-remote'); old_config=file_hash('/etc/config/owrtremote')
                def install(data,check=True):
                    result=subprocess.run(ssh+[builder.INSTALL],input=data,capture_output=True,timeout=180)
                    message=(result.stdout+result.stderr).decode('utf-8','replace'); log.write(message+'\n'); log.flush()
                    if check and result.returncode: raise AssertionError('First-agent install failed:\n'+message)
                    return result
                # A corrupt signed asset must fail before any agent/UCI change.
                def corrupt(data):
                    out=io.BytesIO()
                    with tarfile.open(fileobj=io.BytesIO(data)) as source,tarfile.open(fileobj=out,mode='w') as target:
                        for item in source:
                            value=source.extractfile(item).read()
                            if item.name=='files/usr/sbin/owrt-remote': value=b'#!/bin/sh\nexit 99\n'; item.size=len(value)
                            target.addfile(item,io.BytesIO(value))
                    return out.getvalue()
                assert install(corrupt(install_archive),False).returncode!=0
                assert file_hash('/usr/sbin/owrt-remote')==old_agent and file_hash('/etc/config/owrtremote')==old_config
                assert remote(pid_query).stdout.strip()==before_pid
                install(install_archive)
                assert remote(pid_query).stdout.strip()==before_pid,'installer replaced the working Xray'
                current=json.loads(remote('cat /etc/owrt-remote/migration/state.json').stdout)
                assert current['phase']=='prepared'
                assert current['id']==profiles['node-bootstrap-install']['operation']
                remote('test ! -e /etc/owrt-remote/bootstrap/future.json')
                # A lost SSH response may cause this exact payload to be retried.
                install(install_archive)
                assert remote(pid_query).stdout.strip()==before_pid
                until=time.monotonic()+20
                while time.monotonic()<until:
                    with state_lock: delivered=any(body['router_id']=='node-bootstrap-install' and body['phase']=='prepared' for body in received)
                    if delivered: break
                    time.sleep(.2)
                assert delivered,'installed watchdog did not deliver its authenticated receipt'
                remote("sed '/^cmd=/,$d' /usr/sbin/owrt-remote >/tmp/owrt-agent-test-functions")
                heartbeat_contract=r'''set -e
. /tmp/owrt-agent-test-functions
export OWRT_MIGRATION_ROOT=/tmp/owrt-migration-heartbeat-contract
export TMPDIR=/tmp/owrt-migration-heartbeat-contract
mkdir -p "$OWRT_MIGRATION_ROOT/etc/owrt-remote/migration"
printf '{"phase":"prepared"}' >"$OWRT_MIGRATION_ROOT/etc/owrt-remote/migration/state.json"
[ "$(heartbeat_sleep_interval 600)" = 30 ]
printf '{"phase":"trial"}' >"$OWRT_MIGRATION_ROOT/etc/owrt-remote/migration/state.json"
[ "$(heartbeat_sleep_interval 600)" = 5 ]
heartbeat_self_heal
test ! -e "$TMPDIR/owrt-remote-heartbeat.fail"
printf '{"phase":"retired"}' >"$OWRT_MIGRATION_ROOT/etc/owrt-remote/migration/state.json"
[ "$(heartbeat_sleep_interval 600)" = 600 ]
printf 'MIGRATION_HEARTBEAT_LIVENESS_OK\n'
'''
                remote('sh -c '+shlex.quote(heartbeat_contract))
                remote('/etc/init.d/owrt-remote-migration stop; /etc/init.d/owrt-remote-migration disable')
                (output/'installer.txt').write_text('SIGNED_FIRST_AGENT_INSTALL_PRESERVED_XRAY_OK\n',encoding='utf-8')
                print('SIGNED_FIRST_AGENT_INSTALL_PRESERVED_XRAY_OK',flush=True)
            with state_lock:
                assert all('hub_token' not in body for body in received)
                assert any(body['phase']=='rolled_back' and body['router_id']=='node-watchdog' for body in received)
            (output/'result.txt').write_text('OPENWRT_DEVICE_MIGRATION_VM_OK\n',encoding='utf-8')
            print('OPENWRT_DEVICE_MIGRATION_VM_OK',flush=True)
        finally:
            if vm is not None and vm.poll() is None:
                vm.terminate()
                try: vm.wait(timeout=10)
                except subprocess.TimeoutExpired: vm.kill(); vm.wait(timeout=10)
            secure.shutdown(); secure.server_close(); plain.shutdown(); plain.server_close()
            real_stop.set()
            if real_worker: real_worker.join(timeout=5)
            if real_server: real_server.shutdown(); real_server.server_close()
            log.close(); qlog.close()


if __name__=='__main__': main()
