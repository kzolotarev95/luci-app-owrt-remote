"""Security regression tests; isolated state, no production server access."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import io
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import mock
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


STATE = tempfile.TemporaryDirectory(prefix='security-audit-tests-')
with mock.patch.dict(os.environ, {'OWRT_REMOTE_STATE_DIR': STATE.name}):
    hub = load('security_hub', 'vps/owrt-remote-hub.py')
release = load('security_release', 'vps/hub_release.py')
maintenance = load('security_maintenance', 'vps/log-maintenance.py')
imports = load('security_import', 'vps/hub_import.py')
SH = str(Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin/sh.exe') if os.name == 'nt' else shutil.which('sh')
if os.name == 'nt':
    os.environ['PATH'] = str(Path(SH).parent) + os.pathsep + os.environ['PATH']


class SecurityTests(unittest.TestCase):
    def test_scoped_credentials_never_reuse_the_previously_shared_master(self):
        with tempfile.TemporaryDirectory() as directory:
            secret = Path(directory) / 'agent-credentials-v2.key'
            with mock.patch.object(hub, 'AGENT_CREDENTIAL_SECRET_FILE', secret), mock.patch.object(hub, 'ensure_state'), \
                 mock.patch.dict(os.environ, {'OWRT_REMOTE_AGENT_TOKEN': 'old-shared-secret'}):
                master = hub.agent_token()
                self.assertNotEqual(master, 'old-shared-secret')
                self.assertEqual(master, hub.agent_token())
                self.assertEqual(secret.read_text().strip(), master)

    def test_first_login_initializes_once_without_recursive_password_hashing(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with mock.patch.object(hub, 'STATE_DIR', state), mock.patch.object(hub, 'AUTH_FILE', state / 'auth.json'), \
                 mock.patch.object(hub, 'ensure_state'), mock.patch.dict(os.environ, {}, clear=True):
                auth = hub.load_auth()
                self.assertEqual(auth['username'], 'admin')
                self.assertTrue((state / 'auth.json').exists())
                password = (state / 'hub-login.txt').read_text().split('password: ', 1)[1].strip()
                self.assertGreaterEqual(len(password), 12)
                self.assertEqual(hub.load_auth(), auth)

    def test_static_cookie_does_not_authorize_and_password_policy_is_12(self):
        self.assertFalse(hasattr(hub.Handler, 'legacy_admin_ok'))
        handler = object.__new__(hub.Handler)
        with mock.patch.object(handler, 'current_hub_session', return_value=None):
            self.assertFalse(handler.admin_ok())
        self.assertEqual(hub.MIN_PASSWORD_LENGTH, 12)
        with self.assertRaises(ValueError):
            hub.save_auth('admin', 'four')

    def test_router_credentials_are_bound_to_router_and_instance(self):
        first = {'id': 'a', 'vless_uuid': 'one'}
        token = hub.router_agent_token(first, 'master')
        self.assertEqual(token, hub.router_agent_token(first, 'master'))
        for row in ({'id': 'b', 'vless_uuid': 'one'}, {'id': 'a', 'vless_uuid': 'two'}):
            self.assertNotEqual(token, hub.router_agent_token(row, 'master'))
        self.assertNotEqual(token, 'master')

    def test_agent_auth_cannot_cross_router_or_use_master_token(self):
        rows={name:{'id':name,'vless_uuid':name+'-identity','deleted_at':0} for name in ('a','b')}
        handler=object.__new__(hub.Handler)
        handler.server=SimpleNamespace(app=SimpleNamespace(agent_token='master',conn=lambda:nullcontext(None)))
        handler.headers={'Authorization':'Bearer '+hub.router_agent_token(rows['a'],'master')}
        with mock.patch.object(hub,'get_router',side_effect=lambda conn,ident:rows.get(ident)):
            self.assertTrue(handler.agent_ok({'id':'a'}))
            self.assertFalse(handler.agent_ok({'id':'b'}))
            self.assertFalse(handler.agent_ok({'id':'unknown'}))
            handler.headers={'Authorization':'Bearer master'}
            self.assertFalse(handler.agent_ok({'id':'a'}))

    def test_tls_is_default_and_plain_requires_explicit_flag(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(hub.client_transport_settings('hub.example')['security'], 'tls')
            self.assertFalse(hub.client_transport_settings('hub.example')['tlsSettings']['allowInsecure'])
            with mock.patch.object(hub.Path, 'is_file', return_value=False), self.assertRaises(ValueError):
                hub.server_transport_settings()
        with mock.patch.dict(os.environ, {'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT':'1'}):
            with self.assertRaises(ValueError): hub.server_transport_settings('none')
        with mock.patch.dict(os.environ, {'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME': 'hub.example'}, clear=True):
            self.assertEqual(hub.client_transport_settings('192.0.2.1')['tlsSettings']['serverName'], 'hub.example')

    def test_missing_reverse_tls_certificate_names_files_and_fix(self):
        # rc=3's upstream cause «Нужен сертификат reverse TLS» must tell the
        # operator exactly which file is missing and how to fix it, while the
        # mandatory check stays in place.
        with mock.patch.dict(os.environ, {
                'OWRT_REMOTE_REVERSE_TLS_CERT': '/tmp/missing-cert.pem',
                'OWRT_REMOTE_REVERSE_TLS_KEY': '/tmp/missing-key.pem'}, clear=True):
            with self.assertRaises(ValueError) as error:
                hub.server_transport_settings()
        message = str(error.exception)
        self.assertIn('сертификат /tmp/missing-cert.pem', message)
        self.assertIn('приватный ключ /tmp/missing-key.pem', message)
        self.assertIn('OWRT_REMOTE_REVERSE_TLS_CERT', message)
        self.assertIn('OWRT_REMOTE_REVERSE_TLS_KEY', message)
        self.assertIn('hub.env', message)

    def test_third_party_logrotate_rules_remain_verbatim_and_never_enter_pruning(self):
        custom = '/etc/csqtt/csqtt.log {\n weekly\n rotate 30\n copytruncate\n}\n'
        generated, paths = maintenance.retention_config(custom)
        self.assertEqual(generated, custom)
        self.assertEqual(paths, [])
        with mock.patch.dict(os.environ, {'OWRT_REMOTE_LOG_RETENTION_DAYS':'14'}):
            generated, paths = maintenance.retention_config('/var/log/syslog {\n missingok\n}\n')
        self.assertEqual(paths, ['/var/log/syslog'])
        self.assertIn('rotate 14', generated)
        self.assertIn('maxage 14', generated)

    def test_csv_rejects_duplicates_secrets_and_invalid_ports(self):
        self.assertEqual(len(imports.parse_routers('id,name\na,First\nb,Second\n')), 2)
        for value in ('id,name\na,A\na,B\n', 'id,password\na,secret\n', 'id,ssh_port\na,0\n'):
            with self.assertRaises(ValueError):
                imports.parse_routers(value)

    def test_signature_hashes_and_wrong_key_are_checked_with_real_openssl(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            key = Ed25519PrivateKey.generate()
            public = path / 'public.pem'
            public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
            files = {name: ('data ' + name).encode() for name in release.FILES}
            body = json.dumps({'schema':1, 'sequence':1, 'files':{name:{'size':len(data), 'sha256':hashlib.sha256(data).hexdigest()} for name,data in files.items()}}).encode()
            info = release.verify(body, key.sign(body), public)
            release.verify_files(info, files)
            with self.assertRaises(ValueError):
                release.verify(body+b' ', key.sign(body), public)
            changed = dict(files); changed['mobile_api.py'] += b'bad'
            with self.assertRaises(ValueError):
                release.verify_files(info, changed)

    def test_signed_download_uses_release_assets_and_rejects_replay_and_tampering(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); key=Ed25519PrivateKey.generate(); public=root/'public.pem'
            public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
            files={name:('signed '+name).encode() for name in release.FILES}
            manifest=json.dumps({'schema':1,'sequence':2010003,'files':{name:{'size':len(data),'sha256':hashlib.sha256(data).hexdigest()} for name,data in files.items()}}).encode()
            assets={**files,'hub-release.json':manifest,'hub-release.sig':key.sign(manifest)}
            def fetch(request,**kwargs):
                value=io.BytesIO(assets[request.full_url.rsplit('/',1)[-1]])
                value.geturl=lambda:request.full_url
                return value
            with mock.patch.object(release.urllib.request,'urlopen',side_effect=fetch):
                self.assertEqual(release.download(public_key=public,minimum_sequence=2010003)[0],files)
                with self.assertRaises(ValueError): release.download(public_key=public,minimum_sequence=2010004)
                assets['mobile_api.py']+=b'bad'
                with self.assertRaises(ValueError): release.download(public_key=public)

    def test_download_rejects_retired_v125_r9_release(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); key=Ed25519PrivateKey.generate(); public=root/'public.pem'
            public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
            files={name:('signed '+name).encode() for name in release.FILES}
            manifest=json.dumps({'schema':1,'sequence':1250009,'files':{name:{'size':len(data),'sha256':hashlib.sha256(data).hexdigest()} for name,data in files.items()}}).encode()
            assets={**files,'hub-release.json':manifest,'hub-release.sig':key.sign(manifest)}
            def fetch(request,**kwargs):
                value=io.BytesIO(assets[request.full_url.rsplit('/',1)[-1]])
                value.geturl=lambda:request.full_url
                return value
            with mock.patch.object(release.urllib.request,'urlopen',side_effect=fetch):
                with self.assertRaisesRegex(ValueError,'снят с канала'):
                    release.download(public_key=public)

    def test_rollback_baseline_rejects_old_legacy_function(self):
        self.assertTrue(hub.hub_security_baseline((ROOT/'vps/owrt-remote-hub.py').read_bytes()))
        self.assertFalse(hub.hub_security_baseline(b'MIN_PASSWORD_LENGTH=4\nHUB_SECURITY_REVISION=0\n'))
        self.assertFalse(hub.hub_security_baseline(b'MIN_PASSWORD_LENGTH=12\nHUB_SECURITY_REVISION=1\ndef legacy_admin_ok(): pass\n'))

    def test_shipped_xray_catalog_signature_is_valid(self):
        root=ROOT/'files/etc/owrt-remote'
        result=subprocess.run(['openssl','pkeyutl','-verify','-pubin','-inkey',str(root/'xray-update-public-key.pem'),
            '-rawin','-in',str(root/'xray-trusted-catalog'),'-sigfile',str(root/'xray-trusted-catalog.sig')],capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual((root/'xray-update-public-key.pem').read_bytes(),(ROOT/'vps/update-public-key.pem').read_bytes())

    def test_signed_worker_rechecks_signature_and_restores_current_safe_snapshot(self):
        original_run=subprocess.run
        for healthy in (True,False):
            with self.subTest(healthy=healthy), tempfile.TemporaryDirectory() as temp:
                root=Path(temp); state=root/'update'; state.mkdir()
                source=(ROOT/'vps/owrt-remote-hub.py').read_bytes()
                candidate=source+b'\n# signed worker fixture\n'
                target=root/'owrt-remote-hub.py'; target.write_bytes(source)
                key=Ed25519PrivateKey.generate()
                (root/'update-public-key.pem').write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
                files={'owrt-remote-hub.py':candidate}
                for name in release.FILES:
                    if name!='owrt-remote-hub.py':
                        files[name]=(ROOT/'vps'/name).read_bytes()
                        (root/name).write_bytes(files[name])
                        (state/('candidate-'+name)).write_bytes(files[name])
                body=json.dumps({'schema':1,'sequence':2010003,'files':{name:{'size':len(data),'sha256':hashlib.sha256(data).hexdigest()} for name,data in files.items()}}).encode()
                (state/'release.json').write_bytes(body); (state/'release.sig').write_bytes(key.sign(body))
                (state/'candidate.py').write_bytes(candidate)
                ident='a'*32
                job={'id':ident,'status':'starting','revision':hashlib.sha256(candidate).hexdigest(),
                     'previous_revision':hashlib.sha256(source).hexdigest(),'health_url':'http://127.0.0.1/health'}
                hub.hub_update_state(state,job)
                def run(args,**kwargs):
                    if args[0]=='systemctl': return subprocess.CompletedProcess(args,0,b'',b'')
                    return original_run(args,**kwargs)
                with mock.patch.object(hub,'APP_DIR',root), mock.patch.object(hub,'signed_release_module',return_value=release), \
                     mock.patch.object(hub,'hub_update_lock',return_value=nullcontext()), mock.patch.object(hub.time,'sleep'), \
                     mock.patch.object(hub,'hub_install_log_maintenance'), mock.patch.object(hub,'hub_rollback_log_maintenance'), \
                     mock.patch.object(hub,'hub_prune_log_maintenance_backups'), mock.patch.object(hub.subprocess,'run',side_effect=run), \
                     mock.patch.object(hub,'hub_update_health',side_effect=[True,healthy,True]):
                    self.assertEqual(hub.run_hub_update_worker(ident,state,target),0 if healthy else 1)
                self.assertEqual(target.read_bytes(),candidate if healthy else source)
                self.assertEqual(hub.hub_update_state(state)['status'],'succeeded' if healthy else 'failed')

    @unittest.skipUnless(SH, 'POSIX shell required')
    def test_pasted_shell_never_executes_and_quoted_uci_values_are_data(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp); block = path / 'block'
            env = dict(os.environ, TMPDIR=path.as_posix())
            block.write_text("uci set owrtremote.main.router_name='$(touch /tmp/not-allowed); quote'\nuci commit owrtremote\n", newline='\n')
            result = subprocess.run([SH, str(ROOT/'files/usr/lib/owrt-remote/apply-config.sh'), '--check', str(block)], env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            for attack in ('touch /tmp/not-allowed\n', "uci set owrtremote.main.router_name='ok'; touch /tmp/not-allowed\n", 'uci set owrtremote.main.router_name=$(id)\n'):
                block.write_text(attack, newline='\n')
                result = subprocess.run([SH, str(ROOT/'files/usr/lib/owrt-remote/apply-config.sh'), '--check', str(block)], env=env, capture_output=True)
                self.assertNotEqual(result.returncode, 0)


if __name__ == '__main__':
    unittest.main()
