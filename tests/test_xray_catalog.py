"""The actual shell verifier rejects tampering before any package execution."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
GIT_BIN = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin'
SH = str(GIT_BIN / 'sh.exe') if os.name == 'nt' else shutil.which('sh')


@unittest.skipUnless(SH, 'POSIX shell required')
class CatalogTests(unittest.TestCase):
    def execute(self, change=''):
        with tempfile.TemporaryDirectory(prefix='xray-catalog-') as temp:
            root = Path(temp)
            archive = root / 'package.apk'; archive.write_bytes(b'package fixture, never executed')
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            catalog = root / 'xray-trusted-catalog'
            catalog.write_text('v1 package.apk ' + digest + '\n', newline='\n')
            key = Ed25519PrivateKey.generate()
            (root / 'xray-trusted-catalog.sig').write_bytes(key.sign(catalog.read_bytes()))
            (root / 'xray-update-public-key.pem').write_bytes(key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
            asset = 'package.apk'
            if change == 'package': archive.write_bytes(b'corrupt')
            if change == 'catalog': catalog.write_bytes(catalog.read_bytes() + b'# tampered\n')
            if change == 'missing_key': (root / 'xray-update-public-key.pem').unlink()
            if change == 'unreviewed': asset = 'new-package.apk'
            source = (ROOT / 'files/usr/lib/owrt-remote/verify-xray.sh').read_text().replace('/etc/owrt-remote/', root.as_posix() + '/')
            source += '\nlog() { printf "%s\\n" "$*" >&2; }\nxray_digest() { sha256sum "$1" | cut -d " " -f 1; }\nverify_xray_package "$FIXTURE/package.apk" v1 "$ASSET" "$DIGEST"\n'
            env = dict(os.environ, FIXTURE=root.as_posix(), ASSET=asset, DIGEST=digest, PATH=str(GIT_BIN) + os.pathsep + os.environ['PATH'])
            return subprocess.run([SH, '-s'], input=source, env=env, capture_output=True, text=True, timeout=10)

    def test_signed_package_is_accepted(self):
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_tampered_bytes_or_catalog_or_missing_key_are_rejected(self):
        for change in ('package', 'catalog', 'missing_key'):
            with self.subTest(change=change):
                self.assertEqual(self.execute(change).returncode, 1)

    def test_unreviewed_package_returns_skip_without_execution(self):
        self.assertEqual(self.execute('unreviewed').returncode, 2)


if __name__ == '__main__': unittest.main()
