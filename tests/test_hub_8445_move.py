from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock

from tests.test_hub_tls_port_recovery import PortRecoveryTests

spec = importlib.util.spec_from_file_location('bulk_port_move', Path(__file__).resolve().parents[1]/'scripts/move-hub-tls-port.py')
move = importlib.util.module_from_spec(spec)
with mock.patch.dict(sys.modules, {'fcntl': types.SimpleNamespace()}) if sys.platform == 'win32' else mock.patch.dict(sys.modules, {}):
    spec.loader.exec_module(move)


class BulkMoveTests(unittest.TestCase):
    def setUp(self):
        # Reuse the on-disk SQLite/TLS-profile fixture, not the repair logic.
        PortRecoveryTests.setUp(self)
        patch = mock.patch.multiple(move, STATE=self.root, CONFIG=self.config, ENV=self.env, BACKUPS=self.backups,
            TRANSITION=self.directory/'transition.json', POLICY=self.directory/'policy.py', HOOK=self.directory/'hook.conf')
        patch.start(); self.addCleanup(patch.stop)
        self.env.write_text(self.env.read_text()+'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME=hub.example\n')
        self.original[self.env] = self.env.read_bytes()
        self.runner = mock.patch.object(move, 'run', side_effect=self.fake_run)
        self.runner.start(); self.addCleanup(self.runner.stop)
        probe = mock.patch.object(move, 'tls'); probe.start(); self.addCleanup(probe.stop)
        effective = mock.patch.object(move, 'verify_hub_default')
        self.verify_default = effective.start(); self.addCleanup(effective.stop)
        self.args = types.SimpleNamespace(port=8445)

    rows = PortRecoveryTests.rows

    def fake_run(self, args):
        self.calls.append(args)
        if args[:3] == ['systemctl', 'restart', 'owrt-remote-xray'] and self.fail_once:
            self.fail_once = False
            # Telemetry accepted during maintenance must not be rolled back.
            with closing(sqlite3.connect(self.root/'hub.db')) as conn:
                conn.execute('update routers set status_json=? where id=?', ('{"sequence":10}', 'main')); conn.commit()
            raise OSError('simulated failed restart')
        return b''

    @mock.patch('subprocess.run')
    def test_all_profiles_move_keep_old_endpoints_keys_and_operator_routes(self, probe):
        probe.side_effect = lambda args, **kw: types.SimpleNamespace(returncode=0, stdout=b'123\n' if args[0] == 'systemctl' else b'')
        before = self.rows()
        move.install(self.args)
        rows = self.rows()
        self.assertEqual([r[1] for r in rows], [8445, 8445])
        self.assertEqual([r[2:] for r in rows], [r[2:] for r in before])
        config = json.loads(self.config.read_bytes())
        groups = {i['port']:i for i in config['inbounds']}
        for port in (8444, 8445):
            self.assertEqual({u['id'] for u in groups[port]['settings']['clients']},
                             {'main-http', 'main-ssh', 'node-http', 'node-ssh'})
        self.assertEqual(groups[9000], json.loads(self.original[self.config])['inbounds'][-1])
        self.assertTrue(move.HOOK.exists())
        backup = next(self.backups.iterdir())
        move.rollback(types.SimpleNamespace(backup=str(backup)))
        self.assertEqual(self.rows(), before)
        for path, value in self.original.items(): self.assertEqual(path.read_bytes(), value)
        self.assertFalse(move.TRANSITION.exists()); self.assertFalse(move.HOOK.exists())

    @mock.patch('subprocess.run')
    def test_failed_restart_restores_ports_and_files_but_preserves_new_telemetry(self, probe):
        probe.side_effect = lambda args, **kw: types.SimpleNamespace(returncode=0, stdout=b'123\n' if args[0] == 'systemctl' else b'')
        self.fail_once = True
        with self.assertRaises(OSError): move.install(self.args)
        self.assertEqual([r[1] for r in self.rows()], [8444, 8444])
        self.assertEqual(json.loads(self.rows()[0][-1]), {'sequence': 10})
        for path, value in self.original.items(): self.assertEqual(path.read_bytes(), value)
        self.assertFalse(move.TRANSITION.exists()); self.assertFalse(move.HOOK.exists())

    def test_active_migration_is_not_overwritten(self):
        (self.root/'security-migration/state.json').write_text('{"phase":"committing"}')
        with self.assertRaisesRegex(ValueError, 'existing TLS migration'): move.install(self.args)
        self.assertEqual(self.config.read_bytes(), self.original[self.config])
        self.assertFalse(self.backups.exists() and list(self.backups.iterdir()))

    @mock.patch('shutil.which', return_value='/usr/sbin/ufw')
    def test_active_firewall_without_target_allow_stops_before_changes(self, _which):
        with mock.patch.object(move, 'run', return_value=b'Status: active\n443/tcp ALLOW Anywhere\n'):
            with self.assertRaisesRegex(ValueError, 'UFW is active'): move.install(self.args)
        self.assertEqual(self.config.read_bytes(), self.original[self.config])
        self.assertFalse(list(self.backups.iterdir()))

    @mock.patch('subprocess.run')
    def test_empty_hub_sets_new_card_default_without_restarting_xray_and_rolls_back(self, probe):
        probe.side_effect = lambda args, **kw: types.SimpleNamespace(returncode=0, stdout=b'123\n' if args[0] == 'systemctl' else b'')
        with closing(sqlite3.connect(self.root/'hub.db')) as conn:
            conn.execute('update routers set deleted_at=123'); conn.commit()
        before = self.rows()
        # An empty Hub can be configured before it has a certificate, listener,
        # or a hub.env file. Deleted cards must stay deleted.
        self.env.unlink(); self.config.unlink()
        self.original.pop(self.env); self.original.pop(self.config)
        move.install(self.args)
        self.assertIn('OWRT_REMOTE_VLESS_PORT=8445', self.env.read_text())
        self.verify_default.assert_called_once_with(8445)
        self.assertEqual(self.rows(), before)
        self.assertFalse(self.config.exists())
        self.assertFalse(move.HOOK.exists())
        self.assertFalse(any('owrt-remote-xray' in cmd for cmd in self.calls))
        backup = next(self.backups.iterdir())
        move.rollback(types.SimpleNamespace(backup=str(backup)))
        self.assertFalse(self.env.exists()); self.assertFalse(self.config.exists())
        self.assertEqual(self.rows(), before)
        for path, value in self.original.items(): self.assertEqual(path.read_bytes(), value)
        self.assertFalse(any('owrt-remote-xray' in cmd for cmd in self.calls))

    @mock.patch('subprocess.run')
    def test_empty_hub_restart_failure_restores_default_and_preserves_existing_xray(self, probe):
        probe.side_effect = lambda args, **kw: types.SimpleNamespace(returncode=0, stdout=b'123\n' if args[0] == 'systemctl' else b'')
        with closing(sqlite3.connect(self.root/'hub.db')) as conn:
            conn.execute('delete from routers'); conn.commit()
        self.calls.clear()
        original_runner = self.fake_run
        failed = False
        def fail_start(args):
            nonlocal failed
            if args == ['systemctl', 'start', 'owrt-remote'] and not failed:
                failed = True
                raise OSError('Hub did not start')
            return original_runner(args)
        with mock.patch.object(move, 'run', side_effect=fail_start):
            with self.assertRaises(OSError): move.install(self.args)
        for path, value in self.original.items(): self.assertEqual(path.read_bytes(), value)
        self.assertEqual(self.rows(), [])
        self.assertFalse(any('owrt-remote-xray' in cmd for cmd in self.calls))

    @mock.patch('subprocess.run')
    def test_empty_hub_rollback_does_not_delete_a_new_card(self, probe):
        probe.side_effect = lambda args, **kw: types.SimpleNamespace(returncode=0, stdout=b'123\n' if args[0] == 'systemctl' else b'')
        with closing(sqlite3.connect(self.root/'hub.db')) as conn:
            conn.execute('delete from routers'); conn.commit()
        move.install(self.args)
        with closing(sqlite3.connect(self.root/'hub.db')) as conn:
            conn.execute("insert into routers values('new',8445,'tls','new-http','new-ssh',0,'{}')"); conn.commit()
        with self.assertRaisesRegex(ValueError, 'Router instances changed'):
            move.rollback(types.SimpleNamespace(backup=str(next(self.backups.iterdir()))))
        self.assertEqual(self.rows()[0][0:2], ('new', 8445))

    @mock.patch('subprocess.run')
    def test_empty_hub_does_not_report_success_if_service_ignores_new_default(self, probe):
        probe.side_effect = lambda args, **kw: types.SimpleNamespace(returncode=0, stdout=b'123\n' if args[0] == 'systemctl' else b'')
        with closing(sqlite3.connect(self.root/'hub.db')) as conn:
            conn.execute('delete from routers'); conn.commit()
        self.verify_default.side_effect = ValueError('Hub did not confirm the new default port')
        with self.assertRaisesRegex(ValueError, 'did not confirm'): move.install(self.args)
        self.assertEqual(self.env.read_bytes(), self.original[self.env])
        self.assertEqual(self.config.read_bytes(), self.original[self.config])


class DefaultPortProcessTests(unittest.TestCase):
    def test_new_process_must_contain_target_default(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory); (proc/'123').mkdir()
            (proc/'123/environ').write_bytes(b'OTHER=keep\0OWRT_REMOTE_VLESS_PORT=8445\0')
            with mock.patch.object(move, 'run', return_value=b'123\n'):
                move.verify_hub_default(8445, proc)

    def test_stale_process_default_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory); (proc/'123').mkdir()
            (proc/'123/environ').write_bytes(b'OWRT_REMOTE_VLESS_PORT=8444\0')
            with mock.patch.object(move, 'run', return_value=b'123\n'), mock.patch.object(move.time, 'monotonic', side_effect=[0, 13]):
                with self.assertRaisesRegex(ValueError, 'did not confirm'):
                    move.verify_hub_default(8445, proc)


if __name__ == '__main__': unittest.main()
