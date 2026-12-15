"""Release description injection and manifest sequence cross-check.

The panel update dialog must show the exact package revision, SHA and the
description of the verified candidate build. The signed release preparation
injects that description into the candidate's HUB_UPDATE_NOTES constant before
signing, and cross-checks the manifest sequence against the declared panel
version and package revision (version*10000 + release).
"""
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from cryptography.hazmat.primitives import serialization

ROOT = Path(__file__).resolve().parents[1]

STATE = tempfile.TemporaryDirectory(prefix='hub-release-notes-tests-')
spec = importlib.util.spec_from_file_location('release_notes_hub', ROOT / 'vps/owrt-remote-hub.py')
hub = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = hub
with mock.patch.dict(os.environ, {'OWRT_REMOTE_STATE_DIR': STATE.name}):
    spec.loader.exec_module(hub)

spec = importlib.util.spec_from_file_location('sign_hub_release', ROOT / 'scripts/sign-hub-release.py')
sign = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sign)

SOURCE = (ROOT / 'vps/owrt-remote-hub.py').read_bytes()
SOURCE_TEXT = SOURCE.decode('utf-8')


def make_source(tmp, version=202, release=3):
    src = Path(tmp) / 'src'
    (src / 'vps').mkdir(parents=True)
    (src / 'package/luci-app-owrt-remote').mkdir(parents=True)
    (src / 'package/luci-app-owrt-remote/Makefile').write_text(
        'PKG_VERSION:=' + str(version) + '\nPKG_RELEASE:=' + str(release) + '\n')
    (src / 'vps/owrt-remote-hub.py').write_text(
        'APP_NAME = "OWRT Hub"\n'
        'HUB_PACKAGE_RELEASE = ' + str(release) + '\n'
        'HUB_UPDATE_NOTES = (\n'
        '    "old notes"\n'
        ')\n'
        '_BANNER = \'<span class="appBannerVersion">v' + str(version) + '</span>\'\n')
    for name in ('mobile_api.py', 'log-maintenance.py', 'hub_import.py', 'hub_fleet_migration.py',
                 'hub_fleet_api.py', 'hub_fleet_driver.py', 'hub_fleet_bootstrap.py'):
        (src / 'vps' / name).write_text('# stub\n')
    (src / 'vps/router-models.json').write_text('{}')
    return src


class SequenceTests(unittest.TestCase):
    def test_hub_update_sequence_derives_from_version_and_release(self):
        self.assertEqual(hub.hub_update_sequence(SOURCE), 202 * 10000 + hub.hub_update_release(SOURCE))
        self.assertEqual(hub.hub_update_sequence(SOURCE), 2020010)

    def test_hub_update_sequence_requires_banner(self):
        without = re.sub(rb'appBannerVersion[^>]*>v[0-9]+', b'appBannerVersion>x', SOURCE)
        self.assertNotIn(b'appBannerVersion">v', without)
        with self.assertRaisesRegex(ValueError, 'не указана версия'):
            hub.hub_update_sequence(without)


class InjectNotesTests(unittest.TestCase):
    def test_inject_replaces_and_round_trips(self):
        notes = 'Исправление A.\nИсправление B.'
        injected = sign.inject_update_notes(SOURCE_TEXT, notes)
        self.assertEqual(hub.hub_update_notes(injected.encode('utf-8')), notes)
        self.assertNotEqual(injected, SOURCE_TEXT)

    def test_empty_notes_are_empty(self):
        injected = sign.inject_update_notes(SOURCE_TEXT, '')
        self.assertEqual(hub.hub_update_notes(injected.encode('utf-8')), '')

    def test_missing_constant_is_appended(self):
        text = re.sub(r'HUB_UPDATE_NOTES = \(.*?\)\n', '', SOURCE_TEXT, count=1, flags=re.S)
        self.assertNotIn('HUB_UPDATE_NOTES =', text)
        injected = sign.inject_update_notes(text, 'добавлено')
        self.assertEqual(hub.hub_update_notes(injected.encode('utf-8')), 'добавлено')

    def test_source_version_and_release_helpers(self):
        self.assertEqual(sign.hub_source_version(SOURCE_TEXT), 'v202')
        self.assertEqual(sign.hub_source_release(SOURCE_TEXT), 10)


