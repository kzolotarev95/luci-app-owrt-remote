"""Real Hub HTTP/SQLite/authentication for migration; driver I/O is simulated."""
import datetime as dt
import hashlib
import http.client
import json
from pathlib import Path
import threading
import ssl
import urllib.error
import urllib.request
import unittest
from unittest import mock
from cryptography import x509
from cryptography.fernet import InvalidToken
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from tests import hub_http_fixture as base

hub=base.hub
from tests.test_fleet_migration import HOST_KEY


class RegistryDriver:
    def __init__(self,app): self.app=app; self.old=None; self.proofs=set(); self.rollback_calls=0
    def inventory(self):
        with self.app.conn() as conn: return [dict(row) for row in hub.list_router_rows(conn)]
    def preflight(self,state): pass
    def activate_trial(self,state):
        self.old=self.inventory()
        with self.app.conn() as conn:
            for ident,node in state['nodes'].items():
                conn.execute('update routers set vless_uuid=?,ssh_vless_uuid=? where id=?',
                             (node['uuid'],node['ssh_uuid'],ident))
    def prove_node(self,row,node,started): return row['id'] in self.proofs
    def rollback_trial(self,state):
        self.rollback_calls+=1
        if self.old:
            with self.app.conn() as conn:
                for row in self.old:
                    conn.execute('update routers set vless_uuid=?,ssh_vless_uuid=? where id=?',
                                 (row['vless_uuid'],row['ssh_vless_uuid'],row['id']))
    def retire(self,state): pass


