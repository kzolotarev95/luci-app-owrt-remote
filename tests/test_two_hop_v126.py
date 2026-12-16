"""Hop 2 (v125-r9 -> v126-r10) signed update preserves login, DB and heartbeat.

Runs the real v125-r9 signed updater against a v126-r10 release, then loads the
installed v126-r10 Hub with the SAME state directory and confirms, over real
loopback HTTP: the previous owner can still create a session, the control router
record survives, and the same test router delivers a fresh heartbeat.

Files are packaged under fixtures/ by the disposable VM harness. The release is
signed in-test with a throwaway Ed25519 key; the public key is installed as
update-public-key.pem exactly as the production verifier expects.
"""
import base64
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from contextlib import nullcontext
from types import SimpleNamespace

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]

V125R9 = 'fd2afe1'
V126R10 = 'c461dfc'
FILES = ('owrt-remote-hub.py', 'mobile_api.py', 'log-maintenance.py', 'router-models.json',
         'hub_import.py', 'hub_fleet_migration.py', 'hub_fleet_api.py', 'hub_fleet_driver.py',
         'hub_fleet_bootstrap.py')


def fixture_bytes(label, name):
    path = ROOT / 'fixtures' / label / name
    if path.is_file():
        return path.read_bytes()
    git_env = dict(os.environ, GIT_CONFIG_COUNT='0')
    return subprocess.check_output(['git', 'show', label + ':vps/' + name], cwd=ROOT, env=git_env)


