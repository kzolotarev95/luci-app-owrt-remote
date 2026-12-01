"""Signed local router patch changes only code and supports exact code rollback."""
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
spec=importlib.util.spec_from_file_location('wan_patch_prepare',ROOT/'scripts/prepare-router-wan-check.py')
builder=importlib.util.module_from_spec(spec);spec.loader.exec_module(builder)


@unittest.skipUnless(SH,'POSIX shell required')
class RouterPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);source=self.root/'source';source.mkdir()
        self.device=self.root/'device';self.stage=self.root/'stage'
        self.key=Ed25519PrivateKey.generate();keypath=self.root/'key.pem'
        keypath.write_bytes(self.key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        for name in builder.FILES:
            if name.endswith('panel-version'):continue
            relative='scripts/'+name if name=='router-wan-check-patch.sh' else 'files/'+name
            destination=source/relative;destination.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(ROOT/relative,destination)
        keyfile=source/'files/etc/owrt-remote/panel-update-public-key.pem';keyfile.parent.mkdir(parents=True)
        keyfile.write_bytes(self.key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
        oldroot=builder.ROOT
        try:builder.ROOT=source;builder.prepare(self.stage,keypath)
        finally:builder.ROOT=oldroot
        trust=self.device/'etc/owrt-remote/panel-update-public-key.pem';trust.parent.mkdir(parents=True)
        trust.write_bytes(keyfile.read_bytes())
        self.previous={}
        for name in builder.FILES[:-1]:
            data=b'125 9\n' if name.endswith('panel-version') else b'#!/bin/sh\n# exact previous fixture\n'
            path=self.device/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
            self.previous[name]=data
        self.config=self.device/'etc/config/owrtremote';self.config.parent.mkdir(parents=True)
        self.config.write_bytes(b"config remote 'main'\n option vps_port '8444'\n option transport_security 'tls'\n")
        self.env={**os.environ,'OWRT_PATCH_ROOT':self.device.as_posix()}
        if os.name=='nt':self.env['PATH']=str(GIT)+os.pathsep+self.env['PATH']

    def run_patch(self,action):
        return subprocess.run([SH,(self.stage/'router-wan-check-patch.sh').as_posix(),action,self.stage.as_posix()],
                              capture_output=True,env=self.env,timeout=30)

    def test_install_status_and_rollback_preserve_tls_and_operator_settings(self):
        before=self.config.read_bytes()
        p=self.run_patch('install');self.assertEqual(p.returncode,0,p.stderr.decode())
        self.assertIn(b'INSTALL_OK',p.stdout)
        self.assertEqual(self.config.read_bytes(),before)
        self.assertEqual((self.device/'usr/share/owrt-remote/panel-version').read_bytes(),b'125 12\n')
        self.assertIn(b'code_matches=1',self.run_patch('status').stdout)
        self.assertIn(b'ALREADY_INSTALLED',self.run_patch('install').stdout)
        p=self.run_patch('rollback');self.assertEqual(p.returncode,0,p.stderr.decode())
        for name,data in self.previous.items():self.assertEqual((self.device/name).read_bytes(),data)
        self.assertEqual(self.config.read_bytes(),before)

    def test_corrupt_payload_refused_before_code_is_changed(self):
        (self.stage/'usr/lib/owrt-remote/wan.sh').write_bytes(b'# changed after signing\n')
        self.assertNotEqual(self.run_patch('install').returncode,0)
        for name,data in self.previous.items():self.assertEqual((self.device/name).read_bytes(),data)

    def test_rollback_refuses_to_erase_later_operator_code(self):
        self.assertEqual(self.run_patch('install').returncode,0)
        path=self.device/'usr/sbin/owrt-remote';path.write_bytes(b'# newer operator code\n')
        self.assertNotEqual(self.run_patch('rollback').returncode,0)
        self.assertEqual(path.read_bytes(),b'# newer operator code\n')


if __name__=='__main__':unittest.main()
