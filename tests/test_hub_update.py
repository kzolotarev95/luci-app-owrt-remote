"""Panel self-update: source isolation, validation, restart recovery and owner-only API."""
from contextlib import nullcontext
import ast
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock
from types import SimpleNamespace
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
STATE = tempfile.TemporaryDirectory(prefix='hub-update-tests-')
spec = importlib.util.spec_from_file_location('self_update_hub', ROOT / 'vps/owrt-remote-hub.py')
hub = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = hub
with mock.patch.dict(os.environ, {'OWRT_REMOTE_STATE_DIR': STATE.name}):
    spec.loader.exec_module(hub)
SOURCE = (ROOT / 'vps/owrt-remote-hub.py').read_bytes()
NEW = SOURCE + b'\n# update test build\n'
CURRENT_VERSION = int(hub.HUB_LOADED_VERSION[1:])


def versioned_source(version):
    return re.sub(rb'(appBannerVersion[^>]*>)v[0-9]+',
                  lambda match: match[1] + ('v' + str(version)).encode('ascii'),
                  SOURCE, count=1)


def released_source(release, source=SOURCE):
    return re.sub(rb'(?m)^HUB_PACKAGE_RELEASE = [0-9]+\r?\n',
                  b'' if release is None else ('HUB_PACKAGE_RELEASE = ' + str(release) + '\n').encode(),
                  source, count=1)


