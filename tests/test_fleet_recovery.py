"""A failed pre-COMMIT trial can reprepare without silently cutting over."""
import copy
import unittest
from unittest import mock
from tests import test_fleet_migration as base


class RecoveryTests(unittest.TestCase):
    setUp=base.FleetMigrationTests.setUp
    profile=staticmethod(base.FleetMigrationTests.profile)
    row=base.FleetMigrationTests.row
    receipt=base.FleetMigrationTests.receipt
    prepare=base.FleetMigrationTests.prepare
    trial=base.FleetMigrationTests.trial

    def failed(self):
        self.trial();self.coordinator.fail(self.driver,'fixture failed trial')
        for key in ('node-1','node-2'):self.assertTrue(self.receipt(key,'rolled_back'))
        self.driver.check_recovery=mock.Mock()
        self.driver.recover_node=mock.Mock()
        self.driver.archive_recovered=mock.Mock()

    def test_confirmed_rollback_recovers_same_profiles_and_pauses_for_explicit_selection(self):
        self.failed();before=copy.deepcopy(self.coordinator.raw()['nodes'])
        self.coordinator.request_recovery(self.driver)
        recovery=self.coordinator.raw()['recovery_id']
        self.assertTrue((self.directory/'attempts'/recovery/'failed-state.json').exists())
        for key in before:
            self.assertEqual(self.coordinator.command(self.row(key))['action'],'wait')
            self.coordinator.tick(self.driver)
            self.assertTrue(self.receipt(key,'prepared'))
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'preparing')
        self.assertTrue(self.coordinator.snapshot()['selection_required'])
        for _ in range(3):self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'preparing')
        for key,node in self.coordinator.raw()['nodes'].items():
            for field in ('op','uuid','ssh_uuid','profile_sha256'):
                self.assertEqual(node[field],before[key][field])
        self.assertEqual(self.driver.recover_node.call_count,2)
        self.driver.archive_recovered.assert_called_once()
        self.coordinator.set_selection(['node-1','node-2'],True,self.driver)
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'arming')

    def test_recovery_refuses_commit_or_unconfirmed_device_rollback(self):
        self.failed()
        for change in ({'commit_decided':True},{'phase':'trial'}):
            with self.coordinator.transaction() as state:state.update(change)
            with self.assertRaises(ValueError):self.coordinator.request_recovery(self.driver)
            with self.coordinator.transaction() as state:state.update(phase='failed',commit_decided=False)
        with self.coordinator.transaction() as state:state['nodes']['node-1']['phase']='trial'
        with self.assertRaises(ValueError):self.coordinator.request_recovery(self.driver)

    def test_changed_server_or_expired_confirmed_access_does_not_reset_state(self):
        self.failed();before=self.coordinator.raw()
        self.driver.check_recovery.side_effect=ValueError('changed server')
        with self.assertRaises(ValueError):self.coordinator.request_recovery(self.driver)
        self.assertEqual(self.coordinator.raw(),before)
        self.driver.check_recovery.side_effect=None
        self.clock.advance(86401)
        with self.assertRaises(ValueError):self.coordinator.request_recovery(self.driver)
        self.assertEqual(self.coordinator.raw(),before)

    def test_ssh_error_never_activates_tls_or_exposes_exception(self):
        self.failed();self.coordinator.request_recovery(self.driver)
        self.driver.recover_node.side_effect=OSError('private-password')
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'recovering')
        self.assertNotIn('private-password',str(self.coordinator.snapshot()))
        self.assertFalse(self.driver.activated)

    def test_recovery_retries_back_off_and_fixed_public_reason_survives(self):
        self.failed();self.coordinator.request_recovery(self.driver)
        class BusyError(OSError):public_preparation_error=True
        self.driver.recover_node.side_effect=BusyError('Служба миграции пока занята.')
        self.coordinator.tick(self.driver)
        self.assertIn('пока занята',self.coordinator.snapshot()['nodes'][0]['error'])
        for _ in range(3):self.coordinator.tick(self.driver)
        self.assertEqual(self.driver.recover_node.call_count,2)  # two distinct nodes, not repeated attempts
        self.clock.advance(15)
        self.coordinator.tick(self.driver)
        self.assertEqual(self.driver.recover_node.call_count,3)

    def test_rollback_reset_of_empty_card_liveness_does_not_block_recovered_preparation(self):
        self.failed()
        extra=dict(self.driver.rows[1],id='empty',vless_uuid='old-empty',ssh_vless_uuid='old-ssh-empty',last_seen=0)
        self.driver.rows.append(extra)
        with self.coordinator.transaction() as state:
            node=copy.deepcopy(state['nodes']['node-2'])
            node.update(id='empty',phase='skipped_empty',source_identity=base.migration.identity(extra),
                        old_uuid=extra['vless_uuid'],old_ssh_uuid=extra['ssh_vless_uuid'],excluded_last_seen=100)
            state['nodes']['empty']=node
        self.coordinator.request_recovery(self.driver)
        for key in ('node-1','node-2'):
            self.coordinator.tick(self.driver);self.assertTrue(self.receipt(key,'prepared'))
        self.coordinator.tick(self.driver);self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'preparing')
        self.assertEqual(self.coordinator.raw()['nodes']['empty']['excluded_last_seen'],0)


if __name__=='__main__':unittest.main()
