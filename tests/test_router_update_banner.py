"""Central slide-out router update banner: attention classification and owner API."""
import http.client
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
STATE = tempfile.TemporaryDirectory(prefix='owrt-router-update-banner-tests-')
spec = importlib.util.spec_from_file_location('router_update_banner_hub', ROOT / 'vps/owrt-remote-hub.py')
hub = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = hub
with mock.patch.dict(os.environ, {'OWRT_REMOTE_STATE_DIR': STATE.name}):
    spec.loader.exec_module(hub)


class BannerAttentionTests(unittest.TestCase):
    AVAILABLE = {'ok': True, 'version': 202, 'release': 4}

    def _row(self, **overrides):
        row = {'id': 'main', 'custom_name': '', 'status_json': json.dumps({'xray': 'running'}),
               'last_seen': hub.now_ts(), 'panel_version': 202, 'panel_release': 3,
               'panel_version_confirmed_at': hub.now_ts()}
        row.update(overrides)
        return row

    def test_no_attention_when_all_current(self):
        rows = [self._row(panel_version=202, panel_release=4)]
        self.assertEqual(hub.router_update_banner_rows(rows, self.AVAILABLE), [])

    def test_attention_when_update_available(self):
        rows = [self._row()]
        result = hub.router_update_banner_rows(rows, self.AVAILABLE)
        self.assertEqual([r['id'] for r in result], ['main'])
        self.assertEqual(result[0]['status'], 'update_available')
        self.assertEqual(result[0]['installed_text'], 'Установлена v202-r3')
        self.assertEqual(result[0]['available_text'], 'Доступна v202-r4')

    def test_attention_when_offline_update(self):
        rows = [self._row(last_seen=0)]
        result = hub.router_update_banner_rows(rows, self.AVAILABLE)
        self.assertEqual(result[0]['status'], 'update_available_offline')

    def test_attention_when_version_unknown(self):
        rows = [self._row(panel_version=0, panel_release=0)]
        result = hub.router_update_banner_rows(rows, self.AVAILABLE)
        self.assertEqual(result[0]['status'], 'version_unknown')

    def test_attention_when_source_incompatible(self):
        available = {'ok': False, 'channel_removed': True, 'error': 'снята с канала'}
        rows = [self._row(panel_version=125, panel_release=9)]
        result = hub.router_update_banner_rows(rows, available)
        self.assertEqual(result[0]['status'], 'source_incompatible')

    def test_no_attention_when_check_failed(self):
        available = {'ok': False, 'error': 'GitHub недоступен'}
        rows = [self._row()]
        self.assertEqual(hub.router_update_banner_rows(rows, available), [])

    def test_empty_list(self):
        self.assertEqual(hub.router_update_banner_rows([], self.AVAILABLE), [])


class BannerApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=STATE.name)
        self.addCleanup(self.temp.cleanup)
        self.app = hub.App(Path(self.temp.name) / 'hub.db', 'owner-session', 'agent', '')
        hub.save_auth_state({'username': 'owner', 'password': hub.password_digest('hub-password')})
        hub.save_sessions([])
        self.owner_token, _ = hub.make_hub_session('owner', '127.0.0.1', 'test-browser')
        with self.app.conn() as conn:
            row = hub.upsert_router(conn, {'id': 'main', 'name': 'main',
                                           'entry_port': 18080, 'ssh_entry_port': 19080})
            conn.execute('update routers set status_json=?, last_seen=?, panel_version=?, panel_release=? where id=?',
                         (json.dumps({'name': 'main', 'xray': 'running'}), hub.now_ts(), 202, 3, row['id']))

    def _serve(self):
        class Quiet(hub.Handler):
            def log_message(self, *args):
                pass
        server = hub.HubHTTPServer(('127.0.0.1', 0), Quiet)
        server.app = self.app
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread

    def _get(self, server, path, cookie):
        headers = {}
        if cookie is not None:
            headers['Cookie'] = hub.SESSION_COOKIE + '=' + cookie
        conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
        try:
            conn.request('GET', path, None, headers)
            response = conn.getresponse()
            return response.status, response.read().decode()
        finally:
            conn.close()

    def test_banner_api_auth_and_show(self):
        server, thread = self._serve()
        try:
            self.assertEqual(self._get(server, '/api/router-update-banner', '')[0], 401)
            with mock.patch.object(hub.Handler, 'current_account_profile', return_value={'is_owner': False}):
                self.assertEqual(self._get(server, '/api/router-update-banner', self.owner_token)[0], 403)
            with mock.patch.object(hub, 'panel_update_candidate', return_value={'ok': True, 'version': 202, 'release': 4}):
                status, body = self._get(server, '/api/router-update-banner', self.owner_token)
                self.assertEqual(status, 200)
                data = json.loads(body)
                self.assertTrue(data['ok'])
                self.assertTrue(data['show'])
                self.assertEqual(data['routers'][0]['status'], 'update_available')
                self.assertEqual(data['routers'][0]['installed_text'], 'Установлена v202-r3')
            with self.app.conn() as conn:
                conn.execute('update routers set panel_version=?, panel_release=? where id=?', (202, 4, 'main'))
            with mock.patch.object(hub, 'panel_update_candidate', return_value={'ok': True, 'version': 202, 'release': 4}):
                status, body = self._get(server, '/api/router-update-banner', self.owner_token)
                self.assertEqual(status, 200)
                data = json.loads(body)
                self.assertFalse(data['show'])
                self.assertEqual(data['routers'], [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)


if __name__ == '__main__':
    unittest.main()