def without_mobile_payload(source=SOURCE, names=None):
    names = names or {'HUB_MOBILE_API_SHA256', 'HUB_MOBILE_API_BUNDLE'}
    lines = source.splitlines(keepends=True)
    for node in reversed(ast.parse(source).body):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id in names):
            del lines[node.lineno - 1:node.end_lineno]
    return b''.join(lines)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=STATE.name)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.target = self.root / 'hub.py'
        self.target.write_bytes(SOURCE)
        self.directory = self.root / 'update'
        self.directory.mkdir()
        self.manager = hub.HubUpdateManager(self.target, self.directory)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(hub, 'hub_update_lock', side_effect=lambda *a, **k: nullcontext()).start()
        self.install_logs = mock.patch.object(hub, 'hub_install_log_maintenance').start()
        self.rollback_logs = mock.patch.object(hub, 'hub_rollback_log_maintenance').start()
        self.bootstrap_logs = mock.patch.object(hub, 'hub_run_log_maintenance_unit').start()
        mock.patch.object(hub, 'hub_prune_log_maintenance_backups').start()
        mock.patch.object(hub, 'hub_update_health', return_value=True).start()
        # Transaction fixtures now use a genuinely signed multi-file release.
        # Network/signature transport is separately exercised with real OpenSSL
        # in test_security_revision; systemctl is mocked only in this suite.
        self.signing_key = Ed25519PrivateKey.generate()
        spec = importlib.util.spec_from_file_location('update_test_release', ROOT / 'vps/hub_release.py')
        verifier = importlib.util.module_from_spec(spec); spec.loader.exec_module(verifier)
        self.release_files = {}
        for name in verifier.FILES:
            if name != 'owrt-remote-hub.py':
                self.release_files[name] = (ROOT / 'vps' / name).read_bytes()
                self.target.with_name(name).write_bytes(self.release_files[name])
        def verify(body, signature, public_key):
            self.signing_key.public_key().verify(signature, body)
            return json.loads(body)
        mock.patch.object(hub, 'signed_release_module', return_value=SimpleNamespace(
            verify=verify, verify_files=verifier.verify_files,
            RETIRED_LEGACY_SEQUENCE=verifier.RETIRED_LEGACY_SEQUENCE)).start()
        def candidate(manager, revision=''):
            request = hub.urllib.request.Request(manager.source + '/vps/owrt-remote-hub.py')
            with hub.urllib.request.urlopen(request, timeout=15) as response:
                if not response.geturl().startswith('https://'):
                    raise ValueError('HTTPS required')
                data = response.read(hub.HUB_UPDATE_LIMIT + 1)
            files = {**self.release_files, 'owrt-remote-hub.py': data}
            sequence = hub.hub_update_sequence(data)
            body = json.dumps({'schema':1, 'sequence':sequence, 'files':{name:{'size':len(value),
                'sha256':hashlib.sha256(value).hexdigest()} for name,value in files.items()}}).encode()
            manager.signed_release = (files, body, self.signing_key.sign(body), json.loads(body))
            return data
        mock.patch.object(hub.HubUpdateManager, 'fetch_candidate', candidate).start()

    def response(self, data=NEW, url=None):
        response = io.BytesIO(data)
        response.geturl = lambda: url or self.manager.source + '/vps/owrt-remote-hub.py'
        return response

    def prepare(self):
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response()):
            self.manager._check()
        with mock.patch.object(hub.subprocess, 'run'):
            return self.manager.start(hashlib.sha256(NEW).hexdigest())

    def stage_signed_source(self, data):
        (self.directory / 'candidate.py').write_bytes(data)
        body = json.loads((self.directory / 'release.json').read_bytes())
        body['files']['owrt-remote-hub.py'] = {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
        encoded = json.dumps(body).encode()
        (self.directory / 'release.json').write_bytes(encoded)
        (self.directory / 'release.sig').write_bytes(self.signing_key.sign(encoded))

    def test_default_sources_are_the_standalone_repository(self):
        # The Hub must never fall back to the upstream account: install
        # snippets and the signed release channel are served from the
        # standalone repository that publishes this branch.
        self.assertEqual(hub.RAW_REPO_BASE,
                         'https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main')
        self.assertEqual(self.manager.source,
                         'https://github.com/kzolotarev95/luci-app-owrt-remote/releases/latest/download')
        self.assertNotIn('Blackorange0110', hub.RAW_REPO_BASE + self.manager.source)
        self.assertNotIn('Blackorange0110', (ROOT / 'files/usr/lib/owrt-remote/panel-update.sh').read_text(encoding='utf-8'))

    def test_check_uses_own_repository_even_when_version_is_unchanged(self):
        for source in ('https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main',
                       'https://gitverse.ru/api/repos/kzolotarev95/luci-app-owrt-remote/raw/branch/main'):
            self.manager.source = source
            with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response()) as fetch:
                self.manager._check()
            calls = [call.args[0].full_url for call in fetch.call_args_list]
            self.assertIn(source + '/vps/owrt-remote-hub.py', calls)
            data = self.manager.snapshot()
            self.assertTrue(data['available'])
            self.assertEqual(data['remote_version'], hub.HUB_LOADED_VERSION)
            self.assertEqual(data['remote_revision'], hashlib.sha256(NEW).hexdigest())
        self.assertEqual(self.target.read_bytes(), SOURCE)

    def test_author_notes_are_shown_for_each_candidate_build(self):
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(SOURCE)):
            self.manager._check()
        state = self.manager.snapshot()
        self.assertEqual(state['remote_notes'], hub.HUB_LOADED_NOTES)
        self.assertFalse(state['available'])

        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(SOURCE.replace(b'HUB_UPDATE_NOTES = (', b'HUB_UPDATE_NOTES_REMOVED = ('))):
            self.manager._check()
        state = self.manager.snapshot()
        self.assertTrue(state['available'])
        self.assertEqual(state['remote_notes'], '')

    def test_unchanged_source_is_current_and_errors_do_not_offer_update(self):
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(SOURCE)):
            self.manager._check()
        self.assertFalse(self.manager.snapshot()['available'])
        for response in (b'<html>502 Bad Gateway</html>', b'X' * (hub.HUB_UPDATE_LIMIT + 1), SOURCE + b'\nif broken\n'):
            with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(response)):
                self.manager._check()
            data = self.manager.snapshot()
            self.assertTrue(data['error'])
            self.assertFalse(data['available'])
        self.assertEqual(self.target.read_bytes(), SOURCE)

    def test_older_published_version_is_not_offered_and_stale_start_is_rejected(self):
        older = versioned_source(CURRENT_VERSION - 1)
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(older)):
            self.manager._check()
        state = self.manager.snapshot()
        self.assertNotEqual(state['remote_revision'], state['current_revision'])
        self.assertFalse(state['available'])
        self.assertTrue(state['source_older'])
        self.assertFalse(state['error'])
        self.assertEqual(state['current_version'], hub.HUB_LOADED_VERSION)
        self.assertEqual(state['remote_version'], 'v' + str(CURRENT_VERSION - 1))
        with mock.patch.object(hub.subprocess, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'Понижение версии'):
                self.manager.start(state['remote_revision'])
            self.assertFalse(run.called)
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertFalse((self.directory / 'candidate.py').exists())
        self.assertFalse((self.directory / 'job.json').exists())

    def test_older_revision_of_same_version_cannot_replace_local_fix(self):
        installed_release=max(2,hub.HUB_LOADED_RELEASE)
        installed=released_source(installed_release)
        self.target.write_bytes(installed)
        for release in (None, installed_release - 1):
            older = released_source(release)
            with mock.patch.object(hub,'HUB_LOADED_RELEASE',installed_release), mock.patch.object(
                    hub.urllib.request, 'urlopen', return_value=self.response(older+b'\n# old revision candidate\n')):
                self.manager._check()
                state=self.manager.snapshot()
                self.assertEqual(state['current_release'],installed_release)
                self.assertTrue(state['source_older'])
                self.assertFalse(state['available'])
                with mock.patch.object(hub.subprocess,'run') as run:
                    with self.assertRaisesRegex(ValueError,'Понижение версии'):
                        self.manager.start(state['remote_revision'])
                    run.assert_not_called()
        self.assertEqual(self.target.read_bytes(),installed)
        self.install_logs.assert_not_called()
        self.assertFalse((self.directory/'job.json').exists())

    def test_worker_independently_rejects_older_revision_before_changes(self):
        installed=released_source(max(2,hub.HUB_LOADED_RELEASE))
        for release in (None,max(2,hub.HUB_LOADED_RELEASE)-1):
            self.target.write_bytes(SOURCE)
            job=self.prepare()
            self.target.write_bytes(installed)
            older=released_source(release)
            self.stage_signed_source(older)
            job.update(revision=hashlib.sha256(older).hexdigest(),previous_revision=hashlib.sha256(installed).hexdigest())
            hub.hub_update_state(self.directory,job)
            with mock.patch.object(hub.time,'sleep'),mock.patch.object(hub.subprocess,'run') as run:
                self.assertEqual(hub.run_hub_update_worker(job['id'],self.directory,self.target),1)
                run.assert_not_called()
            self.assertEqual(self.target.read_bytes(),installed)
            self.assertIn('Понижение версии',hub.hub_update_state(self.directory)['message'])
        self.install_logs.assert_not_called()

    def test_newer_panel_version_with_first_release_can_be_installed(self):
        newer = released_source(None, versioned_source(CURRENT_VERSION + 1))
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(newer)):
            self.manager._check()
        state = self.manager.snapshot()
        self.assertTrue(state['available'])
        self.assertFalse(state['source_older'])
        self.assertEqual(state['remote_release'], 1)
        with mock.patch.object(hub.subprocess, 'run'):
            job = self.manager.start(state['remote_revision'])
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run'), \
                mock.patch.object(hub, 'hub_update_health', return_value=True):
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 0)
        self.assertEqual(self.target.read_bytes(), newer)

    def test_invalid_release_metadata_is_a_check_error(self):
        malformed = released_source('"two"')
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(malformed)):
            self.manager._check()
        state = self.manager.snapshot()
        self.assertIn('Некорректная ревизия', state['error'])
        self.assertFalse(state['available'])
        self.assertIsNone(self.manager.candidate)

    def test_source_without_mobile_api_is_unsupported_not_a_check_failure(self):
        for source in (without_mobile_payload(), without_mobile_payload(versioned_source(CURRENT_VERSION + 1))):
            with self.subTest(version=hub.hub_update_version(source)), \
                    mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(source)):
                self.manager._check()
            state = self.manager.snapshot()
            self.assertTrue(state['checked'])
            self.assertEqual(state['error'], '')
            self.assertTrue(state['source_incompatible'])
            self.assertIn('приложение Android', state['notice'])
            self.assertIn('продолжают работать', state['notice'])
            self.assertFalse(state['available'])
            self.assertIsNone(self.manager.candidate)
            self.assertEqual(state['remote_revision'], hashlib.sha256(source).hexdigest())
            self.assertEqual(state['remote_version'], hub.hub_update_version(source))
            with mock.patch.object(hub.subprocess, 'run') as run:
                with self.assertRaisesRegex(ValueError, 'сборка пропущена'):
                    self.manager.start(state['remote_revision'])
                run.assert_not_called()
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertFalse((self.directory / 'candidate.py').exists())
        self.assertFalse((self.directory / 'job.json').exists())

    def test_check_recovers_when_compatible_build_is_published(self):
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(without_mobile_payload())):
            self.manager._check()
        self.assertTrue(self.manager.snapshot()['source_incompatible'])
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response()):
            self.manager._check()
        state = self.manager.snapshot()
        self.assertFalse(state['source_incompatible'])
        self.assertEqual(state['notice'], '')
        self.assertEqual(state['error'], '')
        self.assertTrue(state['available'])
        with mock.patch.object(hub.subprocess, 'run') as run:
            self.manager.start(state['remote_revision'])
            self.assertTrue(run.called)

    def test_incomplete_or_corrupt_mobile_payload_remains_a_real_error(self):
        sources = [without_mobile_payload(names={'HUB_MOBILE_API_BUNDLE'}),
                   SOURCE.replace(hub.HUB_MOBILE_API_SHA256.encode(), b'0' * 64, 1)]
        for source in sources:
            with self.subTest(source_size=len(source)), \
                    mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(source)):
                self.manager._check()
            state = self.manager.snapshot()
            self.assertTrue(state['error'])
            self.assertFalse(state['source_incompatible'])
            self.assertEqual(state['notice'], '')
            self.assertFalse(state['available'])
            self.assertIsNone(self.manager.candidate)

    def test_worker_rejects_source_without_mobile_api_before_any_changes(self):
        job = self.prepare()
        legacy = without_mobile_payload()
        api = self.target.with_name('mobile_api.py')
        api.write_bytes(b'WORKING_API = True\n')
        (self.directory / 'candidate.py').write_bytes(legacy)
        job.update(revision=hashlib.sha256(legacy).hexdigest())
        hub.hub_update_state(self.directory, job)
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run') as run:
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 1)
            run.assert_not_called()
        self.install_logs.assert_not_called()
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertEqual(api.read_bytes(), b'WORKING_API = True\n')
        self.assertEqual(hub.hub_update_state(self.directory)['status'], 'failed')

    def test_older_mobile_api_is_retained_through_real_confirmed_update(self):
        import base64,zlib
        source=versioned_source(CURRENT_VERSION+1)
        api=hub.hub_mobile_api_payload()[0].replace(b'MOBILE_API_REVISION = 3',b'MOBILE_API_REVISION = 1')
        replacements={'HUB_MOBILE_API_SHA256':hashlib.sha256(api).hexdigest(),'HUB_MOBILE_API_BUNDLE':base64.b64encode(zlib.compress(api,9)).decode()}
        lines=source.splitlines(keepends=True)
        for node in reversed(ast.parse(source).body):
            if isinstance(node,ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0],ast.Name) and node.targets[0].id in replacements:
                name=node.targets[0].id;lines[node.lineno-1:node.end_lineno]=[(name+' = '+repr(replacements[name])+'\n').encode()]
        older=b''.join(lines)
        with mock.patch.object(hub.urllib.request,'urlopen',return_value=self.response(older)):
            self.manager._check()
        state=self.manager.snapshot()
        self.assertEqual(state['error'],'');self.assertTrue(state['available']);self.assertFalse(state['source_incompatible'])
        with mock.patch.object(hub.subprocess,'run'):
            job=self.manager.start(state['remote_revision'])
        with mock.patch.object(hub.time,'sleep'),mock.patch.object(hub.subprocess,'run'),mock.patch.object(hub,'hub_update_health',return_value=True):
            self.assertEqual(hub.run_hub_update_worker(job['id'],self.directory,self.target),0)
        installed=self.target.read_bytes()
        self.assertEqual(hashlib.sha256(installed).hexdigest(),state['remote_revision'])
        self.assertEqual(hub.hub_mobile_api_payload(installed)[0],hub.hub_mobile_api_payload()[0])
        self.assertEqual(hub.hub_update_state(self.directory)['status'],'succeeded')

    def test_newer_version_is_offered_and_installed(self):
        newer = versioned_source(CURRENT_VERSION + 1)
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(newer)):
            self.manager._check()
        self.assertTrue(self.manager.snapshot()['available'])
        self.assertFalse(self.manager.snapshot()['source_older'])
        with mock.patch.object(hub.subprocess, 'run'):
            job = self.manager.start(self.manager.remote_revision)
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run'), \
                mock.patch.object(hub, 'hub_update_health', return_value=True):
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 0)
        self.assertEqual(self.target.read_bytes(), newer)
        self.assertEqual(hub.hub_update_state(self.directory)['status'], 'succeeded')

    def completed_fleet(self):
        # Persisted v125 state is retained as user data, without executing the
        # removed transition coordinator in v126.
        state = self.root / 'installed-state'
        state.mkdir()
        journal = state / 'security-migration/state.json'
        journal.parent.mkdir()
        journal.write_text(json.dumps({'phase':'complete','commit_decided':True,
            'nodes':{'main':{'phase':'confirmed','completed':True}}}))
        patch = mock.patch.object(hub, 'STATE_DIR', state)
        patch.start()
        self.addCleanup(patch.stop)
        with sqlite3.connect(state / 'hub.db') as db:
            db.execute('CREATE TABLE routers (id TEXT PRIMARY KEY, data TEXT)')
            db.execute('INSERT INTO routers VALUES (?, ?)', ('main', json.dumps({
                'id':'main','notes':'Сохранить заметку','group':'Дом',
                'vless_uuid':'individual-http','ssh_vless_uuid':'individual-ssh'})))
        (state / 'agent-credentials-v2.key').write_bytes(os.urandom(32))
        (state / 'agent.token').write_text('fixture-retired-shared-token')
        (state / 'xray.json').write_text(json.dumps({'inbounds':[{'port':8445,
            'streamSettings':{'security':'tls'}}]}))
        before = {path.relative_to(state): path.read_bytes()
                  for path in state.rglob('*') if path.is_file()}
        return state, journal, before

    def test_next_signed_version_preserves_completed_tls_migration_and_router_data(self):
        state, fleet, before = self.completed_fleet()
        newer = released_source(1, versioned_source(CURRENT_VERSION + 1))
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(newer)):
            self.manager._check()
        with mock.patch.object(hub.subprocess, 'run'):
            job = self.manager.start(self.manager.remote_revision)
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run') as run:
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 0)
        self.assertEqual(self.target.read_bytes(), newer)
        self.assertEqual(json.loads(fleet.read_bytes())['phase'], 'complete')
        self.assertEqual({path.relative_to(state): path.read_bytes()
                          for path in state.rglob('*') if path.is_file()}, before)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ['systemctl', 'restart', 'owrt-remote']])

    def test_next_signed_version_failure_keeps_completed_tls_migration(self):
        state, fleet, before = self.completed_fleet()
        job = self.prepare()
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run'), \
                mock.patch.object(hub, 'hub_update_health', side_effect=[True, False, True]):
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 1)
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertEqual(json.loads(fleet.read_bytes())['phase'], 'complete')
        self.assertEqual({path.relative_to(state): path.read_bytes()
                          for path in state.rglob('*') if path.is_file()}, before)
        self.assertEqual(hub.hub_update_state(self.directory)['status'], 'failed')

    def test_worker_rejects_a_downgrade_job_before_replacing_or_restarting(self):
        job = self.prepare()
        older = versioned_source(CURRENT_VERSION - 1)
        self.stage_signed_source(older)
        job.update(revision=hashlib.sha256(older).hexdigest(), version=hub.hub_update_version(older))
        hub.hub_update_state(self.directory, job)
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run') as run:
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 1)
            self.assertFalse(run.called)
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertFalse((self.directory / 'previous.py').exists())
        self.assertFalse((self.directory / 'candidate.py').exists())
        self.assertIn('Понижение версии', hub.hub_update_state(self.directory)['message'])

    def test_worker_with_legacy_verifier_without_retired_constant_installs(self):
        # A v125-r9-era installed verifier has verify/verify_files but no
        # RETIRED_LEGACY_SEQUENCE. The mixed installation (old verifier + new
        # worker) must fall back to the fixed 1250009 boundary, not AttributeError.
        spec = importlib.util.spec_from_file_location(
            'hub_release_legacy_test', ROOT / 'tests/fixtures/hub_release_v125_r9.py')
        legacy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(legacy)
        self.assertFalse(hasattr(legacy, 'RETIRED_LEGACY_SEQUENCE'))
        def verify(body, signature, public_key):
            self.signing_key.public_key().verify(signature, body)
            return json.loads(body)
        namespace = SimpleNamespace(verify=verify, verify_files=legacy.verify_files)
        job = self.prepare()
        with mock.patch.object(hub, 'signed_release_module', return_value=namespace), \
                mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run'), \
                mock.patch.object(hub, 'hub_update_health', return_value=True):
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 0)
        self.assertEqual(hub.hub_update_state(self.directory)['status'], 'succeeded')
        self.assertEqual(self.target.read_bytes(), NEW)

    def test_worker_rejects_retired_sequence_before_replacing_files(self):
        job = self.prepare()
        self.stage_signed_source(NEW)
        body = json.loads((self.directory / 'release.json').read_bytes())
        body['sequence'] = 1250009
        encoded = json.dumps(body).encode()
        (self.directory / 'release.json').write_bytes(encoded)
        (self.directory / 'release.sig').write_bytes(self.signing_key.sign(encoded))
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run') as run:
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 1)
            run.assert_not_called()
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertFalse((self.directory / 'previous.py').exists())
        self.assertIn('снят с канала', hub.hub_update_state(self.directory)['message'])

    def test_timeout_and_https_downgrade_never_modify_target(self):
        with mock.patch.object(hub.urllib.request, 'urlopen', side_effect=TimeoutError('DNS/TLS timeout')):
            self.manager._check()
        self.assertIn('timeout', self.manager.snapshot()['error'])
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(url='http://unsafe.example/hub.py')):
            self.manager._check()
        self.assertIn('HTTPS', self.manager.snapshot()['error'])
        self.assertEqual(self.target.read_bytes(), SOURCE)

    def test_unpublished_signed_metadata_is_a_notice_without_a_candidate_or_unsigned_fallback(self):
        url='https://github.com/kzolotarev95/luci-app-owrt-remote/releases/latest/download/hub-release.json'
        error=urllib.error.HTTPError(url,404,'Not Found',{},None)
        with mock.patch.object(hub.HubUpdateManager,'fetch_candidate',side_effect=error):
            self.manager._check()
        state=self.manager.snapshot()
        self.assertEqual(state['error'],'');self.assertTrue(state['source_incompatible'])
        self.assertIn('ещё не опубликован',state['notice'])
        self.assertFalse(state['available']);self.assertIsNone(self.manager.candidate)
        self.assertEqual(state['remote_revision'],'');self.assertEqual(state['remote_version'],'')
        self.assertEqual(self.target.read_bytes(),SOURCE)

    def test_missing_signed_component_is_a_real_error_and_does_not_offer_an_incomplete_release(self):
        for name in ('hub_fleet_driver.py','hub-release.sig'):
            url='https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v126/'+name
            with mock.patch.object(hub.HubUpdateManager,'fetch_candidate',side_effect=urllib.error.HTTPError(url,404,'Not Found',{},None)):
                self.manager._check()
            self.assertIn('404',self.manager.snapshot()['error']);self.assertFalse(self.manager.snapshot()['available'])

    def test_checks_are_shared_and_throttled(self):
        self.manager.checked_at = hub.time.monotonic()
        with mock.patch.object(hub.threading, 'Thread') as thread:
            for _ in range(5): self.manager.check()
            self.assertFalse(thread.called)
            self.manager.checked_at -= 30
            self.manager.check(force=True)
            self.assertEqual(thread.call_count, 1)
            self.manager.check(force=True)
            self.assertEqual(thread.call_count, 1)

    def test_launch_survives_hub_restart_and_duplicate_request_is_rejected(self):
        job = self.prepare()
        manager_after_restart = hub.HubUpdateManager(self.target, self.directory)
        self.assertEqual(manager_after_restart.snapshot()['job']['id'], job['id'])
        with self.assertRaisesRegex(RuntimeError, 'уже выполняется'):
            self.manager.start(job['revision'])
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run') as run, \
                mock.patch.object(hub, 'hub_update_health', return_value=True):
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 0)
        self.assertEqual(self.target.read_bytes(), NEW)
        self.assertEqual((self.directory / 'previous.py').read_bytes(), SOURCE)
        self.assertEqual(manager_after_restart.snapshot()['job']['status'], 'succeeded')
        self.assertFalse((self.directory / 'candidate.py').exists())
        self.assertEqual(run.call_args.args[0], ['systemctl', 'restart', 'owrt-remote'])
        self.install_logs.assert_called_once_with(self.directory, job['id'], source=NEW,
                                                payload=self.release_files['log-maintenance.py'])

    def test_failed_health_restores_previous_bytes_and_restarts(self):
        job = self.prepare()
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run') as run, \
                mock.patch.object(hub, 'hub_update_health', side_effect=[True, False, True]):
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 1)
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertEqual(run.call_count, 2)
        self.rollback_logs.assert_called_once_with(self.directory, job['id'])
        self.assertIn('Предыдущий файл восстановлен', hub.hub_update_state(self.directory)['message'])

    def test_failure_to_write_rollback_progress_does_not_prevent_restoration(self):
        job = self.prepare()
        state_write = hub.hub_update_state
        def write(directory, value=None):
            if value and value.get('status') == 'rollback': raise OSError('state disk full')
            return state_write(directory, value)
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run'), \
                mock.patch.object(hub, 'hub_update_state', side_effect=write), \
                mock.patch.object(hub, 'hub_update_health', side_effect=[True, False, True]):
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 1)
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertEqual(hub.hub_update_state(self.directory)['status'], 'failed')

    def test_changed_candidate_or_target_never_restarts_service(self):
        job = self.prepare()
        (self.directory / 'candidate.py').write_bytes(SOURCE)
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run') as run:
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 1)
            self.assertFalse(run.called)
        self.assertEqual(self.target.read_bytes(), SOURCE)
        job = self.prepare()
        self.target.write_bytes(SOURCE + b'\n# manual change\n')
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run') as run:
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 1)
            self.assertFalse(run.called)
        self.assertTrue(self.target.read_bytes().endswith(b'# manual change\n'))

    def test_launch_failure_and_stale_confirmation_preserve_working_file(self):
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response()):
            self.manager._check()
        with self.assertRaises(ValueError): self.manager.start('wrong-revision')
        with mock.patch.object(hub.subprocess, 'run', side_effect=OSError('systemd unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'systemd'):
                self.manager.start(self.manager.remote_revision)
        self.assertEqual(self.manager.snapshot()['job']['status'], 'failed')
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertFalse((self.directory / 'candidate.py').exists())

    def test_dead_worker_is_not_reported_as_infinite_update(self):
        hub.hub_update_state(self.directory, {'id': 'dead', 'status': 'starting', 'started_at': hub.time.time() - 421})
        self.assertEqual(self.manager.snapshot()['job']['status'], 'failed')

    def test_atomic_failure_does_not_truncate_target(self):
        with mock.patch.object(hub.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError): hub.hub_update_write(self.target, NEW)
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertFalse(list(self.root.glob('.hub.py-*')))

    def test_failed_current_build_can_retry_and_clear_maintenance_error(self):
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(SOURCE)):
            self.manager._check()
        revision = hub.HUB_LOADED_REVISION
        with self.assertRaisesRegex(ValueError, 'уже установлена'):
            self.manager.start(revision)
        hub.hub_update_state(self.directory, {'id': 'failed-maintenance', 'status': 'failed',
            'revision': revision, 'message': 'Обновление не выполнено: Обслуживание журналов: rc=1'})
        self.manager.log_maintenance_status = 'failed'
        self.manager.log_maintenance_error = 'Custom logrotate rule'
        state = self.manager.snapshot()
        self.assertTrue(state['available'])
        self.assertTrue(state['retry_available'])
        self.assertEqual(state['job']['status'], 'failed')
        with mock.patch.object(hub.subprocess, 'run'):
            job = self.manager.start(revision)
        self.assertEqual(self.manager.log_maintenance_status, '')
        self.assertEqual(self.manager.log_maintenance_error, '')
        self.assertEqual(job['previous_revision'], revision)
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run'), \
                mock.patch.object(hub, 'hub_update_health', return_value=True):
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 0)
        self.install_logs.assert_called_once()
        state = self.manager.snapshot()
        self.assertEqual(state['job']['status'], 'succeeded')
        self.assertFalse(state['available'])
        self.assertFalse(state['retry_available'])

    def test_failed_job_does_not_allow_retry_of_invalid_source(self):
        hub.hub_update_state(self.directory, {'id': 'failed', 'status': 'failed'})
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(b'invalid')):
            self.manager._check()
        state = self.manager.snapshot()
        self.assertFalse(state['available'])
        self.assertFalse(state['retry_available'])
        with self.assertRaisesRegex(ValueError, 'устарел'):
            self.manager.start(hub.HUB_LOADED_REVISION)

    def test_bootstrap_failure_allows_retry_after_original_worker_completed(self):
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(SOURCE)):
            self.manager._check()
        hub.hub_update_state(self.directory, {'id': 'old-worker', 'status': 'succeeded',
            'revision': hub.HUB_LOADED_REVISION})
        self.manager.log_maintenance_status = 'failed'
        self.manager.log_maintenance_error = 'Custom logrotate rule'
        self.assertTrue(self.manager.snapshot()['retry_available'])
        with mock.patch.object(hub.subprocess, 'run'):
            self.assertEqual(self.manager.start(hub.HUB_LOADED_REVISION)['status'], 'starting')

    def test_failed_bootstrap_cannot_overlap_original_active_worker(self):
        with mock.patch.object(hub.urllib.request, 'urlopen', return_value=self.response(SOURCE)):
            self.manager._check()
        hub.hub_update_state(self.directory, {'id': 'old-worker', 'status': 'restarting',
            'revision': hub.HUB_LOADED_REVISION, 'started_at': hub.time.time()})
        self.manager.log_maintenance_status = 'failed'
        self.manager.log_maintenance_error = 'Custom logrotate rule'
        self.assertFalse(self.manager.snapshot()['retry_available'])
        with self.assertRaisesRegex(RuntimeError, 'уже выполняется'):
            self.manager.start(hub.HUB_LOADED_REVISION)
        job = hub.hub_update_state(self.directory)
        job['started_at'] = hub.time.time() - 421
        hub.hub_update_state(self.directory, job)
        self.assertTrue(self.manager.snapshot()['retry_available'], 'a vanished old worker cannot block recovery forever')

    def test_failed_maintenance_does_not_replace_or_restart_hub(self):
        job = self.prepare()
        self.install_logs.side_effect = RuntimeError('nginx validation failed')
        with mock.patch.object(hub.time, 'sleep'), mock.patch.object(hub.subprocess, 'run') as run:
            self.assertEqual(hub.run_hub_update_worker(job['id'], self.directory, self.target), 1)
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertFalse(run.called)
        self.assertIn('nginx validation failed', hub.hub_update_state(self.directory)['message'])

    def test_separate_maintenance_matches_source(self):
        actual, digest = hub.hub_log_maintenance_payload(SOURCE)
        self.assertEqual(actual, (ROOT / 'vps/log-maintenance.py').read_bytes().replace(b'\r\n', b'\n'))
        self.assertEqual(hashlib.sha256(actual).hexdigest(), digest)
        # v126 removes the transition adapter; retention is independently signed.
        self.assertNotIn(b'HUB_LOG_MAINTENANCE_BUNDLE =',SOURCE)

    def test_first_update_from_old_worker_waits_for_maintenance(self):
        job = {'id': 'a' * 32, 'status': 'restarting', 'revision': hub.HUB_LOADED_REVISION,
               'started_at': hub.time.time()}
        hub.hub_update_state(self.directory, job)
        self.bootstrap_logs.side_effect = None
        captured = {}
        def thread(**kwargs):
            captured['install'] = kwargs['target']
            return mock.Mock()
        with mock.patch.object(hub.threading, 'Thread', side_effect=thread):
            self.manager.resume_log_maintenance()
        self.assertEqual(self.manager.log_maintenance_status, 'installing')
        self.assertEqual(self.manager.snapshot()['job']['status'], 'installing')
        captured['install']()
        self.assertEqual(self.manager.log_maintenance_status, 'ready')
        self.bootstrap_logs.assert_called_once_with(self.directory, job['id'], self.target)
        self.install_logs.assert_not_called()
        self.bootstrap_logs.side_effect = RuntimeError('disk full')
        captured['install']()
        self.assertEqual(self.manager.snapshot()['job']['status'], 'failed')
        self.assertIn('disk full', self.manager.snapshot()['job']['message'])

    def test_new_worker_receipt_prevents_duplicate_startup_installation(self):
        job = {'id': 'b' * 32, 'status': 'restarting', 'revision': hub.HUB_LOADED_REVISION,
               'started_at': hub.time.time()}
        hub.hub_update_state(self.directory, job)
        with mock.patch.object(hub, 'hub_log_maintenance_receipt', return_value={
                'status': 'ready', 'sha256': hub.hub_log_maintenance_payload()[1]}), \
                mock.patch.object(hub.threading, 'Thread') as thread:
            self.manager.resume_log_maintenance()
        self.assertFalse(thread.called)


