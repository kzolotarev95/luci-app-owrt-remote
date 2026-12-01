"""Native Windows argv for the explicit-target reverse correction installer."""
import base64
import os
from pathlib import Path
import re
import subprocess
import unittest
from tests.test_v126_powershell_transport import PowerShellTransportTests, CSC, ROOT


@unittest.skipUnless(os.name=='nt' and CSC.is_file() and (ROOT/'.local-hub/reverse-tunnel-s1260016').is_dir(),'local signed reverse fix required')
class ReverseFixTransportTests(unittest.TestCase):
    setUpClass=classmethod(PowerShellTransportTests.setUpClass.__func__)

    def test_install_status_and_rollback_use_only_explicit_test_vps(self):
        env={k:v for k,v in os.environ.items() if k.upper()!='PSMODULEPATH'}
        env.update(OWRT_V126_NATIVE_CAPTURE=str(self.root),PATH=str(self.root)+os.pathsep+env['PATH'])
        for action in ['Install','Status','Rollback']:
            args=['powershell.exe','-NoProfile','-ExecutionPolicy','Bypass','-File',str(ROOT/'vps/deploy-reverse-tunnel-fix.ps1'),'-Vps','root@185.231.246.182','-Action',action]
            if action=='Rollback':args+=['-Backup','/root/owrt-hub-v126-before-20261201-000000-12345678']
            result=subprocess.run(args,env=env,capture_output=True,timeout=30)
            self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
            argv=[base64.b64decode(line).decode() for line in (self.root/'ssh.txt').read_text().splitlines()]
            self.assertEqual(argv[:4],['-T','-o','ConnectTimeout=10','root@185.231.246.182'])
            self.assertEqual(len(argv),5)
            match=re.fullmatch(r'printf %s ([A-Za-z0-9+/=]+) \| base64 -d > (/tmp/owrt-hub-reverse-[a-f0-9]{32}/launch.sh) && sh \2',argv[-1])
            self.assertIsNotNone(match)
            remote=base64.b64decode(match[1]).decode()
            self.assertIn('--expected-ip 185.231.246.182',remote)
            self.assertNotIn('13.143.167.219',remote)
