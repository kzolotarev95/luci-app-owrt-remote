"""Paused administration keeps mixed profiles and survives interrupted deletion."""
import copy
import hashlib
import json
import http.server
import ssl
import threading
from unittest import mock
import unittest
from tests import test_fleet_parallel_driver as base

hub=base.base.hub


class FleetAdminTests(unittest.TestCase):
    setUp=base.ParallelDriverTests.setUp
    row=base.ParallelDriverTests.row
    write_config=base.ParallelDriverTests.write_config
    plan=base.ParallelDriverTests.plan
    node=base.ParallelDriverTests.node
    prepare=base.ParallelDriverTests.prepare
    start=base.ParallelDriverTests.start

    def set_up_mixed(self):
        self.start();self.prepare();self.driver.activate_trial(self.plan())
        self.driver.stage(self.driver.load(self.plan()),'retired')
        with self.app.fleet.transaction() as state:
            state.update(phase='partial',commit_decided=True,selection_required=True)
            state['nodes']['main'].update(phase='confirmed',completed=True)

    def test_paused_cfg_application_keeps_identities_and_configuration_bytes(self):
        self.start()
        before=(self.config.read_bytes(),self.env.read_bytes(),self.plan(),self.driver.inventory())
        result=self.driver.maintain_xray(self.plan())
        self.assertTrue(result['working_profiles_preserved'])
        self.assertEqual((self.config.read_bytes(),self.env.read_bytes(),self.plan(),self.driver.inventory()),before)
        self.assertIn(['systemctl','restart','owrt-remote-xray'],self.runner.calls)

    def test_previous_tls_cohort_and_deferred_plain_router_survive_restart(self):
        self.set_up_mixed()
        before=(self.config.read_bytes(),self.env.read_bytes(),self.plan(),self.driver.inventory(),
                (self.driver.directory/'ready.json').read_bytes())
        self.driver.maintain_xray(self.plan())
        self.assertEqual((self.config.read_bytes(),self.env.read_bytes(),self.plan(),self.driver.inventory(),
                          (self.driver.directory/'ready.json').read_bytes()),before)

    def test_cutover_and_automatic_arming_cannot_be_restarted_manually(self):
        self.start()
        for phase in ('arming','activating','trial','committing','retiring','recovering','rolling_back','failed'):
            with self.subTest(phase=phase):
                state=self.plan();state['phase']=phase
                with self.assertRaises(ValueError):self.driver.maintain_xray(state)
        state=self.plan();state['selection_required']=False
        with self.assertRaises(ValueError):self.driver.maintain_xray(state)
        self.assertEqual(self.runner.calls,[])

    def test_unreviewed_working_configuration_is_not_blessed_by_restart(self):
        self.set_up_mixed();before=list(self.runner.calls)
        self.config.write_bytes(self.config.read_bytes()+b'\n')
        with self.assertRaises(ValueError):self.driver.maintain_xray(self.plan())
        self.assertEqual(self.runner.calls,before)

    def test_delete_completed_router_removes_only_its_keys_and_preserves_next_cohort(self):
        self.set_up_mixed();before=copy.deepcopy(self.driver.inventory())
        original=json.loads(self.config.read_bytes())
        with mock.patch.object(hub,'forget_router_runtime'):
            result=self.driver.delete_router(self.plan(),'main')
        self.assertTrue(result['deleted']);self.assertTrue(result['working_profiles_preserved'])
        self.assertEqual(self.driver.inventory(),[row for row in before if row['id']=='later'])
        current=json.loads(self.config.read_bytes())
        self.assertNotIn('entry-main',{item['tag'] for item in current['inbounds']})
        self.assertEqual(current['operator_setting'],original['operator_setting'])
        self.assertIn(original['routing']['rules'][-1],current['routing']['rules'])
        record=self.driver.load(self.plan())
        self.assertEqual(record['files']['future.json'],hashlib.sha256(self.config.read_bytes()).hexdigest())
        self.assertNotIn('main',record['identities'])
        self.assertNotIn('main',[node['id'] for node in self.app.fleet.snapshot()['nodes']])
        self.driver.begin_cohort(self.plan())
        self.assertFalse(self.driver.directory.exists())

    def test_process_death_after_tombstone_can_complete_without_undoing_other_receipts(self):
        self.start();actual=self.driver.atomic
        def crash(path,data):
            if path==self.config:raise OSError('simulated process loss')
            return actual(path,data)
        with mock.patch.object(hub,'forget_router_runtime'),mock.patch.object(self.driver,'atomic',side_effect=crash):
            with self.assertRaises(OSError):self.driver.delete_router(self.plan(),'main')
        self.assertTrue((self.app.fleet.directory/'delete-router.active').exists())
        with self.app.fleet.transaction() as state:state['nodes']['later']['last_receipt']=12345
        with mock.patch.object(hub,'forget_router_runtime'):
            self.assertTrue(self.driver.recover_deleted_router())
        self.assertFalse((self.app.fleet.directory/'delete-router.active').exists())
        self.assertEqual(self.plan()['nodes']['main']['phase'],'removed')
        self.assertEqual(self.plan()['nodes']['later']['last_receipt'],12345)
        self.assertNotIn('entry-main',{item['tag'] for item in json.loads(self.config.read_bytes())['inbounds']})
        self.assertFalse(self.driver.recover_deleted_router())

    def last_unfinished_card_removed(self):
        self.set_up_mixed()
        final=self.app.fleet.directory/'last-working'
        self.driver.atomic(final/'xray.json',self.config.read_bytes())
        self.driver.atomic(final/'hub.env',self.env.read_bytes())
        self.driver.atomic(final/'ready.json',json.dumps({'campaign':self.plan()['id'],'files':{
            'xray.json':hashlib.sha256(self.config.read_bytes()).hexdigest(),
            'hub.env':hashlib.sha256(self.env.read_bytes()).hexdigest()},'identities':{}}).encode())
        with mock.patch.object(hub,'forget_router_runtime'):self.driver.delete_router(self.plan(),'later')
        self.driver.completed_listener=mock.Mock()
        self.driver.hub_status=lambda:{'ok':True,'revision':self.plan()['target_revision'],'security_revision':1,
            'transport_security':'tls','migration_id':self.plan()['id'],'legacy_retired':True}

    def test_removing_last_unfinished_card_finishes_real_state_and_retires_empty_legacy_port(self):
        self.last_unfinished_card_removed()
        identities=copy.deepcopy(self.driver.inventory())
        self.assertTrue(self.app.fleet.completed_fleet(self.plan()))
        self.app.fleet.tick(self.driver)
        value=self.app.fleet_progress()
        self.assertEqual(value['phase'],'complete')
        self.assertEqual((value['fleet_total'],value['fleet_confirmed']),(1,1))
        self.assertFalse(value['selection_required'])
        self.assertEqual(self.driver.inventory(),identities)
        self.assertNotIn('OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT=1',self.env.read_text())
        listeners=[item for item in json.loads(self.config.read_bytes())['inbounds'] if item.get('protocol')=='vless']
        self.assertTrue(all(item['streamSettings']['security']=='tls' for item in listeners))
        self.assertEqual(len(listeners),1)
        self.assertFalse(self.app.migration_pending())
        before=(self.config.read_bytes(),self.env.read_bytes(),list(self.runner.calls))
        self.app.fleet.tick(self.driver)
        self.assertEqual((self.config.read_bytes(),self.env.read_bytes(),self.runner.calls),before)

    def test_completion_resumes_forward_after_loss_between_config_and_service_restart(self):
        self.last_unfinished_card_removed()
        restart=self.driver.restart
        with mock.patch.object(self.driver,'restart',side_effect=OSError('process lost')):
            with self.assertRaises(OSError):self.app.fleet.tick(self.driver)
        self.assertEqual(self.plan()['phase'],'retiring')
        self.assertTrue(self.plan()['completion_only'])
        self.driver.restart=restart
        self.app.fleet.tick(self.driver)
        self.assertEqual(self.plan()['phase'],'complete')
        self.assertTrue(all(row['transport_security']=='tls' for row in self.driver.inventory()))

    def test_unconfirmed_router_or_changed_registry_cannot_be_completed_from_progress_counter(self):
        self.last_unfinished_card_removed()
        with self.app.conn() as conn:conn.execute("update routers set vless_uuid='changed-instance' where id='main'")
        before=(self.config.read_bytes(),self.env.read_bytes())
        with self.assertRaises(ValueError):self.app.fleet.tick(self.driver)
        self.assertEqual((self.config.read_bytes(),self.env.read_bytes()),before)
        self.assertNotEqual(self.plan()['phase'],'complete')

    def test_completion_listener_verifies_real_tls_name_and_certificate(self):
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),http.server.BaseHTTPRequestHandler)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(self.cert,self.key)
        server.socket=context.wrap_socket(server.socket,server_side=True)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        config={'inbounds':[{'protocol':'vless','listen':'127.0.0.1','port':server.server_port,
                            'streamSettings':{'security':'tls'}}]}
        self.driver.completed_listener(config,'hub.test',self.cert)
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.driver.completed_listener(config,'wrong.test',self.cert)


if __name__=='__main__':unittest.main()