class SignReleaseTests(unittest.TestCase):
    def run_sign(self, src, sequence, notes=None, notes_file=None, generate_key=True):
        out = src.parent / 'out'
        key = src.parent / 'key.pem'
        argv = ['sign-hub-release.py', '--key', str(key), '--sequence', str(sequence),
                '--output', str(out), '--source', str(src)]
        if generate_key:
            argv.append('--generate-key')
        if notes is not None:
            argv += ['--notes', notes]
        if notes_file is not None:
            argv += ['--notes-file', str(notes_file)]
        with mock.patch.object(sign.subprocess, 'run'), \
                mock.patch.object(sign.subprocess, 'check_output', return_value='a' * 40), \
                mock.patch.object(sys, 'argv', argv):
            sign.main()
        return out, key

    def test_signed_candidate_carries_its_own_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = make_source(tmp)
            notes = 'Ревизия A: первое изменение.\nВторое изменение.'
            out, key = self.run_sign(src, 2020003, notes=notes)
            candidate = (out / 'owrt-remote-hub.py').read_bytes()
            self.assertEqual(hub.hub_update_notes(candidate), notes)
            manifest = json.loads((out / 'hub-release.json').read_bytes())
            self.assertEqual(manifest['files']['owrt-remote-hub.py']['sha256'], hashlib.sha256(candidate).hexdigest())
            self.assertEqual(manifest['sequence'], 2020003)
            private = serialization.load_pem_private_key(key.read_bytes(), password=None)
            private.public_key().verify((out / 'hub-release.sig').read_bytes(), (out / 'hub-release.json').read_bytes())

    def test_two_revisions_have_distinct_sha_and_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_a = make_source(tmp + '-a', release=3)
            out_a, _ = self.run_sign(src_a, 2020003, notes='Ревизия один: описание один.')
            sha_a = hashlib.sha256((out_a / 'owrt-remote-hub.py').read_bytes()).hexdigest()
            notes_a = hub.hub_update_notes((out_a / 'owrt-remote-hub.py').read_bytes())
            src_b = make_source(tmp + '-b', release=4)
            out_b, _ = self.run_sign(src_b, 2020004, notes='Ревизия два: описание два.')
            sha_b = hashlib.sha256((out_b / 'owrt-remote-hub.py').read_bytes()).hexdigest()
            notes_b = hub.hub_update_notes((out_b / 'owrt-remote-hub.py').read_bytes())
            self.assertNotEqual(sha_a, sha_b)
            self.assertNotEqual(notes_a, notes_b)
            self.assertEqual(notes_a, 'Ревизия один: описание один.')
            self.assertEqual(notes_b, 'Ревизия два: описание два.')

    def test_build_without_description_ships_empty_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = make_source(tmp)
            out, _ = self.run_sign(src, 2020003)
            self.assertEqual(hub.hub_update_notes((out / 'owrt-remote-hub.py').read_bytes()), '')

    def test_notes_file_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = make_source(tmp)
            notes_file = Path(tmp) / 'notes.txt'
            notes_file.write_text('Описание из файла.\nВторая строка.', encoding='utf-8')
            out, _ = self.run_sign(src, 2020003, notes_file=notes_file)
            self.assertEqual(hub.hub_update_notes((out / 'owrt-remote-hub.py').read_bytes()),
                             'Описание из файла.\nВторая строка.')

    def test_sequence_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = make_source(tmp, release=3)
            with self.assertRaises(SystemExit):
                self.run_sign(src, 9990001)


if __name__ == '__main__':
    unittest.main()
