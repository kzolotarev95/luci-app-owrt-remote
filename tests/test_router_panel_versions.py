"""Panel version reporting and the fleet update list status computation."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
STATE = tempfile.TemporaryDirectory(prefix='owrt-panel-version-tests-')
spec = importlib.util.spec_from_file_location('panel_version_hub', ROOT / 'vps/owrt-remote-hub.py')
hub = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = hub
with mock.patch.dict(os.environ, {'OWRT_REMOTE_STATE_DIR': STATE.name}):
    spec.loader.exec_module(hub)


MANIFEST_OK = b'OWRT_ROUTER_UPDATE 1\nversion 202\nrelease 4\n' + b'0' * 64 + b' 0755 usr/sbin/owrt-remote\n'


class PanelVersionParsingTests(unittest.TestCase):
    def test_payload_validation(self):
        self.assertEqual(hub.panel_version_from_payload({'panel_version': 202, 'panel_release': 3}), (202, 3))
        self.assertEqual(hub.panel_version_from_payload({'panel_version': '202', 'panel_release': '3'}), (202, 3))
        self.assertEqual(hub.panel_version_from_payload({'panel_version': 202}), (202, 1))
        self.assertEqual(hub.panel_version_from_payload({'panel_version': 0}), (0, 0))
        self.assertEqual(hub.panel_version_from_payload({}), (0, 0))
        self.assertEqual(hub.panel_version_from_payload({'panel_version': 'abc'}), (0, 0))
        self.assertEqual(hub.panel_version_from_payload({'panel_version': 9999999}), (0, 0))
        self.assertEqual(hub.panel_version_from_payload({'panel_version': 202, 'panel_release': 0}), (0, 0))

    def test_manifest_parse(self):
        self.assertEqual(hub._panel_parse_manifest(MANIFEST_OK), (202, 4))
        self.assertEqual(hub._panel_parse_manifest(b'OWRT_ROUTER_UPDATE 2\nversion 202\nrelease 3\n'), (None, None))
        self.assertEqual(hub._panel_parse_manifest(b'OWRT_ROUTER_UPDATE 1\nrelease 3\nversion 202\n'), (None, None))
        self.assertEqual(hub._panel_parse_manifest(b'OWRT_ROUTER_UPDATE 1\nversion abc\nrelease 3\n'), (None, None))
        self.assertEqual(hub._panel_parse_manifest(b'OWRT_ROUTER_UPDATE 1\nversion 0\nrelease 3\n'), (None, None))
        self.assertEqual(hub._panel_parse_manifest(b'OWRT_ROUTER_UPDATE 1\nversion 202\nrelease 9999999\n'), (None, None))
        self.assertEqual(hub._panel_parse_manifest(b'only one line'), (None, None))


class PanelVerifyTests(unittest.TestCase):
    def test_verify_uses_openssl_pkeyutl(self):
        with mock.patch.object(hub.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run:
            self.assertTrue(hub._panel_verify_manifest(b'manifest', b'sig'))
        args = run.call_args[0][0]
        self.assertIn('pkeyutl', args)
        self.assertIn('-rawin', args)
        self.assertIn('-verify', args)
        with mock.patch.object(hub.subprocess, 'run', return_value=mock.Mock(returncode=1)):
            self.assertFalse(hub._panel_verify_manifest(b'manifest', b'sig'))

    def test_verify_tolerates_missing_openssl(self):
        with mock.patch.object(hub.subprocess, 'run', side_effect=FileNotFoundError):
            self.assertFalse(hub._panel_verify_manifest(b'manifest', b'sig'))


class PanelFetchTests(unittest.TestCase):
    def _commit_response(self):
        response = mock.Mock()
        response.read.return_value = json.dumps({'sha': 'a' * 40}).encode()
        return response

    def test_fetch_candidate_ok(self):
        endpoints = ('https://raw.githubusercontent.com/o/r', 'https://api.github.com/repos/o/r/commits/main')
        with mock.patch.object(hub.urllib.request, 'urlopen') as urlopen, \
                mock.patch.object(hub, '_panel_fetch_bytes', side_effect=[MANIFEST_OK, b'sig']), \
                mock.patch.object(hub, '_panel_verify_manifest', return_value=True):
            urlopen.return_value.__enter__.return_value = self._commit_response()
            result = hub._panel_fetch_candidate(endpoints)
        self.assertTrue(result['ok'])
        self.assertEqual((result['version'], result['release']), (202, 4))
        self.assertEqual(result['revision'], 'a' * 40)

    def test_fetch_candidate_channel_removed(self):
        manifest = b'OWRT_ROUTER_UPDATE 1\nversion 125\nrelease 9\n' + b'0' * 64 + b' 0755 usr/sbin/owrt-remote\n'
        endpoints = ('https://raw.githubusercontent.com/o/r', 'https://api.github.com/repos/o/r/commits/main')
        with mock.patch.object(hub.urllib.request, 'urlopen') as urlopen, \
                mock.patch.object(hub, '_panel_fetch_bytes', side_effect=[manifest, b'sig']), \
                mock.patch.object(hub, '_panel_verify_manifest', return_value=True):
            urlopen.return_value.__enter__.return_value = self._commit_response()
            result = hub._panel_fetch_candidate(endpoints)
        self.assertFalse(result['ok'])
        self.assertTrue(result.get('channel_removed'))
        self.assertIn('снята с канала', result['error'])

    def test_fetch_candidate_bad_signature(self):
        endpoints = ('https://raw.githubusercontent.com/o/r', 'https://api.github.com/repos/o/r/commits/main')
        with mock.patch.object(hub.urllib.request, 'urlopen') as urlopen, \
                mock.patch.object(hub, '_panel_fetch_bytes', side_effect=[MANIFEST_OK, b'sig']), \
                mock.patch.object(hub, '_panel_verify_manifest', return_value=False):
            urlopen.return_value.__enter__.return_value = self._commit_response()
            result = hub._panel_fetch_candidate(endpoints)
        self.assertFalse(result['ok'])
        self.assertIn('Подпись', result['error'])

    def test_fetch_candidate_github_failure(self):
        endpoints = ('https://raw.githubusercontent.com/o/r', 'https://api.github.com/repos/o/r/commits/main')
        with mock.patch.object(hub.urllib.request, 'urlopen', side_effect=OSError('offline')):
            result = hub._panel_fetch_candidate(endpoints)
        self.assertFalse(result['ok'])


class PanelCandidateCacheTests(unittest.TestCase):
    def test_cache_reuses_and_expires(self):
        endpoints = ('https://raw.githubusercontent.com/o/r', 'https://api.github.com/repos/o/r/commits/main')
        result = {'ok': True, 'version': 202, 'release': 4, 'revision': 'a' * 40}
        with mock.patch.object(hub, '_panel_fetch_candidate', return_value=result) as fetch:
            hub._PANEL_UPDATE_CACHE.update({'source': '', 'result': None, 'fetched_at': 0})
            self.assertEqual(hub.panel_update_candidate(), result)
            self.assertEqual(hub.panel_update_candidate(), result)
            self.assertEqual(fetch.call_count, 1)
        # Force expiry and confirm a refetch.
        hub._PANEL_UPDATE_CACHE['fetched_at'] = hub.now_ts() - hub.PANEL_UPDATE_TTL - 5
        with mock.patch.object(hub, '_panel_fetch_candidate', return_value=result) as fetch:
            hub.panel_update_candidate()
            self.assertEqual(fetch.call_count, 1)


class PanelViewTests(unittest.TestCase):
    AVAILABLE = {'ok': True, 'version': 202, 'release': 4}

    def view(self, installed_v, installed_r, online, available=None):
        return hub.router_panel_update_view(installed_v, installed_r, 0, online, available)

    def test_version_unknown(self):
        view = self.view(0, 0, True, self.AVAILABLE)
        self.assertEqual(view['status'], 'version_unknown')
        self.assertEqual(view['status_text'], 'Ожидаем данные о версии')
        self.assertEqual(view['installed_text'], 'Версия неизвестна')
        self.assertFalse(view['can_update'])
        view = self.view(0, 0, False, self.AVAILABLE)
        self.assertEqual(view['status_text'], 'Версия неизвестна')

    def test_up_to_date(self):
        view = self.view(202, 4, True, self.AVAILABLE)
        self.assertEqual(view['status'], 'up_to_date')
        self.assertEqual(view['status_text'], 'Установлена последняя версия')
        self.assertEqual(view['installed_text'], 'Установлена v202-r4')

    def test_update_available(self):
        view = self.view(202, 3, True, self.AVAILABLE)
        self.assertEqual(view['status'], 'update_available')
        self.assertEqual(view['available_text'], 'Доступна v202-r4')
        self.assertTrue(view['can_update'])

    def test_update_available_offline(self):
        view = self.view(202, 3, False, self.AVAILABLE)
        self.assertEqual(view['status'], 'update_available_offline')
        self.assertEqual(view['installed_text'], 'Последняя известная v202-r3')
        self.assertEqual(view['available_text'], 'Доступна v202-r4')
        self.assertFalse(view['can_update'])

    def test_newer_installed(self):
        view = self.view(203, 1, True, self.AVAILABLE)
        self.assertEqual(view['status'], 'newer_installed')
        self.assertEqual(view['status_text'], 'Установлена более новая версия')
        self.assertEqual(view['available_text'], '')

    def test_check_failed(self):
        view = self.view(202, 3, True, {'ok': False, 'error': 'GitHub недоступен'})
        self.assertEqual(view['status'], 'check_failed')
        self.assertEqual(view['status_text'], 'Не удалось проверить обновление')

    def test_source_incompatible(self):
        view = self.view(202, 3, True, {'ok': False, 'channel_removed': True, 'error': 'снята с канала'})
        self.assertEqual(view['status'], 'source_incompatible')
        self.assertIn('Несовместимый источник', view['status_text'])


class RouterUpdateStatusTests(unittest.TestCase):
    def _row(self, **overrides):
        row = {'id': 'main', 'name': 'Роутер', 'custom_name': '',
               'status_json': json.dumps({'name': 'Роутер', 'xray': 'running'}),
               'last_seen': hub.now_ts(), 'panel_version': 202, 'panel_release': 3,
               'panel_version_confirmed_at': hub.now_ts()}
        row.update(overrides)
        return row

    def test_status_carries_version_fields(self):
        available = {'ok': True, 'version': 202, 'release': 4}
        status = hub.router_update_status(self._row(), available)
        self.assertEqual(status['status'], 'update_available')
        self.assertEqual(status['installed_version'], 202)
        self.assertEqual(status['available_version'], 202)
        self.assertTrue(status['can_update'])
        self.assertIn('id', status)
        self.assertIn('online', status)


class HeartbeatVersionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=STATE.name)
        self.addCleanup(self.temp.cleanup)
        self.app = hub.App(Path(self.temp.name) / 'hub.db', 'owner-session', 'agent', '')
        hub.save_auth_state({'username': 'owner', 'password': hub.password_digest('hub-password')})

    def test_heartbeat_stores_and_preserves_panel_version(self):
        with self.app.conn() as conn:
            hub.heartbeat(conn, {'id': 'main', 'name': 'a', 'panel_version': 202, 'panel_release': 3})
            row = hub.get_router(conn, 'main')
            self.assertEqual(row['panel_version'], 202)
            self.assertEqual(row['panel_release'], 3)
            self.assertGreater(row['panel_version_confirmed_at'], 0)
            confirmed = row['panel_version_confirmed_at']
            # A legacy heartbeat without a version keeps the last known value.
            hub.heartbeat(conn, {'id': 'main', 'name': 'a'})
            row = hub.get_router(conn, 'main')
            self.assertEqual(row['panel_version'], 202)
            self.assertEqual(row['panel_version_confirmed_at'], confirmed)


class RouterUpdatesHtmlTests(unittest.TestCase):
    def test_page_renders_version_controls(self):
        page = hub.router_updates_html('csrf-token')
        self.assertIn('Выбрать с обновлениями', page)
        self.assertIn('selectWithUpdates', page)
        self.assertIn('router-status', page)
        self.assertIn('installed_text', page)
        self.assertIn('available_text', page)
        self.assertIn('status_text', page)
        self.assertIn('can_update', page)


if __name__ == '__main__':
    unittest.main()