class FleetApiTests(base.HubHttpFixture):
    def setUp(self):
        super().setUp()
        if not hasattr(self.app, 'fleet'):
            self.skipTest('Legacy Fleet HTTP coordinator was removed in v126')
        # These tests construct the coordinator directly without the legacy
        # signed bootstrap receipt. Exercise the pre-publication access branch
        # explicitly; production readiness/receipt requirements have dedicated
        # tests below.
        patch=mock.patch.object(hub,'HUB_FLEET_MIGRATION_READY',False)
        patch.start();self.addCleanup(patch.stop)
        self.now=1000
        self.app.fleet.clock=lambda:self.now
        with self.app.conn() as conn:
            conn.execute('update routers set last_seen=990')
            rows=[dict(row) for row in hub.list_router_rows(conn)]
        self.app.fleet.create(rows,'a'*64,'b'*32,'owner',lambda row,node:
            self.app.fleet_api.profile(row,node,self.app.fleet_token,'https://hub.example'))
        with self.app.fleet.transaction() as state:
            for node in state['nodes'].values(): node['phase']='waiting_agent'
        self.driver=RegistryDriver(self.app)
        self.url=f'http://127.0.0.1:{self.server.server_port}'

    def row(self,ident):
        with self.app.conn() as conn: return self.app.fleet_router(conn,ident)

    def packet(self,ident='main',phase='prepared'):
        node=self.app.fleet.raw()['nodes'][ident]
        return {'schema':1,'router_id':ident,'id':node['op'],'phase':phase,
                'profile_sha256':node['profile_sha256'],'intentional_stop':False}

    def token(self,ident='main'):
        row=self.row(ident)
        row['vless_uuid']=self.app.fleet.raw()['nodes'][ident]['uuid']
        return self.app.fleet_token(row)

    def call(self,path,payload=None,token=None,headers=None,method=None):
        values={'Content-Type':'application/json','X-Forwarded-Proto':'https'}
        if token is not None: values['Authorization']='Bearer '+token
        values.update(headers or {})
        raw=payload if isinstance(payload,bytes) else json.dumps(payload).encode() if payload is not None else None
        request=urllib.request.Request(self.url+path,data=raw,headers=values,method=method)
        try:
            opener=getattr(self,'opener',None)
            with (opener.open(request,timeout=8) if opener else urllib.request.urlopen(request,timeout=8)) as response:
                return response.status,json.load(response),response.headers
        except urllib.error.HTTPError as error:
            return error.code,json.load(error),error.headers

    def poll(self,ident='main',phase='prepared',**options):
        return self.call('/api/agent/migration',self.packet(ident,phase),self.token(ident),**options)

    def prepare_all(self):
        for ident in ('main','other'):
            status,reply,_=self.poll(ident)
            self.assertEqual(status,200,reply)
            self.assertTrue(reply['acknowledged'])
        self.app.fleet.tick(self.driver)
        self.assertEqual(self.app.fleet.snapshot()['phase'],'arming')

    def decide(self):
        self.prepare_all()
        for ident in ('main','other'): self.assertEqual(self.poll(ident,'armed')[0],200)
        self.app.fleet.tick(self.driver)
        for ident in ('main','other'): self.assertEqual(self.poll(ident,'trial')[0],200)
        self.driver.proofs={'main','other'}
        self.app.fleet.tick(self.driver)
        self.assertTrue(self.app.fleet.snapshot()['commit_decided'])

    def test_individual_future_key_required_no_cookie_master_or_bridge_key(self):
        original=self.app.fleet.raw()
        for token in ('',self.app.agent_token,hub.router_agent_token(self.row('main'),self.app.agent_token),self.token('other')):
            with self.subTest(token_kind=hashlib.sha256(token.encode()).hexdigest()[:6]):
                status,reply,_=self.call('/api/agent/migration',self.packet(),token,
                                        {'Cookie':'owrt_remote_session=session-test'})
                self.assertEqual(status,401,reply)
        self.assertEqual(self.app.fleet.raw(),original)
        self.assertEqual(len(self.app.fleet_budget.nodes),0)
        self.assertEqual(self.poll()[0],200)

    def test_operation_profile_and_router_identity_are_bound(self):
        original=self.app.fleet.raw()
        for changes in ({'id':'f'*32},{'profile_sha256':'f'*64},{'router_id':'other'},{'router_id':'unknown'}):
            packet=dict(self.packet(),**changes)
            self.assertEqual(self.call('/api/agent/migration',packet,self.token())[0],401)
        self.assertEqual(self.app.fleet.raw(),original)

    def test_receipt_is_not_a_normal_heartbeat_and_response_never_has_secrets(self):
        before=self.row('main')
        status,reply,_=self.poll()
        self.assertEqual(status,200,reply)
        self.assertEqual(set(reply),{'ok','id','action','profile_sha256','rollback_after','acknowledged'})
        self.assertEqual(reply['action'],'wait')
        for value in (self.token(),before['vless_uuid'],self.app.agent_token):
            self.assertNotIn(value,json.dumps(reply))
        self.assertEqual(self.row('main')['last_seen'],before['last_seen'])

    def test_https_required_and_forwarded_proto_is_not_trusted_from_remote_peer(self):
        self.assertEqual(self.poll(headers={'X-Forwarded-Proto':'http'})[0],403)
        with mock.patch.object(self.app.fleet_api.ipaddress,'ip_address',return_value=mock.Mock(is_loopback=False)):
            self.assertEqual(self.poll()[0],403)
        self.assertEqual(self.poll()[0],200)

    def test_cross_origin_request_is_denied_even_with_valid_node_key(self):
        self.assertEqual(self.poll(headers={'Origin':'https://external.invalid'})[0],403)
        self.assertEqual(self.poll()[0],200)

    def test_strict_bounded_json_no_duplicate_keys_commands_or_password_echo(self):
        for raw in (b'[]',b'not-json',b'{"schema":1,"schema":1}',b'\xff',b'{}',b'"'+b'x'*5000+b'"'):
            code,reply,_=self.call('/api/agent/migration',raw,self.token())
            self.assertIn(code,(400,413),reply)
        for changes in ({'schema':True},{'phase':'sh -e /tmp/attack'},{'intentional_stop':'false'},
                        {'router_id':'../main'},{'command':'touch /tmp/pwned'}):
            self.assertEqual(self.call('/api/agent/migration',dict(self.packet(),**changes),self.token())[0],400)
        self.assertEqual(self.app.fleet.raw()['nodes']['main']['phase'],'waiting_agent')

    def test_unknown_deleted_or_recreated_node_cannot_reuse_old_key(self):
        packet,token=self.packet(),self.token()
        with self.app.conn() as conn: conn.execute('update routers set deleted_at=999 where id=?',('main',))
        self.assertEqual(self.call('/api/agent/migration',packet,token)[0],401)
        with self.app.conn() as conn:
            conn.execute('update routers set deleted_at=0,vless_uuid=? where id=?',('new-instance','main'))
        self.assertEqual(self.call('/api/agent/migration',packet,token)[0],401)

    def test_lost_commit_reply_restart_and_local_rollback_receive_durable_commit(self):
        self.decide()
        # The server decision is durable, but the router missed its response.
        status,reply,_=self.poll('main','trial')
        self.assertEqual(status,200,reply)
        self.assertEqual(reply['action'],'commit')
        self.assertFalse(reply['acknowledged'])
        coordinator=self.app.fleet.__class__
        self.app.fleet=coordinator(self.app.fleet.directory,lambda:self.now)
        self.now+=400
        status,reply,_=self.poll('main','rolled_back')
        self.assertEqual(status,200,reply)
        self.assertEqual(reply['action'],'commit')
        for ident in ('main','other'): self.assertEqual(self.poll(ident,'committed')[0],200)
        self.app.fleet.tick(self.driver); self.app.fleet.tick(self.driver)
        self.assertEqual(self.app.fleet.snapshot()['phase'],'complete')
        self.assertEqual(self.poll('main','committed')[1]['action'],'retire')
        # Even a correlated older journal receives the decision, not RETIRE.
        self.assertEqual(self.poll('main','rolled_back')[1]['action'],'commit')
        self.assertEqual(self.driver.rollback_calls,0)

    def test_expired_trial_returns_rollback_before_worker_runs(self):
        self.prepare_all()
        for ident in ('main','other'): self.poll(ident,'armed')
        self.app.fleet.tick(self.driver)
        self.now+=90
        self.assertEqual(self.poll('main','trial')[1]['action'],'rollback')
        self.app.fleet.tick(self.driver)
        self.assertEqual(self.poll('main','rolled_back')[1]['action'],'rollback')
        self.assertEqual(self.app.fleet.snapshot()['phase'],'failed')

    def test_authenticated_poll_budget_is_bounded_and_recovers(self):
        clock=[0]
        self.app.fleet_budget=self.app.fleet_api.PollBudget(clock=lambda:clock[0],burst=2,window=4,capacity=2)
        self.assertEqual(self.poll()[0],200)
        self.assertEqual(self.poll()[0],200)
        status,reply,headers=self.poll()
        self.assertEqual(status,429,reply)
        self.assertEqual(headers['Retry-After'],'1')
        clock[0]=5
        self.assertEqual(self.poll()[0],200)
        self.app.fleet_budget.admit('a'); self.app.fleet_budget.admit('b')
        self.assertLessEqual(len(self.app.fleet_budget.nodes),2)

    def test_owner_progress_csrf_access_and_no_secret_disclosure(self):
        self.assertEqual(self.call('/api/security-migration',method='GET')[0],401)
        headers={'Cookie':'owrt_remote_session=session-test'}
        status,reply,_=self.call('/api/security-migration',headers=headers,method='GET')
        self.assertEqual(status,200,reply)
        self.assertFalse(reply['can_start'])
        for secret in (self.token(),self.row('main')['vless_uuid']): self.assertNotIn(secret,json.dumps(reply))
        access={'router_id':'main','password':'private-password-test','host_key':HOST_KEY}
        with self.app.fleet.transaction() as state: state['nodes']['main']['phase']='waiting_access'
        self.assertEqual(self.call('/api/security-migration/access',access,headers=headers)[0],403)
        headers['X-Migration-CSRF']=reply['csrf']
        status,reply,_=self.call('/api/security-migration/access',access,headers=headers)
        self.assertEqual(status,200,reply)
        self.assertNotIn(access['password'],json.dumps(reply))
        for item in self.app.fleet.directory.iterdir():
            if item.is_file(): self.assertNotIn(access['password'].encode(),item.read_bytes())
        self.assertEqual(self.call('/api/security-migration/access',access,headers=dict(headers,Origin='https://wrong.invalid'))[0],403)
        self.assertEqual(self.call('/api/security-migration/start',{},headers=headers)[0],503)

    def test_profile_is_canonical_private_scoped_and_requires_https(self):
        row=self.row('main'); node=self.app.fleet.raw()['nodes']['main']
        make=lambda url:self.app.fleet_api.profile(row,node,self.app.fleet_token,url)
        raw=make('https://hub.example')
        self.assertEqual(raw,make('https://hub.example/'))
        payload=json.loads(raw)
        self.assertEqual(payload['hub_token'],self.token())
        self.assertEqual(payload['tls_server_name'],'hub.example')
        self.assertEqual(hashlib.sha256(raw).hexdigest(),node['profile_sha256'])
        for url in ('http://hub.example','https://user:pass@hub.example','https://hub.example/path','https://hub.example/#fragment'):
            with self.assertRaises(ValueError): make(url)

    def test_owner_selects_only_confirmed_empty_cards_with_https_csrf(self):
        with self.app.conn() as conn:conn.execute("update routers set last_seen=100 where id='other'")
        with self.app.fleet.transaction() as state:
            state['nodes']['main'].update(phase='prepared',last_receipt=999)
            state['nodes']['other'].update(phase='waiting_access',last_receipt=0)
        headers={'Cookie':'owrt_remote_session=session-test','X-Migration-CSRF':self.app.fleet_csrf}
        data={'router_ids':['main'],'empty_confirmed':True}
        with mock.patch.object(self.app,'fleet_controls_enabled',return_value=True), \
             mock.patch.object(hub.fleet_module('hub_fleet_driver').FleetDriver,'reachable',return_value=False):
            self.assertEqual(self.call('/api/security-migration/selection',data,
                headers=dict(headers,**{'X-Migration-CSRF':''}))[0],403)
            self.assertEqual(self.call('/api/security-migration/selection',data,
                headers=dict(headers,Origin='https://untrusted.invalid'))[0],403)
            self.assertEqual(self.call('/api/security-migration/selection',data,
                headers=dict(headers,**{'X-Forwarded-Proto':'http'}))[0],403)
            code,value,_=self.call('/api/security-migration/selection',data,headers=headers)
        self.assertEqual(code,200,value)
        self.assertEqual((value['total'],value['prepared'],value['skipped']),(1,1,1))
        self.assertIsNotNone(self.row('other'))
        self.assertEqual(self.row('other')['last_seen'],100)
        self.assertEqual(self.poll('other')[0],401)

    def test_owner_cannot_deliver_ssh_password_or_start_over_plain_http(self):
        headers={'Cookie':'owrt_remote_session=session-test','X-Migration-CSRF':self.app.fleet_csrf,
                 'X-Forwarded-Proto':'http'}
        before=self.app.fleet.raw()
        data={'router_id':'main','password':'never-store-on-http','host_key':HOST_KEY}
        status,reply,_=self.call('/api/security-migration/access',data,headers=headers)
        self.assertEqual(status,403,reply)
        self.assertIn('HTTPS',reply['error'])
        self.assertNotIn(data['password'],json.dumps(reply))
        self.assertEqual(self.app.fleet.raw(),before)
        self.assertFalse((self.app.fleet.directory/'access.fernet').exists())
        self.assertEqual(self.call('/api/security-migration/start',{},headers=headers)[0],403)

    def test_duplicate_fast_receipts_do_not_rewrite_the_vps_journal(self):
        self.assertEqual(self.poll()[0],200)
        before=self.app.fleet.path.read_bytes()
        self.now+=1
        self.assertEqual(self.poll()[0],200)
        self.assertEqual(self.app.fleet.path.read_bytes(),before)
        self.now+=5
        self.assertEqual(self.poll()[0],200)
        self.assertNotEqual(self.app.fleet.path.read_bytes(),before)

    def test_password_vault_is_closed_until_the_legacy_updater_finishes(self):
        headers={'Cookie':'owrt_remote_session=session-test','X-Migration-CSRF':self.app.fleet_csrf}
        data={'router_id':'main','password':'must-not-be-stored','host_key':HOST_KEY}
        with mock.patch.object(self.app,'fleet_access_ready',return_value=False):
            code,reply,_=self.call('/api/security-migration/access',data,headers=headers)
        self.assertEqual(code,409,reply)
        self.assertFalse((self.app.fleet.directory/'access.fernet').exists())
        self.assertNotIn(data['password'],json.dumps(reply))

    def test_ready_runtime_still_requires_verified_bootstrap_before_accepting_access(self):
        headers={'Cookie':'owrt_remote_session=session-test','X-Migration-CSRF':self.app.fleet_csrf}
        data={'router_id':'main','password':'must-not-be-stored','host_key':HOST_KEY}
        with mock.patch.object(hub,'HUB_FLEET_MIGRATION_READY',True):
            self.assertFalse(self.app.fleet_access_ready())
            self.assertFalse(self.app.fleet_controls_enabled())
            code,reply,_=self.call('/api/security-migration/access',data,headers=headers)
            self.assertEqual(code,409,reply)
            self.assertEqual(self.call('/api/security-migration/start',{},headers=headers)[0],503)
        self.assertFalse((self.app.fleet.directory/'access.fernet').exists())
        self.assertNotIn(data['password'],json.dumps(reply))

    def test_progress_polling_does_not_run_release_verification_or_ssh_probes(self):
        headers={'Cookie':'owrt_remote_session=session-test'}
        with mock.patch.object(self.app,'fleet_controls_enabled',return_value=True), \
             mock.patch.object(self.app,'fleet_access_ready',side_effect=AssertionError('Expensive verification during progress GET')):
            code,data,_=self.call('/api/security-migration',headers=headers,method='GET')
        self.assertEqual(code,200,data)
        self.assertTrue(data['can_start'])
        self.assertTrue(data['access_ready'])
        self.assertTrue(data['transport_secure'])

    def test_lightweight_controls_require_exact_finished_legacy_job_and_campaign(self):
        record={'stage':'ready','campaign':self.app.fleet.raw()['id'],'job_id':'b'*32,
                'target_revision':hub.HUB_LOADED_REVISION}
        marker=self.app.fleet.directory/'bridge.json'
        marker.write_text(json.dumps(record))
        directory=self.app.db_path.parent/'panel-update'
        job={'id':'b'*32,'status':'succeeded','revision':hub.HUB_LOADED_REVISION}
        hub.hub_update_state(directory,job)
        with mock.patch.object(hub,'HUB_FLEET_MIGRATION_READY',True), \
             mock.patch.object(hub,'legacy_bridge_entry',side_effect=AssertionError('GET must not verify/execute anything')):
            self.assertTrue(self.app.fleet_controls_enabled())
            for changes in ({'status':'restarting'},{'revision':'e'*64},{'id':'c'*32}):
                hub.hub_update_state(directory,dict(job,**changes))
                self.assertFalse(self.app.fleet_controls_enabled())
            hub.hub_update_state(directory,job)
            marker.write_text(json.dumps(dict(record,campaign='c'*32)))
            self.assertFalse(self.app.fleet_controls_enabled())

    def test_resume_uses_only_the_existing_verified_campaign(self):
        headers={'Cookie':'owrt_remote_session=session-test','X-Migration-CSRF':self.app.fleet_csrf}
        with mock.patch.object(self.app,'fleet_controls_enabled',return_value=True), \
             mock.patch.object(self.app,'fleet_start',return_value=True) as start:
            self.assertEqual(self.call('/api/security-migration/start',{},headers=headers)[0],200)
            start.assert_called_once_with()
            self.assertEqual(self.call('/api/security-migration/start',{'command':'anything'},headers=headers)[0],400)
        with mock.patch.object(self.app,'fleet_controls_enabled',return_value=False), \
             mock.patch.object(self.app,'fleet_start') as start:
            self.assertEqual(self.call('/api/security-migration/start',{},headers=headers)[0],503)
            start.assert_not_called()

    def test_recovery_is_owner_https_origin_csrf_only_and_accepts_no_command(self):
        headers={'Cookie':'owrt_remote_session=session-test','X-Migration-CSRF':self.app.fleet_csrf}
        with mock.patch.object(self.app,'fleet_controls_enabled',return_value=True), \
             mock.patch.object(self.app,'fleet_access_ready',return_value=True), \
             mock.patch.object(self.app,'fleet_recover',return_value={'phase':'recovering'}) as recover:
            for values in (dict(headers,Origin='https://wrong.invalid'),dict(headers,**{'X-Migration-CSRF':'bad'}),
                           dict(headers,**{'X-Forwarded-Proto':'http'})):
                self.assertEqual(self.call('/api/security-migration/recover',{},headers=values)[0],403)
            self.assertEqual(self.call('/api/security-migration/recover',{'command':'reset'},headers=headers)[0],400)
            recover.assert_not_called()
            code,value,_=self.call('/api/security-migration/recover',{},headers=headers)
            self.assertEqual(code,200,value);self.assertEqual(value['phase'],'recovering')
            recover.assert_called_once_with()

    def test_observed_ssh_key_is_owner_only_and_is_never_automatically_trusted(self):
        headers={'Cookie':'owrt_remote_session=session-test','X-Migration-CSRF':self.app.fleet_csrf}
        observed={'host_key':HOST_KEY,'fingerprint':'SHA256:fixture','observed':True,'trusted':False}
        with mock.patch.object(self.app,'fleet_controls_enabled',return_value=True), \
             mock.patch.object(self.app,'fleet_access_ready',return_value=True), \
             mock.patch.object(self.app,'fleet_host_key',return_value=observed) as probe:
            code,data,_=self.call('/api/security-migration/host-key',{'router_id':'main'},headers=headers)
            self.assertEqual(code,200,data); self.assertFalse(data['trusted'])
            probe.assert_called_once_with('main')
            self.assertFalse((self.app.fleet.directory/'access.fernet').exists())
            for extra in ({'router_id':'main','host':'8.8.8.8'},{'router_id':'../main'},{'router_id':True}):
                self.assertEqual(self.call('/api/security-migration/host-key',extra,headers=headers)[0],400)
            for values in (dict(headers,Origin='https://elsewhere.invalid'),dict(headers,**{'X-Forwarded-Proto':'http'}),dict(headers,**{'X-Migration-CSRF':'wrong'})):
                self.assertEqual(self.call('/api/security-migration/host-key',{'router_id':'main'},headers=values)[0],403)
            self.assertEqual(probe.call_count,1)

    def test_corrupt_host_key_is_rejected_before_writing_the_password_vault(self):
        headers={'Cookie':'owrt_remote_session=session-test','X-Migration-CSRF':self.app.fleet_csrf}
        with self.app.fleet.transaction() as state: state['nodes']['main']['phase']='waiting_access'
        data={'router_id':'main','password':'never-save-a-bad-key','host_key':'ssh-ed25519 '+'A'*44}
        code,reply,_=self.call('/api/security-migration/access',data,headers=headers)
        self.assertEqual(code,409,reply)
        self.assertFalse((self.app.fleet.directory/'access.fernet').exists())
        self.assertNotIn(data['password'],json.dumps(reply))

    def test_host_key_probe_is_bound_to_registry_identity_and_waiting_nodes(self):
        with self.app.fleet.transaction() as state: state['nodes']['main']['phase']='waiting_access'
        observer=mock.Mock(return_value={'trusted':False})
        with mock.patch.object(hub,'fleet_module',return_value=type('Bootstrap',(),{'observe_host_key':observer})):
            self.app.fleet_host_key('main')
            self.assertEqual(observer.call_args.args[0]['ssh_entry_port'],self.row('main')['ssh_entry_port'])
            with self.assertRaises(ValueError): self.app.fleet_host_key('unknown')
            with self.app.conn() as conn: conn.execute("update routers set vless_uuid='different' where id='main'")
            with self.assertRaises(ValueError): self.app.fleet_host_key('main')
            self.assertEqual(observer.call_count,1)

    def test_delegated_login_cannot_read_progress_or_supply_credentials(self):
        auth=hub.read_json_file(hub.AUTH_FILE,{}) if hasattr(hub,'read_json_file') else json.loads(hub.AUTH_FILE.read_bytes())
        auth['delegated_users']=[{'username':'guest','enabled':True,'password_hash':'unused','router_flags':{'main':['A']}}]
        hub.write_json_private(hub.AUTH_FILE,auth)
        with mock.patch.object(hub.secrets,'token_urlsafe',return_value='guest-session'):
            hub.make_hub_session('guest','127.0.0.1','')
        headers={'Cookie':'owrt_remote_session=guest-session','X-Migration-CSRF':self.app.fleet_csrf}
        self.assertEqual(self.call('/api/security-migration',headers=headers,method='GET')[0],403)
        data={'router_id':'main','password':'private','host_key':HOST_KEY}
        self.assertEqual(self.call('/api/security-migration/access',data,headers=headers)[0],403)

    def test_internal_error_does_not_echo_private_exception_or_profile(self):
        for error in (OSError('private-password-secret'),InvalidToken('private-password-secret')):
            with mock.patch.object(self.app.fleet,'exchange',side_effect=error): code,data,_=self.poll()
            self.assertEqual(code,503)
            self.assertNotIn('private-password-secret',json.dumps(data))
            self.assertNotIn(self.token(),json.dumps(data))

    def test_shared_legacy_heartbeat_is_bounded_telemetry_without_keys_or_commands(self):
        row=self.row('main')
        payload={'id':'main','name':'Original','agent_identity':hashlib.sha256(row['vless_uuid'].encode()).hexdigest(),
                 'xray':'running','xray_control':1,'event':'wan-reconnect'}
        with self.app.fleet.transaction() as state: state['nodes']['main']['phase']='waiting_access'
        with mock.patch.dict(hub.os.environ,{'OWRT_REMOTE_AGENT_TOKEN':'shared-legacy-test'}), \
             mock.patch.object(hub,'reload_vps_xray') as reload, \
             mock.patch.object(hub,'maybe_restart_vps_xray_after_wan_reconnect') as restart, \
             mock.patch.object(hub,'xray_control_exchange') as command:
            code,data,_=self.call('/api/heartbeat',payload,'shared-legacy-test')
            self.assertEqual(code,200,data)
            self.assertEqual(set(data['router']),{'id','online','last_seen'})
            self.assertEqual(data['hub_update'],{})
            self.assertIsNone(data['xray_command'])
            for secret in ('shared-legacy-test',self.token(),row['vless_uuid']): self.assertNotIn(secret,json.dumps(data))
            reload.assert_not_called(); restart.assert_not_called(); command.assert_not_called()
            self.app.fleet.clock=lambda:10**12
            self.assertEqual(self.call('/api/heartbeat',payload,'shared-legacy-test')[0],401)

    def test_scoped_heartbeat_remains_live_without_mutating_transport_during_migration(self):
        payload={'id':'main','xray':'running','xray_control':1,'event':'wan-reconnect'}
        with mock.patch.object(hub,'reload_vps_xray') as reload, \
             mock.patch.object(hub,'maybe_restart_vps_xray_after_wan_reconnect') as restart, \
             mock.patch.object(hub,'xray_control_exchange') as command:
            token=hub.router_agent_token(self.row('main'),self.app.agent_token)
            code,data,_=self.call('/api/heartbeat',payload,token)
            self.assertEqual(code,200,data)
            self.assertIsNone(data['xray_command'])
            self.assertEqual(data['hub_update'],{})
            reload.assert_not_called(); restart.assert_not_called(); command.assert_not_called()

    def test_migration_blocks_conflicting_updates_without_changing_registry(self):
        headers={'Cookie':'owrt_remote_session=session-test'}
        before=self.driver.inventory()
        for path in ('/api/backup/restore','/api/routers','/api/router','/api/routers/import','/api/routers/rewrite-endpoints','/api/router/main/delete','/api/router/main/vps-host',
                     '/api/router/main/xray-control','/api/router-updates/start'):
            self.assertEqual(self.call(path,{},headers=headers)[0],409,path)
        with self.assertRaisesRegex(RuntimeError,'переход'):
            self.app.hub_update.start('a'*64)
        self.assertEqual(self.driver.inventory(),before)

    def test_progress_uses_live_names_and_omits_deleted_and_recreated_cards(self):
        headers={'Cookie':'owrt_remote_session=session-test'}
        with self.app.conn() as conn:
            conn.execute("update routers set custom_name='Новое имя' where id='main'")
            conn.execute("update routers set deleted_at=999 where id='other'")
        code,data,_=self.call('/api/security-migration',headers=headers,method='GET')
        self.assertEqual(code,200,data)
        self.assertEqual([(node['id'],node['name']) for node in data['nodes']],[('main','Новое имя')])
        self.assertEqual(data['fleet_total'],1)
        with self.app.conn() as conn:conn.execute("update routers set vless_uuid='recreated-instance' where id='main'")
        self.assertEqual(self.call('/api/security-migration',headers=headers,method='GET')[1]['nodes'],[])

    def completed_main(self):
        with self.app.fleet.transaction() as state:
            state.update(parallel_enabled=True,selection_required=True,phase='preparing')
            node=state['nodes']['main'];node.update(phase='confirmed',completed=True)
            future=(node['uuid'],node['ssh_uuid'])
            state['nodes']['other'].update(phase='prepared',deferred=False)
        with self.app.conn() as conn:
            conn.execute('update routers set vless_uuid=?,ssh_vless_uuid=?,status_json=? where id=?',
                         (*future,json.dumps({'xray_control':1}),'main'))

    def test_completed_router_restart_is_delivered_by_heartbeat_while_another_waits(self):
        self.completed_main()
        headers={'Cookie':'owrt_remote_session=session-test','X-Xray-Control-CSRF':self.app.xray_control_csrf}
        code,data,_=self.call('/api/router/main/xray-control',{'action':'restart','request_id':'c'*32},headers=headers)
        self.assertEqual(code,200,data)
        row=self.row('main')
        code,data,_=self.call('/api/heartbeat',{'id':'main','xray':'running','xray_control':1,
            'agent_identity':hub.router_agent_identity(row)},hub.router_agent_token(row,self.app.agent_token))
        self.assertEqual(code,200,data)
        self.assertEqual(data['xray_command'],{'id':'c'*32,'action':'restart'})
        self.assertEqual(data['hub_update'],{})
        with self.app.fleet.transaction() as state:state['phase']='trial'
        self.assertEqual(self.call('/api/router/main/xray-control',{'action':'restart','request_id':'d'*32},headers=headers)[0],409)

    def test_pending_host_change_is_not_delivered_to_a_completed_router_during_pause(self):
        self.completed_main()
        with self.app.conn() as conn:
            conn.execute('update routers set status_json=? where id=?',(json.dumps({'xray_control':1,'vps_host_control':1}),'main'))
            hub.xray_control_enqueue(conn,'main','set-host','c'*32,{'vps_host':'different.example','vps_host_mode':'manual'})
        row=self.row('main')
        code,data,_=self.call('/api/heartbeat',{'id':'main','xray':'running','xray_control':1,'vps_host_control':1,
            'agent_identity':hub.router_agent_identity(row)},hub.router_agent_token(row,self.app.agent_token))
        self.assertEqual(code,200,data);self.assertIsNone(data['xray_command'])

    def test_unsafe_xray_restart_returns_clear_conflict_without_invoking_service(self):
        headers={'Cookie':'owrt_remote_session=session-test'}
        with mock.patch.object(hub,'restart_vps_xray') as restart:
            code,data,_=self.call('/api/xray/restart',{},headers=headers)
        self.assertEqual(code,409,data);restart.assert_not_called()
        self.assertIn('переключаются',data['error'])

    def test_http_framing_rejects_chunked_and_extreme_length_without_reading_body(self):
        for header,value,expected in (('Transfer-Encoding','chunked',400),('Content-Length','99999',413),
                                      ('Content-Length','9'*5000,413)):
            connection=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=5)
            try:
                connection.putrequest('POST','/api/agent/migration')
                connection.putheader('Content-Type','application/json')
                connection.putheader('X-Forwarded-Proto','https')
                connection.putheader(header,value)
                connection.endheaders()
                response=connection.getresponse()
                self.assertEqual(response.status,expected,response.read())
            finally: connection.close()

    def test_real_https_transport_with_trusted_ca_and_rejection_without_ca(self):
        # Replace the fixture listener, retaining the real Hub app/SQLite.
        self.close()
        key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'localhost')])
        now=dt.datetime.now(dt.timezone.utc)
        cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
              .serial_number(x509.random_serial_number()).not_valid_before(now-dt.timedelta(minutes=1))
              .not_valid_after(now+dt.timedelta(days=1))
              .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost')]),critical=False)
              .add_extension(x509.BasicConstraints(ca=True,path_length=None),critical=True).sign(key,hashes.SHA256()))
        root=Path(self.temp.name)
        cert_path,key_path=root/'cert.pem',root/'key.pem'
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(cert_path,key_path)
        self.server=hub.HubHTTPServer(('127.0.0.1',0),base.QuietHandler)
        self.server.app=self.app; self.server.is_tls=True
        self.server.socket=context.wrap_socket(self.server.socket,server_side=True)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True); self.thread.start()
        self.url=f'https://localhost:{self.server.server_port}'
        self.opener=urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(cert_path))))
        self.assertEqual(self.poll(headers={'X-Forwarded-Proto':'http'})[0],200)
        self.opener=urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        with self.assertRaises(urllib.error.URLError): self.poll()


if __name__=='__main__': unittest.main()
