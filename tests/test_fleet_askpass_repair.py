"""The repair only redirects the fixed worker helper; secrets stay in runtime."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('askpass_repair_test',ROOT/'vps/fleet-askpass-repair.py')
repair=importlib.util.module_from_spec(spec);spec.loader.exec_module(repair)
spec=importlib.util.spec_from_file_location('askpass_module_test',ROOT/'vps/hub_fleet_bootstrap.py')
bootstrap=importlib.util.module_from_spec(spec);spec.loader.exec_module(bootstrap)


class HelperTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(bootstrap, 'password_helper'), 'Legacy Fleet askpass was removed in v126')
    def test_fixed_helper_contains_only_a_file_read_and_rejects_existing_modified_file(self):
        with tempfile.TemporaryDirectory() as directory,mock.patch.object(bootstrap,'ASKPASS_DIRECTORY',Path(directory)/'program'):
            helper=bootstrap.password_helper()
            self.assertEqual(helper.read_bytes(),repair.PASSWORD_HELPER)
            self.assertNotIn(b'password-value',helper.read_bytes())
            helper.write_bytes(b'#!/bin/sh\necho unauthorized\n')
            with self.assertRaisesRegex(ValueError,'fixed installed'):bootstrap.password_helper()

    @unittest.skipUnless(shutil.which('sh'),'POSIX shell required')
    def test_wrapper_redirects_only_our_runtime_helper_and_preserves_fixed_ssh_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);stub=root/'ssh-stub';wrapper=root/'wrapper'
            stub.write_bytes(b'#!/bin/sh\nprintf "%s\\n" "$SSH_ASKPASS" "$@"\n');stub.chmod(0o700)
            code=repair.WRAPPER.replace(b'exec /usr/bin/ssh "$@"',b'exec sh "'+stub.as_posix().encode()+b'" "$@"')
            wrapper.write_bytes(code)
            for helper,expected in (('/run/owrt-remote-fleet/ssh-one/askpass.sh','/opt/owrt-remote/fleet-ssh/ssh-askpass'),
                                    ('/other/askpass.sh','/other/askpass.sh')):
                env={**os.environ,'SSH_ASKPASS':helper}
                result=subprocess.run(['sh',str(wrapper),'-T','root@127.0.0.1','fixed-command'],env=env,capture_output=True,timeout=5,check=True)
                self.assertEqual(result.stdout.decode().splitlines(),[expected,'-T','root@127.0.0.1','fixed-command'])
            self.assertNotIn(b'mount',code);self.assertNotIn(b'chmod',code)

    def test_dropin_only_changes_path_for_fleet_service(self):
        self.assertEqual(set(repair.targets()),{Path('/opt/owrt-remote/fleet-ssh/ssh'),Path('/opt/owrt-remote/fleet-ssh/ssh-askpass'),Path('/etc/systemd/system/owrt-remote-fleet.service.d/askpass.conf')})
        self.assertNotIn(b'EnvironmentFile',repair.UNIT)
        self.assertNotIn(b'ExecStart',repair.UNIT)
        self.assertNotIn(b'SSH_ASKPASS_REQUIRE',repair.UNIT)


if __name__=='__main__':unittest.main()
