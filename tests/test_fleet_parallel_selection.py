"""Prepared selections are separate cohorts; deferred identities never change."""
import copy
import json
import unittest
from tests import test_fleet_migration as base


class ParallelDriver(base.Driver):
    def __init__(self, rows):
        super().__init__(rows)
        self.replans=[]
        self.cohorts=[]

    def parallel_port(self,state):return 8444

    @staticmethod
    def planned_profile(row,node):
        return json.dumps({'id':row['id'],'uuid':node['uuid'],'ssh_uuid':node['ssh_uuid'],
                           'op':node['op'],'port':node.get('target_port',8443)},sort_keys=True).encode()

    def replan_node(self,row,node,access):self.replans.append(node['id'])

    def begin_cohort(self,state):self.cohorts.append(state['cohort'])

    def activate_trial(self,state):
        self.before=copy.deepcopy(self.rows);self.activated=True
        ids={node['id'] for node in base.migration.participants(state)}
        for row in self.rows:
            if row['id'] in ids:
                node=state['nodes'][row['id']]
                row.update(vless_uuid=node['uuid'],ssh_vless_uuid=node['ssh_uuid'])


class PreparedSelectionTests(unittest.TestCase):
    setUp=base.FleetMigrationTests.setUp
    row=base.FleetMigrationTests.row
    receipt=base.FleetMigrationTests.receipt
    profile=staticmethod(base.FleetMigrationTests.profile)

    def start(self):
        self.coordinator.path.unlink()
        self.driver=ParallelDriver(self.rows)
        self.coordinator.create(self.rows,'a'*64,'b'*32,'owner',self.driver.planned_profile,parallel=True)
        for key in ('node-1','node-2'):
            self.coordinator.set_access(key,'fixture-only',base.HOST_KEY)
            self.coordinator.tick(self.driver)
            self.assertTrue(self.receipt(key,'prepared'))

    def select(self,keys):return self.coordinator.set_selection(list(keys),False,self.driver)

    def enter_trial(self,key):
        self.coordinator.tick(self.driver)  # future-only replan
        self.assertTrue(self.receipt(key,'prepared'))
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'arming')
        self.assertTrue(self.receipt(key,'armed'))
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'trial')
        self.assertTrue(self.receipt(key,'trial'))

    def finish(self,key):
        self.driver.proofs.add(key)
        self.coordinator.tick(self.driver)
        self.assertTrue(self.coordinator.raw()['commit_decided'])
        self.assertTrue(self.receipt(key,'committed'))
        self.coordinator.tick(self.driver)
        self.coordinator.tick(self.driver)

    def test_prepared_router_can_be_unchecked_without_changing_its_profile_or_access(self):
        self.start();before=copy.deepcopy(self.coordinator.raw()['nodes']['node-2']);row=copy.deepcopy(self.row('node-2'))
        value=self.select(['node-1'])
        deferred=self.coordinator.raw()['nodes']['node-2']
        for key in ('uuid','ssh_uuid','op','profile_sha256','source_identity'):
            self.assertEqual(deferred[key],before[key])
        self.assertTrue(deferred['deferred'])
        self.assertEqual(self.row('node-2'),row)
        self.assertEqual((value['total'],value['deferred']),(1,1))
        self.assertFalse(next(n for n in value['nodes'] if n['id']=='node-2')['selection_locked'])
        self.assertEqual(self.coordinator.command(row)['action'],'wait')
        self.enter_trial('node-1');self.finish('node-1')
        self.assertEqual(self.coordinator.snapshot()['phase'],'partial')
        self.assertEqual(self.row('node-2'),row)
        self.assertEqual(self.coordinator.command(row)['action'],'wait')
        self.assertIsNotNone(self.coordinator.vault.get('node-2',self.clock()))

    def test_zero_selection_pauses_and_reselecting_is_possible(self):
        self.start();value=self.select([])
        self.assertEqual((value['total'],value['deferred']),(0,2))
        for _ in range(3):self.coordinator.tick(self.driver)
        self.assertFalse(self.driver.activated)
        self.assertFalse(self.driver.preparations[2:])
        value=self.select(['node-2'])
        self.assertEqual(value['total'],1)
        self.enter_trial('node-2')

    def test_next_cohort_failure_cannot_roll_back_previously_confirmed_router(self):
        self.start();self.select(['node-1']);self.enter_trial('node-1');self.finish('node-1')
        confirmed=copy.deepcopy(self.row('node-1'))
        self.select(['node-2'])
        self.assertEqual(len(self.driver.cohorts),1)
        self.assertEqual(self.coordinator.command(self.row('node-1'))['action'],'retire')
        self.enter_trial('node-2')
        self.clock.advance(91);self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'failed')
        self.assertEqual(self.row('node-1'),confirmed)
        self.assertEqual(self.coordinator.command(confirmed)['action'],'retire')

    def test_second_cohort_completes_without_reinstalling_first(self):
        self.start();self.select(['node-1']);self.enter_trial('node-1');self.finish('node-1')
        first=copy.deepcopy(self.row('node-1'))
        self.select(['node-2']);self.enter_trial('node-2');self.finish('node-2')
        self.assertEqual(self.coordinator.snapshot()['phase'],'complete')
        self.assertEqual(self.coordinator.snapshot()['completed'],2)
        self.assertEqual(self.row('node-1'),first)
        self.assertEqual(self.driver.preparations,['node-1','node-2'])

    def test_global_counts_retain_completed_devices_in_the_next_selection(self):
        self.start();self.select(['node-1']);self.enter_trial('node-1');self.finish('node-1')
        self.select(['node-2'])
        value=self.coordinator.snapshot(self.driver.inventory())
        self.assertEqual((value['fleet_total'],value['fleet_confirmed'],value['fleet_remaining']),(2,1,1))
        self.assertEqual((value['total'],value['confirmed']),(1,0))

    def test_removed_journal_does_not_block_remaining_selection(self):
        self.start()
        with self.coordinator.transaction() as state:state['nodes']['node-2'].update(phase='removed',completed=False,deferred=False)
        self.driver.rows=[row for row in self.driver.rows if row['id']!='node-2']
        value=self.select(['node-1'])
        self.assertEqual([node['id'] for node in value['nodes']],['node-1'])
        self.enter_trial('node-1');self.finish('node-1')
        self.assertEqual(self.coordinator.snapshot()['phase'],'complete')


if __name__=='__main__':unittest.main()
