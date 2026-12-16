"""Actual signatures, private staging and loopback OpenSSH boundary checks."""
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import shutil
import socket
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests import hub_http_fixture as base

ROOT=base.ROOT; hub=base.hub
spec=importlib.util.spec_from_file_location('bootstrap_test',ROOT/'vps/hub_fleet_bootstrap.py')
bootstrap=importlib.util.module_from_spec(spec); spec.loader.exec_module(bootstrap)
if not hasattr(bootstrap, 'Payload'):
    raise unittest.SkipTest('Legacy Fleet SSH bootstrap was removed in v126')
spec=importlib.util.spec_from_file_location('bootstrap_inventory_test',ROOT/'scripts/router-update-manifest.py')
inventory=importlib.util.module_from_spec(spec); spec.loader.exec_module(inventory)


class PayloadTests(unittest.TestCase):
    def test_rearm_failure_stage_is_fixed_and_does_not_echo_raw_output(self):
        self.assertNotIn('flock -w',bootstrap.REARM)
        self.assertIn('while ! flock -n 9',bootstrap.REARM)
        self.assertIn('int($1)+30',bootstrap.REARM)
        message=bootstrap.ssh_failure(b'OWRT_FLEET_REARM_FAILED=lock_timeout\nprivate-password')
        self.assertIn('15 секунд',message)
        self.assertNotIn('private-password',message)
        for stage in ('signed_helper','operation','snapshots','live_profile','stopped_marker','journal'):
            message=bootstrap.ssh_failure(('OWRT_FLEET_REARM_FAILED='+stage+'\nprivate-token').encode())
            self.assertNotIn('private-token',message)
            self.assertNotIn('требуется диагностика',message)

    def setUp(self):
        self.key=Ed25519PrivateKey.generate()
        self.public=self.key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
        self.files={name:(ROOT/'files'/name).read_bytes().replace(b'\r\n',b'\n') if not name.endswith('.sig') else (ROOT/'files'/name).read_bytes() for name in bootstrap.FILES}
        self.manifest=self.make_manifest()

    def make_manifest(self):
        return ('OWRT_ROUTER_UPDATE 1\nversion 125\nrelease 5\n'+'\n'.join(hashlib.sha256(value).hexdigest()+' '+bootstrap.FILES[name]+' '+name for name,value in self.files.items())+'\n').encode()

    def payload(self,manifest=None,signature=None,files=None,pin=None):
        data=manifest or self.manifest
        return bootstrap.Payload(data,signature if signature is not None else self.key.sign(data),
                                 self.files if files is None else files,self.public,pin or hashlib.sha256(data).hexdigest())

    def test_inventory_and_modes_match_router_updater_and_signed_hub_pin(self):
        self.assertEqual(bootstrap.FILES,inventory.FILES)
        self.assertEqual(hub.HUB_ROUTER_MANIFEST_SHA256,hashlib.sha256((ROOT/'router-update.manifest').read_bytes()).hexdigest())
        payload=bootstrap.Payload((ROOT/'router-update.manifest').read_bytes(),(ROOT/'router-update.manifest.sig').read_bytes(),
                                  self.files,(ROOT/'vps/update-public-key.pem').read_bytes(),hub.HUB_ROUTER_MANIFEST_SHA256)
        self.assertEqual(len(payload.files),25)

    def test_signature_wrong_key_pin_modified_asset_and_size_are_rejected(self):
        for options in ({'signature':b'x'*64},{'pin':'a'*64},{'files':dict(self.files,**{'usr/sbin/owrt-remote':b'bad'})},
                        {'files':dict(self.files,**{'usr/sbin/owrt-remote':b'x'*1048577})}):
            with self.subTest(options=set(options)):
                with self.assertRaises(Exception): self.payload(**options)
        old=self.public; other=Ed25519PrivateKey.generate()
        self.public=other.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
        with self.assertRaises(Exception): self.payload()
        self.public=old

    def test_paths_duplicates_modes_and_extra_files_are_rejected_even_if_signed(self):
        data=self.manifest
        first=data.splitlines()[3]
        variants=(data.replace(b'usr/sbin/owrt-remote\n',b'etc/shadow\n',1),
                  data.replace(first,first.replace(b'0755',b'0777'),1),
                  b'\n'.join(data.splitlines()[:-1]+[first])+b'\n',data+b'\n')
        for value in variants:
            with self.assertRaises(ValueError): self.payload(manifest=value)
        with self.assertRaises(ValueError): self.payload(files=dict(self.files,extra=b'bad'))

    def test_archive_has_only_fixed_regular_names_no_password_or_links(self):
        future=b'{"fixture":"future","token":"future-test"}\n'; bridge=b'{"fixture":"bridge"}\n'
        raw=self.payload().archive(bridge,future)
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            names=archive.getnames()
            self.assertEqual(len(names),len(bootstrap.FILES)+8)
            self.assertTrue(all(item.isreg() and item.mode==0o600 and not item.name.startswith('/') and '..' not in item.name for item in archive))
            self.assertEqual(archive.extractfile('future.sha256').read(),hashlib.sha256(future).hexdigest().encode())
            self.assertEqual(archive.extractfile('bridge.json').read(),bridge)
        self.assertNotIn('password',names)

    def test_profiles_are_bounded_and_download_requires_immutable_commit(self):
        for value in (b'',b'x'*16385,'text'):
            with self.assertRaises(ValueError): self.payload().archive(b'{}',value)
        for commit in ('main','v125','../foo','a'*39,'A'*40):
            with self.assertRaises(ValueError): bootstrap.Payload.download(commit,'a'*64,self.public)

    def test_offline_payload_is_bound_to_the_same_signature_exact_inventory_and_size_limits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            (root/'router-update.manifest').write_bytes(self.manifest)
            (root/'router-update.manifest.sig').write_bytes(self.key.sign(self.manifest))
            for name,data in self.files.items():
                path=root/'files'/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
            pin=hashlib.sha256(self.manifest).hexdigest()
            self.assertEqual(bootstrap.Payload.load(root,pin,self.public).files,self.files)
            path=root/'files/usr/sbin/owrt-remote';original=path.read_bytes();path.write_bytes(b'modified')
            with self.assertRaises(ValueError):bootstrap.Payload.load(root,pin,self.public)
            path.write_bytes(original)
            (root/'router-update.manifest').write_bytes(b'x'*16385)
            with self.assertRaises(ValueError):bootstrap.Payload.load(root,pin,self.public)

    def test_download_is_bound_to_github_signature_hashes_and_limits(self):
        resources={'router-update.manifest':self.manifest,'router-update.manifest.sig':self.key.sign(self.manifest)}
        resources.update({'files/'+name:value for name,value in self.files.items()})
        seen=[]
        class Response(io.BytesIO):
            def geturl(self): return self.url
        def fetch(request,timeout):
            self.assertEqual(timeout,10); self.assertTrue(request.full_url.startswith(bootstrap.RAW+'a'*40+'/'))
            name=request.full_url.split('/'+'a'*40+'/',1)[1]; seen.append(name)
            response=Response(resources[name]); response.url=request.full_url; return response
        with mock.patch.object(bootstrap.urllib.request,'urlopen',side_effect=fetch):
            result=bootstrap.Payload.download('a'*40,hashlib.sha256(self.manifest).hexdigest(),self.public)
        self.assertEqual(result.files,self.files); self.assertEqual(len(seen),27)
        resources['router-update.manifest.sig']=b'x'*64; seen.clear()
        with mock.patch.object(bootstrap.urllib.request,'urlopen',side_effect=fetch):
            with self.assertRaises(Exception): bootstrap.Payload.download('a'*40,hashlib.sha256(self.manifest).hexdigest(),self.public)
        self.assertEqual(seen,['router-update.manifest','router-update.manifest.sig'])