class HttpTests(unittest.TestCase):
    def test_owner_csrf_origin_validation_and_revision_health(self):
        class TestHandler(hub.Handler):
            def owner_ok(self): return self.headers.get('Cookie') == 'owner'
            def admin_ok(self): return self.headers.get('Cookie') in {'owner', 'delegated'}
            def log_message(self, *args): pass
        app = hub.App(Path(STATE.name) / 'unused.db', 'legacy', 'agent', '')
        server = hub.HubHTTPServer(('127.0.0.1', 0), TestHandler)
        server.app, server.is_tls = app, False
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = 'http://127.0.0.1:' + str(server.server_port)
        def request(path, cookie='', payload=None, csrf='', source=''):
            headers = {'Cookie': cookie, 'X-Hub-Update-CSRF': csrf, 'Content-Type': 'application/json'}
            if source: headers['Origin'] = source
            req = urllib.request.Request(origin + path, headers=headers,
                                         data=json.dumps(payload).encode() if payload is not None else None)
            try: response = urllib.request.urlopen(req, timeout=5)
            except urllib.error.HTTPError as error: response = error
            with response: return response.status, json.load(response)
        try:
            with mock.patch.object(app.hub_update, 'check'), mock.patch.object(app.hub_update, 'start') as start:
                self.assertEqual(request('/api/hub-update')[0], 401)
                self.assertEqual(request('/api/hub-update', 'delegated')[0], 403)
                status, data = request('/api/hub-update', 'owner')
                self.assertEqual(status, 200)
                csrf = data['csrf']
                self.assertEqual(request('/api/hub-update/start', 'owner', {'revision': 'abc'})[0], 403)
                self.assertEqual(request('/api/hub-update/start', 'owner', {'revision': 'abc'}, csrf, 'https://foreign.example')[0], 403)
                self.assertFalse(start.called)
                self.assertEqual(request('/api/hub-update/start', 'owner', {'revision': 'abc'}, csrf, origin)[0], 200)
                start.assert_called_once_with('abc')
            self.assertEqual(request('/health')[1], {'ok': True})
            self.assertEqual(request('/health?panel-update=1')[1]['revision'], hub.HUB_LOADED_REVISION)
            app.hub_update.log_maintenance_status = 'installing'
            self.assertTrue(request('/health')[1]['ok'], 'normal heartbeat health is independent')
            self.assertFalse(request('/health?panel-update=1')[1]['ok'])
            app.hub_update.log_maintenance_status = 'failed'
            app.hub_update.log_maintenance_error = 'test maintenance failure'
            self.assertEqual(request('/health?panel-update=1')[1]['log_maintenance']['error'], 'test maintenance failure')
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
