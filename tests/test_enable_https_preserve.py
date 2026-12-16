"""enable-https.sh must keep a working HTTPS vhost when ACME issuance fails."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SH = shutil.which('sh')
if not SH and os.name == 'nt':
    candidate = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin/sh.exe'
    SH = str(candidate) if candidate.is_file() else None


class EnableHttpsPreserveFlowTests(unittest.TestCase):
    """Source-level guards on the ordering and rollback that keep HTTPS alive."""

    def setUp(self):
        self.source = (ROOT / 'vps/enable-https.sh').read_text(encoding='utf-8')

    def main_body(self):
        return self.source.split('main() {', 1)[1].split('\n}\nmain "$@"', 1)[0]

    def test_snapshot_happens_before_bootstrap_and_bootstrap_is_conditional(self):
        main = self.main_body()
        self.assertIn('trap cleanup_on_exit EXIT', main)
        self.assertIn('snapshot_nginx_state', main)
        self.assertLess(main.index('snapshot_nginx_state'), main.index('start_nginx_http_bootstrap "$host"'))
        # The temporary HTTP bootstrap replaces the HTTPS vhost only when there
        # is no working HTTPS vhost yet (the else branch).
        self.assertIn('if has_working_https_vhost; then', main)
        self.assertIn('start_nginx_http_bootstrap "$host"', main)
        self.assertRegex(main, r'else\n\s*start_nginx_http_bootstrap "\$host"')

    def test_success_marks_final_ok_so_trap_does_not_roll_back(self):
        main = self.main_body()
        self.assertIn('HTTPS_FINAL_OK=1', main)
        # Ветка selector-only (OWRT_REMOTE_SELECTOR_ONLY=1) ставит свой
        # HTTPS_FINAL_OK=1 после enable_selector_routes и сразу выходит; основной
        # поток HTTPS обязан выставить метку успеха только ПОСЛЕ check_https,
        # иначе trap cleanup_on_exit откатит рабочую конфигурацию при успехе.
        self.assertLess(main.index('check_https'), main.rindex('HTTPS_FINAL_OK=1'))

    def test_rollback_restores_snapshot_and_verifies_nginx(self):
        self.assertIn('restore_nginx_state', self.source)
        self.assertIn("tar -C /etc/nginx -xf", self.source)
        self.assertIn('nginx -t', self.source)
        self.assertIn('cleanup_on_exit', self.source)


@unittest.skipUnless(SH, 'POSIX shell required')
class HasWorkingHttpsVhostTests(unittest.TestCase):
    """Functional check of has_working_https_vhost against a fake nginx root."""

    def run_function(self, function, root):
        match = re.search(r'(?m)^' + function + r'\(\) \{\n.*?^\}', self.source, re.S | re.M)
        self.assertIsNotNone(match)
        code = match[0].replace('/etc/nginx', root.as_posix() + '/etc/nginx')
        code += '\n' + function + '\n'
        env = dict(os.environ)
        env['PATH'] = str(Path(SH).parent) + os.pathsep + env.get('PATH', '')
        return subprocess.run([SH, '-s'], input=code, text=True, capture_output=True, env=env, timeout=10)

    def setUp(self):
        self.source = (ROOT / 'vps/enable-https.sh').read_text(encoding='utf-8')

    def test_detects_loopback_panel_ssl_vhost_in_conf_d(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            conf = root / 'etc/nginx/conf.d/owrt-remote.conf'
            conf.parent.mkdir(parents=True)
            conf.write_text('server {\n  listen 127.0.0.1:8444 ssl;\n  server_name hub.example;\n}\n')
            self.assertEqual(self.run_function('has_working_https_vhost', root).returncode, 0)

    def test_ignores_commented_ssl_and_missing_vhost(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            conf = root / 'etc/nginx/conf.d/owrt-remote.conf'
            conf.parent.mkdir(parents=True)
            conf.write_text('# listen 443 ssl default_server;\nserver { listen 80; }\n')
            self.assertEqual(self.run_function('has_working_https_vhost', root).returncode, 1)


if __name__ == '__main__':
    unittest.main()