class HostKeyObservationTests(unittest.TestCase):
    def test_probe_is_fixed_loopback_bounded_and_returns_only_a_public_key(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        import base64
        public=Ed25519PublicKey.from_public_bytes(bytes(range(32))).public_bytes(serialization.Encoding.OpenSSH,serialization.PublicFormat.OpenSSH)
        reply=subprocess.CompletedProcess([],0,b'[127.0.0.1]:19080 '+public+b'\n',b'')
        run=mock.Mock(return_value=reply)
        result=bootstrap.observe_host_key({'ssh_entry_port':19080,'vps_host':'must-never-use.invalid'},run)
        self.assertEqual(run.call_args.args[0],['ssh-keyscan','-T','3','-p','19080','-t','ed25519,ecdsa,rsa','127.0.0.1'])
        self.assertEqual(run.call_args.kwargs['timeout'],7)
        self.assertFalse(result['trusted']);self.assertTrue(result['observed'])
        raw=base64.b64decode(public.split()[1])
        self.assertEqual(result['fingerprint'],'SHA256:'+base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip('='))
        self.assertEqual(result['host_key'],public.decode())
        self.assertNotIn('password',result)

    def test_invalid_ports_foreign_hosts_and_malformed_keys_are_rejected(self):
        for port in (None,True,'22',0,65536):
            run=mock.Mock()
            with self.assertRaises(ValueError): bootstrap.observe_host_key({'ssh_entry_port':port},run)
            run.assert_not_called()
        for body in (b'otherhost ssh-ed25519 '+b'A'*44+b'\n',b'# banner only\n'):
            with self.assertRaises(OSError): bootstrap.observe_host_key({'ssh_entry_port':22},mock.Mock(return_value=subprocess.CompletedProcess([],1,body,b'')))
        with self.assertRaises(ValueError):
            bootstrap.observe_host_key({'ssh_entry_port':22},mock.Mock(return_value=subprocess.CompletedProcess([],0,b'x'*32769,b'')))


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'private'
        self.key=Ed25519PrivateKey.generate()
        self.host=self.key.public_key().public_bytes(serialization.Encoding.OpenSSH,serialization.PublicFormat.OpenSSH).decode()
        self.row={'id':'node-2','ssh_entry_port':19100,'vps_host':'do-not-connect.example'}
        self.node={'op':'a'*32}
        self.password='private $(touch bad) \' " password'
        patch=mock.patch.object(bootstrap,'ASKPASS_DIRECTORY',self.root.parent/(self.root.name+'-libexec'))
        patch.start();self.addCleanup(patch.stop)
        self.addCleanup(lambda:shutil.rmtree(bootstrap.ASKPASS_DIRECTORY,ignore_errors=True))

    def client(self,run,**access):
        return bootstrap.PinnedSSH(self.row,self.node,{'password':self.password,'host_key':self.host,**access},self.root,run=run)

    def test_pinned_host_loopback_only_private_password_not_argv_or_environment(self):
        folders=[]; calls=[]
        def run(args,**kwargs):
            calls.append(args); self.assertEqual(args[-2],'root@127.0.0.1')
            self.assertIn('StrictHostKeyChecking=yes',args); self.assertNotIn('StrictHostKeyChecking=no',args)
            self.assertNotIn(self.password,str(args)); self.assertNotIn(self.password,str(kwargs['env']))
            file=Path(kwargs['env']['OWRT_FLEET_PASSWORD_FILE']); folders.append(file.parent)
            self.assertEqual(file.read_bytes(),self.password.encode()+b'\n')
            config=Path(args[args.index('-F')+1]).read_text()
            known=next(line.split('UserKnownHostsFile ',1)[1].strip('"') for line in config.splitlines() if 'UserKnownHostsFile ' in line)
            self.assertEqual(Path(known).read_text(),'owrt-node-2-'+'a'*32+' '+self.host+'\n')
            if os.name!='nt': self.assertEqual(file.stat().st_mode&0o777,0o600)
            return subprocess.CompletedProcess(args,0,b'OWRT_PINNED_SSH_OK\n' if len(calls)==1 else b'OWRT_FLEET_PREPARED\n',b'')
        self.client(run).install(b'private-profile-tar')
        self.assertEqual(len(calls),2); self.assertTrue(all(not path.exists() for path in folders))

    def test_bad_host_key_destination_password_cannot_start_ssh(self):
        run=mock.Mock()
        for changes in ({'host_key':'ssh-ed25519 not-a-key'},{'password':'bad\npassword'},{'password':'x'*1025}):
            with self.assertRaises(ValueError): self.client(run,**changes)
        for value in (0,65536):
            self.row['ssh_entry_port']=value
            with self.assertRaises(ValueError): self.client(run)
        run.assert_not_called(); self.assertFalse(self.root.exists())

    def test_failures_and_timeouts_do_not_echo_profiles_or_password_and_clean_staging(self):
        for failure in (False,True):
            folders=[]
            def run(args,**kwargs):
                folders.append(Path(kwargs['env']['OWRT_FLEET_PASSWORD_FILE']).parent)
                if failure: raise subprocess.TimeoutExpired(args,15,output=self.password)
                return subprocess.CompletedProcess(args,255,b'future-private-token',self.password.encode())
            with self.assertRaises(OSError) as error: self.client(run).install(b'future-private-token')
            self.assertNotIn(self.password,str(error.exception)); self.assertNotIn('future-private-token',str(error.exception))
            self.assertTrue(all(not path.exists() for path in folders))

    def test_key_auth_uses_no_password_helper_and_missing_receipt_fails(self):
        calls=[]
        def run(args,**kwargs):
            calls.append(args); self.assertIn('BatchMode=yes',args); self.assertNotIn('SSH_ASKPASS',kwargs['env'])
            return subprocess.CompletedProcess(args,0,b'OWRT_PINNED_SSH_OK\n' if len(calls)==1 else b'other output',b'')
        with self.assertRaises(OSError): self.client(run,password='').install(b'payload')

    def test_ssh_failures_are_classified_without_echoing_raw_credentials_or_remote_output(self):
        for message,expected in ((b'Permission denied (publickey,password).','отклонил доступ'),
                                 (b'Host key verification failed.','SSH-ключ'),
                                 (b'Connection timed out','недоступен'),
                                 (b'ssh_askpass: exec(/private/helper): Permission denied','ввод пароля'),
                                 (b'no matching host key type found','алгоритмы'),
                                 (b'unknown remote stderr','диагностика')):
            with self.subTest(message=message):
                result=bootstrap.ssh_failure(message+b' private-token-'+self.password.encode())
                self.assertIn(expected,result)
                self.assertNotIn('private-token',result);self.assertNotIn(self.password,result)


class ProvisionerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.app=hub.App(Path(self.temp.name)/'hub.db','fixture-session','fixture-master','https://hub.test')
        with self.app.conn() as conn:
            for ident,port in (('main',18080),('node-2',18100)):
                hub.upsert_router(conn,{'id':ident,'name':ident,'vps_host':'hub.test','entry_port':port,'ssh_entry_port':port+1000})
            conn.execute('update routers set last_seen=1')
            self.rows=[dict(row) for row in hub.list_router_rows(conn)]
        self.app.fleet.create(self.rows,'a'*64,'b'*32,'owner',lambda row,node:self.app.fleet_api.profile(row,node,self.app.fleet_token,self.app.public_url))
        self.captured=[]
        outer=self
        class Transport:
            def __init__(self,row,node,access,directory): self.record=(copy.deepcopy(row),copy.deepcopy(access),directory)
            def install(self,payload): outer.captured.append((*self.record,payload))
        self.transport=Transport
        self.payload=mock.Mock()
        self.payload.archive.side_effect=lambda bridge,future:json.dumps({'bridge':json.loads(bridge),'future':json.loads(future)}).encode()
        self.provisioner=bootstrap.AgentProvisioner(self.app,self.payload,self.transport)

    def test_each_router_has_distinct_bridge_future_keys_and_password_without_cutover(self):
        before=self.app.fleet.raw()
        for i,row in enumerate(self.rows):
            node=before['nodes'][row['id']]
            self.provisioner.prepare_node(row,node,{'password':'password-'+str(i),'host_key':'not-used-by-fixture'})
        self.assertEqual(self.app.fleet.raw(),before)
        bridge_tokens=set(); future_tokens=set()
        for i,(row,access,path,data) in enumerate(self.captured):
            self.assertEqual(path,Path('/run/owrt-remote-fleet'))
            self.assertEqual(access['password'],'password-'+str(i))
            profiles=json.loads(data); bridge_tokens.add(profiles['bridge']['hub_token']); future_tokens.add(profiles['future']['hub_token'])
            self.assertEqual(profiles['bridge']['vless_uuid'],row['vless_uuid'])
            self.assertNotEqual(profiles['future']['vless_uuid'],row['vless_uuid'])
        self.assertEqual(len(bridge_tokens|future_tokens),4)

    def test_stale_registry_or_profile_plan_is_rejected_before_ssh(self):
        row=self.rows[0]; node=self.app.fleet.raw()['nodes'][row['id']]
        with self.assertRaises(ValueError): self.provisioner.prepare_node(dict(row,vless_uuid='changed'),node,{})
        node['profile_sha256']='0'*64
        with self.assertRaises(ValueError): self.provisioner.prepare_node(row,node,{})
        self.assertFalse(self.captured)


@unittest.skipUnless(importlib.util.find_spec('paramiko') and shutil.which('ssh'),'Local SSH server/client test dependencies unavailable')
class RealSSHTests(unittest.TestCase):
    def setUp(self):
        import paramiko
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        patch=mock.patch.object(bootstrap,'ASKPASS_DIRECTORY',self.root/'installed-libexec')
        patch.start();self.addCleanup(patch.stop)
        self.host=paramiko.RSAKey.generate(2048)
        self.user=Ed25519PrivateKey.generate()
        self.identity=self.root/'client-key'
        self.identity.write_bytes(self.user.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.OpenSSH,serialization.NoEncryption()))
        self.identity.chmod(0o600)
        if os.name=='nt':
            owner=subprocess.check_output(['whoami'],text=True).strip()
            subprocess.run(['icacls',str(self.identity),'/inheritance:r','/grant:r',owner+':F','SYSTEM:F'],
                           check=True,capture_output=True,timeout=10)
        public=self.user.public_key().public_bytes(serialization.Encoding.OpenSSH,serialization.PublicFormat.OpenSSH).decode()
        self.authenticated=[]; self.commands=[]; self.inputs=[]; self.transports=[]
        self.ssh_diagnostics=[]
        self.password_fixture='private SSH password $(not-a-command)'
        outer=self
        class Server(paramiko.ServerInterface):
            def check_auth_publickey(self,username,key):
                outer.authenticated.append(username)
                return paramiko.AUTH_SUCCESSFUL if username=='root' and key.get_name()+' '+key.get_base64()==public else paramiko.AUTH_FAILED
            def check_auth_password(self,username,password):
                outer.authenticated.append('password:'+username)
                return paramiko.AUTH_SUCCESSFUL if username=='root' and password==outer.password_fixture else paramiko.AUTH_FAILED
            def get_allowed_auths(self,username): return 'publickey,password'
            def check_channel_request(self,kind,channel): return paramiko.OPEN_SUCCEEDED if kind=='session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED
            def check_channel_exec_request(self,channel,command):
                outer.commands.append(command.decode()); return True
        self.socket=socket.socket(); self.socket.bind(('127.0.0.1',0)); self.socket.listen(8); self.socket.settimeout(.3)
        self.port=self.socket.getsockname()[1]; self.stopped=threading.Event()
        def serve_one(stream):
            transport=paramiko.Transport(stream); self.transports.append(transport)
            try:
                transport.add_server_key(self.host); transport.start_server(server=Server())
                channel=transport.accept(5)
                if channel is None: return
                channel.settimeout(5); body=bytearray()
                while True:
                    value=channel.recv(65536)
                    if not value: break
                    body.extend(value)
                self.inputs.append(bytes(body))
                command=self.commands[-1]
                output=b'OWRT_FLEET_PREPARED\n' if command==bootstrap.INSTALL else b'OWRT_PINNED_SSH_OK\n'
                channel.sendall(output); channel.send_exit_status(0); channel.shutdown_write(); channel.close()
                # Send channel CLOSE too, then let OpenSSH disconnect the
                # transport. EOF without CLOSE makes the peers wait for each
                # other, and an immediate TCP close can discard exit-status.
                until=time.monotonic()+15
                while transport.is_active() and time.monotonic()<until: time.sleep(.02)
            except (EOFError,OSError,paramiko.SSHException): pass
            finally: transport.close()
        def serve():
            while not self.stopped.is_set():
                try: stream,_=self.socket.accept()
                except socket.timeout: continue
                except OSError: break
                threading.Thread(target=serve_one,args=(stream,),daemon=True).start()
        self.thread=threading.Thread(target=serve,daemon=True); self.thread.start(); self.addCleanup(self.close)

    def close(self):
        self.stopped.set(); self.socket.close()
        for transport in self.transports: transport.close()
        self.thread.join(timeout=2)

    def client(self,host=None):
        return bootstrap.PinnedSSH({'id':'node-test','ssh_entry_port':self.port},{'op':'a'*32},
            {'password':'','host_key':host or self.host.get_name()+' '+self.host.get_base64()},
            self.root/'private space',identity_file=self.identity,run=self.run_ssh)

    @unittest.skipUnless(shutil.which('ssh-keyscan'),'OpenSSH ssh-keyscan is unavailable')
    def test_observation_uses_a_real_ssh_handshake_without_login_or_stored_trust(self):
        result=bootstrap.observe_host_key({'ssh_entry_port':self.port})
        self.assertEqual(result['host_key'],self.host.get_name()+' '+self.host.get_base64())
        self.assertFalse(result['trusted']);self.assertTrue(result['observed'])
        self.assertEqual(self.authenticated,[])
        self.assertEqual(self.commands,[])

    def run_ssh(self,*args,**kwargs):
        result=subprocess.run(*args,**kwargs)
        # Only disposable fixture stderr is retained. Production deliberately
        # returns generic failures without reflecting credentials/profiles.
        self.ssh_diagnostics.append(result.stderr.decode('utf-8','replace'))
        return result

    def successful_install(self,client,payload):
        try: client.install(payload)
        except OSError as error:
            self.fail('Loopback OpenSSH fixture failed: '+repr(self.ssh_diagnostics)+': '+str(error))

    def test_real_openssh_verifies_host_key_authenticates_and_transmits_profile_on_stdin(self):
        value=b'private-profile-data\n'
        self.successful_install(self.client(),value)
        self.assertTrue(self.authenticated)
        self.assertEqual(self.inputs,[b'',value])
        self.assertEqual(len(self.commands),2)
        self.assertNotIn('private-profile-data',str(self.commands))

    def test_real_openssh_accepts_a_staging_path_without_spaces_too(self):
        client=self.client();client.directory=self.root/'private'
        self.successful_install(client,b'profile-without-space-in-staging-path')
        self.assertEqual(self.inputs,[b'',b'profile-without-space-in-staging-path'])

    def test_wrong_host_key_is_rejected_before_user_auth_or_profile_transfer(self):
        other=Ed25519PrivateKey.generate().public_key().public_bytes(serialization.Encoding.OpenSSH,serialization.PublicFormat.OpenSSH).decode()
        with self.assertRaises(OSError): self.client(other).install(b'never-transfer-this-profile')
        self.assertEqual(self.authenticated,[]); self.assertEqual(self.inputs,[]); self.assertEqual(self.commands,[])

    @unittest.skipIf(os.name=='nt','Password helper runs in the Linux VPS worker')
    def test_linux_askpass_uses_private_file_and_authenticates_without_a_terminal(self):
        client=bootstrap.PinnedSSH({'id':'node-test','ssh_entry_port':self.port},{'op':'a'*32},
            {'password':self.password_fixture,'host_key':self.host.get_name()+' '+self.host.get_base64()},self.root/'private space',run=self.run_ssh)
        self.successful_install(client,b'profile-over-password-SSH')
        self.assertIn('password:root',self.authenticated)
        self.assertEqual(self.inputs,[b'',b'profile-over-password-SSH'])

    @unittest.skipIf(os.name=='nt','Password helper runs in the Linux VPS worker')
    def test_linux_wrong_password_cannot_transfer_a_profile(self):
        client=bootstrap.PinnedSSH({'id':'node-test','ssh_entry_port':self.port},{'op':'a'*32},
            {'password':'wrong fixture password','host_key':self.host.get_name()+' '+self.host.get_base64()},self.root/'private space')
        with self.assertRaises(OSError): client.install(b'never-send-profile')
        self.assertEqual(self.inputs,[]); self.assertEqual(self.commands,[])

    @unittest.skipUnless(os.name=='posix' and getattr(os,'geteuid',lambda:-1)()==0,'Real noexec mount needs Linux root VM')
    def test_password_authentication_works_with_noexec_runtime_without_changing_the_mount(self):
        runtime=self.root/'runtime-noexec';runtime.mkdir()
        mounted=subprocess.run(['mount','-t','tmpfs','-o','noexec,nosuid,nodev,size=1m','tmpfs',str(runtime)],capture_output=True,timeout=10)
        if mounted.returncode:self.skipTest('Disposable guest does not permit tmpfs mounts')
        try:
            blocked=runtime/'must-not-execute';blocked.write_bytes(b'#!/bin/sh\nexit 0\n');blocked.chmod(0o700)
            with self.assertRaises(PermissionError):subprocess.run([str(blocked)],capture_output=True,timeout=3)
            client=bootstrap.PinnedSSH({'id':'node-test','ssh_entry_port':self.port},{'op':'a'*32},
                {'password':self.password_fixture,'host_key':self.host.get_name()+' '+self.host.get_base64()},runtime/'private',run=self.run_ssh)
            self.successful_install(client,b'profile-through-noexec-runtime')
            self.assertEqual(self.inputs,[b'',b'profile-through-noexec-runtime'])
            with self.assertRaises(PermissionError):subprocess.run([str(blocked)],capture_output=True,timeout=3)
        finally:subprocess.run(['umount',str(runtime)],check=True,capture_output=True,timeout=10)


if __name__=='__main__': unittest.main()
