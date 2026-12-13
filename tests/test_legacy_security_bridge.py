"""Real signatures/files/SQLite and the published updater's actual Python ABI.

Service/maintenance calls are confined to a disposable root by a bounded fake
runner. This is not the full systemd/OpenWrt fleet end-to-end test.
"""
import ast
import base64
import copy
from contextlib import nullcontext
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests import hub_http_fixture as base
from tests.test_fleet_driver import certificates

ROOT=base.ROOT
FLEET_CANDIDATE_REVISION = "fd2afe1105c64d4d53b1d00dabe7b42575cc5dff"  # v125-r9
PUBLISHED_SOURCE_REVISION='a11ebe4f8a4a2fcf247852fa3a44ed64ecdc310e'
PUBLISHED_SOURCE_SHA256='fe7ffc0f4b5903fff07e393b0ff752ff9b2b9ca1ce13557954be37c3124e0f87'
spec=importlib.util.spec_from_file_location('legacy_bridge_test',ROOT/'vps/hub_legacy_bridge.py')
bridge=importlib.util.module_from_spec(spec); spec.loader.exec_module(bridge)
spec=importlib.util.spec_from_file_location('fleet_entry_test',ROOT/'vps/hub_fleet_entry.py')
entry=importlib.util.module_from_spec(spec); spec.loader.exec_module(entry)
spec=importlib.util.spec_from_file_location('bridge_generator_test',ROOT/'scripts/embed-security-bridge.py')
generator=importlib.util.module_from_spec(spec); spec.loader.exec_module(generator)


class BridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        git_env = dict(os.environ, GIT_CONFIG_COUNT='0')
        # The transition adapter is only part of the v125 release path.
        # Keep the signed candidate and its helper modules on that same ABI.
        cls.payload = {
            name: subprocess.check_output(
                ['git', 'show', f'{FLEET_CANDIDATE_REVISION}:vps/{name}'], cwd=ROOT, env=git_env,
            )
            for name in bridge.FILES
        }
        cls.helpers = {
            name: subprocess.check_output(
                ['git', 'show', f'{FLEET_CANDIDATE_REVISION}:vps/{name}'], cwd=ROOT, env=git_env,
            )
            for name in generator.HELPERS
        }
        fixture=ROOT/'tests/fixtures/published-v125.py'
        if fixture.is_file():
            # Only the disposable VM harness supplies this authenticated local
            # copy. Production code never accepts a legacy-source argument.
            cls.legacy_source=fixture.read_bytes()
            expected=fixture.with_suffix('.sha256').read_text().strip()
            if expected!=PUBLISHED_SOURCE_SHA256 or hashlib.sha256(cls.legacy_source).hexdigest()!=expected:
                raise AssertionError('Published updater fixture checksum mismatch')
            return
        env=dict(os.environ); env['GIT_CONFIG_COUNT']='0'
        cls.legacy_source=subprocess.check_output(['git','show',PUBLISHED_SOURCE_REVISION+':vps/owrt-remote-hub.py'],cwd=ROOT,env=env)
        if hashlib.sha256(cls.legacy_source).hexdigest()!=PUBLISHED_SOURCE_SHA256:
            raise AssertionError('Immutable published updater reference checksum mismatch')

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='legacy-bridge-'); self.addCleanup(self.temp.cleanup)
        if not shutil.which('openssl') and os.name=='nt':
            executable=Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Git/usr/bin'
            patch=mock.patch.dict(os.environ,{'PATH':str(executable)+os.pathsep+os.environ.get('PATH','')})
            patch.start(); self.addCleanup(patch.stop)
        self.root=Path(self.temp.name).resolve(); self.state=self.root/'var/lib/owrt-remote'; self.app=self.root/'opt/owrt-remote'
        self.state.mkdir(parents=True); self.app.mkdir(parents=True)
        self.key=Ed25519PrivateKey.generate()
        self.public=self.key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
        self.payload = self.__class__.payload.copy()
        self.helpers = self.__class__.helpers.copy()
        self.pins={name:bridge.sha(data) for name,data in self.helpers.items()}
        self.resign()
        self.env=self.root/'etc/owrt-remote/hub.env'; self.env.parent.mkdir(parents=True)
        self.env.write_bytes(b'OPERATOR_SETTING=keep\nOWRT_REMOTE_PUBLIC_URL=https://hub.test\n')
        self.original_env=self.env.read_bytes()
        self.xray=self.root/'etc/xray/owrt-remote.json'; self.xray.parent.mkdir(parents=True)
        self.xray.write_bytes(json.dumps({'inbounds':[{'tag':'owrt-remote-vless','protocol':'vless',
            'streamSettings':{'network':'tcp','security':'none'},'settings':{'clients':[]}}]}).encode())
        self.original_reverse=self.xray.read_bytes()
        cert,key,self.ca=certificates(self.root)
        target=self.root/'etc/letsencrypt/live/hub.test'; target.mkdir(parents=True)
        shutil.copyfile(cert,target/'fullchain.pem'); shutil.copyfile(key,target/'privkey.pem')
        self.database=base.hub.App(self.state/'hub.db','fixture-session','old-shared','https://hub.test')
        with self.database.conn() as conn:
            base.hub.upsert_router(conn,{'id':'main','name':'Preserve name','vps_host':'hub.test',
                                        'entry_port':18080,'ssh_entry_port':19080})
            conn.execute("update routers set last_seen=1,notes='Preserve notes',group_id='keep-group'")
        (self.state/'hub-auth.json').write_text('{"username":"owner"}')
        (self.state/'agent.token').write_bytes(b'old-shared-fixture\n')
        (self.app/'owrt-remote-hub.py').write_bytes(self.legacy_source)
        (self.app/'mobile_api.py').write_bytes(b'# previous mobile helper\n')
        (self.app/'log-maintenance.py').write_bytes(b'# previous policy\n')
        self.previous_mobile=(self.app/'mobile_api.py').read_bytes()
        self.previous_policy=(self.app/'log-maintenance.py').read_bytes()
        self.original_rows=self.rows()
        update=self.state/'panel-update'; update.mkdir()
        self.backup=update/('log-maintenance-'+'b'*32)/'backup'
        self.job={'id':'b'*32,'status':'installing','revision':bridge.sha(self.payload['owrt-remote-hub.py']),
                  'previous_revision':bridge.sha(self.legacy_source),'started_at':bridge.time.time(),
                  'health_url':'http://127.0.0.1:8088/health'}
        self.write_job()
        (update/'candidate.py').write_bytes(self.payload['owrt-remote-hub.py'])
        self.calls=[]; self.fetched=[]; self.fail_policy=False; self.legacy_active=True
        self.bridge=self.make_bridge()

    def rows(self):
        with self.database.conn() as conn: return [dict(row) for row in base.hub.list_router_rows(conn)]

    def write_job(self): (self.state/'panel-update/job.json').write_text(json.dumps(self.job))

    def resign(self):
        self.info={'schema':1,'sequence':1250005,'source_revision':'c'*40,
                   'files':{name:{'size':len(data),'sha256':bridge.sha(data)} for name,data in self.payload.items()}}
        self.manifest=json.dumps(self.info,sort_keys=True).encode(); self.signature=self.key.sign(self.manifest)

    def fetch(self,url,limit):
        self.fetched.append(url); name=url.rsplit('/',1)[-1]
        if name=='hub-release.json': return self.manifest
        if name=='hub-release.sig': return self.signature
        return self.payload.get(name,self.helpers.get(name))

    def runner(self,args,**kwargs):
        self.calls.append(list(args))
        self.assertFalse(kwargs.get('shell')); self.assertLessEqual(kwargs['timeout'],90)
        if args[0]=='openssl':
            executable=shutil.which('openssl') or str(Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Git/usr/bin/openssl.exe')
            return subprocess.run([executable,*args[1:]],**kwargs)
        if len(args)>2 and args[0]==sys.executable and Path(args[1]).name=='log-maintenance.py':
            self.assertTrue(Path(args[1]).resolve().is_relative_to(self.root))
            action=args[2]
            if action=='install':
                self.backup.mkdir(parents=True,exist_ok=True); (self.backup/'manifest.json').write_text('{"fixture":true}')
                (self.app/'log-maintenance.py').write_bytes(Path(args[1]).read_bytes())
                if self.fail_policy: return subprocess.CompletedProcess(args,1,b'',b'fixture policy failure')
            elif action=='rollback': (self.app/'log-maintenance.py').write_bytes(self.previous_policy)
            elif action!='run': raise AssertionError('Unexpected fixture policy operation')
            return subprocess.CompletedProcess(args,0,b'OK\n',b'')
        self.assertEqual(args[0],'systemctl')
        if args[1:4]==['show','--property=LoadState','--value']:
            unit=self.root/'etc/systemd/system/owrt-remote-fleet.service'
            return subprocess.CompletedProcess(args,0,b'loaded\n' if unit.exists() else b'not-found\n',b'')
        if args[1:4]==['show','--property=ActiveState','--value']:
            return subprocess.CompletedProcess(args,0,b'active\n' if self.legacy_active else b'failed\n',b'')
        if args[1:4]==['show','--property=Environment','--value']:
            return subprocess.CompletedProcess(args,0,b'',b'')
        self.assertIn(args[1],('stop','disable','daemon-reload','enable','start'))
        return subprocess.CompletedProcess(args,0,b'',b'')

    def make_bridge(self):
        return bridge.Bridge(root=self.root,fetch=self.fetch,run=self.runner,public_key=self.public,
                             helpers=self.pins,ca_file=str(self.ca))

    def installed_entry(self): return entry.Entry(self.app,self.state,self.runner,health=lambda _:True)

    def copy_new_core(self,status='restarting'):
        (self.app/'owrt-remote-hub.py').write_bytes(self.payload['owrt-remote-hub.py'])
        self.job['status']=status; self.write_job()

    def unchanged(self,aux=True):
        self.assertEqual(self.xray.read_bytes(),self.original_reverse)
        self.assertEqual(self.rows(),self.original_rows)
        self.assertEqual((self.state/'agent.token').read_bytes(),b'old-shared-fixture\n')
        if aux:
            self.assertEqual((self.app/'owrt-remote-hub.py').read_bytes(),self.legacy_source)
            self.assertEqual((self.app/'mobile_api.py').read_bytes(),self.previous_mobile)
            self.assertEqual((self.app/'log-maintenance.py').read_bytes(),self.previous_policy)
            self.assertEqual(self.env.read_bytes(),self.original_env)

    def test_signed_install_preserves_database_reverse_and_legacy_main_until_old_worker_copies_it(self):
        record=self.bridge.install(self.backup)
        self.unchanged(aux=False)
        self.assertEqual((self.app/'owrt-remote-hub.py').read_bytes(),self.legacy_source)
        self.assertIn(b'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT=1',self.env.read_bytes())
        self.assertIn(b'OPERATOR_SETTING=keep',self.env.read_bytes())
        self.assertEqual(json.loads((self.state/'security-migration/state.json').read_bytes())['phase'],'preparing')
        self.assertFalse(any(args[:2]==['systemctl','start'] for args in self.calls))
        self.assertFalse(self.installed_entry().await_ready())  # old main still installed
        self.copy_new_core()
        state,proof=self.installed_entry().verified()
        self.assertEqual(state['id'],record['campaign']); self.assertEqual(proof['job_id'],self.job['id'])
        self.assertFalse(self.installed_entry().legacy_ready(proof))  # live legacy worker owns decision
        self.legacy_active=False
        self.assertTrue(self.installed_entry().await_ready())  # dead worker + signed healthy Hub
        self.assertEqual(json.loads((self.state/'panel-update/job.json').read_bytes())['status'],'succeeded')
        self.assertEqual(json.loads((self.state/'panel-update/trusted-release.json').read_bytes())['sequence'],1250005)

    def test_unready_candidate_refuses_before_network_or_active_changes(self):
        path=self.state/'panel-update/candidate.py'
        data=path.read_bytes().replace(b'HUB_FLEET_MIGRATION_READY = True',b'HUB_FLEET_MIGRATION_READY = False')
        path.write_bytes(data); self.job['revision']=bridge.sha(data); self.write_job()
        with self.assertRaisesRegex(ValueError,'not enabled'): self.bridge.install(self.backup)
        self.assertEqual(self.fetched,[]); self.unchanged()

    def test_invalid_signature_and_corrupt_asset_never_change_live_files(self):
        self.signature=b'x'*64
        with self.assertRaises(OSError): self.bridge.install(self.backup)
        self.assertEqual(len(self.fetched),2); self.unchanged()
        self.signature=self.key.sign(self.manifest)
        self.payload['hub_fleet_api.py']+=b'\n# unsigned change'
        with self.assertRaisesRegex(ValueError,'checksum'): self.bridge.install(self.backup)
        self.unchanged()

    def test_pinned_helper_and_signed_candidate_mismatch_are_rejected(self):
        self.helpers['hub_fleet_entry.py']+=b'\n# unsigned helper'
        with self.assertRaisesRegex(ValueError,'helper checksum'): self.bridge.install(self.backup)
        self.unchanged()
        self.helpers['hub_fleet_entry.py']=(ROOT/'vps/hub_fleet_entry.py').read_bytes().replace(b'\r\n',b'\n')
        self.payload['owrt-remote-hub.py']+=b'\n# another signed candidate'
        self.resign()
        with self.assertRaisesRegex(ValueError,'confirmed candidate'): self.bridge.install(self.backup)
        self.unchanged()

    def test_replay_of_a_older_confirmed_release_is_rejected_before_active_changes(self):
        (self.state/'panel-update/trusted-release.json').write_text(json.dumps({'sequence':1250006,'manifest_sha256':'d'*64}))
        with self.assertRaisesRegex(ValueError,'rollback'): self.bridge.install(self.backup)
        self.unchanged()

    def test_failed_maintenance_restores_only_own_files_and_leaves_router_data(self):
        self.fail_policy=True
        with self.assertRaises(OSError): self.bridge.install(self.backup)
        self.unchanged()
        self.assertEqual(json.loads((self.state/'security-bridge/ready.json').read_bytes())['stage'],'rolled_back')
        self.assertFalse((self.state/'agent-credentials-v2.key').exists())

    def test_worker_cannot_start_before_legacy_success_and_cannot_use_changed_helpers(self):
        self.bridge.install(self.backup); self.copy_new_core()
        check=self.installed_entry(); state,record=check.verified()
        self.assertFalse(check.legacy_ready(record))
        (self.app/'hub_fleet_entry.py').write_bytes(b'not the pinned entry')
        with self.assertRaisesRegex(ValueError,'helper changed'): check.verified()
        self.assertFalse(any(args[:2]==['systemctl','start'] for args in self.calls))

    def test_new_hub_recognizes_bridge_receipt_without_overwriting_legacy_rollback_adapter(self):
        self.bridge.install(self.backup); self.copy_new_core()
        constants=bridge.assignments(self.payload['owrt-remote-hub.py'],{'HUB_LOG_MAINTENANCE_SHA256'})
        digest=constants['HUB_LOG_MAINTENANCE_SHA256']
        self.assertTrue(self.installed_entry().maintenance_ready(self.job['id'],digest))
        self.assertFalse(self.installed_entry().maintenance_ready(self.job['id'],'e'*64))

    def test_operator_edits_and_changed_registry_epoch_never_get_legacy_rollback(self):
        self.bridge.install(self.backup)
        self.env.write_bytes(self.env.read_bytes()+b'KEEP_MANUAL_CHANGE=yes\n')
        with self.assertRaisesRegex(ValueError,'outside this update'): self.bridge.rollback(self.backup)
        self.assertIn(b'KEEP_MANUAL_CHANGE',self.env.read_bytes())
        with self.database.conn() as conn: conn.execute("update routers set vless_uuid='changed-by-operator'")
        with self.assertRaisesRegex(ValueError,'epoch changed'): self.bridge.rollback(self.backup)

    def test_any_agent_attempt_or_commit_forbids_legacy_rollback(self):
        self.bridge.install(self.backup)
        path=self.state/'security-migration/state.json'; state=json.loads(path.read_bytes())
        state['nodes']['main']['attempt_started']=1; path.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError,'Device preparation'): self.bridge.rollback(self.backup)
        state['nodes']['main'].pop('attempt_started'); state['commit_decided']=True; path.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError,'Device preparation'): self.bridge.rollback(self.backup)

    def test_confirmed_or_already_replaced_hub_cannot_trigger_a_new_legacy_rollback(self):
        self.bridge.install(self.backup); self.copy_new_core('succeeded')
        environment=self.env.read_bytes()
        with self.assertRaisesRegex(ValueError,'Confirmed Hub'): self.bridge.rollback(self.backup)
        self.job['id']='e'*32; self.job['status']='installing'; self.write_job()
        self.backup=self.state/'panel-update'/('log-maintenance-'+'e'*32)/'backup'
        with self.assertRaisesRegex(ValueError,'Installed Hub changed'): self.make_bridge().install(self.backup)
        self.assertEqual(self.env.read_bytes(),environment)
        self.assertEqual((self.app/'owrt-remote-hub.py').read_bytes(),self.payload['owrt-remote-hub.py'])

    def test_parent_symlink_is_not_a_live_install_or_rollback_target(self):
        outside=self.root/'outside'; outside.mkdir()
        shortcut=self.root/'shortcut'
        try: shortcut.symlink_to(outside,target_is_directory=True)
        except OSError as error:
            if os.name=='nt': self.skipTest('Creating directory symlinks requires Windows developer mode')
            raise error
        with self.assertRaisesRegex(ValueError,'symlink'): bridge.atomic(shortcut/'unsafe',b'no')
        self.assertFalse((outside/'unsafe').exists())

    def test_legacy_systemd_https_origin_is_recovered_without_printing_other_environment(self):
        self.env.write_bytes(b'OPERATOR_SETTING=keep\n')
        real_run=self.runner
        def run(args,**kwargs):
            if args[:4]==['systemctl','show','--property=Environment','--value']:
                return subprocess.CompletedProcess(args,0,
                    b'OWRT_REMOTE_PUBLIC_URL=https://hub.test OWRT_REMOTE_PORT=8099 OTHER_SECRET=never-copy-this\n',b'')
            return real_run(args,**kwargs)
        self.bridge.run=run
        self.bridge.install(self.backup)
        self.assertIn(b'OWRT_REMOTE_PUBLIC_URL=https://hub.test',self.env.read_bytes())
        self.assertIn(b'OWRT_REMOTE_PORT=8099',self.env.read_bytes())
        self.assertNotIn(b'never-copy-this',self.env.read_bytes())
        dropin=self.root/'etc/systemd/system/owrt-remote.service.d/security-bridge.conf'
        self.assertEqual(dropin.read_bytes(),b'[Service]\nEnvironmentFile=-/etc/owrt-remote/hub.env\n')
        self.bridge.rollback(self.backup)
        self.assertFalse(dropin.exists())
        self.assertEqual(self.env.read_bytes(),b'OPERATOR_SETTING=keep\n')

    def test_interrupted_copy_is_recovered_before_overwriting_the_source_snapshot(self):
        original=bridge.atomic
        class PowerLoss(BaseException): pass
        def atomic(path,data,mode=0o600):
            if Path(path)==self.app/'hub_fleet_api.py': raise PowerLoss()
            return original(path,data,mode)
        with mock.patch.object(bridge,'atomic',side_effect=atomic):
            with self.assertRaises(PowerLoss): self.bridge.install(self.backup)
        self.assertEqual(json.loads((self.state/'security-bridge/ready.json').read_bytes())['stage'],'preparing')
        self.make_bridge().install(self.backup)
        self.unchanged(aux=False)
        self.assertEqual(json.loads((self.state/'security-bridge/ready.json').read_bytes())['stage'],'ready')

    def published_updater(self):
        source_path=self.root/'published-v125.py'; source_path.write_bytes(self.legacy_source)
        spec=importlib.util.spec_from_file_location('published_v125_reader',source_path)
        old=importlib.util.module_from_spec(spec); sys.modules[spec.name]=old
        with mock.patch.dict(os.environ,{'OWRT_REMOTE_STATE_DIR':str(self.state)}): spec.loader.exec_module(old)
        return old

    def test_published_v125_ast_reader_accepts_only_the_reviewed_adapter(self):
        old=self.published_updater()
        candidate=self.payload['owrt-remote-hub.py']
        self.assertEqual(old.hub_update_validate(candidate),candidate)
        data,digest=old.hub_log_maintenance_payload(candidate)
        self.assertEqual(data,(ROOT/'vps/hub_legacy_bridge.py').read_bytes().replace(b'\r\n',b'\n'))
        self.assertEqual(hashlib.sha256(data).hexdigest(),digest)
        self.assertEqual(old.hub_mobile_api_payload(candidate)[0],self.payload['mobile_api.py'])
        self.unchanged()

    def published_worker(self,healthy):
        old=self.published_updater()
        self.health_checks=[]
        result=self.root/'maintenance-result.json'
        result.write_text(json.dumps({'ok':True,'day':old.dt.date.today().isoformat()}))
        old.HUB_LOG_MAINTENANCE_RESULT=result
        def command(args,deadline):
            self.assertGreater(deadline,old.time.monotonic())
            if args[0]==sys.executable:
                script=Path(args[1]); self.assertTrue(script.resolve().is_relative_to(self.root))
                self.assertEqual(script.read_bytes(),(ROOT/'vps/hub_legacy_bridge.py').read_bytes().replace(b'\r\n',b'\n'))
                adapter=bridge.Bridge.module(script,'published_adapter_fixture')
                real=adapter.Bridge(root=self.root,fetch=self.fetch,run=self.runner,public_key=self.public,
                                    helpers=self.pins,ca_file=str(self.ca))
                if args[2]=='install': real.install(self.backup)
                elif args[2]=='run': real.run_maintenance()
                elif args[2]=='rollback': real.rollback(self.backup)
                else: self.fail('Unexpected compatibility action')
            else:
                self.assertIn(args,(['systemctl','is-active','logrotate.timer'],['systemctl','is-enabled','logrotate.timer']))
        def restart(args,**kwargs):
            self.assertEqual(args,['systemctl','restart','owrt-remote'])
            self.assertTrue(kwargs['check']); self.assertEqual(kwargs['timeout'],35)
            return subprocess.CompletedProcess(args,0,b'',b'')
        def health(url,revision,**kwargs):
            if revision==self.job['revision']:
                self.assertEqual((self.app/'owrt-remote-hub.py').read_bytes(),self.payload['owrt-remote-hub.py'])
                current=json.loads((self.state/'panel-update/job.json').read_bytes())
                self.assertEqual(current['status'],'restarting')
                check=self.installed_entry(); _,record=check.verified()
                self.assertFalse(check.legacy_ready(record))
                self.assertFalse(any(node.get('attempt_started') for node in check.journal()['nodes'].values()))
                stage=self.backup.parent/'log-maintenance.py'; before=stage.read_bytes()
                with mock.patch.dict(os.environ, {'OWRT_REMOTE_STATE_DIR': str(self.state)}):
                    candidate = bridge.Bridge.module(self.app / 'owrt-remote-hub.py', 'fleet_candidate_fixture')
                with (mock.patch.object(candidate, 'APP_DIR', self.app),
                      mock.patch.object(candidate, 'HUB_LOADED_REVISION', revision),
                      mock.patch.object(candidate, 'threading', SimpleNamespace(Thread=mock.Mock(), Lock=candidate.threading.Lock))):
                    manager = candidate.HubUpdateManager(target=self.app / 'owrt-remote-hub.py', directory=self.state / 'panel-update')
                    manager.resume_log_maintenance()
                    candidate.threading.Thread.assert_not_called()
                    self.assertEqual(manager.log_maintenance_status, '')
                self.assertEqual(stage.read_bytes(),before,'New Hub must preserve the old worker rollback adapter')
                self.health_checks.append(revision)
                return healthy
            self.assertEqual(revision,self.job['previous_revision'])
            self.assertEqual((self.app/'owrt-remote-hub.py').read_bytes(),self.legacy_source)
            return True
        self.job['status']='starting'; self.write_job()
        # Only bounded process/clock/lock I/O is replaced. The actual published
        # worker, adapter, signature checks, SQLite and file rollback run here.
        with (mock.patch.object(old,'hub_log_maintenance_command',side_effect=command),
              mock.patch.object(old,'subprocess',SimpleNamespace(run=restart)),
              mock.patch.object(old,'shutil',SimpleNamespace(which=lambda _:True)),
              mock.patch.object(old,'time',SimpleNamespace(time=old.time.time,monotonic=old.time.monotonic,sleep=lambda _:None)),
              mock.patch.object(old,'hub_update_lock',return_value=nullcontext()),
              mock.patch.object(old,'hub_update_health',side_effect=health)):
            return old.run_hub_update_worker(self.job['id'],self.state/'panel-update',self.app/'owrt-remote-hub.py')

    def test_published_worker_success_waits_for_final_old_job_receipt(self):
        result=self.published_worker(True)
        job=json.loads((self.state/'panel-update/job.json').read_bytes())
        self.assertEqual(result,0,job.get('message'))
        self.assertEqual(self.health_checks,[self.job['revision']])
        self.assertEqual(job['status'],'succeeded')
        self.assertTrue(self.installed_entry().await_ready(timeout=1))
        self.unchanged(aux=False)
        self.assertFalse((self.state/'panel-update/candidate.py').exists())

    def test_published_worker_failure_restores_legacy_hub_without_switching_a_router(self):
        self.assertEqual(self.published_worker(False),1)
        self.assertEqual(self.health_checks,[self.job['revision']])
        job=json.loads((self.state/'panel-update/job.json').read_bytes())
        self.assertEqual(job['status'],'failed')
        self.unchanged()
        self.assertFalse(self.installed_entry().await_ready(timeout=1))
        self.assertFalse((self.state/'agent-credentials-v2.key').exists())


if __name__=='__main__': unittest.main()
