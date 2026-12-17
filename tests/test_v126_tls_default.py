import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest import mock
from tests import hub_http_fixture as base

hub=base.hub
ROOT=base.ROOT


class V126HttpTests(base.HubHttpFixture):
    def test_dashboard_has_v126_and_no_transition_controls_or_polling(self):
        raw,_=self.request('/')
        body=raw.decode()
        self.assertIn('v202',body)
        for old in ('Защита роутеров','Защита удалённых роутеров','data-fleet-open','fleetDialog','/api/security-migration'):
            self.assertNotIn(old,body)

    def test_removed_transition_api_cannot_start_or_change_profiles(self):
        with self.app.conn() as conn:
            before=[dict(r) for r in hub.list_router_rows(conn)]
        for path in ('/api/security-migration','/api/security-migration/start','/api/security-migration/selection','/api/agent/migration'):
            with self.subTest(path=path),self.assertRaises(urllib.error.HTTPError) as error:
                self.request(path,payload={} if path!='/api/security-migration' else None)
            self.assertEqual(error.exception.code,410)
        with self.app.conn() as conn:self.assertEqual(before,[dict(r) for r in hub.list_router_rows(conn)])

    def test_stale_v125_journal_does_not_block_heartbeat_or_current_xray_commands(self):
        path=self.app.db_path.parent/'security-migration/state.json'
        path.parent.mkdir(parents=True);path.write_text('{"phase":"preparing"}')
        with self.app.conn() as conn:identity=hub.router_agent_identity(hub.get_router(conn,'main'))
        self.request('/api/heartbeat',payload={'id':'main','agent_security_revision':1,'transport_security':'tls',
            'xray_control':1,'xray':'running','agent_identity':identity},agent=True,cookie=False)
        with self.app.conn() as conn:
            hub.xray_control_enqueue(conn,'main','restart','a'*32)
        body,_=self.request('/api/heartbeat',payload={'id':'main','agent_security_revision':1,'transport_security':'tls',
            'xray_control':1,'xray':'running','agent_identity':identity},agent=True,cookie=False)
        self.assertEqual(json.loads(body)['xray_command']['action'],'restart')
        self.assertEqual(path.read_text(),'{"phase":"preparing"}')


class TLSDefaultsTests(unittest.TestCase):
    def test_new_and_recreated_cards_get_tls_and_individual_credentials(self):
        with tempfile.TemporaryDirectory() as directory,hub.connect(Path(directory)/'hub.db') as conn:
            hub.init_db(conn)
            a=hub.upsert_router(conn,{'id':'one','entry_port':18080,'vps_host':'hub.example'})
            b=hub.upsert_router(conn,{'id':'two','entry_port':18090,'vps_host':'hub.example'})
            self.assertEqual((a['transport_security'],a['vless_port']),('tls',8445))
            self.assertNotEqual(a['vless_uuid'],b['vless_uuid'])
            with mock.patch.dict(os.environ,{'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT':'1'}):
                config=hub.make_router_xray_config(a)
                self.assertTrue(all(o['streamSettings']['security']=='tls' for o in config['outbounds'] if o['protocol']=='vless'))
                self.assertIn("transport_security='tls'",hub.make_openwrt_config(a,'https://hub.example'))
            old=a['vless_uuid'];hub.delete_router(conn,'one')
            recreated=hub.upsert_router(conn,{'id':'one','entry_port':18080,'vps_host':'hub.example'})
            self.assertEqual(recreated['transport_security'],'tls')
            self.assertNotEqual(recreated['vless_uuid'],old)

    def test_explicit_cleartext_is_rejected_even_with_old_environment_override(self):
        with mock.patch.dict(os.environ,{'OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT':'1'}):
            with self.assertRaises(ValueError):hub.server_transport_settings('none')
            with self.assertRaises(ValueError):hub.client_transport_settings('hub.example','none')

    def test_current_versions_are_synchronized(self):
        version, release = (ROOT/'files/usr/share/owrt-remote/panel-version').read_text().split()
        recipe = (ROOT/'package/luci-app-owrt-remote/Makefile').read_text().splitlines()
        self.assertIn(f'PKG_VERSION:={version}', recipe)
        self.assertIn(f'PKG_RELEASE:={release}', recipe)
        self.assertEqual(hub.HUB_LOADED_VERSION, f'v{version}')
        self.assertEqual(hub.HUB_PACKAGE_RELEASE, int(release))


if __name__=='__main__':unittest.main()
