import hashlib
import importlib.util
import json
from pathlib import Path
import unittest
from unittest import mock
from tests import test_hub_update as base

spec=importlib.util.spec_from_file_location('local_port_check_install',base.ROOT/'scripts/install-hub-port-check-fix.py')
install=importlib.util.module_from_spec(spec);spec.loader.exec_module(install)


class LocalSignedPortFixTests(unittest.TestCase):
    setUp=base.UpdateTests.setUp

    def bundle(self):
        directory=self.root/'bundle';directory.mkdir()
        files={**self.release_files,'owrt-remote-hub.py':base.NEW}
        for name,value in files.items():(directory/name).write_bytes(value)
        raw=json.dumps({'schema':1,'sequence':2010003,'files':{name:{'size':len(data),'sha256':hashlib.sha256(data).hexdigest()}
            for name,data in files.items()}}).encode()
        (directory/'hub-release.json').write_bytes(raw)
        (directory/'hub-release.sig').write_bytes(self.signing_key.sign(raw))
        verifier=base.hub.signed_release_module()
        verifier.FILES={name:4194304 for name in files}
        return directory

    def prepare_local(self,bundle):
        with mock.patch.object(install,'APP',self.target.parent),mock.patch.object(base.hub,'HubUpdateManager',return_value=self.manager):
            return install.prepare(base.hub,bundle)

    def test_local_signed_bundle_uses_existing_worker_and_keeps_signed_components(self):
        manager,files,info=self.prepare_local(self.bundle())
        with mock.patch.object(base.hub.subprocess,'run'):
            job=manager.start(manager.remote_revision)
            self.assertEqual(base.hub.run_hub_update_worker(job['id'],self.directory,self.target),0)
        self.assertEqual(self.target.read_bytes(),base.NEW)
        self.assertEqual(base.hub.hub_update_state(self.directory)['status'],'succeeded')
        self.assertEqual(base.hub.hub_update_trust(self.directory)['sequence'],info['sequence'])
        for name,value in files.items():
            if name!='owrt-remote-hub.py':self.assertEqual(self.target.with_name(name).read_bytes(),value)

    def test_local_corrupted_component_stops_before_worker_or_install(self):
        directory=self.bundle();(directory/'hub_fleet_driver.py').write_bytes(b'unsigned edit')
        with self.assertRaises(ValueError):self.prepare_local(directory)
        self.assertEqual(self.target.read_bytes(),base.SOURCE)
        self.assertFalse((self.directory/'job.json').exists())

    def test_local_older_signed_sequence_stops_before_worker(self):
        directory=self.bundle()
        (self.directory/'trusted-release.json').write_text(json.dumps({'sequence':2010004,'manifest_sha256':'a'*64}))
        with self.assertRaisesRegex(ValueError,'older than'):self.prepare_local(directory)
        self.assertEqual(self.target.read_bytes(),base.SOURCE)


if __name__=='__main__':unittest.main()
