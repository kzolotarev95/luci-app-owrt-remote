"""Per-router discovery lifecycle, authenticated proxy and fixed reverse targets."""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

import test_host_policy as base
hub = base.hub


def detected(**values):
    return dict(checked=True, installed=True, version='2.0.0~beta.8-1',
                mode='standalone', port=1680, service='running', available=True, **values)


class StateTests(unittest.TestCase):
    def setUp(self):
        # These tests cover routing, not certificate loading (covered by the
        # security suite). Supply the TLS transport dependency explicitly.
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

    def beat(self, rid='a', tachyon=None):
        row = hub.get_router(self.conn, rid)
        return hub.heartbeat(self.conn, dict(id=rid, agent_identity=hub.router_agent_identity(row),
                                             xray='running', tachyon=tachyon))

    def observe_panel(self, status='ok'):
        self.conn.execute("update routers set tachyon_xray_probe_at=?, tachyon_xray_probe_status=? where id='a'",
                          (hub.now_ts(), status))

    def test_independent_install_stop_remove_reinstall_and_network_recovery(self):
        a = self.beat(tachyon=detected())
        self.assertFalse(a['tachyon']['online'], 'heartbeat alone does not confirm the panel')
        self.assertTrue(a['_xray_reload_required'])
        self.observe_panel()
        a = self.beat(tachyon=detected())
        self.assertTrue(a['tachyon']['online'])
        self.assertNotIn('tachyon', self.beat('b', {'checked': True, 'installed': False}))
        port = a['tachyon_entry_port']
        value = detected(); value.update(service='stopped', available=False)
        self.observe_panel('error')
        a = self.beat(tachyon=value)
        self.assertFalse(a['tachyon']['online'])
        self.assertFalse(a['_xray_reload_required'], 'service status must not restart every tunnel')
        self.assertEqual(a['tachyon']['url'], '/tachyon/a/')
        a = self.beat(tachyon={'checked': False})
        self.assertIn('tachyon', a, 'inventory error is not uninstall')
        self.assertFalse(a['tachyon']['online'])
        a = self.beat(tachyon={'checked': True, 'installed': False})
        self.assertNotIn('tachyon', a)
        self.assertTrue(a['_xray_reload_required'])
        a = self.beat(tachyon=detected())
        self.assertEqual(a['tachyon_entry_port'], port)
        self.conn.execute("update routers set last_seen=1 where id='a'")
        self.assertFalse(hub.row_to_router(hub.get_router(self.conn, 'a'))['tachyon']['online'])
        self.observe_panel()
        self.assertTrue(self.beat(tachyon=detected())['tachyon']['online'])

    def test_bad_endpoints_never_create_arbitrary_target(self):
        for patch in ({'port': 22}, {'port': '1680'}, {'port': 65536}, {'mode': 'http://evil'},
                      {'port': True}, {'checked': 'true'}, {'installed': 'true'}):
            value = detected(); value.update(patch)
            self.assertIsNone(hub.normalize_tachyon(value), patch)
        value = detected(); value.update(host='169.254.169.254', token='SECRET')
        clean = hub.normalize_tachyon(value)
        self.assertNotIn('host', clean); self.assertNotIn('token', clean)

    def test_unknown_probe_keeps_last_confirmation_without_extending_it_forever(self):
        with mock.patch.object(hub, 'now_ts', return_value=1000):
            self.observe_panel()
            self.assertTrue(self.beat(tachyon=detected())['tachyon']['online'])
        with mock.patch.object(hub, 'now_ts', return_value=1030):
            state = self.beat(tachyon={'checked':False})['tachyon']
            self.assertTrue(state['online'])
            self.assertTrue(state['checking'])
            self.assertEqual(state['observed_at'],1000)
        with mock.patch.object(hub, 'now_ts', return_value=1121):
            state = self.beat(tachyon={'checked':False})['tachyon']
            self.assertFalse(state['online'])
            self.assertTrue(state['checking'])
            self.assertEqual(state['observed_at'],1000)
        with mock.patch.object(hub, 'now_ts', return_value=1122):
            self.observe_panel()
            self.assertTrue(self.beat(tachyon=detected())['tachyon']['online'])

    def test_both_generators_share_fixed_loopback_target_and_existing_reverse(self):
        a = self.beat(tachyon=detected())
        row = hub.get_router(self.conn, 'a')
        server = hub.make_server_xray_config([row])
        inbound = next(i for i in server['inbounds'] if i['tag'] == 'tachyon-a')
        self.assertEqual(inbound['listen'], '127.0.0.1')
        self.assertEqual(inbound['settings']['rewriteAddress'], '127.0.0.1')
        self.assertEqual(inbound['settings']['rewritePort'], 1680)
        self.assertEqual(inbound['settings']['address'], inbound['settings']['rewriteAddress'])
        self.assertEqual(inbound['settings']['port'], inbound['settings']['rewritePort'])
        self.assertEqual(inbound['settings']['network'], 'tcp')
        client = hub.make_router_xray_config(row)
        rule = client['routing']['rules'][0]
        self.assertEqual(rule['outboundTag'], 'router-tachyon')
        self.assertEqual(rule['ip'], ['127.0.0.1'])
        self.assertEqual(client['outbounds'][0]['settings']['redirect'], '127.0.0.1:1680')
        self.assertEqual(len(server['inbounds'][0]['settings']['clients']), 2)
        self.assertEqual(hub.get_router_by_any_port(self.conn, a['tachyon_entry_port'])['id'], 'a')
        with self.assertRaisesRegex(ValueError, 'Tachyon'):
            hub.upsert_router(self.conn, {'id': 'a', 'entry_port': a['tachyon_entry_port']})

    def test_legacy_luci_uses_existing_admin_tunnel(self):
        value = detected(); value.update(mode='luci', port=0, version='1.3.13')
        self.beat(tachyon=value)
        self.assertFalse(any(i['tag'] == 'tachyon-a' for i in hub.make_server_xray_config([hub.get_router(self.conn, 'a')])['inbounds']))

    def test_existing_report_with_no_entry_port_still_requests_server_reload(self):
        self.conn.execute("update routers set status_json=? where id='a'", (json.dumps({'tachyon': detected()}),))
        self.conn.commit()
        router = self.beat(tachyon=detected())
        self.assertGreater(router['tachyon_entry_port'], 0)
        self.assertTrue(router['_xray_reload_required'])

    def test_rewrite_keeps_api_and_assets_inside_selected_router(self):
        body = b'<html><head></head><body><script>fetch("/api/login");fetch("/ubus");</script><img src="/assets/icon.png"></body></html>'
        rendered = hub.rewrite_html(body, '/tachyon/a', 'text/html').decode()
        for path in ('/api/login', '/ubus', '/assets/icon.png'):
            self.assertIn('/tachyon/a' + path, rendered)
        self.assertNotIn('/tachyon/a/api/login', hub.rewrite_html(body, '/access/a', 'text/html').decode())


