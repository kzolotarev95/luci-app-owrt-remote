"""Exercise Windows PowerShell 5.1 native argv, then the real shell preflight."""
import base64
import os
from pathlib import Path
import re
import shutil
import shlex
import subprocess
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
CSC=Path('C:/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe')
GIT=Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Git/usr/bin'
BUNDLE=ROOT/'.local-hub/v126-local-s1260001/router'


@unittest.skipUnless(os.name=='nt' and CSC.is_file() and BUNDLE.is_dir(), 'Windows local deployment fixture required')
class PowerShellTransportTests(unittest.TestCase):
    bundle=BUNDLE
    installer=ROOT/'vps/deploy-router-v126.ps1'
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory(prefix='v126-native-argv-')
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root=Path(cls.temp.name)
        source=cls.root/'capture.cs'
        source.write_text('''using System;
using System.IO;
using System.Diagnostics;
class Capture {
 static int Main(string[] args) {
  string name=Path.GetFileNameWithoutExtension(Process.GetCurrentProcess().MainModule.FileName);
  string[] encoded=Array.ConvertAll(args,a=>Convert.ToBase64String(System.Text.Encoding.UTF8.GetBytes(a)));
  File.WriteAllLines(Path.Combine(Environment.GetEnvironmentVariable("OWRT_V126_NATIVE_CAPTURE"),name+".txt"),encoded);
  return 0;
 }
}''')
        subprocess.run([str(CSC),'/nologo','/out:'+str(cls.root/'ssh.exe'),str(source)],check=True,capture_output=True)
        shutil.copyfile(cls.root/'ssh.exe',cls.root/'scp.exe')

    def capture_command(self,action):
        env={**os.environ,'OWRT_V126_NATIVE_CAPTURE':str(self.root),
             'PATH':str(self.root)+os.pathsep+str(GIT)+os.pathsep+os.environ['PATH']}
        # A pwsh host may export only its own module locations. Let Windows
        # PowerShell construct its native 5.1 module path for this child.
        env={k:v for k,v in env.items() if k.upper()!='PSMODULEPATH'}
        result=subprocess.run(['powershell.exe','-NoProfile','-ExecutionPolicy','Bypass','-File',
            str(self.installer),'-Action',action],env=env,capture_output=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
        args=[base64.b64decode(line).decode() for line in (self.root/'ssh.txt').read_text().splitlines()]
        self.assertEqual(args[:4],['-T','-o','ConnectTimeout=10','root@192.168.2.1'])
        self.assertEqual(len(args),5)
        command=args[-1]
        self.assertNotIn('"',command)
        match=re.fullmatch(r'printf %s ([A-Za-z0-9+/=]+) \| base64 -d > (/tmp/owrt-v126-router-[a-f0-9]{32}/launch.sh) && sh \2',command)
        self.assertIsNotNone(match,command)
        shell=base64.b64decode(match[1]).decode()
        self.assertIn('sh install.sh '+action.lower()+' ',shell)
        return command,shell,match[2].removesuffix('/launch.sh'),env

    def preflight(self,action,corrupt=False):
        command,shell,remote,env=self.capture_command(action)
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            stage=Path(directory)/'stage';shutil.copytree(self.bundle,stage)
            if corrupt:(stage/'install.sh').write_bytes(b'unsigned changed installer')
            release=Path(directory)/'openwrt_release';release.write_text('fixture')
            shell=shell.replace(remote,stage.as_posix()).replace('/etc/openwrt_release',release.as_posix())
            shell=shell.replace('/etc/owrt-remote/panel-update-public-key.pem',shlex.quote((ROOT/'files/etc/owrt-remote/panel-update-public-key.pem').as_posix()))
            # The real signed installer is tested separately. Here execution
            # stops after its native transport, hashes and signature checks.
            shell=shell.replace('sh install.sh '+action.lower()+' '+stage.as_posix(),'printf WRAPPER_PREFLIGHT_OK')
            encoded=base64.b64encode(shell.encode()).decode()
            native=re.sub(r'(?<=printf %s )[A-Za-z0-9+/=]+',encoded,command,count=1).replace(remote,stage.as_posix())
            result=subprocess.run([str(GIT/'sh.exe'),'-c',native],env=env,capture_output=True,timeout=15)
            if corrupt:
                self.assertNotEqual(result.returncode,0)
                self.assertNotIn(b'WRAPPER_PREFLIGHT_OK',result.stdout)
            else:
                self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
                self.assertIn(b'WRAPPER_PREFLIGHT_OK',result.stdout)

    def test_install_status_and_rollback_survive_real_powershell_native_quoting(self):
        for action in ('Install','Status','Rollback'):
            with self.subTest(action=action):self.preflight(action)

    def test_changed_installer_stops_before_execution(self):
        self.preflight('Install',corrupt=True)


@unittest.skipUnless((ROOT/'.local-hub/router-panel-v126-r9/router').is_dir(), 'Reviewed v126-r9 router fixture required')
class V126R9PowerShellTransportTests(PowerShellTransportTests):
    bundle=ROOT/'.local-hub/router-panel-v126-r9/router'
    installer=ROOT/'vps/deploy-router-v126-r9.ps1'


if __name__=='__main__':unittest.main()
