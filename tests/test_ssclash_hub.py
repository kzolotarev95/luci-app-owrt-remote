"""Hub-side SSClash-Go route, heartbeat and authenticated proxy (t5 QA).

Covers the contract SSCLASH-GO-INTEGRATION-CONTRACT.md §1/§3/§4 on the Hub side:
  - normalize_ssclash never accepts secrets and pins port to SSCLASH_PANEL_PORT;
  - make_server_xray_config / make_router_xray_config share the fixed loopback
    target 127.0.0.1:9091 on the existing reverse tunnel;
  - heartbeat allocates ssclash_entry_port once and flags a server reload;
  - /ssclash/{id}/ requires session + router access for EVERY request, CSRF for
    mutations, and rewrites absolute panel paths into the selected router.
"""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import test_host_policy as base
hub = base.hub


def detected(**values):
    return dict(checked=True, installed=True, service='running', available=True,
                port=9091, version='8.2.0', **values)


class StateTests(unittest.TestCase):
    def setUp(self):
        transport = mock.patch.object(hub, 'server_transport_settings', return_value={'security': 'tls'})
        transport.start()
        self.addCleanup(transport.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'hub.db'
        self.context = hub.connect(self.db)
        self.conn = self.context.__enter__()
        hub.init_db(self.conn)
        self.addCleanup(self.context.__exit__, None, None, None)
        for rid, port in [('a', 18080), ('b', 18081)]:
            hub.upsert_router(self.conn, dict(id=rid, entry_port=port))

    def beat(self, rid='a', ssclash=None):
        row = hub.get_router(self.conn, rid)
        return hub.heartbeat(self.conn, dict(id=rid, agent_identity=hub.router_agent_identity(row),
                                             xray='running', ssclash=ssclash))

    def test_normalize_never_accepts_secrets_or_bad_values(self):
        self.assertIsNone(hub.normalize_ssclash(None))
        self.assertIsNone(hub.normalize_ssclash({'checked': False}))
        self.assertIsNone(hub.normalize_ssclash({'checked': True}))
        self.assertEqual(hub.normalize_ssclash({'checked': True, 'installed': False}),
                         {'checked': True, 'installed': False})
        clean = hub.normalize_ssclash(dict(detected(), token='SECRET', host='169.254.169.254', port=22))
        self.assertEqual(clean['port'], 9091, 'port is server-fixed, never agent-controlled')
        self.assertNotIn('token', clean)
        self.assertNotIn('host', clean)
        self.assertEqual(clean['version'], '8.2.0')

    def test_both_generators_share_fixed_loopback_target(self):
        a = self.beat(ssclash=detected())
        row = hub.get_router(self.conn, 'a')
        server = hub.make_server_xray_config([row])
        inbound = next(i for i in server['inbounds'] if i['tag'] == 'ssclash-a')
        self.assertEqual(inbound['listen'], '127.0.0.1')
        self.assertEqual(inbound['protocol'], 'tunnel')
        self.assertEqual(inbound['settings']['rewriteAddress'], '127.0.0.1')
        self.assertEqual(inbound['settings']['rewritePort'], 9091)
        self.assertEqual(inbound['port'], a['ssclash_entry_port'])
        client = hub.make_router_xray_config(row)
        outbound = client['outbounds'][0]
        self.assertEqual(outbound['tag'], 'ssclash-a')
        self.assertEqual(outbound['settings']['redirect'], '127.0.0.1:9091')
        rule = client['routing']['rules'][0]
        self.assertEqual(rule['outboundTag'], 'ssclash-a')
        self.assertEqual(rule['ip'], ['127.0.0.1'])
        self.assertEqual(rule['port'], 9091)

    def test_not_installed_has_no_route_and_no_entry_port(self):
        a = self.beat(ssclash={'checked': True, 'installed': False})
        row = hub.get_router(self.conn, 'a')
        self.assertNotIn('ssclash', a)
        self.assertFalse(a['ssclash_entry_port'])
        self.assertFalse(any(i['tag'] == 'ssclash-a' for i in hub.make_server_xray_config([row])['inbounds']))
        client = hub.make_router_xray_config(row)
        self.assertFalse(any(o['tag'] == 'ssclash-a' for o in client['outbounds']))
        self.assertFalse(any(r['outboundTag'] == 'ssclash-a' for r in client['routing']['rules']))

    def test_heartbeat_allocates_entry_once_and_flags_reload(self):
        a = self.beat(ssclash=detected())
        self.assertGreater(a['ssclash_entry_port'], 0)
        self.assertTrue(a['_xray_reload_required'])
        self.assertEqual(a['ssclash']['url'], '/ssclash/a/')
        # Second heartbeat keeps the port and must NOT restart the tunnel.
        b = self.beat(ssclash=detected())
        self.assertEqual(b['ssclash_entry_port'], a['ssclash_entry_port'])
        self.assertFalse(b['_xray_reload_required'])

    def test_rewrite_keeps_absolute_paths_inside_ssclash_router(self):
        body = b'<html><head></head><body><form action="/login"></form><img src="/assets/x.png"><script>fetch("/api/status")</script></body></html>'
        rendered = hub.rewrite_html(body, '/ssclash/a', 'text/html').decode()
        for path in ('/login', '/assets/x.png', '/api/status'):
            self.assertIn('/ssclash/a' + path, rendered)


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = hub.App(Path(self.temp.name) / 'hub.db', 'session-test', 'agent-test', '')
        hub.write_json_private(hub.AUTH_FILE, {'username': 'owner', 'password_hash': 'unused'})
        hub.save_sessions([])
        with mock.patch.object(hub.secrets, 'token_urlsafe', return_value='session-test'):
            hub.make_hub_session('owner', '127.0.0.1', '')

        class Backend(BaseHTTPRequestHandler):
            def do_GET(self):
                data = json.dumps({'path': self.path, 'method': self.command,
                                   'cookie': self.headers.get('Cookie', '')}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Set-Cookie', 'ssclash_session=test-private; Path=/; HttpOnly')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_POST = do_GET
            do_PUT = do_GET
            do_DELETE = do_GET
            def log_message(self, *args): pass

        self.backend = ThreadingHTTPServer(('127.0.0.1', 0), Backend)
        self.server = hub.HubHTTPServer(('127.0.0.1', 0), hub.Handler)
        self.server.app = self.app
        self.server.is_tls = False
        for server in (self.backend, self.server):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(self.close, server, thread)
        with self.app.conn() as conn:
            hub.upsert_router(conn, {'id': 'main', 'entry_port': 18880})
            conn.execute("update routers set status_json=? where id='main'",
                         (json.dumps({'ssclash': detected()}),))
            conn.execute("update routers set ssclash_entry_port=? where id='main'",
                         (self.backend.server_port,))
            hub.upsert_router(conn, {'id': 'absent'})

    @staticmethod
    def close(server, thread):
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    def request(self, path='/ssclash/main/', method='GET', origin=None, cookie=True):
        headers = {}
        if cookie:
            headers['Cookie'] = 'owrt_remote_session=session-test; ssclash_session=private-router-session'
        if origin:
            headers['Origin'] = origin
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body='{}' if method != 'GET' else None, headers=headers)
            with connection.getresponse() as result:
                return result.status, result.read(), result.getheaders()
        finally:
            connection.close()

    def test_proxy_requires_session_router_access_and_csrf(self):
        self.assertEqual(self.request(cookie=False)[0], 401)
        self.assertEqual(self.request('/ssclash/absent/')[0], 404)
        with mock.patch.object(hub.Handler, 'router_access_allowed', return_value=False):
            self.assertEqual(self.request()[0], 403)
        self.assertEqual(self.request(method='POST', origin='https://foreign.example')[0], 403)
        origin = 'http://127.0.0.1:' + str(self.server.server_port)
        status, raw, _ = self.request('/ssclash/main/api/status', 'POST', origin)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['path'], '/api/status')

    def test_proxy_runtime_is_external_for_ssclash_csp(self):
        prefix = '/ssclash/main'
        html = hub.rewrite_html(b'<html><head></head></html>', prefix, 'text/html')
        self.assertIn(b'<script src="/ssclash/main/_hub_proxy.js"></script>', html)
        self.assertEqual(self.request(prefix + '/_hub_proxy.js', cookie=False)[0], 401)
        status, script, headers = self.request(prefix + '/_hub_proxy.js')
        self.assertEqual(status, 200)
        self.assertIn(b'window.__owrtRemotePrefix', script)
        self.assertIn('application/javascript; charset=utf-8', dict(headers)['Content-Type'])

    def test_proxy_uses_veil_when_xray_is_offline(self):
        with mock.patch.object(self.app.veil, 'device_online', return_value=True), \
             mock.patch.object(self.app.veil, 'netloc', return_value=('127.0.0.1', self.backend.server_port)):
            status, raw, _ = self.request('/ssclash/main/api/status')
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['path'], '/ssclash/main/api/status')

    def test_proxy_forwards_only_private_router_cookie_and_scopes_set_cookie(self):
        status, raw, headers = self.request('/ssclash/main/api/status')
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)
        self.assertNotIn('session-test', result['cookie'])
        self.assertIn('private-router-session', result['cookie'])
        cookie = next(v for k, v in headers if k.lower() == 'set-cookie')
        self.assertIn('Path=/ssclash/main/', cookie)


if __name__ == "__main__":
    unittest.main()
