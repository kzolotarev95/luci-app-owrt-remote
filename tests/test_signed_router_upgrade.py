"""Bulk updates must wait for the signed updater and propagate its result."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
GIT_BIN = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin'
SH = str(GIT_BIN / 'sh.exe') if os.name == 'nt' else shutil.which('sh')


@unittest.skipUnless(SH, 'POSIX shell required')
class SignedUpgradeTests(unittest.TestCase):
    def execute(self, check, installed=None):
        with tempfile.TemporaryDirectory(prefix='signed-upgrade-') as temp:
            root = Path(temp)
            for name, value in [('check', check), ('install', installed or {'status': 'succeeded'})]:
                (root / (name + '.json')).write_text(json.dumps(value))
            (root / 'key').write_text('test trust anchor')
            updater = root / 'updater.sh'
            updater.write_text('''#!/bin/sh
set -eu
case "$1" in
 check) cp "$FIXTURE/check.json" "$FIXTURE/status.json" ;;
 install) printf '%s' "$2" >"$FIXTURE/installed-revision"; cp "$FIXTURE/install.json" "$FIXTURE/status.json" ;;
 status) cat "$FIXTURE/status.json" ;;
 *) exit 99 ;;
esac
''', newline='\n')
            updater.chmod(0o755)
            parser = root / 'parser.py'
            parser.write_text("import json,sys; print(json.load(sys.stdin)[sys.argv[-1][2:]])\n")
            tool = root / 'jsonfilter'
            tool.write_text('#!/bin/sh\nexec ' + shlex.quote(Path(os.sys.executable).as_posix()) + ' ' + shlex.quote(parser.as_posix()) + ' "$@"\n', newline='\n')
            tool.chmod(0o755)
            source = (ROOT / 'files/usr/lib/owrt-remote/upgrade.sh').read_text()
            source = source.replace('/usr/lib/owrt-remote/panel-update.sh', updater.as_posix()).replace('/etc/owrt-remote/panel-update-public-key.pem', (root / 'key').as_posix())
            env = dict(os.environ, FIXTURE=root.as_posix(), PATH=str(root) + os.pathsep + str(GIT_BIN) + os.pathsep + os.environ['PATH'])
            result = subprocess.run([SH, '-s'], input=source, env=env, capture_output=True, text=True, timeout=10)
            revision = root / 'installed-revision'
            return result, revision.read_text() if revision.exists() else None

    def test_current_does_not_start_install(self):
        result, revision = self.execute({'status': 'current'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(revision)

    def test_available_installs_only_confirmed_revision_and_waits_for_success(self):
        result, revision = self.execute({'status': 'available', 'revision': 'a' * 40})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(revision, 'a' * 40)

    def test_verification_failure_or_failed_install_is_not_success(self):
        result, revision = self.execute({'status': 'failed', 'message': 'signature rejected'})
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(revision)
        result, revision = self.execute({'status': 'available', 'revision': 'b' * 40}, {'status': 'failed'})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(revision, 'b' * 40)


if __name__ == '__main__': unittest.main()
