"""Coordinator fault injection, with a simulated deployment driver.

These are transaction tests, not evidence of a live OpenWrt/TLS migration.
Network authentication, signed preparation, services and reboot integration
need separate end-to-end tests before the publication gate can be opened.
"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('hub_fleet_migration', ROOT/'vps/hub_fleet_migration.py')
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding,PublicFormat
HOST_KEY = Ed25519PublicKey.from_public_bytes(bytes(range(32))).public_bytes(Encoding.OpenSSH,PublicFormat.OpenSSH).decode()


class Clock:
    def __init__(self): self.value = 1000
    def __call__(self): return self.value
    def advance(self, seconds): self.value += seconds


class Driver:
    """Only models outcomes; no SSH, Xray or real hardware is exercised."""
    def __init__(self, rows):
        self.rows = copy.deepcopy(rows)
        self.offline = set()
        self.preparations = []
        self.passwords = []
        self.proofs = set()
        self.activated = False
        self.before = None
        self.rollback_calls = 0
        self.retire_calls = 0
        self.preflight_failure = False
        self.prepare_failure = False
        self.crash_after_activate = False
        self.retire_failure = False

    def inventory(self): return copy.deepcopy(self.rows)
    def reachable(self, row): return row['id'] not in self.offline
    def prepare_node(self, row, node, access):
        self.preparations.append(node['id'])
        self.passwords.append(access['password'])
        if self.prepare_failure: raise RuntimeError('a private password must not reach public status')
    def preflight(self, state):
        if self.preflight_failure: raise ValueError('invalid TLS certificate')
    def activate_trial(self, state):
        self.before = copy.deepcopy(self.rows)
        self.activated = True
        for row in self.rows:
            node=state['nodes'][row['id']]
            if node['phase']=='not_installed': continue
            row.update(vless_uuid=node['uuid'], ssh_vless_uuid=node['ssh_uuid'])
        if self.crash_after_activate: raise KeyboardInterrupt('simulated power loss')
    def prove_node(self, row, node, started): return node['id'] in self.proofs
    def rollback_trial(self, state):
        self.rollback_calls += 1
        if self.before: self.rows = copy.deepcopy(self.before)
        self.activated=False
    def retire(self, state):
        self.retire_calls += 1
        if self.retire_failure: raise OSError('simulated disk failure')


class FleetMigrationTests(unittest.TestCase):
    def setUp(self):
        if not hasattr(migration.FleetMigrationCoordinator, 'create'):
            self.skipTest('Legacy Fleet transaction coordinator was removed in v126')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)/'migration'
        self.clock = Clock()
        self.coordinator = migration.FleetMigrationCoordinator(self.directory,self.clock)
        self.rows = [{'id': 'node-'+str(i), 'name': 'Роутер '+str(i), 'vless_uuid': 'old-'+str(i),
                      'ssh_vless_uuid': 'ssh-old-'+str(i), 'last_seen': 990} for i in range(1,3)]
        self.driver = Driver(self.rows)
        self.coordinator.create(self.rows,'a'*64,'b'*32,'owner',self.profile)

    @staticmethod
    def profile(row,node):
        return json.dumps({'id':row['id'],'uuid':node['uuid'],'ssh_uuid':node['ssh_uuid'],
                           'op':node['op']},sort_keys=True).encode()

    def row(self,key): return next(row for row in self.driver.rows if row['id']==key)

    def receipt(self,key,phase,stop=False,**override):
        node=self.coordinator.raw()['nodes'][key]
        payload={'id':node['op'],'profile_sha256':node['profile_sha256'],
                 'phase':phase,'intentional_stop':stop}
        payload.update(override)
        return self.coordinator.accept_receipt(self.row(key),payload)

    def prepare(self):
        for i,row in enumerate(self.rows):
            self.coordinator.set_access(row['id'],'password-'+str(i),HOST_KEY)
        for _ in self.rows: self.coordinator.tick(self.driver)
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'prepared'))

    def trial(self):
        self.prepare()
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'arming')
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'armed'))
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'trial')

    def test_classified_activation_stage_survives_rollback_without_claiming_commit(self):
        self.prepare()
        self.coordinator.tick(self.driver)
        for row in self.rows:self.assertTrue(self.receipt(row['id'],'armed'))
        class SafeActivationFailure(OSError):public_activation_error=True
        def activate(state):raise SafeActivationFailure('Не выполнен этап «ожидание нового процесса Xray».')
        self.driver.activate_trial=activate
        self.coordinator.tick(self.driver)
        state=self.coordinator.snapshot()
        self.assertEqual(state['phase'],'failed')
        self.assertIn('ожидание нового процесса Xray',state['error'])
        self.assertFalse(state['commit_decided'])

    def test_unclassified_activation_exception_never_reaches_public_error(self):
        self.prepare()
        self.coordinator.tick(self.driver)
        for row in self.rows:self.assertTrue(self.receipt(row['id'],'armed'))
        def activate(state):raise OSError('PRIVATE-UUID-and-password')
        self.driver.activate_trial=activate
        self.coordinator.tick(self.driver)
        state=self.coordinator.snapshot()
        self.assertEqual(state['phase'],'failed')
        self.assertNotIn('PRIVATE',state['error'])
        self.assertFalse(state['commit_decided'])

    def decide(self):
        self.trial()
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'trial'))
        self.driver.proofs={row['id'] for row in self.rows}
        self.coordinator.tick(self.driver)
        self.assertTrue(self.coordinator.snapshot()['commit_decided'])

    def test_individual_passwords_encrypted_and_no_credentials_in_public_progress(self):
        self.prepare()
        self.assertEqual(self.driver.passwords,['password-0','password-1'])
        for file in self.directory.iterdir():
            self.assertNotIn(b'password-0',file.read_bytes())
            self.assertNotIn(b'password-1',file.read_bytes())
        public=json.dumps(self.coordinator.snapshot())
        for forbidden in ['uuid','profile_sha256', 'old-1','password','ssh-ed25519','op']:
            self.assertNotIn('"'+forbidden+'"',public)
        with self.assertRaises(ValueError): self.coordinator.set_access('unknown','p',HOST_KEY)

    def test_expired_temporary_passwords_are_removed_without_extending_other_nodes(self):
        vault=self.coordinator.vault
        vault.put('node-1','expired-password',HOST_KEY,1000)
        vault.put('node-2','still-valid-password',HOST_KEY,2000)
        self.assertIsNone(vault.get('node-1',1000+86400))
        self.assertEqual(set(vault.read()),{'node-2'})
        self.assertEqual(vault.get('node-2',1000+86400)['expires'],2000+86400)
        self.assertIsNone(vault.get('node-2',2000+86400))
        self.assertFalse((self.directory/'access.fernet').exists())
        self.assertFalse((self.directory/'access.key').exists())

    def test_fleet_proofs_use_bounded_parallel_io_without_aging_serial_queue_results(self):
        self.rows=[{'id':'node-'+str(i),'name':'Router '+str(i),'vless_uuid':'old-'+str(i),
                    'ssh_vless_uuid':'ssh-old-'+str(i),'last_seen':990} for i in range(1,9)]
        self.driver=Driver(self.rows)
        self.coordinator=migration.FleetMigrationCoordinator(self.directory/'large',self.clock)
        self.coordinator.create(self.rows,'a'*64,'b'*32,'owner',self.profile)
        self.trial()
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'trial'))
        barrier=threading.Barrier(4,timeout=5); lock=threading.Lock()
        active=0; peak=0; calls=[]
        def probe(row,node,started):
            nonlocal active,peak
            with lock: active+=1; peak=max(peak,active); calls.append(node['id'])
            try: barrier.wait(); return True
            finally:
                with lock: active-=1
        self.driver.prove_node=probe
        self.coordinator.tick(self.driver)
        self.assertEqual(peak,4)
        self.assertEqual(set(calls),{row['id'] for row in self.rows})
        self.assertTrue(self.coordinator.raw()['commit_decided'])

    def test_missing_ssh_access_cannot_start_a_cutover(self):
        for _ in range(8): self.coordinator.tick(self.driver)
        self.assertFalse(self.driver.activated)
        self.assertEqual(self.coordinator.snapshot()['prepared'],0)

    def test_invalid_probe_response_never_commits_or_kills_timeout_recovery(self):
        self.trial()
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'trial'))
        def malformed(*args): raise ValueError('private invalid probe detail')
        self.driver.prove_node=malformed
        self.coordinator.tick(self.driver)
        self.assertFalse(self.coordinator.raw()['commit_decided'])
        self.assertNotIn('private',json.dumps(self.coordinator.snapshot()))
        self.clock.advance(91)
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'failed')
        self.assertEqual(self.driver.rollback_calls,1)

    def test_successful_ssh_exit_does_not_substitute_agent_receipt(self):
        self.coordinator.set_access('node-1','p',HOST_KEY)
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.raw()['nodes']['node-1']['phase'],'waiting_agent')
        self.coordinator.tick(self.driver)
        self.assertFalse(self.driver.activated)

    def test_offline_router_holds_barrier_and_can_reconnect(self):
        for row in self.rows: self.coordinator.set_access(row['id'],'p',HOST_KEY)
        self.driver.offline.add('node-2')
        self.coordinator.tick(self.driver)
        self.assertTrue(self.receipt('node-1','prepared'))
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.raw()['nodes']['node-2']['phase'],'offline')
        self.assertFalse(self.driver.activated)
        self.driver.offline.clear()
        self.coordinator.tick(self.driver)
        self.assertTrue(self.receipt('node-2','prepared'))
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'arming')

    def test_wrong_node_nonce_digest_and_premature_commit_rejected(self):
        self.prepare()
        self.assertFalse(self.receipt('node-1','prepared',id=self.coordinator.raw()['nodes']['node-2']['op']))
        self.assertFalse(self.receipt('node-1','prepared',profile_sha256='f'*64))
        self.assertFalse(self.receipt('node-1','committed'))
        self.assertFalse(self.receipt('node-1','trial'))

    def test_preflight_failure_preserves_running_profiles(self):
        self.prepare(); self.driver.preflight_failure=True
        self.coordinator.tick(self.driver)
        self.assertFalse(self.driver.activated)
        self.assertEqual(self.driver.rows,self.rows)
        self.assertIn('сохранены',self.coordinator.snapshot()['error'])
        self.driver.preflight_failure=False
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'arming')

    def test_stale_prepared_receipt_cannot_arm_fleet(self):
        self.prepare(); self.clock.advance(16)
        self.coordinator.tick(self.driver)
        self.assertNotEqual(self.coordinator.snapshot()['phase'],'arming')
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'prepared'))
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'arming')

    def test_probe_failure_rolls_back_server_then_tells_agents_to_restore(self):
        self.trial()
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'trial'))
        self.driver.proofs={'node-1'}
        self.coordinator.tick(self.driver)
        self.assertFalse(self.coordinator.snapshot()['commit_decided'])
        self.clock.advance(90)
        # A delayed worker cannot authorize GO after the trial deadline.
        self.assertEqual(self.coordinator.command(self.row('node-2'))['action'],'rollback')
        self.coordinator.tick(self.driver)
        self.assertEqual(self.driver.rows,self.rows)
        self.assertEqual(self.coordinator.snapshot()['phase'],'failed')
        self.assertEqual(self.coordinator.command(self.row('node-1'))['action'],'rollback')
        self.assertTrue(self.receipt('node-1','rolled_back'))
        with self.assertRaises(ValueError):
            self.coordinator.create(self.rows,'a'*64,'c'*32,'owner',self.profile)

    def test_restart_at_destructive_boundary_restores_previous_server(self):
        self.prepare(); self.coordinator.tick(self.driver)
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'armed'))
        self.driver.crash_after_activate=True
        with self.assertRaises(KeyboardInterrupt): self.coordinator.tick(self.driver)
        self.assertTrue(self.driver.activated)
        self.coordinator=migration.FleetMigrationCoordinator(self.directory,self.clock)
        self.coordinator.tick(self.driver)
        self.assertEqual(self.driver.rows,self.rows)
        self.assertEqual(self.coordinator.snapshot()['phase'],'failed')

    def test_commit_decision_survives_restart_and_late_router_reconnect(self):
        self.decide()
        self.assertTrue(self.receipt('node-1','committed'))
        self.coordinator.tick(self.driver)
        self.coordinator=migration.FleetMigrationCoordinator(self.directory,self.clock)
        self.clock.advance(500)
        self.coordinator.fail(self.driver,'node-2 disappeared')
        self.assertEqual(self.driver.rollback_calls,0)
        self.assertEqual(self.coordinator.command(self.row('node-2'))['action'],'commit')
        # The router may have used its local timeout before receiving COMMIT.
        self.assertTrue(self.receipt('node-2','rolled_back'))
        self.assertEqual(self.coordinator.command(self.row('node-2'))['action'],'commit')
        self.assertTrue(self.receipt('node-2','committed'))
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'retiring')
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'complete')
        self.assertEqual(self.coordinator.snapshot()['confirmed'],2)
        self.assertFalse((self.directory/'access.key').exists())
        self.assertFalse((self.directory/'access.fernet').exists())

    def test_no_final_success_without_every_router_commit_ack(self):
        self.decide()
        self.assertTrue(self.receipt('node-1','committed'))
        for _ in range(3): self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'committing')
        self.assertEqual(self.coordinator.snapshot()['confirmed'],1)

    def test_duplicate_trial_ack_does_not_undo_verified_node(self):
        self.trial()
        self.assertTrue(self.receipt('node-1','trial'))
        self.driver.proofs={'node-1'}
        self.coordinator.tick(self.driver)
        self.assertTrue(self.receipt('node-1','trial'))
        self.assertEqual(self.coordinator.raw()['nodes']['node-1']['phase'],'verified')

    def test_install_lease_retries_after_worker_restart_not_forever_installing(self):
        self.coordinator.set_access('node-1','p',HOST_KEY)
        with self.coordinator.transaction() as state:
            state['nodes']['node-1'].update(phase='installing',attempt_started=self.clock())
        self.clock.advance(181)
        self.coordinator=migration.FleetMigrationCoordinator(self.directory,self.clock)
        self.coordinator.tick(self.driver)
        self.assertEqual(self.driver.preparations,['node-1'])
        self.assertEqual(self.coordinator.raw()['nodes']['node-1']['phase'],'waiting_agent')

    def test_expired_access_is_not_reused(self):
        self.coordinator.set_access('node-1','p',HOST_KEY)
        self.clock.advance(86401)
        self.coordinator.tick(self.driver)
        self.assertEqual(self.driver.preparations,[])
        self.assertEqual(self.coordinator.raw()['nodes']['node-1']['phase'],'waiting_access')

    def test_recreated_deleted_or_added_card_cannot_inherit_migration_receipt(self):
        for mutation in ['recreated','deleted','added']:
            with self.subTest(mutation=mutation):
                with tempfile.TemporaryDirectory() as directory:
                    coordinator=migration.FleetMigrationCoordinator(directory,self.clock)
                    coordinator.create(self.rows,'a'*64,'b'*32,'owner',self.profile)
                    driver=Driver(self.rows)
                    if mutation=='recreated': driver.rows[0]['vless_uuid']='new-instance'
                    elif mutation=='deleted': driver.rows[0]['deleted_at']=999
                    else: driver.rows.append(dict(self.rows[0],id='node-new'))
                    coordinator.tick(driver)
                    self.assertEqual(coordinator.snapshot()['phase'],'failed')
                    self.assertFalse(driver.activated)

    def test_legacy_compatibility_is_bounded_and_never_an_admin_session(self):
        row=self.row('node-1')
        payload={'agent_identity':hashlib.sha256(row['vless_uuid'].encode()).hexdigest()}
        self.assertFalse(self.coordinator.legacy_allowed(row,{'agent_identity':'wrong'}))
        self.assertTrue(self.coordinator.legacy_allowed(row,payload))
        self.clock.advance(3601)
        self.assertFalse(self.coordinator.legacy_allowed(row,payload))
        self.clock.value=1000
        self.prepare(); self.coordinator.tick(self.driver)
        self.assertFalse(self.coordinator.legacy_allowed(row,payload))

    def test_preparation_error_does_not_disclose_private_exception(self):
        self.driver.prepare_failure=True
        self.coordinator.set_access('node-1','password',HOST_KEY)
        self.coordinator.tick(self.driver)
        public=json.dumps(self.coordinator.snapshot())
        self.assertNotIn('private password',public)
        self.assertFalse(self.driver.activated)

    def test_classified_ssh_error_is_visible_and_new_access_can_retry_without_cutover(self):
        class SafeFailure(OSError):public_preparation_error=True
        def prepare(*args):raise SafeFailure('SSH роутера отклонил доступ. Проверь root-пароль.')
        self.driver.prepare_node=prepare
        self.coordinator.set_access('node-1','wrong-password',HOST_KEY)
        self.coordinator.tick(self.driver)
        node=self.coordinator.snapshot()['nodes'][0]
        self.assertEqual(node['phase'],'waiting_access');self.assertIn('root-пароль',node['error'])
        self.assertNotIn('wrong-password',json.dumps(node));self.assertFalse(self.driver.activated)
        self.coordinator.set_access('node-1','correct-password',HOST_KEY)
        self.assertEqual(self.coordinator.raw()['nodes']['node-1']['phase'],'queued')
        self.assertEqual(self.coordinator.raw()['nodes']['node-1']['error'],'')

    def test_retirement_failure_does_not_undo_durable_commit_or_claim_completion(self):
        self.decide()
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'committed'))
        self.coordinator.tick(self.driver)
        self.driver.retire_failure=True
        with self.assertRaises(OSError): self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'retiring')
        self.assertTrue(self.coordinator.snapshot()['commit_decided'])
        self.driver.retire_failure=False
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'complete')

    def test_parallel_receipts_are_not_lost(self):
        self.prepare(); self.coordinator.tick(self.driver)
        results=[]
        threads=[threading.Thread(target=lambda key=row['id']: results.append(self.receipt(key,'armed'))) for row in self.rows]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(results,[True,True])
        self.assertTrue(all(n['phase']=='armed' for n in self.coordinator.raw()['nodes'].values()))

    def test_idempotent_request_and_no_competing_update(self):
        previous=self.coordinator.snapshot()['id']
        self.coordinator.create(self.rows,'a'*64,'b'*32,'owner',self.profile)
        self.assertEqual(self.coordinator.snapshot()['id'],previous)
        with self.assertRaises(ValueError):
            self.coordinator.create(self.rows,'a'*64,'c'*32,'owner',self.profile)
        with self.assertRaises(ValueError): self.coordinator.block_unsafe_update()

    def test_empty_fleet_still_requires_server_tls_activation_and_retirement(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator=migration.FleetMigrationCoordinator(directory,self.clock)
            coordinator.create([],'a'*64,'b'*32,'owner',self.profile)
            driver=Driver([])
            coordinator.tick(driver)
            self.assertEqual(coordinator.snapshot()['phase'],'arming')
            coordinator.tick(driver)
            self.assertTrue(driver.activated)
            self.assertEqual(coordinator.snapshot()['phase'],'trial')
            coordinator.tick(driver)
            self.assertTrue(coordinator.snapshot()['commit_decided'])
            coordinator.tick(driver)
            coordinator.tick(driver)
            self.assertEqual(coordinator.snapshot()['phase'],'complete')
            self.assertEqual(driver.retire_calls,1)

    def test_worker_lock_prevents_two_simultaneous_installations(self):
        self.coordinator.set_access('node-1','p',HOST_KEY)
        entered,release=threading.Event(),threading.Event()
        original=self.driver.prepare_node
        def preparing(*args):
            entered.set()
            if not release.wait(5): raise TimeoutError('fixture wait')
            original(*args)
        self.driver.prepare_node=preparing
        first=threading.Thread(target=self.coordinator.tick,args=(self.driver,))
        first.start()
        try:
            self.assertTrue(entered.wait(5))
            other=migration.FleetMigrationCoordinator(self.directory,self.clock)
            other.tick(self.driver)
        finally:
            release.set(); first.join(5)
        self.assertFalse(first.is_alive())
        self.assertEqual(self.driver.preparations,['node-1'])

    def test_rollback_receipt_during_probe_cannot_be_overwritten_as_verified(self):
        self.trial()
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'trial'))
        def probe(row,node,started):
            if node['id']=='node-1': self.assertTrue(self.receipt('node-1','rolled_back'))
            return True
        self.driver.prove_node=probe
        self.coordinator.tick(self.driver)
        self.assertFalse(self.coordinator.snapshot()['commit_decided'])
        self.assertEqual(self.coordinator.snapshot()['phase'],'failed')
        self.assertEqual(self.driver.rows,self.rows)

    def test_slow_successful_probes_cannot_commit_after_trial_deadline(self):
        self.trial()
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'trial'))
        def probe(*args):
            self.clock.advance(60)
            return True
        self.driver.prove_node=probe
        self.coordinator.tick(self.driver)
        self.assertFalse(self.coordinator.snapshot()['commit_decided'])
        self.assertEqual(self.coordinator.snapshot()['phase'],'failed')

    def test_agent_failure_during_server_preflight_prevents_arming(self):
        self.prepare()
        self.driver.preflight=lambda state:self.receipt('node-1','failed')
        self.coordinator.tick(self.driver)
        self.assertNotEqual(self.coordinator.snapshot()['phase'],'arming')
        self.assertFalse(self.driver.activated)

    def test_slow_preflight_cannot_arm_using_stale_prepared_receipts(self):
        self.prepare()
        self.driver.preflight=lambda state:self.clock.advance(16)
        self.coordinator.tick(self.driver)
        self.assertNotEqual(self.coordinator.snapshot()['phase'],'arming')
        self.assertFalse(self.driver.activated)

    def test_lost_ssh_reply_does_not_erase_an_authenticated_agent_ack(self):
        self.coordinator.set_access('node-1','p',HOST_KEY)
        def prepare(*args):
            self.assertTrue(self.receipt('node-1','prepared'))
            raise ConnectionError('SSH reply lost after the agent acknowledged')
        self.driver.prepare_node=prepare
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.raw()['nodes']['node-1']['phase'],'prepared')

    def test_network_probe_timeout_keeps_bounded_trial_without_claiming_success(self):
        self.trial()
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'trial'))
        def probe(*args): raise TimeoutError('unreachable')
        self.driver.prove_node=probe
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'trial')
        self.assertFalse(self.coordinator.snapshot()['commit_decided'])
        self.clock.advance(90)
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'failed')

    def test_stopped_xray_is_recorded_as_configured_not_a_verified_live_tunnel(self):
        for row in self.rows: self.coordinator.set_access(row['id'],'p',HOST_KEY)
        for row in self.rows: self.coordinator.tick(self.driver)
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'prepared',stop=True))
        self.coordinator.tick(self.driver)
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'armed',stop=True))
        self.coordinator.tick(self.driver)
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'trial',stop=True))
        # Intentional-stop status is fixed at PREPARED; it cannot be toggled to
        # bypass the driver's required tunnel verification midway through trial.
        self.assertFalse(self.receipt('node-1','trial',stop=False))
        self.driver.proofs={row['id'] for row in self.rows}
        self.coordinator.tick(self.driver)
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'committed',stop=True))
        self.coordinator.tick(self.driver)
        self.coordinator.tick(self.driver)
        self.assertTrue(all(n['phase']=='configured_stopped' for n in self.coordinator.snapshot()['nodes']))

    def test_failed_agent_gets_rollback_immediately_without_waiting_for_worker(self):
        self.trial()
        self.assertTrue(self.receipt('node-1','rolled_back'))
        self.assertEqual(self.coordinator.command(self.row('node-1'))['action'],'rollback')

    def test_expired_tunnel_proof_must_be_renewed_before_final_decision(self):
        self.trial()
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'trial'))
        self.driver.proofs={'node-1'}
        self.coordinator.tick(self.driver)
        self.clock.advance(16)
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'trial'))
        self.driver.proofs={'node-2'}
        self.coordinator.tick(self.driver)
        self.assertFalse(self.coordinator.snapshot()['commit_decided'])
        self.driver.proofs={'node-1','node-2'}
        self.coordinator.tick(self.driver)
        self.assertTrue(self.coordinator.snapshot()['commit_decided'])

    def test_process_death_releases_worker_lock_and_next_process_restores_snapshot(self):
        self.prepare(); self.coordinator.tick(self.driver)
        for row in self.rows: self.assertTrue(self.receipt(row['id'],'armed'))
        registry=self.directory/'registry.json'
        migration.atomic(registry,json.dumps(self.rows).encode())
        child=r'''
import json,os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import hub_fleet_migration as migration
directory=Path(sys.argv[2])
class DiskDriver:
    def inventory(self): return json.loads((directory/'registry.json').read_bytes())
    def activate_trial(self,state):
        rows=self.inventory()
        migration.atomic(directory/'registry-before.json',json.dumps(rows).encode())
        for row in rows:
            node=state['nodes'][row['id']]
            row.update(vless_uuid=node['uuid'],ssh_vless_uuid=node['ssh_uuid'])
        migration.atomic(directory/'registry.json',json.dumps(rows).encode())
        os._exit(73)  # Bypass finally, file close and Python cleanup.
migration.FleetMigrationCoordinator(directory,lambda:1000).tick(DiskDriver())
os._exit(72)
'''
        result=subprocess.run([sys.executable,'-c',child,str(ROOT/'vps'),str(self.directory)],
                              capture_output=True,timeout=15)
        self.assertEqual(result.returncode,73,result.stderr.decode('utf-8','replace'))
        self.assertNotEqual(json.loads(registry.read_bytes()),self.rows)
        self.coordinator=migration.FleetMigrationCoordinator(self.directory,self.clock)
        self.assertEqual(self.coordinator.snapshot()['phase'],'activating')
        self.driver.inventory=lambda:json.loads(registry.read_bytes())
        def rollback(state):
            self.driver.rollback_calls+=1
            migration.atomic(registry,(self.directory/'registry-before.json').read_bytes())
        self.driver.rollback_trial=rollback
        self.coordinator.tick(self.driver)
        self.assertEqual(self.coordinator.snapshot()['phase'],'failed')
        self.assertEqual(json.loads(registry.read_bytes()),self.rows)
        self.assertEqual(self.driver.rollback_calls,1)


if __name__ == '__main__': unittest.main()
