"""Local migration helpers: actual crypto/files, disposable services and roots."""
import datetime as dt
from contextlib import closing
import hashlib
import base64
import http.server
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import socketserver
import sqlite3
import sys
import tempfile
import unittest
import threading
import time
from unittest import mock
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.x509.oid import NameOID

ROOT = Path(__file__).resolve().parents[1]
GIT = Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Git/usr/bin'
if os.name=='nt': os.environ['PATH']=str(GIT)+os.pathsep+os.environ['PATH']
SH = str(GIT/'sh.exe') if os.name=='nt' else shutil.which('sh')

def embedded(file, variable):
    return (ROOT/file).read_text(encoding='utf-8').split('$'+variable+" = @'\n",1)[1].split("\n'@",1)[0]

class TlsPreparationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.ns={'__name__':'tls_fixture'}
        exec(embedded('vps/prepare-security-tls.ps1','RemoteTool'),self.ns)
        name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'test CA')])
        now=dt.datetime.now(dt.timezone.utc)
        ca_key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        ca=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-dt.timedelta(days=1)).not_valid_after(now+dt.timedelta(days=7))
            .add_extension(x509.BasicConstraints(ca=True,path_length=None),critical=True).sign(ca_key,hashes.SHA256()))
        key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        leaf=(x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'hub.test')]))
              .issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(now-dt.timedelta(days=1)).not_valid_after(now+dt.timedelta(days=5))
              .add_extension(x509.SubjectAlternativeName([x509.DNSName('hub.test')]),critical=False).sign(ca_key,hashes.SHA256()))
        cert=self.root/'etc/letsencrypt/live/hub.test/fullchain.pem'; cert.parent.mkdir(parents=True)
        cert.write_bytes(leaf.public_bytes(serialization.Encoding.PEM)+ca.public_bytes(serialization.Encoding.PEM))
        cert.with_name('privkey.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        store=self.root/'etc/ssl/certs'; store.mkdir(parents=True)
        ca_file=store/'ca.pem'; ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
        digest=subprocess.run(['openssl','x509','-in',str(ca_file),'-noout','-subject_hash'],check=True,capture_output=True,text=True).stdout.strip()
        (store/(digest+'.0')).write_bytes(ca_file.read_bytes())
        self.env=self.root/'etc/owrt-remote/hub.env'; self.env.parent.mkdir(parents=True)
        self.original=b'CUSTOM_HARDENING=keep\nOWRT_REMOTE_ALLOW_INSECURE_TRANSPORT=1\n'
        self.env.write_bytes(self.original)
        self.config=self.root/'etc/xray/owrt-remote.json'; self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({'inbounds':[{'tag':'owrt-remote-vless','protocol':'vless',
            'streamSettings':{'network':'tcp','security':'none'},'settings':{'clients':[{'id':'preserve'}]}}],
            'routing':{'keep':'unchanged'}}))
        client=mock.Mock(); client.open.return_value=io.BytesIO(b'{"ok":true}')
        self.http=mock.patch.object(self.ns['urllib'].request,'build_opener',return_value=client)
        self.http.start(); self.addCleanup(self.http.stop)
        self.client=client

    def call(self,action):
        self.client.open.return_value=io.BytesIO(b'{"ok":true}')
        with mock.patch('builtins.print'):
            self.ns['configure'](action,'hub.test',self.root)

    def test_check_is_read_only_and_apply_preserves_custom_settings_then_rolls_back(self):
        self.call('Check')
        self.assertEqual(self.env.read_bytes(),self.original)
        self.assertFalse((self.root/'root').exists())
        self.call('Apply')
        value=self.env.read_text()
        self.assertIn('CUSTOM_HARDENING=keep',value)
        self.assertIn('OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT=0',value)
        self.assertIn('OWRT_REMOTE_REVERSE_TLS_SERVER_NAME=hub.test',value)
        hook=self.root/'etc/letsencrypt/renewal-hooks/deploy/owrt-remote-reverse-tls.sh'
        self.assertIn('try-restart',hook.read_text())
        self.call('Rollback')
        self.assertEqual(self.env.read_bytes(),self.original)
        self.assertFalse(hook.exists())

    def test_mismatched_certificate_fails_before_configuration_changes(self):
        cert=self.root/'etc/letsencrypt/live/hub.test'
        other=cert.with_name('wrong.test'); shutil.copytree(cert,other)
        with self.assertRaisesRegex(RuntimeError,'Certificate'):
            self.ns['configure']('Apply','wrong.test',self.root)
        self.assertEqual(self.env.read_bytes(),self.original)

    def test_failed_xray_validation_preserves_working_server_configuration(self):
        source=self.root/'opt/owrt-remote/owrt-remote-hub.py'; source.parent.mkdir(parents=True)
        source.write_text('HUB_SECURITY_REVISION = 1\n')
        config=self.config
        before=config.read_bytes()
        original_run=subprocess.run
        def run(args,**kwargs):
            if args[0]=='openssl': return original_run(args,**kwargs)
            raise subprocess.CalledProcessError(1,args)
        with mock.patch.object(self.ns['subprocess'],'run',side_effect=run),self.assertRaises(subprocess.CalledProcessError):
            self.call('Activate')
        self.assertEqual(config.read_bytes(),before)

    def test_tls_activation_preserves_existing_clients_and_routes(self):
        source=self.root/'opt/owrt-remote/owrt-remote-hub.py'; source.parent.mkdir(parents=True)
        source.write_text('HUB_SECURITY_REVISION = 1\n')
        before=json.loads(self.config.read_bytes())
        original_run=subprocess.run
        def run(args,**kwargs):
            if args[0]=='openssl': return original_run(args,**kwargs)
            return subprocess.CompletedProcess(args,0,b'',b'')
        with mock.patch.object(self.ns['subprocess'],'run',side_effect=run),mock.patch.object(self.ns['time'],'sleep'):
            self.call('Activate')
        after=json.loads(self.config.read_bytes())
        self.assertEqual(after['routing'],before['routing'])
        self.assertEqual(after['inbounds'][0]['settings'],before['inbounds'][0]['settings'])
        self.assertEqual(after['inbounds'][0]['streamSettings']['security'],'tls')


