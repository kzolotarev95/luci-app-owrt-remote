import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT=Path(__file__).resolve().parents[1]
GIT=Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Git/usr/bin'
SH=str(GIT/'sh.exe') if os.name=='nt' else shutil.which('sh')
spec=importlib.util.spec_from_file_location('v126_patch_inventory',ROOT/'scripts/router-update-manifest.py')
inventory=importlib.util.module_from_spec(spec);spec.loader.exec_module(inventory)


@unittest.skipUnless(SH,'POSIX shell required')
class V126RouterPatchTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.base=Path(temp.name);self.device=self.base/'router';self.stage=self.base/'stage'
        self.stage.mkdir();self.device.mkdir()
        key=Ed25519PrivateKey.generate()
        trust=self.device/'etc/owrt-remote/panel-update-public-key.pem';trust.parent.mkdir(parents=True)
        trust.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
        self.previous={}
        for name,mode in inventory.FILES.items():
            path=self.stage/'files'/name;path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes((ROOT/'files'/name).read_bytes().replace(b'\r\n',b'\n'))
            target=self.device/name;target.parent.mkdir(parents=True,exist_ok=True)
            old=(b'125 9\n' if name.endswith('panel-version') else b'#!/bin/sh\n# previous local code\n')
            if name=='etc/init.d/owrt-remote':old=b'#!/bin/sh\ncase "$1" in running) exit 1;; *) exit 0;; esac\n'
            target.write_bytes(old);target.chmod(int(mode,8));self.previous[name]=old
        self.config=self.device/'etc/config/owrtremote';self.config.parent.mkdir(parents=True,exist_ok=True)
        self.config.write_bytes(b"config remote 'main'\n option transport_security 'tls'\n option vps_port '8445'\n")
        self.web=self.device/'etc/owrt-remote/web.key';self.web.write_bytes(b'private-panel-key')
        self.xray=self.device/'etc/xray/client.json';self.xray.parent.mkdir(parents=True);self.xray.write_bytes(b'private-working-json')
        self.binary=self.device/'tmp/owrt-xray/xray';self.binary.parent.mkdir(parents=True);self.binary.write_bytes(b'working-xray-binary')
        raw=(ROOT/'router-update.manifest').read_bytes().replace(b'\r\n',b'\n')
        (self.stage/'router-update.manifest').write_bytes(raw);(self.stage/'router-update.manifest.sig').write_bytes(key.sign(raw))
        script=(ROOT/'scripts/router-v126-local.sh').read_bytes().replace(b'\r\n',b'\n')
        (self.stage/'install.sh').write_bytes(script)
        local=('OWRT_LOCAL_ROUTER_V126 1\n'+hashlib.sha256(script).hexdigest()+'  install.sh\n'+hashlib.sha256(raw).hexdigest()+'  router-update.manifest\n').encode()
        (self.stage/'local.manifest').write_bytes(local);(self.stage/'local.manifest.sig').write_bytes(key.sign(local))
        self.env={**os.environ,'OWRT_V126_TEST_ROOT':self.device.as_posix()}
        if os.name=='nt':self.env['PATH']=str(GIT)+os.pathsep+self.env['PATH']

    def action(self,name):
        return subprocess.run([SH,(self.stage/'install.sh').as_posix(),name,self.stage.as_posix()],
            env=self.env,capture_output=True,timeout=50)

    def preserved(self):
        self.assertIn(b"vps_port '8445'",self.config.read_bytes())
        self.assertEqual(self.web.read_bytes(),b'private-panel-key')
        self.assertEqual(self.xray.read_bytes(),b'private-working-json')
        self.assertEqual(self.binary.read_bytes(),b'working-xray-binary')

    def test_install_and_rollback_all_agent_ui_files_preserve_private_state(self):
        p=self.action('install');self.assertEqual(p.returncode,0,p.stderr.decode())
        self.assertIn(b'V126_ROUTER_INSTALLED',p.stdout)
        self.assertEqual((self.device/'usr/share/owrt-remote/panel-version').read_bytes(),b'126 10\n')
        self.preserved()
        p=self.action('rollback');self.assertEqual(p.returncode,0,p.stderr.decode())
        for name,old in self.previous.items():self.assertEqual((self.device/name).read_bytes(),old,name)
        self.preserved()

    def test_corrupt_payload_is_rejected_before_installation(self):
        (self.stage/'files/usr/sbin/owrt-remote').write_bytes(b'unsigned change')
        self.assertNotEqual(self.action('install').returncode,0)
        for name,old in self.previous.items():self.assertEqual((self.device/name).read_bytes(),old)
        self.preserved()

    def test_new_revision_keeps_older_local_backup(self):
        old=self.device/'etc/owrt-remote/local-v126-backup'
        old.mkdir();(old/'keep').write_bytes(b'older recovery snapshot')
        p=self.action('install');self.assertEqual(p.returncode,0,p.stderr.decode())
        self.assertEqual((old/'keep').read_bytes(),b'older recovery snapshot')
        self.assertTrue((self.device/'etc/owrt-remote/local-v126-r10-backup/complete').is_file())
        p=self.action('rollback');self.assertEqual(p.returncode,0,p.stderr.decode())
        self.assertEqual((old/'keep').read_bytes(),b'older recovery snapshot')

    def test_later_operator_code_is_not_overwritten_by_rollback(self):
        p=self.action('install');self.assertEqual(p.returncode,0,p.stderr.decode())
        agent=self.device/'usr/sbin/owrt-remote';agent.write_bytes(b'later operator code')
        self.assertNotEqual(self.action('rollback').returncode,0)
        self.assertEqual(agent.read_bytes(),b'later operator code')


if __name__=='__main__':unittest.main()