class TwoHopV126Tests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        if os.name == 'nt' and not __import__('shutil').which('openssl'):
            git_bin = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin'
            patch = mock.patch.dict(os.environ, {'PATH': str(git_bin) + os.pathsep + os.environ.get('PATH', '')})
            patch.start()
            self.addCleanup(patch.stop)
        self.temp = tempfile.TemporaryDirectory(prefix='two-hop-v126-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.app = self.root / 'app'
        self.state = self.root / 'state'
        self.app.mkdir()
        self.state.mkdir()
        # Installed v125-r9 code plus the pinned verifier and release key.
        for name in FILES:
            (self.app / name).write_bytes(fixture_bytes(V125R9, name))
        (self.app / 'hub_release.py').write_bytes(fixture_bytes(V125R9, 'hub_release.py'))
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        (self.app / 'update-public-key.pem').write_bytes(self.public)
        # Durable state: control router, owner auth and the shared agent token.
        self.env = {'OWRT_REMOTE_STATE_DIR': str(self.state), 'OWRT_REMOTE_AGENT_TOKEN': 'shared-test',
                    'OWRT_REMOTE_PUBLIC_URL': 'https://hub.test'}
        old = self.load_hub(self.app / 'owrt-remote-hub.py', 'installed_v125_for_v126')
        with old.App(self.state / 'hub.db', 'session-fixture', 'shared-test', 'https://hub.test').conn() as conn:
            old.upsert_router(conn, {'id': 'main', 'name': 'Control router', 'vps_host': 'hub.test'})
            conn.execute("update routers set last_seen=1, notes='preserve-me', vless_uuid='old-uuid-main'")
        old.write_json_private(old.AUTH_FILE, {'username': 'owner', 'password_hash': 'unused'})
        old.save_sessions([])
        self.old = old
        # Signed v126-r10 release from the pinned commit.
        self.bundle = self.root / 'bundle'
        self.bundle.mkdir()
        self.info, self.files = self.build_release()
        for name, data in self.files.items():
            (self.bundle / name).write_bytes(data)
        (self.bundle / 'hub-release.json').write_bytes(self.manifest)
        (self.bundle / 'hub-release.sig').write_bytes(self.signature)

    def load_hub(self, path, name):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        with mock.patch.dict(os.environ, self.env):
            spec.loader.exec_module(module)
        return module

    def build_release(self):
        files = {name: fixture_bytes(V126R10, name) for name in FILES}
        info = {'schema': 1, 'sequence': 1260001, 'source_revision': 'c' * 40,
                'files': {name: {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
                          for name, data in files.items()}}
        self.manifest = json.dumps(info, sort_keys=True).encode()
        self.signature = self.key.sign(self.manifest)
        return info, files

    def prepare(self):
        spec = importlib.util.spec_from_file_location('two_hop_installer', ROOT / 'scripts/install-hub-v126.py')
        installer = importlib.util.module_from_spec(spec)
        sys.modules['two_hop_installer'] = installer
        spec.loader.exec_module(installer)
        with mock.patch.object(installer, 'APP', self.app):
            return installer.prepare(self.old, self.bundle)

    def test_hop2_preserves_login_control_record_and_heartbeat(self):
        manager, files, info = self.prepare()

        real_run = self.old.subprocess.run

        def run(args, *pos, **kwargs):
            if Path(args[0]).name in ('systemctl', 'systemd-run'):
                return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')
            return real_run(args, *pos, **kwargs)

        with mock.patch.object(self.old, 'hub_update_lock', side_effect=lambda *a, **k: nullcontext()), \
             mock.patch.object(self.old, 'hub_install_log_maintenance'), \
             mock.patch.object(self.old, 'hub_prune_log_maintenance_backups'), \
             mock.patch.object(self.old, 'hub_update_health', return_value=True), \
             mock.patch.object(self.old.subprocess, 'run', side_effect=run), \
             mock.patch.object(self.old.time, 'sleep'):
            job = manager.start(manager.remote_revision)
            result = self.old.run_hub_update_worker(job['id'], manager.directory, manager.target)
        self.assertEqual(result, 0, self.old.hub_update_state(manager.directory))
        self.assertEqual(self.old.hub_update_trust(manager.directory)['sequence'], 1260001)
        for name, data in files.items():
            self.assertEqual((self.app / name).read_bytes(), data, name)

        # Reload the installed v126-r10 Hub against the SAME durable state.
        hub = self.load_hub(self.app / 'owrt-remote-hub.py', 'installed_v126_after_hop2')
        app = hub.App(self.state / 'hub.db', 'session-fixture', 'shared-test', 'https://hub.test')
        with app.conn() as conn:
            row = hub.get_router(conn, 'main')
            self.assertIsNotNone(row, 'control router record lost')
            self.assertEqual(row['notes'], 'preserve-me')
        auth = (hub.read_json_file(hub.AUTH_FILE, {}) if hasattr(hub, 'read_json_file')
                else json.loads(hub.AUTH_FILE.read_bytes()))
        self.assertEqual(auth.get('username'), 'owner')

        class Quiet(hub.Handler):
            def log_message(self, *args):
                pass

        server = hub.HubHTTPServer(('127.0.0.1', 0), Quiet)
        server.app = app
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(3)))

        # Login: the previous owner still receives a working session.
        with mock.patch.object(hub.secrets, 'token_urlsafe', return_value='hop2-session'):
            hub.make_hub_session('owner', '127.0.0.1', '')

        def call(path, payload=None, cookie=True, bearer=None):
            headers = {}
            if cookie:
                headers['Cookie'] = 'owrt_remote_session=hop2-session'
            if bearer is not None:
                headers['Authorization'] = 'Bearer ' + bearer
            raw = json.dumps(payload).encode() if payload is not None else None
            if raw is not None:
                headers['Content-Type'] = 'application/json'
            client = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)
            try:
                client.request('GET' if payload is None else 'POST', path, raw, headers)
                response = client.getresponse()
                body = response.read(262144)
                return response.status, json.loads(body) if body else {}
            finally:
                client.close()

        status, data = call('/api/routers')
        self.assertEqual(status, 200, data)
        routers = data.get('routers', data) if isinstance(data, dict) else data
        self.assertTrue(any(r.get('id') == 'main' for r in routers),
                        'control record absent from the owner dashboard: ' + json.dumps(data)[:200])

        # Fresh heartbeat from the same test router.
        token = hub.router_agent_token(row, app.agent_token)
        before = float(row['last_seen'] or 0)
        status, data = call('/api/heartbeat', {'id': 'main', 'xray': 'running', 'xray_control': 1},
                            cookie=False, bearer=token)
        self.assertEqual(status, 200, data)
        with app.conn() as conn:
            after = float(hub.get_router(conn, 'main')['last_seen'] or 0)
        self.assertGreater(after, before, 'heartbeat did not refresh last_seen')


if __name__ == '__main__':
    unittest.main()
