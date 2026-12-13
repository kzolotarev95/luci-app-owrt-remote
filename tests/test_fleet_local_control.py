"""Signed local control bundle, old updater ABI and failed-install recovery."""
from contextlib import nullcontext
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock
from tests import test_legacy_security_bridge as fixture

ROOT=fixture.ROOT
sys.path.insert(0,str(ROOT/'vps'))
import hub_fleet_bootstrap

if not hasattr(hub_fleet_bootstrap, 'Payload'):
    raise unittest.SkipTest('Legacy Fleet SSH bootstrap was removed in v126')

spec=importlib.util.spec_from_file_location('fleet_local_control_test',ROOT/'vps/hub_fleet_local.py')
control=importlib.util.module_from_spec(spec);spec.loader.exec_module(control)


class ControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):fixture.BridgeTests.setUpClass()

    def setUp(self):
        self.fx=fixture.BridgeTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.directory=self.fx.root/'local-control';self.directory.mkdir()
        for name,data in {**self.fx.payload,**self.fx.helpers,'update-public-key.pem':self.fx.public,
                          'hub-release.json':self.fx.manifest,'hub-release.sig':self.fx.signature}.items():
            (self.directory/name).write_bytes(data)
        router=self.directory/'router-payload';router.mkdir()
        manifest=(ROOT/'router-update.manifest').read_bytes()
        (router/'router-update.manifest').write_bytes(manifest)
        (router/'router-update.manifest.sig').write_bytes(self.fx.key.sign(manifest))
        import hub_fleet_bootstrap
        for name in hub_fleet_bootstrap.FILES:
            path=router/'files'/name;path.parent.mkdir(parents=True,exist_ok=True)
            value=(ROOT/'files'/name).read_bytes();path.write_bytes(value if name.endswith('.sig') else value.replace(b'\r\n',b'\n'))
        public=mock.patch.object(control,'PUBLIC_KEY',self.fx.public.decode());public.start();self.addCleanup(public.stop)
        helpers=mock.patch.object(control,'HELPERS',self.fx.pins);helpers.start();self.addCleanup(helpers.stop)
        self.bridge=self.fx.make_bridge();self.local=control.Control(self.directory,bridge=self.bridge)

    def test_signed_bundle_and_offline_router_inventory_are_verified_together(self):
        info,payload=control.verify_bundle(self.directory)
        self.assertEqual(info,self.fx.info)
        self.assertEqual(payload['owrt-remote-hub.py'],self.fx.payload['owrt-remote-hub.py'])
        (self.directory/'router-payload/files/usr/sbin/owrt-remote').write_bytes(b'bad')
        with self.assertRaises(ValueError):control.verify_bundle(self.directory)

    def test_unsigned_helper_and_modified_core_are_rejected_before_preflight(self):
        name='hub_fleet_entry.py';original=(self.directory/name).read_bytes()
        (self.directory/name).write_bytes(original+b'\n# unsigned')
        with self.assertRaises(ValueError):control.verify_bundle(self.directory)
        (self.directory/name).write_bytes(original)
        (self.directory/'owrt-remote-hub.py').write_bytes(b'bad')
        with self.assertRaises(ValueError):control.verify_bundle(self.directory)

    def test_real_published_worker_installs_local_signed_bundle_and_preserves_reverse_and_rows(self):
        old=self.fx.published_updater();job=self.fx.job;job['status']='starting';self.fx.write_job()
        self.bridge.run=self.published_runner
        result=self.fx.root/'maintenance-result.json'
        result.write_text(json.dumps({'ok':True,'day':old.dt.date.today().isoformat()}))
        old.HUB_LOG_MAINTENANCE_RESULT=result
        with (mock.patch.object(old,'hub_update_lock',return_value=nullcontext()),
              mock.patch.object(old,'subprocess',SimpleNamespace(run=self.published_runner)),
              mock.patch.object(old,'hub_update_health',return_value=True),
              mock.patch.object(old,'shutil',SimpleNamespace(which=lambda _:True))):
            try:self.local.execute(old,job['id'])
            except OSError:
                self.fail('Published local ABI failed: '+str(old.hub_update_state(self.fx.state/'panel-update').get('message')))
        self.assertEqual(old.hub_update_state(self.fx.state/'panel-update')['status'],'succeeded')
        self.assertEqual(self.fx.xray.read_bytes(),self.fx.original_reverse)
        self.assertEqual(self.fx.rows(),self.fx.original_rows)
        self.assertEqual((self.fx.app/'owrt-remote-hub.py').read_bytes(),self.fx.payload['owrt-remote-hub.py'])
        self.assertTrue((self.bridge.fleet/'router-payload/router-update.manifest').is_file())

    def published_runner(self,args,**kwargs):
        if args[:2]==['systemctl','restart']:return subprocess.CompletedProcess(args,0,b'',b'')
        if args[:2] in (['systemctl','is-active'],['systemctl','is-enabled']):return subprocess.CompletedProcess(args,0,b'active\n',b'')
        return self.fx.runner(args,**kwargs)

    def test_confirmed_installation_never_allows_legacy_rollback(self):
        self.fx.job['status']='succeeded';self.fx.write_job()
        with mock.patch.object(self.local,'install_lock',return_value=nullcontext()):
            with self.assertRaisesRegex(ValueError,'failed initial'):self.local.rollback()
        self.fx.unchanged()

    def test_driver_uses_verified_offline_payload_and_corruption_never_falls_back_to_network(self):
        self.bridge.install(self.fx.backup);self.fx.copy_new_core(status='succeeded')
        import hub_fleet_bootstrap
        import hub_fleet_driver
        import hub_release
        hub=SimpleNamespace(__file__=str(self.fx.app/'owrt-remote-hub.py'),
            HUB_ROUTER_MANIFEST_SHA256=fixture.base.hub.HUB_ROUTER_MANIFEST_SHA256,
            signed_release_module=lambda:hub_release,fleet_module=lambda name:hub_fleet_bootstrap)
        destination=self.bridge.fleet/'router-payload'
        import shutil
        shutil.copytree(self.directory/'router-payload',destination)
        driver=hub_fleet_driver.FleetDriver(self.fx.database,hub)
        with mock.patch.object(hub_fleet_bootstrap.Payload,'download') as network:
            payload=driver.approved_payload()
            self.assertEqual(len(payload.files),25);network.assert_not_called()
            (destination/'files/usr/sbin/owrt-remote').write_bytes(b'bad')
            driver.payload=None
            with self.assertRaises(ValueError):driver.approved_payload()
            network.assert_not_called()

    def test_prepare_saves_consistent_database_and_starts_only_the_fixed_independent_unit(self):
        self.fx.job['status']='failed';self.fx.write_job()
        calls=[]
        def run(args,**kwargs):
            if args[0]=='systemd-run':calls.append(args);return subprocess.CompletedProcess(args,0,b'',b'')
            return self.fx.runner(args,**kwargs)
        self.bridge.run=run
        self.local.preflight=lambda bridge:{'revision':control.BASELINE}
        result=self.local.prepare_locked()
        self.assertTrue((Path(result['backup'])/'hub.db').is_file())
        self.assertEqual(self.fx.rows(),self.fx.original_rows)
        self.assertEqual(self.fx.xray.read_bytes(),self.fx.original_reverse)
        self.assertEqual((self.fx.app/'owrt-remote-hub.py').read_bytes(),self.fx.legacy_source)
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][1],'--unit=owrt-remote-panel-update-'+result['job_id'])
        self.assertEqual(calls[0][-2:],[ 'worker',result['job_id']])
        self.assertFalse((self.bridge.fleet/'state.json').exists())

    def test_failed_unit_start_marks_the_job_failed_without_replacing_hub_or_router_config(self):
        self.fx.job['status']='failed';self.fx.write_job()
        self.bridge.run=lambda *args,**kwargs:subprocess.CompletedProcess(args,1,b'',b'')
        self.local.preflight=lambda bridge:{'revision':control.BASELINE}
        with self.assertRaises(OSError):self.local.prepare_locked()
        job=json.loads((self.fx.state/'panel-update/job.json').read_bytes())
        self.assertEqual(job['status'],'failed')
        self.assertFalse((self.fx.state/'panel-update/candidate.py').exists())
        self.assertEqual((self.fx.app/'owrt-remote-hub.py').read_bytes(),self.fx.legacy_source)
        self.assertEqual(self.fx.rows(),self.fx.original_rows)

    def test_failed_install_recovery_restores_only_the_verified_baseline_before_any_device_attempt(self):
        self.bridge.install(self.fx.backup);self.fx.copy_new_core(status='failed')
        (self.fx.state/'panel-update/previous.py').write_bytes(self.fx.legacy_source)
        self.bridge.run=self.published_runner
        with mock.patch.object(self.local,'install_lock',return_value=nullcontext()):result=self.local.rollback()
        self.assertEqual(result['revision'],control.BASELINE)
        self.fx.unchanged()

    def test_failed_job_cannot_roll_back_after_any_router_attempt(self):
        self.bridge.install(self.fx.backup);self.fx.copy_new_core(status='failed')
        (self.fx.state/'panel-update/previous.py').write_bytes(self.fx.legacy_source)
        path=self.bridge.fleet/'state.json';state=json.loads(path.read_bytes())
        state['nodes']['main']['attempt_started']=1;path.write_text(json.dumps(state))
        with mock.patch.object(self.local,'install_lock',return_value=nullcontext()):
            with self.assertRaisesRegex(ValueError,'Device preparation'):self.local.rollback()
        self.assertEqual((self.fx.app/'owrt-remote-hub.py').read_bytes(),self.fx.payload['owrt-remote-hub.py'])


if __name__=='__main__':unittest.main()
