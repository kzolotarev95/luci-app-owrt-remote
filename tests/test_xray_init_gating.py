"""init.d must register the Xray procd instance only for provisioned routers.

Regression for the enabled-but-unprovisioned crash loop: when `enabled=1` but
`vps_host` is empty, `start_service` used to register an `xray` instance that
crashed on `render-client` ("vps_host пустой") and procd respawned forever.
Heartbeat must stay registered so the Hub config can still arrive.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SH = str(Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin/sh.exe') if os.name == 'nt' else 'sh'


class XrayInitGatingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='xray-init-gating-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_start_service(self, vps_host, stopped):
        stopped_path = self.root / 'stopped'
        if stopped:
            stopped_path.write_text('')
        mocks = r'''
uci() { case "$3" in *vps_host) printf '%s' "$TEST_VPS_HOST";; *enabled) echo 1;; esac; }
mkdir() { :; }
procd_open_instance() { echo "$1" >>"$TEST_ROOT/instances"; }
procd_set_param() { :; }
procd_close_instance() { :; }
'''
        init = (ROOT / 'files/etc/init.d/owrt-remote').read_text(encoding='utf-8')
        init = init.replace('/etc/owrt-remote/control/stopped', stopped_path.as_posix())
        script = mocks + '\n' + init + '\nstart_service\n'
        env = {**os.environ, 'TEST_ROOT': self.root.as_posix(), 'TEST_VPS_HOST': vps_host,
               'PATH': str(Path(SH).parent) + os.pathsep + os.environ['PATH']}
        result = subprocess.run([SH], input=script, capture_output=True, encoding='utf-8',
                                env=env, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        instances = (self.root / 'instances').read_text().splitlines()
        return instances

    def test_provisioned_router_registers_xray_and_heartbeat(self):
        instances = self.run_start_service(vps_host='hub.example', stopped=False)
        self.assertIn('xray', instances)
        self.assertIn('heartbeat', instances)

    def test_unprovisioned_router_keeps_heartbeat_but_no_xray(self):
        instances = self.run_start_service(vps_host='', stopped=False)
        self.assertNotIn('xray', instances)
        self.assertIn('heartbeat', instances)

    def test_remote_stop_marker_keeps_heartbeat_but_no_xray(self):
        instances = self.run_start_service(vps_host='hub.example', stopped=True)
        self.assertNotIn('xray', instances)
        self.assertIn('heartbeat', instances)


if __name__ == '__main__':
    unittest.main()
