"""The former unsigned fixture installer is now a read-only signed-state check."""
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
GIT_BIN = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin'
if os.name == 'nt': os.environ['PATH'] = str(GIT_BIN) + os.pathsep + os.environ['PATH']


class LocalTestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / 'state'; self.state.mkdir()
        text = (ROOT / 'vps/test-hub-self-update.ps1').read_text()
        self.ns = {'__name__': 'read_only_test'}
        exec(text.split("$RemoteTool = @'\n", 1)[1].split("\n'@", 1)[0], self.ns)
        (self.root / 'hub_release.py').write_bytes((ROOT / 'vps/hub_release.py').read_bytes())
        scope = {}; exec((ROOT / 'vps/hub_release.py').read_bytes(), scope)
        self.files = {name: ('fixture ' + name).encode() for name in scope['FILES']}
        for name, data in self.files.items(): (self.root / name).write_bytes(data)
        key = Ed25519PrivateKey.generate()
        (self.root / 'update-public-key.pem').write_bytes(key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        info = {'schema': 1, 'sequence': 9, 'files': {name: {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()} for name, data in self.files.items()}}
        body = json.dumps(info).encode()
        (self.state / 'release.json').write_bytes(body)
        (self.state / 'release.sig').write_bytes(key.sign(body))
        (self.state / 'trusted-release.json').write_text(json.dumps({'sequence': 9, 'manifest_sha256': hashlib.sha256(body).hexdigest()}))
        self.health = {'ok': True, 'revision': info['files']['owrt-remote-hub.py']['sha256']}

    def check(self):
        before = {str(path.relative_to(self.root)): path.read_bytes() for path in self.root.rglob('*') if path.is_file()}
        with mock.patch.object(self.ns['urllib'].request, 'urlopen', return_value=io.BytesIO(json.dumps(self.health).encode())), mock.patch('builtins.print'):
            try:
                self.ns['verify_installed'](self.root, self.state)
            finally:
                for name, data in before.items(): self.assertEqual((self.root / name).read_bytes(), data)

    def test_valid_signature_files_and_running_revision(self):
        self.check()

    def test_corrupt_installed_file_is_rejected_without_changes(self):
        (self.root / 'mobile_api.py').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'Контрольная сумма'): self.check()

    def test_old_running_revision_is_rejected(self):
        self.health['revision'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'Running Hub'): self.check()

    def test_stale_sequence_is_rejected(self):
        trust = json.loads((self.state / 'trusted-release.json').read_text())
        trust['sequence'] = 10
        (self.state / 'trusted-release.json').write_text(json.dumps(trust))
        with self.assertRaisesRegex(ValueError, 'trusted sequence'): self.check()


if __name__ == '__main__': unittest.main()