@unittest.skipUnless(SH,'POSIX shell required')
class RouterMigrationTests(unittest.TestCase):
    def execute(self, fail_prepare=False, corrupt=False):
        with tempfile.TemporaryDirectory(prefix='router-migration-') as temp:
            root=Path(temp); stage=root/'tmp/stage'; stage.mkdir(parents=True)
            source={
                'usr/sbin/owrt-remote': '#!/bin/sh\n[ "$1" != prepare-xray ] || [ "${FAIL_PREPARE:-0}" = 0 ]\n',
                'etc/init.d/owrt-remote': '#!/bin/sh\nexit 0\n',
                'usr/lib/owrt-remote/apply-config.sh': '#!/bin/sh\n[ "$1" = --check ] && exit 0\nprintf updated >"$OWRT_SECURITY_TEST_ROOT/etc/config/owrtremote"\n',
                'www/cgi-bin/owrt-remote': '#!/bin/sh\necho new-panel\n'}
            before={}
            for name in (*source,'etc/config/owrtremote','etc/xray/owrt-remote-client.json'):
                target=root/name; target.parent.mkdir(parents=True,exist_ok=True)
                data=b'#!/bin/sh\nexit 0\n' if name in source else b'original private settings'
                target.write_bytes(data); target.chmod(0o755)
                before[name]=data
            lines=['OWRT_ROUTER_UPDATE 1','version 125','release 5']
            for name,text in source.items():
                target=stage/'files'/name; target.parent.mkdir(parents=True,exist_ok=True)
                target.write_text(text,newline='\n')
                lines.append(hashlib.sha256(target.read_bytes()).hexdigest()+' 0755 '+name)
            body=('\n'.join(lines)+'\n').encode(); key=ed25519.Ed25519PrivateKey.generate()
            (stage/'manifest').write_bytes(body); (stage/'manifest.sig').write_bytes(key.sign(body))
            (stage/'panel-update-public-key.pem').write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
            (stage/'config').write_text("uci set owrtremote.main.router_id='main'\n")
            if corrupt: (stage/'files/usr/sbin/owrt-remote').write_bytes(b'bad candidate')
            script=embedded('vps/deploy-router-security.ps1','RemoteScript').replace('__STAGE__',stage.as_posix()).replace('__ACTION__','Install')
            result=subprocess.run([SH,'-s'],input=script,text=True,capture_output=True,timeout=20,
                                  env=dict(os.environ,OWRT_SECURITY_TEST_ROOT=root.as_posix(),FAIL_PREPARE='1' if fail_prepare else '0'))
            if fail_prepare or corrupt:
                self.assertNotEqual(result.returncode,0,result.stderr)
                for name,data in before.items(): self.assertEqual((root/name).read_bytes(),data,name)
            else:
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertIn('ROUTER_SECURITY_INSTALL_OK',result.stdout)
                self.assertEqual((root/'etc/config/owrtremote').read_text(),'updated')
            self.assertFalse(stage.exists())
            self.assertFalse((root/'tmp/owrt-router-security-deploy.lock').exists())

    def test_verified_install_and_backup(self): self.execute()
    def test_prepare_failure_restores_previous_files_and_configuration(self): self.execute(fail_prepare=True)
    def test_corrupt_candidate_never_replaces_files(self): self.execute(corrupt=True)


