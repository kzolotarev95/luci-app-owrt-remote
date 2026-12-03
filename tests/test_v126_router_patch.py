"""Exercise the frozen v126 local router installer against pinned v126 inputs.

router-v126-local.sh is a one-off migration installer for the v126 release: it
hard-codes `version 126`, emits V126_ROUTER_* markers and writes backups to
local-v126-r<release>-backup. It is intentionally frozen and must never be
re-pointed at the current package version. This test therefore builds its own
v126 manifest (version 126 / release 10) and a deterministic v126 payload
instead of reading the live router-update.manifest and files/, so a future
version bump cannot silently break it.
"""
import hashlib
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

# Frozen file set of the v126-r10 payload. Pinned as a literal so the v126
# installer test cannot drift when the current package gains or drops files.
V126_FILES={
    'usr/sbin/owrt-remote':'0755',
    'usr/lib/owrt-remote/wan.sh':'0644',
    'usr/lib/owrt-remote/control.sh':'0644',
    'usr/lib/owrt-remote/apply-config.sh':'0644',
    'usr/lib/owrt-remote/migration.sh':'0644',
    'usr/lib/owrt-remote/bootstrap.sh':'0644',
    'usr/lib/owrt-remote/verify-xray.sh':'0644',
    'usr/lib/owrt-remote/upgrade.sh':'0644',
    'etc/owrt-remote/xray-trusted-catalog':'0644',
    'etc/owrt-remote/xray-trusted-catalog.sig':'0644',
    'etc/owrt-remote/xray-update-public-key.pem':'0644',
    'usr/lib/owrt-remote/tachyon.sh':'0644',
    'usr/lib/owrt-remote/retire-logs.sh':'0644',
    'usr/lib/owrt-remote/panel-update.sh':'0644',
    'usr/lib/owrt-remote/panel-download.sh':'0644',
    'etc/init.d/owrt-remote':'0755',
    'etc/init.d/owrt-remote-migration':'0755',
    'etc/hotplug.d/iface/99-owrt-remote':'0755',
    'www/cgi-bin/owrt-remote':'0755',
    'www/luci-static/resources/owrt_remote_effects.js':'0644',
    'www/luci-static/resources/owrt_remote_update.js':'0644',
    'www/luci-static/resources/view/owrt_remote.js':'0644',
    'usr/share/luci/menu.d/luci-app-owrt-remote.json':'0644',
    'usr/share/rpcd/acl.d/luci-app-owrt-remote.json':'0644',
    'usr/share/owrt-remote/panel-version':'0644',
}


def v126_payload(name):
    """Deterministic frozen v126 file contents; shell-checked paths stay valid shell."""
    if name=='usr/share/owrt-remote/panel-version':
        return b'126 10\n'
    if name.endswith('.sh') or name.startswith(('usr/sbin/','etc/init.d/','etc/hotplug.d/','www/cgi-bin/')):
        return b'#!/bin/sh\n# frozen v126 fixture\n'
    return b'frozen v126 fixture '+name.encode()+b'\n'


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
        for name,mode in V126_FILES.items():
            path=self.stage/'files'/name;path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(v126_payload(name))
            target=self.device/name;target.parent.mkdir(parents=True,exist_ok=True)
            old=(b'125 9\n' if name.endswith('panel-version') else b'#!/bin/sh\n# previous local code\n')
            if name=='etc/init.d/owrt-remote':old=b'#!/bin/sh\ncase "$1" in running) exit 1;; *) exit 0;; esac\n'
            target.write_bytes(old);target.chmod(int(mode,8));self.previous[name]=old
        self.config=self.device/'etc/config/owrtremote';self.config.parent.mkdir(parents=True,exist_ok=True)
        self.config.write_bytes(b"config remote 'main'\n option transport_security 'tls'\n option vps_port '8445'\n")
        self.web=self.device/'etc/owrt-remote/web.key';self.web.write_bytes(b'private-panel-key')
        self.xray=self.device/'etc/xray/client.json';self.xray.parent.mkdir(parents=True);self.xray.write_bytes(b'private-working-json')
        self.binary=self.device/'tmp/owrt-xray/xray';self.binary.parent.mkdir(parents=True);self.binary.write_bytes(b'working-xray-binary')
        lines=['OWRT_ROUTER_UPDATE 1','version 126','release 10']
        for name,mode in V126_FILES.items():
            lines.append(hashlib.sha256((self.stage/'files'/name).read_bytes()).hexdigest()+' '+mode+' '+name)
        raw=('\n'.join(lines)+'\n').encode()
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
