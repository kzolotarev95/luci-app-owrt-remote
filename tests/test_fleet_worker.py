"""Durable root-worker boundaries and final TLS profile retirement."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock
from tests import test_fleet_driver as fixture
from tests import hub_http_fixture as http_fixture

driver_module=fixture.driver_module


class RetirementTests(unittest.TestCase):
    # Reuse actual SQLite/config/TLS setup without collecting its tests twice.
    setUp=fixture.ServerTransportTests.setUp
    row=fixture.ServerTransportTests.row
    write_config=fixture.ServerTransportTests.write_config
    plan=fixture.ServerTransportTests.plan
    node=fixture.ServerTransportTests.node
    prepare=fixture.ServerTransportTests.prepare
    activate=fixture.ServerTransportTests.activate
    def ready(self):
        self.env.write_bytes(self.env.read_bytes()+b'OWRT_REMOTE_AGENT_TOKEN=obsolete-shared-fixture\n')
        self.activate()
        with self.app.fleet.transaction() as state:
            state.update(phase='retiring',commit_decided=True,legacy_retired=True)
            for node in state['nodes'].values(): node['phase']='confirmed'
        self.status={'ok':True,'revision':self.plan()['target_revision'],'security_revision':1,
                     'transport_security':'tls','migration_id':self.plan()['id'],'legacy_retired':True}
        self.driver.hub_status=lambda:dict(self.status)
        self.old=self.root/'agent.token'; self.old.write_bytes(b'obsolete-shared-fixture')
        self.new=self.root/'agent-credentials-v2.key'; self.new.write_bytes(b'preserve-new-master')

    def test_final_profile_requires_runtime_and_database_proof_then_cleans_only_owned_old_files(self):
        self.ready(); self.driver.retire(self.plan())
        record=self.driver.load(self.plan()); self.assertEqual(record['stage'],'retired')
        final=self.app.fleet.directory/'last-working'
        seal=json.loads((final/'ready.json').read_bytes())
        self.assertEqual(seal['transport_security'],'tls')
        self.assertEqual((final/'xray.json').read_bytes(),self.config.read_bytes())
        self.assertEqual((final/'hub.env').read_bytes(),self.env.read_bytes())
        self.assertNotIn(b'OWRT_REMOTE_AGENT_TOKEN',self.env.read_bytes())
        self.assertEqual(seal['files']['xray.json'],hashlib.sha256(self.config.read_bytes()).hexdigest())
        self.assertFalse((self.driver.directory/'previous.json').exists())
        self.assertFalse((self.driver.directory/'previous.env').exists())
        self.assertFalse(self.old.exists()); self.assertEqual(self.new.read_bytes(),b'preserve-new-master')
        self.assertEqual(self.row()['notes'],'Keep notes')
        with self.assertRaisesRegex(ValueError,'COMMIT'): self.driver.rollback_trial(self.plan())
        self.driver.retire(self.plan())  # loss of the final reply does not downgrade/restart
        self.assertFalse(any(call==['systemctl','restart','owrt-remote'] for call in self.runner.calls))

    def test_wrong_runtime_restarts_only_hub_and_requires_verified_new_health(self):
        self.ready(); correct=copy.deepcopy(self.status)
        self.status['transport_security']='none'
        def run(args,**kwargs):
            if args==['systemctl','restart','owrt-remote']: self.status.update(correct)
            return self.runner(args,**kwargs)
        self.driver.run=run; self.driver.retire(self.plan())
        self.assertIn(['systemctl','restart','owrt-remote'],self.runner.calls)
        self.assertEqual(self.driver.load(self.plan())['stage'],'retired')

    def test_runtime_restart_failure_keeps_previous_snapshot_and_does_not_bless_last_working(self):
        self.ready(); self.status['revision']='0'*64
        self.runner.fail='owrt-remote'
        with self.assertRaises(OSError): self.driver.retire(self.plan())
        self.assertTrue(self.old.exists()); self.assertTrue((self.driver.directory/'previous.json').exists())
        self.assertFalse((self.app.fleet.directory/'last-working/ready.json').exists())
        self.assertTrue(self.plan()['commit_decided'])

    def test_unconfirmed_changed_identity_or_changed_config_cannot_be_retired(self):
        self.ready(); state=self.plan(); state['commit_decided']=False
        with self.assertRaises(ValueError): self.driver.retire(state)
        state=self.plan(); state['nodes']['main']['phase']='committed'
        with self.assertRaises(ValueError): self.driver.retire(state)
        with self.app.conn() as conn: conn.execute("update routers set vless_uuid='changed'")
        with self.assertRaises(ValueError): self.driver.retire(self.plan())
        self.assertTrue(self.old.exists()); self.assertFalse((self.app.fleet.directory/'last-working/ready.json').exists())

    def test_lost_cleanup_after_retired_journal_is_repeated_without_old_snapshot_requirement(self):
        self.ready()
        original=Path.unlink
        def fail_one(path,*args,**kwargs):
            if path==self.driver.directory/'previous.env': raise OSError('fixture power loss')
            return original(path,*args,**kwargs)
        with mock.patch.object(Path,'unlink',fail_one):
            with self.assertRaises(OSError): self.driver.retire(self.plan())
        self.assertEqual(self.driver.load(self.plan())['stage'],'retired')
        self.assertFalse((self.driver.directory/'previous.json').exists())
        self.driver.retire(self.plan())
        self.assertFalse((self.driver.directory/'previous.env').exists()); self.assertFalse(self.old.exists())


@unittest.skipUnless(hasattr(driver_module, 'FleetWorker'), 'Legacy Fleet worker API was removed in v126')
class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.app=mock.Mock(); self.hub=mock.Mock(HUB_LOADED_REVISION='a'*64)
        self.state={'id':'b'*32,'target_revision':'a'*64,'phase':'preparing'}
        self.app.fleet.raw.side_effect=lambda:copy.deepcopy(self.state)
        self.stop=mock.Mock(); self.stop.is_set.return_value=False
        self.driver=mock.Mock(); self.worker=driver_module.FleetWorker(self.app,self.hub,self.driver)

    def test_worker_continues_from_durable_state_and_stops_at_complete(self):
        def tick(driver): self.assertIs(driver,self.driver); self.state['phase']='complete'
        self.app.fleet.tick.side_effect=tick
        self.assertEqual(self.worker.run('b'*32,self.stop),'complete')
        self.app.fleet.tick.assert_called_once_with(self.driver); self.stop.wait.assert_called_once_with(3)

    def test_changed_campaign_or_code_cannot_drive_migration(self):
        for campaign in ('bad','c'*32):
            with self.assertRaises(ValueError): self.worker.run(campaign,self.stop)
        self.hub.HUB_LOADED_REVISION='d'*64
        with self.assertRaises(ValueError): self.worker.run('b'*32,self.stop)
        self.app.fleet.tick.assert_not_called()

    def test_unexpected_error_does_not_echo_credentials_or_discard_commit(self):
        self.state.update(phase='committing',commit_decided=True)
        self.app.fleet.tick.side_effect=OSError('private-password-and-profile')
        self.app.fleet.transaction.return_value=mock.MagicMock()
        self.app.fleet.transaction.return_value.__enter__.return_value=self.state
        self.stop.wait.side_effect=lambda delay:self.stop.is_set.configure_mock(return_value=True)
        self.worker.run('b'*32,self.stop)
        self.assertTrue(self.state['commit_decided']); self.assertEqual(self.state['phase'],'committing')
        self.assertNotIn('private-password',self.state['error'])

    def test_approved_payload_requires_signed_matching_installed_release_before_network_fetch(self):
        # A release download must not be substituted by a free-form source URL
        # or caller-supplied shell operation. The exact negative path is enough
        # here; real Ed25519 verification is covered by the bootstrap suite.
        app=mock.Mock(); app.fleet.directory=Path('not-an-approved-release')
        driver=driver_module.FleetDriver(app,self.hub,payload=None)
        self.hub.signed_release_module.side_effect=ValueError('missing trusted verifier')
        with self.assertRaises(ValueError): driver.approved_payload()
        self.hub.fleet_module.assert_not_called()


@unittest.skipUnless(hasattr(driver_module, 'ServerTransportDriver'), 'Legacy Fleet worker API was removed in v126')
class RuntimeHealthTests(http_fixture.HubHttpFixture):
    def test_actual_http_status_is_bound_to_systemd_pid_revision_and_environment(self):
        driver=driver_module.ServerTransportDriver(self.app,http_fixture.hub)
        def run(*args,**kwargs): return subprocess.CompletedProcess(args,0,str(os.getpid()).encode(),b'')
        driver.run=run
        with mock.patch.dict(os.environ,{'OWRT_REMOTE_PORT':str(self.server.server_port),
                                         'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT':'1'}):
            value=driver.runtime_status()
        self.assertEqual(value['pid'],os.getpid())
        self.assertEqual(value['transport_security'],'none')
        self.assertEqual(value['revision'],http_fixture.hub.HUB_LOADED_REVISION)
        self.assertEqual(value['security_revision'],1)
        self.assertNotIn(self.app.agent_token,json.dumps(value))
        self.assertNotIn(self.app.session_token,json.dumps(value))
        driver.run=lambda *args,**kwargs:subprocess.CompletedProcess(args,0,b'123456789',b'')
        with mock.patch.dict(os.environ,{'OWRT_REMOTE_PORT':str(self.server.server_port)}):
            with self.assertRaisesRegex(ValueError,'another process'): driver.runtime_status()

    def test_status_from_another_campaign_or_plaintext_cannot_complete_retirement(self):
        driver=driver_module.ServerTransportDriver(self.app,http_fixture.hub)
        driver.load=mock.Mock(return_value={'legacy':False})
        state={'id':'a'*32,'target_revision':'b'*64}
        value={'ok':True,'migration_id':'a'*32,'revision':'b'*64,
               'security_revision':1,'transport_security':'tls','legacy_retired':True}
        driver.hub_status=lambda:dict(value)
        self.assertTrue(driver.runtime_matches(state))
        for field,changed in (('migration_id','c'*32),('revision','d'*64),('security_revision',0),
                              ('transport_security','none'),('legacy_retired',False),('ok',False)):
            with self.subTest(field=field),mock.patch.dict(value,{field:changed}):
                self.assertFalse(driver.runtime_matches(state))


if __name__=='__main__': unittest.main()