class ExportAndProbeTests(unittest.TestCase):
    def test_configuration_export_preserves_utf8_and_forces_verified_tls(self):
        source=embedded('vps/deploy-router-security.ps1','ExportTool')
        data="uci set owrtremote.main.router_name='Основной роутер'\n".encode('utf-8')
        with mock.patch.object(Path,'read_bytes',return_value=b'HUB_SECURITY_REVISION=1\n'), \
             mock.patch.object(subprocess,'run',return_value=subprocess.CompletedProcess([],0,data,b'')) as run, \
             mock.patch.object(sys,'argv',['export','main','hub.test']), mock.patch('builtins.print') as output:
            exec(source,{})
        self.assertEqual(base64.b64decode(output.call_args.args[0]),data)
        self.assertEqual(run.call_args.kwargs['env']['OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT'],'0')
        self.assertEqual(run.call_args.kwargs['env']['OWRT_REMOTE_REVERSE_TLS_SERVER_NAME'],'hub.test')

    def test_legacy_hub_cannot_export_shared_credentials(self):
        with mock.patch.object(Path,'read_bytes',return_value=b'APP_NAME="old"\n'), mock.patch.object(subprocess,'run') as run, \
             self.assertRaises(SystemExit):
            exec(embedded('vps/deploy-router-security.ps1','ExportTool'),{})
        run.assert_not_called()

    def test_status_requires_fresh_heartbeat_and_real_http_and_ssh_responses(self):
        class Http(http.server.BaseHTTPRequestHandler):
            def do_GET(self): self.send_response(200); self.end_headers()
            def log_message(self,*args): pass
        class Banner(socketserver.BaseRequestHandler):
            def handle(self): self.request.sendall(b'SSH-2.0-test-fixture\r\n')
        web=http.server.ThreadingHTTPServer(('127.0.0.1',0),Http)
        ssh=socketserver.TCPServer(('127.0.0.1',0),Banner)
        threads=[]
        for server in (web,ssh):
            thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start(); threads.append(thread)
        try:
            with tempfile.TemporaryDirectory() as temp:
                db_path=Path(temp)/'test.db'
                original_connect=sqlite3.connect
                with closing(original_connect(db_path)) as db, db:
                    db.execute('create table routers (id text,entry_port int,ssh_entry_port int,last_seen real,status_json text,deleted_at int)')
                    db.execute('insert into routers values (?,?,?,?,?,0)',('main',web.server_port,ssh.server_address[1],time.time(),'{"xray":"running"}'))
                with mock.patch.object(sqlite3,'connect',side_effect=lambda *a,**k:original_connect(db_path)), \
                     mock.patch.object(sys,'argv',['probe','main']), mock.patch('builtins.print') as output:
                    exec(embedded('vps/test-security-migration.ps1','ProbeTool'),{})
                self.assertTrue(any('ROUTER_TUNNELS_OK' in str(call.args) for call in output.call_args_list))
                with closing(original_connect(db_path)) as db, db: db.execute('update routers set last_seen=0')
                with mock.patch.object(sqlite3,'connect',side_effect=lambda *a,**k:original_connect(db_path)), \
                     mock.patch.object(sys,'argv',['probe','main']), self.assertRaises(SystemExit):
                    exec(embedded('vps/test-security-migration.ps1','ProbeTool'),{})
        finally:
            for server in (web,ssh): server.shutdown(); server.server_close()
            for thread in threads: thread.join(timeout=3)

if __name__=='__main__': unittest.main()
