"""upgrade-agent.sh rollback must never copy a damaged snapshot into the live tree.

The rollback path is exercised through the actual `cleanup()` function extracted
from upgrade-agent.sh, with a disposable ROOT/BACKUP/WORK layout under one temp
directory. A POSIX shell (Git Bash `sh` on Windows, /bin/sh elsewhere) runs the
harness with that temp directory as its working directory, so only relative
paths cross the shell boundary and no drive-letter translation is involved.
"""
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
GIT_BIN = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin'
SH = str(GIT_BIN / 'sh.exe') if os.name == 'nt' else shutil.which('sh')


def _extract_function(source, name):
    """Return the text of the first top-level `name() { ... }` function.

    Handles both the single-line form (`name() { ...; }`) and the multi-line
    form (`name() {\n ... \n}`).
    """
    start = re.search(r'(?m)^' + re.escape(name) + r'\(\)\s*\{', source)
    if not start:
        raise AssertionError('Function ' + name + ' not found in upgrade-agent.sh')
    index = start.end() - 1
    depth = 0
    while index < len(source):
        char = source[index]
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                return source[start.start():index + 1]
        index += 1
    raise AssertionError('Unbalanced braces in function ' + name)


@unittest.skipUnless(SH, 'POSIX shell required')
class RollbackTests(unittest.TestCase):
    def run_cleanup(self, corrupt=False, key_preexisting=False):
        """Return (result, tempdir, root, backup); the caller owns cleanup."""
        source = (ROOT / 'upgrade-agent.sh').read_text(encoding='utf-8').replace('\r\n', '\n')
        log = _extract_function(source, 'log')
        cleanup = _extract_function(source, 'cleanup')
        temp = tempfile.TemporaryDirectory(prefix='v125-rollback-')
        base = Path(temp.name)
        root = base / 'root'
        backup = base / 'backup'
        work = base / 'work'
        for directory in (root / 'usr/sbin', backup / 'usr/sbin', work):
            directory.mkdir(parents=True)
        path = 'usr/sbin/owrt-remote'
        original = b'# original v125 file\n'
        installed = b'# newly installed file\n'
        old_key = b'# old release key v125\n'
        new_key = b'new release key\n'
        (root / path).write_bytes(installed)
        # The snapshot is taken from the ORIGINAL content. A corrupted backup
        # keeps the SHA256SUMS entry of the original, so `sha256sum -c` fails.
        (backup / path).write_bytes(b'# CORRUPTED backup\n' if corrupt else original)
        added = 'etc/owrt-remote/panel-update-public-key.pem'
        (root / added).parent.mkdir(parents=True)
        (root / added).write_bytes(new_key)
        (backup / added).parent.mkdir(parents=True)
        if key_preexisting:
            (backup / added).write_bytes(old_key)
            key_entry = (added, old_key)
        else:
            (backup / (added + '.missing')).write_bytes(b'')
            key_entry = (added + '.missing', b'')
        paths = (path + '\n' + added + '\n').encode('ascii')
        (backup / 'paths').write_bytes(paths)
        (backup / 'complete').write_bytes(b'')
        entries = [('paths', paths), (path, original), key_entry]
        (backup / 'SHA256SUMS').write_text(
            ''.join(f'{hashlib.sha256(data).hexdigest()}  {name}\n' for name, data in entries),
            encoding='ascii', newline='\n',
        )
        (work / 'inventory').write_bytes(('x' * 64 + ' 0755 ' + path + '\n').encode('ascii'))
        (work / 'rollback-armed').write_bytes(b'')
        harness = (
            'set -u\n'
            + log + '\n'
            + cleanup + '\n'
            + 'WORK="$(pwd)/work"\nBACKUP="$(pwd)/backup"\nROOT="$(pwd)/root"\n'
            + 'cleanup\n'
        )
        env = dict(os.environ)
        env['PATH'] = str(GIT_BIN) + os.pathsep + env.get('PATH', '')
        result = subprocess.run([SH, '-c', harness], cwd=base, capture_output=True,
                                text=True, timeout=20, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result, temp, root, backup

    def test_corrupted_backup_is_never_restored_into_the_live_tree(self):
        result, temp, root, backup = self.run_cleanup(corrupt=True)
        try:
            self.assertIn('rollback ABORTED', result.stderr)
            self.assertEqual((root / 'usr/sbin/owrt-remote').read_bytes(), b'# newly installed file\n')
            self.assertTrue((root / 'etc/owrt-remote/panel-update-public-key.pem').exists())
            self.assertTrue((backup / 'rollback-failed.log').exists())
            self.assertIn('FAILED', (backup / 'rollback-failed.log').read_text())
        finally:
            temp.cleanup()

    def test_intact_backup_is_restored(self):
        result, temp, root, backup = self.run_cleanup(corrupt=False)
        try:
            self.assertIn('Previous files restored', result.stderr)
            self.assertEqual((root / 'usr/sbin/owrt-remote').read_bytes(), b'# original v125 file\n')
            self.assertFalse((root / 'etc/owrt-remote/panel-update-public-key.pem').exists())
            self.assertFalse((backup / 'rollback-failed.log').exists())
        finally:
            temp.cleanup()

    def test_preexisting_key_is_restored(self):
        result, temp, root, backup = self.run_cleanup(key_preexisting=True)
        try:
            self.assertIn('Previous files restored', result.stderr)
            self.assertEqual((root / 'usr/sbin/owrt-remote').read_bytes(), b'# original v125 file\n')
            self.assertEqual((root / 'etc/owrt-remote/panel-update-public-key.pem').read_bytes(), b'# old release key v125\n')
            self.assertFalse((backup / 'rollback-failed.log').exists())
        finally:
            temp.cleanup()


if __name__ == '__main__':
    unittest.main()
