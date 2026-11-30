"""Ancillary setup must preserve a working Hub and its SSH password helper."""
import ast
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SH = shutil.which('sh')
if not SH and os.name == 'nt':
    candidate = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin/sh.exe'
    SH = str(candidate) if candidate.is_file() else None


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(SH, 'POSIX shell required')
class SetupPreservationTests(unittest.TestCase):
    def execute(self, source, function, root):
        match = re.search(r'(?m)^' + function + r'\(\) \{\n.*?^\}', source, re.S | re.M)
        self.assertIsNotNone(match)
        code = match[0].replace('/opt/owrt-remote', root.as_posix() + '/app')
        code = code.replace('/etc/systemd/system', root.as_posix() + '/units')
        code += '\ndie() { printf "%s\\n" "$*" >&2; exit 23; }\n' + function + '\n'
        env = dict(os.environ, STATE_DIR=str(root / 'state'))
        env['PATH'] = str(Path(SH).parent) + os.pathsep + env.get('PATH', '')
        return subprocess.run([SH, '-s'], input=code, text=True, capture_output=True, env=env, timeout=10)

    def test_https_setup_preserves_installed_core_and_custom_service(self):
        source = (ROOT / 'vps/enable-https.sh').read_text(encoding='utf-8')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, value in [('app/owrt-remote-hub.py', b'installed core'),
                                ('units/owrt-remote.service', b'custom service')]:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(value)
            before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
            reply = self.execute(source, 'require_hub_files', root)
            self.assertEqual(reply.returncode, 0, reply.stderr)
            self.assertEqual({p: p.read_bytes() for p in root.rglob('*') if p.is_file()}, before)

    def test_https_requires_a_complete_service_installation(self):
        source = (ROOT / 'vps/enable-https.sh').read_text(encoding='utf-8')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(self.execute(source, 'require_hub_files', root).returncode, 23)
            path = root / 'app/owrt-remote-hub.py'
            path.parent.mkdir()
            path.write_bytes(b'core')
            self.assertEqual(self.execute(source, 'require_hub_files', root).returncode, 23)

    def test_fresh_installer_refuses_existing_core_or_database_before_changes(self):
        source = (ROOT / 'vps/install-vps.sh').read_text(encoding='utf-8')
        for name in ['app/owrt-remote-hub.py', 'state/hub.db']:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                path = root / name
                path.parent.mkdir(parents=True)
                path.write_bytes(b'preserve')
                self.assertEqual(self.execute(source, 'require_new_installation', root).returncode, 23)
                self.assertEqual(path.read_bytes(), b'preserve')
        with tempfile.TemporaryDirectory() as temporary:
            self.assertEqual(self.execute(source, 'require_new_installation', Path(temporary)).returncode, 0)


class SSHDiagnosticTests(unittest.TestCase):
    def test_ssh_probe_never_rewrites_shared_helper_or_injects_marker_environment(self):
        source = (ROOT / 'vps/fleet-preparation-diagnostics.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        probe = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'probe')
        run = next(n for n in probe.body if isinstance(n, ast.FunctionDef) and n.name == 'run')
        process = mock.Mock(return_value=subprocess.CompletedProcess([], 0, b'ok', b''))
        namespace = {'subprocess': type('Process', (), {'run': staticmethod(process)}), 're': re, 'Path': Path}
        exec(compile(ast.Module(body=[run], type_ignores=[]), '<diagnostic-ssh>', 'exec'), namespace)
        with tempfile.TemporaryDirectory() as temporary:
            helper = Path(temporary) / 'ssh-askpass'
            original = b'#!/bin/sh\nexec /bin/cat -- "$OWRT_FLEET_PASSWORD_FILE"\n'
            helper.write_bytes(original)
            env = {'SSH_ASKPASS': str(helper), 'OWRT_FLEET_PASSWORD_FILE': '/private/password'}
            before = dict(env)
            namespace['run'](['ssh'], env=env)
            self.assertEqual(helper.read_bytes(), original)
            self.assertEqual(env, before)
            self.assertEqual([p.name for p in Path(temporary).iterdir()], ['ssh-askpass'])

    def test_all_waiting_checks_only_attempted_nodes_and_continues_after_a_failure(self):
        module = load('preparation_diagnostic_preservation', ROOT / 'vps/fleet-preparation-diagnostics.py')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / 'security-migration/state.json'
            state.parent.mkdir()
            state.write_text(json.dumps({'nodes': {
                'empty': {'phase': 'waiting_access'},
                'failed': {'phase': 'waiting_access', 'attempt_started': 1},
                'second': {'phase': 'waiting_access', 'attempt_started': 2},
                'ready': {'phase': 'prepared', 'attempt_started': 1}}}))
            with mock.patch.object(module, 'STATE', root), mock.patch.object(module, 'probe', side_effect=[ValueError('fixture'), None]) as probe, \
                    mock.patch('sys.argv', ['diagnostic', '--all-waiting']), mock.patch('sys.stdout'), mock.patch('sys.stderr'):
                module.main()
            self.assertEqual(probe.call_args_list, [mock.call('failed'), mock.call('second')])


if __name__ == '__main__':
    unittest.main()
