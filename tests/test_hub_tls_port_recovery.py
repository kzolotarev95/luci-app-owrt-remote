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

source = Path(__file__).resolve().parents[1] / 'scripts/recover-hub-tls-port.py'
spec = importlib.util.spec_from_file_location('tls_recovery', source)
repair = importlib.util.module_from_spec(spec)
if sys.platform == 'win32':
    with mock.patch.dict(sys.modules, {'fcntl': types.SimpleNamespace()}):
        spec.loader.exec_module(repair)
else:
    spec.loader.exec_module(repair)


class PortRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.root = self.directory / 'state'
        self.root.mkdir()
        self.backups = self.directory / 'backups'
        self.backups.mkdir()
        self.config = self.directory / 'xray.json'
        self.env = self.directory / 'hub.env'
        patch = mock.patch.multiple(repair, ROOT=self.root, CONFIG=self.config, ENV=self.env, BACKUPS=self.backups)
        patch.start()
        self.addCleanup(patch.stop)
        with closing(sqlite3.connect(self.root / 'hub.db')) as conn:
            conn.execute('create table routers(id text primary key,vless_port integer,transport_security text,vless_uuid text,ssh_vless_uuid text,deleted_at integer,status_json text)')
            conn.executemany('insert into routers values(?,8444,\'tls\',?,?,0,?)',
                             [('main', 'main-http', 'main-ssh', '{"sequence":7}'),
                              ('node-3', 'node-http', 'node-ssh', '{"sequence":9}')])
            conn.commit()
        clients = [{'id': key, 'reverse': {'tag': 'reverse-' + key}} for key in
                   ('main-http', 'main-ssh', 'node-http', 'node-ssh')]
        config = {'inbounds': [{'tag': 'owrt-remote-vless', 'port': 8444, 'listen': '0.0.0.0',
                  'protocol': 'vless', 'settings': {'clients': clients, 'decryption': 'none'},
                  'streamSettings': {'security': 'tls', 'tlsSettings': {'minVersion': '1.2'}}},
                 {'tag': 'operator-only', 'port': 9000, 'protocol': 'http', 'listen': '127.0.0.1'}],
                  'routing': {'rules': [{'inboundTag': ['entry-main'], 'outboundTag': 'reverse-main'}]}}
        self.config.write_text(json.dumps(config))
        self.env.write_text('OWRT_REMOTE_VLESS_PORT=8444\nOWRT_REMOTE_ALLOW_INSECURE_TRANSPORT=0\nCUSTOM=unchanged\n')
        migration = self.root / 'security-migration'
        migration.mkdir()
        (migration / 'state.json').write_text(json.dumps({'phase': 'complete'}))
        for path in repair.metadata_paths():
            path.parent.mkdir(exist_ok=True, parents=True)
            if path.name == 'xray.json':
                path.write_bytes(self.config.read_bytes())
            elif path.name == 'hub.env':
                path.write_bytes(self.env.read_bytes())
            else:
                path.write_text(json.dumps({'files': {'hub.env': {'sha256': 'old'}}, 'campaign': 'fixture'}))
        self.original = {p: p.read_bytes() for p in [self.config, self.env, *repair.metadata_paths()]}
        self.calls = []
        self.fail_once = False

        def run(args):
            self.calls.append(args)
            if args[:2] == ['systemctl', 'show']:
                return b'123\n'
            if args[:3] == ['systemctl', 'restart', 'owrt-remote-xray'] and self.fail_once:
                self.fail_once = False
                raise OSError('Simulated service failure')
            return b''

        runner = mock.patch.object(repair, 'run', side_effect=run)
        runner.start()
        self.addCleanup(runner.stop)
        listener = mock.patch.object(repair, 'validate_listener')
        listener.start()
        self.addCleanup(listener.stop)
        self.args = types.SimpleNamespace(router_id='node-3', port=8445)

    def rows(self):
        with closing(sqlite3.connect(self.root / 'hub.db')) as conn:
            return list(conn.execute('select * from routers order by id'))

    def test_only_selected_port_and_default_change_and_rollback_restores_exact_bytes(self):
        before_rows = self.rows()
        repair.apply(self.args)
        rows = self.rows()
        self.assertEqual(rows[0], before_rows[0])
        self.assertEqual(rows[1][1], 8445)
        self.assertEqual(rows[1][2:], before_rows[1][2:])
        config = json.loads(self.config.read_bytes())
        self.assertEqual(config['inbounds'][-1], json.loads(self.original[self.config])['inbounds'][-1])
        self.assertEqual({i['port'] for i in config['inbounds'] if i['protocol'] == 'vless'}, {8444, 8445})
        self.assertIn('CUSTOM=unchanged', self.env.read_text())
        self.assertIn('OWRT_REMOTE_VLESS_PORT=8445', self.env.read_text())
        backup = next(self.backups.iterdir())
        repair.rollback(types.SimpleNamespace(backup=str(backup)))
        self.assertEqual(self.rows(), before_rows)
        for path, value in self.original.items():
            self.assertEqual(path.read_bytes(), value)

    def test_failed_service_start_restores_metadata_database_and_profiles(self):
        before_rows = self.rows()
        self.fail_once = True
        with self.assertRaises(OSError):
            repair.apply(self.args)
        self.assertEqual(self.rows(), before_rows)
        for path, value in self.original.items():
            self.assertEqual(path.read_bytes(), value)
        self.assertEqual(self.calls[-1], ['systemctl', 'start', 'owrt-remote'])

    def test_rollback_refuses_outside_changes(self):
        repair.apply(self.args)
        self.config.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'changed'):
            repair.rollback(types.SimpleNamespace(backup=str(next(self.backups.iterdir()))))
        self.assertEqual(self.config.read_text(), '{}')


if __name__ == '__main__':
    unittest.main()
