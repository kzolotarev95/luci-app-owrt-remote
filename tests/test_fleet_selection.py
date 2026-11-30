"""Selective cutover excludes only explicitly confirmed unused cards."""
import copy
import unittest
from unittest import mock
from tests import test_fleet_migration as base
HOST_KEY,migration=base.HOST_KEY,base.migration


class FleetSelectionTests(unittest.TestCase):
    setUp = base.FleetMigrationTests.setUp
    profile = staticmethod(base.FleetMigrationTests.profile)
    row = base.FleetMigrationTests.row
    receipt = base.FleetMigrationTests.receipt

    def stale(self, key='node-2'):
        self.row(key)['last_seen']=100
        self.driver.offline.add(key)

    def select(self, keys=('node-1',), confirm=True):
        return self.coordinator.set_selection(list(keys),confirm,self.driver)

    def test_empty_card_is_excluded_and_can_be_selected_again(self):
        self.stale()
        before=copy.deepcopy(self.coordinator.raw()['nodes']['node-1'])
        value=self.select()
        self.assertEqual((value['total'],value['skipped']),(1,1))
        self.assertEqual(self.coordinator.raw()['nodes']['node-1'],before)
        self.assertEqual(self.coordinator.raw()['nodes']['node-2']['phase'],'skipped_empty')
        self.select(('node-1','node-2'))
        self.assertEqual(self.coordinator.snapshot()['total'],2)

    def test_recent_heartbeat_or_live_reverse_ssh_blocks_exclusion(self):
        for stale,offline in ((False,True),(True,False)):
            self.row('node-2')['last_seen']=100 if stale else 990
            self.driver.offline={'node-2'} if offline else set()
            with self.assertRaises(ValueError):self.select()
            self.assertEqual(self.coordinator.snapshot()['total'],2)

    def test_attempted_or_acknowledged_agent_cannot_be_excluded(self):
        self.stale()
        for changes in ({'attempt_started':1},{'last_receipt':1},{'phase':'prepared'}):
            with self.coordinator.transaction() as state:
                node=state['nodes']['node-2'];node.pop('attempt_started',None)
                node.update(phase='waiting_access',last_receipt=0);node.update(changes)
            with self.assertRaises(ValueError):self.select()

    def test_empty_confirmation_exact_ids_and_nonempty_selection_required(self):
        self.stale()
        for keys,confirm in (([],True),(['unknown'],True),(['node-1','node-1'],True),(['node-1'],False),(['node-1'],1)):
            with self.assertRaises(ValueError):self.coordinator.set_selection(keys,confirm,self.driver)

    def test_worker_lease_and_cutover_freeze_the_selection(self):
        self.stale()
        with self.coordinator.worker_guard() as acquired:
            self.assertTrue(acquired)
            with self.assertRaises(ValueError):self.select()
        with self.coordinator.transaction() as state:state['phase']='arming'
        with self.assertRaises(ValueError):self.select()

    def test_prepared_server_snapshot_blocks_selection(self):
        self.stale();path=self.directory/'server/ready.json'
        path.parent.mkdir();path.write_text('{}')
        with self.assertRaises(ValueError):self.select()

    def test_skipped_agent_cannot_receive_decisions_and_reappearing_agent_stops_trial(self):
        self.stale();self.select()
        self.assertIsNone(self.coordinator.command(self.row('node-2')))
        self.row('node-2')['last_seen']=1001
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'failed')
        self.assertFalse(self.driver.activated)

    def test_two_prepared_and_four_empty_cards_complete_without_reinstall(self):
        # The user's in-progress six-card campaign, preserving each op/profile.
        extra=[]
        for i in range(3,7):
            extra.append(dict(self.rows[1],id='node-'+str(i),vless_uuid='old-'+str(i),ssh_vless_uuid='ssh-'+str(i),last_seen=100))
        self.driver.rows.extend(extra)
        self.coordinator.path.unlink()
        self.coordinator.create(self.driver.rows,'a'*64,'b'*32,'owner',self.profile)
        for key in ('node-1','node-2'):
            self.coordinator.set_access(key,'fixture-only',HOST_KEY)
            self.coordinator.tick(self.driver)
            self.assertTrue(self.receipt(key,'prepared'))
        self.driver.offline={row['id'] for row in extra}
        before={key:copy.deepcopy(self.coordinator.raw()['nodes'][key]) for key in ('node-1','node-2')}
        value=self.select(('node-1','node-2'))
        self.assertEqual((value['total'],value['prepared'],value['skipped']),(2,2,4))
        for key,node in before.items():self.assertEqual(self.coordinator.raw()['nodes'][key],node)
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'arming')
        for key in before:self.assertTrue(self.receipt(key,'armed'))
        self.coordinator.tick(self.driver)
        for key in before:self.assertTrue(self.receipt(key,'trial'))
        self.driver.proofs=set(before)
        self.coordinator.tick(self.driver)
        for key in before:self.assertTrue(self.receipt(key,'committed'))
        for _ in range(3):self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'complete')
        self.assertEqual(self.driver.preparations,['node-1','node-2'])
        self.assertEqual(len(self.driver.inventory()),6)


if __name__=='__main__':unittest.main()
