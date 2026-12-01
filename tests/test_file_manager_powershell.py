"""Capture real Windows PowerShell native argv without touching a server."""
import base64
import os
from pathlib import Path
import re
import subprocess
import unittest
from tests.test_v126_powershell_transport import PowerShellTransportTests,CSC,ROOT


@unittest.skipUnless(os.name=='nt' and CSC.is_file() and (ROOT/'.local-hub/file-manager-s1260007').is_dir(),'Windows local file manager bundle required')
class FileManagerPowerShellTests(unittest.TestCase):
    setUpClass=classmethod(PowerShellTransportTests.setUpClass.__func__)

    def test_install_and_rollback_transport_preserves_all_remote_shell_quotes(self):
        env={k:v for k,v in os.environ.items() if k.upper()!='PSMODULEPATH'}
        env.update(OWRT_V126_NATIVE_CAPTURE=str(self.root),PATH=str(self.root)+os.pathsep+env['PATH'])
        for action in ['Install','Status','Rollback']:
            command=['powershell.exe','-NoProfile','-ExecutionPolicy','Bypass','-File',str(ROOT/'vps/deploy-file-manager.ps1'),'-Action',action]
            if action=='Rollback':command+=['-Backup','/root/owrt-hub-v126-before-20261201-000000-12345678']
            result=subprocess.run(command,env=env,capture_output=True,timeout=30)
            self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
            args=[base64.b64decode(line).decode() for line in (self.root/'ssh.txt').read_text().splitlines()]
            self.assertEqual(args[:4],['-T','-o','ConnectTimeout=10','root@13.143.167.219'])
            self.assertEqual(len(args),5)
            match=re.fullmatch(r'printf %s ([A-Za-z0-9+/=]+) \| base64 -d > (/tmp/owrt-file-manager-[a-f0-9]{32}/launch.sh) && sh \2',args[-1])
            self.assertIsNotNone(match)
            remote=base64.b64decode(match[1]).decode()
            self.assertIn('/install.py '+action.lower()+' --expected-ip 13.143.167.219',remote)
            if action=='Install':self.assertIn('if [ "$result" -eq 0 ]; then systemd-run',remote)
            if action=='Rollback':self.assertIn('--backup /root/owrt-hub-v126-before-20261201-000000-12345678',remote)


if __name__=='__main__':unittest.main()