@unittest.skipUnless(base.SH, 'POSIX shell required')
class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.harness = base.RouterShellTests()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.harness.config(vps_host='hub.example', vless_uuid='11111111-1111-4111-8111-111111111111')
        self.root = self.harness.directory
        self.harness.env.update(OWRT_REMOTE_TACHYON_HELPER=str(base.ROOT / 'files/usr/lib/owrt-remote/tachyon.sh').replace('\\', '/'),
                                OWRT_REMOTE_TACHYON_RUNTIME=self.root.as_posix() + '/tachyon')
        if os.environ.get('TACHYON_TEST_BUSYBOX'):
            def busybox_shell(command, **env):
                mocks = re.sub(r'(?ms)^owrt-remote\(\) \{.*?^\}\n', '', base.MOCKS)
                return subprocess.run([os.environ['TACHYON_TEST_BUSYBOX'], 'ash'],
                    input=self.harness.agent + '\n' + mocks + '\n' + command,
                    env={**self.harness.env, **env}, cwd=base.ROOT, capture_output=True,
                    encoding='utf-8', timeout=60)
            self.harness.run_shell = busybox_shell
        self.mocks = r'''
opkg() {
    [ ! -e "$TEST_ROOT/inventory-error" ] || return 1
    [ ! -e "$TEST_ROOT/absent" ] || return 0
    printf 'Package: tachyon\nVersion: %s\nStatus: install user installed\n' "$TEST_VERSION"
}
curl() {
    [ "$TEST_HTTP" != fail ] || return 7
    for last do :; done
    case "$last" in
        */api/agent/v1/health) [ "${TEST_API:-1}" = 1 ] || return 22; printf '{"core_running":false}' ;;
        */api/agent/v1/openapi.json) printf '{"info":{"version":"2.0.0-beta.14"}}' ;;
        *) printf '%s' "$TEST_HTTP" ;;
    esac
}
ubus() { printf '{"running":%s}' "$TEST_SERVICE"; }
jsonfilter() {
    "$TEST_PYTHON" -c 'import sys,json
a=sys.argv[1:]; data=json.load(open(a[1])) if a and a[0]=="-i" else json.load(sys.stdin)
path=a[-1]
if "instances" in path: value=data.get("running")
elif "router-tachyon" in path: value=next((o["settings"]["redirect"] for o in data.get("outbounds",[]) if o["tag"]=="router-tachyon"),"")
else:
 value=data
 for key in path.removeprefix("@.").split("."): value=value.get(key,"") if isinstance(value,dict) else ""
print(str(value).lower() if isinstance(value,bool) else value)' "$@"
}
'''

    def run_shell(self, command, **env):
        return self.harness.run_shell(self.mocks + command, TEST_VERSION='2.0.0~beta.8-1',
                                      TEST_HTTP='200', TEST_SERVICE='true', **env)

    def test_opkg_present_http_offline_inventory_failure_and_uninstall(self):
        result = self.run_shell('tachyon_json force')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['port'], 1680)
        self.assertEqual(json.loads(result.stdout)['api'], '/api/agent/v1')
        self.assertEqual(json.loads(result.stdout)['version'], '2.0.0-beta.14')
        self.assertEqual(json.loads(result.stdout)['package_version'], '2.0.0~beta.8-1')
        self.assertTrue(json.loads(result.stdout)['available'])
        result = self.harness.run_shell(self.mocks + 'tachyon_json force', TEST_VERSION='2.0.0', TEST_HTTP='fail', TEST_SERVICE='false')
        self.assertTrue(json.loads(result.stdout)['installed'])
        self.assertFalse(json.loads(result.stdout)['available'])
        self.root.joinpath('inventory-error').touch()
        self.assertFalse(json.loads(self.run_shell('tachyon_json force').stdout)['checked'])
        self.root.joinpath('inventory-error').unlink()
        self.root.joinpath('absent').touch()
        self.assertEqual(json.loads(self.run_shell('tachyon_json force').stdout), dict(checked=True, installed=False))
        self.assertFalse(list(self.root.glob('tachyon/probe.*')))

    def test_rc2_authenticated_api_and_stopped_core_do_not_hide_reachable_web_ui(self):
        result = self.harness.run_shell(self.mocks + 'tachyon_json force',
            TEST_VERSION='2.0.0~rc.2-1', TEST_HTTP='200', TEST_SERVICE='false', TEST_API='0')
        state = json.loads(result.stdout)
        self.assertEqual(state['mode'],'standalone')
        self.assertEqual(state['port'],1680)
        self.assertEqual(state['service'],'stopped')
        self.assertTrue(state['available'],'web reachability is independent of the core service')

    def test_actual_binary_version_wins_over_stale_opkg_and_protected_api(self):
        result = self.harness.run_shell(self.mocks + r'''
tachyon_binary_version() { printf '2.0.0-rc.5'; }
tachyon_json force
''', TEST_VERSION='2.0.0~rc.2-1', TEST_HTTP='200', TEST_SERVICE='true', TEST_API='0')
        status = json.loads(result.stdout)
        self.assertEqual(status['version'], '2.0.0-rc.5')
        self.assertEqual(status['package_version'], '2.0.0~rc.2-1')
        self.assertTrue(status['available'])
        self.assertEqual(status['mode'], 'standalone')

    def test_actual_binary_version_wins_over_stale_apk_and_old_openapi(self):
        result = self.run_shell(r'''
apk() {
    case "$1" in
        info) printf 'base-files\ntachyon\n' ;;
        list) printf 'tachyon 2.0.0~rc.2-r1\n' ;;
        *) return 1 ;;
    esac
}
tachyon_binary_version() { printf '2.0.0-rc.5'; }
tachyon_json force
''')
        status = json.loads(result.stdout)
        self.assertEqual(status['version'], '2.0.0-rc.5')
        self.assertEqual(status['package_version'], '2.0.0~rc.2-r1')

    def test_binary_version_reader_accepts_only_tachyon_semver(self):
        command = r'''
command() { if [ "$1:$2" = '-v:tachyon' ]; then printf /test/tachyon; else builtin command "$@"; fi; }
timeout() { printf '%s\n' "$TEST_BINARY_OUTPUT"; }
tachyon_binary_version
'''
        for output, expected in [('tachyon 2.0.0-rc.5', '2.0.0-rc.5'),
                                 ('tachyon v2.0.0-rc.5', '2.0.0-rc.5'),
                                 ('tachyon-core 0.6.8', ''), ('tachyon invalid', ''),
                                 ('panic: permission denied', '')]:
            with self.subTest(output=output):
                result = self.run_shell(command, TEST_BINARY_OUTPUT=output)
                self.assertEqual(result.stdout.strip(), expected, result.stderr)

    def test_first_transient_web_failure_is_unknown_and_second_confirms_unreachable(self):
        self.assertTrue(json.loads(self.run_shell('tachyon_json force').stdout)['available'])
        first = self.harness.run_shell(self.mocks + 'tachyon_json force',
            TEST_VERSION='2.0.0~rc.2-1', TEST_HTTP='fail', TEST_SERVICE='true')
        self.assertFalse(json.loads(first.stdout)['checked'])
        second = self.harness.run_shell(self.mocks + 'tachyon_json force',
            TEST_VERSION='2.0.0~rc.2-1', TEST_HTTP='fail', TEST_SERVICE='true')
        state = json.loads(second.stdout)
        self.assertTrue(state['checked'])
        self.assertFalse(state['available'])
        self.assertTrue(json.loads(self.run_shell('tachyon_json force').stdout)['available'])

    def test_missing_package_version_keeps_known_standalone_route_with_protected_api(self):
        self.assertTrue(json.loads(self.run_shell('tachyon_json force').stdout)['available'])
        result = self.harness.run_shell(self.mocks + 'tachyon_json force',
            TEST_VERSION='', TEST_HTTP='200', TEST_SERVICE='false', TEST_API='0')
        state = json.loads(result.stdout)
        self.assertEqual(state['mode'],'standalone')
        self.assertEqual(state['port'],1680)
        self.assertTrue(state['available'])

    def test_discovery_cache_is_invalidated_after_binary_replacement(self):
        result = self.run_shell(r'''
stat() { printf '%s' "$TEST_BINARY_STAMP"; }
ls() { printf '%s' "$TEST_BINARY_STAMP"; }
tachyon_binary_version() { printf '%s' "$TEST_RUNNING_VERSION"; }
TEST_BINARY_STAMP=old; TEST_RUNNING_VERSION=2.0.0-rc.4
tachyon_json
TEST_BINARY_STAMP=new; TEST_RUNNING_VERSION=2.0.0-rc.5
tachyon_json
''')
        states = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        self.assertEqual([state['version'] for state in states], ['2.0.0-rc.4', '2.0.0-rc.5'])

    def test_apk_discovery_and_legacy_luci(self):
        code = r'''
apk() {
    case "$1" in
        info) printf 'base-files\ntachyon\n' ;;
        list) printf 'tachyon 2.0.0-r1\n' ;;
        *) return 1 ;;
    esac
}
tachyon_json force
'''
        result = self.run_shell(code)
        self.assertEqual(json.loads(result.stdout)['package_version'], '2.0.0-r1')
        with (self.root / 'uci').open('a') as config:
            config.write('tachyon.settings.listen_port=1602\n')
        result = self.harness.run_shell(self.mocks + 'tachyon_json force', TEST_VERSION='1.3.13', TEST_HTTP='403', TEST_SERVICE='true', TEST_API='0')
        self.assertEqual(json.loads(result.stdout)['mode'], 'luci')
        self.assertEqual(json.loads(result.stdout)['port'], 0)

    def test_apk_305_description_is_not_a_version_and_manifest_selects_standalone(self):
        result = self.run_shell(r'''
apk() {
    case "$1:$2" in
        info:) printf 'base-files\ntachyon\n' ;;
        info:-v) printf 'tachyon: Pure-Rust routing orchestrator and web panel for OpenWrt (aarch64)\ntachyon: https://github.com/Dushnilin/tachyon\ntachyon: 7136 KiB\n' ;;
        list:--installed) printf 'tachyon 2.0.0~beta.15-r1\n' ;;
        *) return 1 ;;
    esac
}
tachyon_json force
''')
        status = json.loads(result.stdout)
        self.assertEqual(status['mode'], 'standalone')
        self.assertEqual(status['port'], 1680)
        self.assertEqual(status['package_version'], '2.0.0~beta.15-r1')
        self.assertTrue(status['available'])

    def test_actual_api_recovers_missing_or_stale_package_version(self):
        for version in ('', '1.3.13'):
            result = self.harness.run_shell(self.mocks + 'tachyon_json force',
                                            TEST_VERSION=version, TEST_HTTP='200', TEST_SERVICE='true')
            status = json.loads(result.stdout)
            self.assertEqual(status['mode'], 'standalone')
            self.assertEqual(status['port'], 1680)
            self.assertEqual(status['version'], '2.0.0-beta.14')

    def test_luci_login_response_is_not_proof_of_an_unknown_tachyon_ui(self):
        result = self.harness.run_shell(self.mocks + 'tachyon_json force',
                                        TEST_VERSION='', TEST_API='0', TEST_HTTP='403', TEST_SERVICE='true')
        self.assertFalse(json.loads(result.stdout)['available'])

    def test_custom_web_port_and_no_reconfigure_when_manually_stopped(self):
        with (self.root / 'uci').open('a') as config:
            config.write('tachyon.settings.listen_port=1800\n')
        result = self.run_shell('tachyon_json force')
        self.assertEqual(json.loads(result.stdout)['port'], 1800)
        self.harness.config(enabled='1')
        result = self.run_shell(r'''
xray_control_stopped() { return 0; }
xray_running() { return 0; }
ubus() { echo unexpected >>"$TEST_ROOT/changed"; }
tachyon_reconcile_xray
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / 'changed').exists())

    def test_shell_generator_matches_tachyon_route(self):
        result = self.run_shell('render_client_config --stdout')
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(config['outbounds'][0]['settings']['redirect'], '127.0.0.1:1680')
        self.assertEqual(config['routing']['rules'][0]['outboundTag'], 'router-tachyon')

    def test_heartbeat_binds_instance_without_sending_raw_tunnel_key(self):
        import hashlib
        result = self.run_shell('heartbeat_json')
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload['agent_identity'], hashlib.sha256(
            b'11111111-1111-4111-8111-111111111111').hexdigest())
        self.assertNotIn('11111111-1111-4111-8111-111111111111', result.stdout)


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
                if self.path == '/layout':
                    data = b'<html><head><style>.tachyon-bg-layer{position:fixed;inset:0}</style></head><body><div class="tachyon-bg-layer"></div><main>Tachyon</main></body></html>'
                    self.send_response(200); self.send_header('Content-Type', 'text/html')
                    self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
                    return
                data = json.dumps({'path': self.path, 'cookie': self.headers.get('Cookie', ''),
                                   'method': self.command, 'body': self.rfile.read(int(self.headers.get('Content-Length', 0))).decode()}).encode()
                self.send_response(200); self.send_header('Content-Type', 'application/json')
                self.send_header('Set-Cookie', 'tachyon_session=test-private; Path=/; HttpOnly')
                self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
            do_POST = do_GET
            do_PUT = do_GET
            do_DELETE = do_GET
            def log_message(self, *args): pass
        self.backend = ThreadingHTTPServer(('127.0.0.1', 0), Backend)
        self.server = hub.HubHTTPServer(('127.0.0.1', 0), hub.Handler)
        self.server.app = self.app; self.server.is_tls = False
        for server in (self.backend, self.server):
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            self.addCleanup(self.close, server, thread)
        with self.app.conn() as conn:
            hub.upsert_router(conn, {'id': 'main', 'entry_port': 18880})
            # Пишем состояние Tachyon напрямую в status_json: heartbeat теперь
            # требует agent_identity (heartbeat_requires_identity=1) и не
            # принимает анонимные тестовые вызовы.
            conn.execute("update routers set status_json=? where id='main'",
                         (json.dumps({'tachyon': detected()}),))
            conn.execute("update routers set tachyon_entry_port=? where id='main'", (self.backend.server_port,))
            hub.upsert_router(conn, {'id': 'absent'})

    @staticmethod
    def close(server, thread):
        server.shutdown(); server.server_close(); thread.join(timeout=3)

    def request(self, path='/tachyon/main/', method='GET', origin=None, cookie=True):
        headers = {}
        if cookie: headers['Cookie'] = 'owrt_remote_session=session-test; tachyon_session=private-router-session'
        if origin: headers['Origin'] = origin
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body='{}' if method != 'GET' else None, headers=headers)
            with connection.getresponse() as result: return result.status, result.read(), result.getheaders()
        finally: connection.close()

    def test_proxy_authentication_selected_router_cookie_scope_and_mutations(self):
        self.assertEqual(self.request(cookie=False)[0], 401)
        status, raw, headers = self.request('/tachyon/main/api/status?view=x')
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)
        self.assertEqual(result['path'], '/api/status?view=x')
        self.assertNotIn('session-test', result['cookie'])
        self.assertIn('private-router-session', result['cookie'])
        cookie = next(v for k, v in headers if k.lower() == 'set-cookie')
        self.assertIn('Path=/tachyon/main/', cookie)
        self.assertEqual(self.request('/tachyon/absent/')[0], 404)
        self.assertEqual(self.request('/tachyon/missing/')[0], 404)
        with mock.patch.object(hub.Handler, 'router_access_allowed', return_value=False):
            self.assertEqual(self.request()[0], 403)
        self.assertEqual(self.request(method='POST', origin='https://foreign.example')[0], 403)
        origin = 'http://127.0.0.1:' + str(self.server.server_port)
        for method in ('POST', 'PUT', 'DELETE'):
            status, raw, _ = self.request('/tachyon/main/api/settings', method, origin)
            self.assertEqual(status, 200, raw)
            self.assertEqual(json.loads(raw)['method'], method)
            self.assertEqual(json.loads(raw)['body'], '{}')

    def test_tachyon_html_keeps_own_layout_without_shared_hub_effects(self):
        status, raw, _ = self.request('/tachyon/main/layout')
        self.assertEqual(status, 200)
        self.assertNotIn(b'owrt-hub-design-head', raw)
        self.assertNotIn(b'body>*:not(.seasonalFx)', raw)
        self.assertIn(b'.tachyon-bg-layer{position:fixed;inset:0}', raw)
        self.assertIn(b'const prefix = "/tachyon/main"', raw, 'URL forwarding still applies')

    def test_tachyon_via_veil_standalone_returns_502_no_silent_xray(self):
        # Standalone-панель Tachyon живёт на отдельном порту роутера (1680),
        # который туннель Veil не несёт (Veil: LuCI 80 + SSH 22). После
        # ?via=veil Hub обязан НЕ переключаться незаметно на Xray — вместо
        # этого честный 502 с локальным адресом роутера.
        status, raw, _ = self.request('/tachyon/main/?via=veil')
        self.assertEqual(status, 502, raw)
        text = raw.decode('utf-8')
        self.assertIn('Tachyon standalone', text)
        self.assertIn(hub.VEIL_LOCAL_ADDRESS, text)

    def test_tachyon_via_veil_luci_mode_redirects_with_via_veil(self):
        # LuCI-режим Tachyon (luci-app-tachyon) доступен через Veil по обычному
        # LuCI-потоку (порт 80): /tachyon/{id}/?via=veil редиректит на
        # /access/{id}/cgi-bin/luci/admin/services/tachyon с сохранением via=veil.
        with self.app.conn() as conn:
            hub.upsert_router(conn, {'id': 'luci-main', 'entry_port': 18881})
            value = detected(); value.update(mode='luci', port=0)
            conn.execute("update routers set status_json=? where id='luci-main'",
                         (json.dumps({'tachyon': value}),))
        status, raw, headers = self.request('/tachyon/luci-main/?via=veil')
        self.assertEqual(status, 302, raw)
        location = next(v for k, v in headers if k.lower() == 'location')
        self.assertEqual(location, '/access/luci-main/cgi-bin/luci/admin/services/tachyon?via=veil')

    def test_tachyon_via_param_stripped_before_backend(self):
        # ?via=xray — явный Xray-first; параметр НЕ пересылается устройству.
        status, raw, _ = self.request('/tachyon/main/api/status?via=xray')
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)
        self.assertEqual(result['path'], '/api/status')
        self.assertNotIn('via', result['path'])


class ProbeTests(unittest.TestCase):
    """probe_tachyon_http не должен порождать failed_auth в honeypot Tachyon.

    Раньше probe POST-ил `{}` в /login — панель трактовала это как неудачный
    вход (failed_auth) с loopback-адреса ::ffff:127.0.0.1 и засчитывала его в
    лимит неудачных попыток. Теперь проверка /login выполняется GET без тела.
    """

    def setUp(self):
        self.requests = []

        class Panel(BaseHTTPRequestHandler):
            def do_GET(self):
                self.server.server_requests.append(('GET', self.path))
                if self.path in ('/', ''):
                    data = (b'<html><head><title>Tachyon v2.0.1</title>'
                            b'<style>x{}</style></head><body><script>1</script></body></html>')
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html')
                elif self.path == '/login':
                    data = b'{"error":"unauthorized"}'
                    self.send_response(401)
                    self.send_header('Content-Type', 'application/json; charset=utf-8')
                else:
                    data = b'{}'
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                self.server.server_requests.append(('POST', self.path))
                data = b'{"error":"invalid credentials"}'
                self.send_response(401)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        class PanelServer(ThreadingHTTPServer):
            def __init__(self, requests, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.server_requests = requests

        self.server = PanelServer(self.requests, ('127.0.0.1', 0), Panel)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def test_login_probe_is_get_and_never_posts_credentials(self):
        probe = hub.probe_tachyon_http('127.0.0.1', self.server.server_port, '/')
        self.assertTrue(probe['ok'], probe)
        self.assertTrue(probe['api_ok'], probe)
        self.assertEqual(probe['title_version'], 'Tachyon v2.0.1')
        login_methods = [method for method, path in self.requests if path == '/login']
        self.assertEqual(login_methods, ['GET'], self.requests)


if __name__ == '__main__':
    unittest.main()
