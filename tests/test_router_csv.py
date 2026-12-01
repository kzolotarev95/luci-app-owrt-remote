"""Portable card CSV, owner-only downloads and usable imported tunnel endpoints."""
import csv
import http.client
import importlib.util
import io
import json
from pathlib import Path
import socket
from unittest import mock

from tests.hub_http_fixture import HubHttpFixture, hub, ROOT

spec = importlib.util.spec_from_file_location('csv_tools_test', ROOT/'vps/hub_import.py')
csv_tools = importlib.util.module_from_spec(spec)
spec.loader.exec_module(csv_tools)


class RouterCsvTests(HubHttpFixture):
    def call(self, path, source=None, cookie=True, confirmed=True):
        headers = {'Cookie': 'owrt_remote_session=session-test'} if cookie else {}
        body = None
        if source is not None:
            body = json.dumps({'csv': source}).encode()
            headers['Content-Type'] = 'application/json'
            if confirmed:
                headers['X-Router-Import'] = '1'
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=8)
        try:
            conn.request('POST' if body is not None else 'GET', path, body, headers)
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def test_export_uses_current_display_names_and_only_public_columns(self):
        with self.app.conn() as conn:
            conn.execute("update routers set custom_name=?, notes=? where id='main'", ('Офис, "Север"', 'private-note'))
            hub.upsert_router(conn, {'id': 'removed', 'name': 'Removed'})
            conn.execute("update routers set deleted_at=1 where id='removed'")
            ids = {row['vless_uuid'] for row in hub.list_router_rows(conn)}
        status, headers, raw = self.call('/api/routers/export')
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'], 'text/csv; charset=utf-8')
        self.assertIn('attachment;', headers['Content-Disposition'])
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertTrue(raw.startswith(b'\xef\xbb\xbf'))
        reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig')))
        rows = list(reader)
        self.assertEqual(tuple(reader.fieldnames), csv_tools.FIELDS)
        self.assertEqual([r['id'] for r in rows], ['main', 'other'])
        self.assertEqual(rows[0]['name'], 'Офис, "Север"')
        self.assertNotIn(b'private-note', raw)
        for identity in ids:
            self.assertNotIn(identity.encode(), raw)
        self.assertEqual(csv_tools.parse_routers(raw.decode())[0]['name'], rows[0]['name'])

    def test_export_requires_owner_and_import_requires_confirmation_header(self):
        self.assertEqual(self.call('/api/routers/export', cookie=False)[0], 401)
        with mock.patch.object(hub.Handler, 'owner_ok', return_value=False):
            self.assertEqual(self.call('/api/routers/export')[0], 403)
        self.assertEqual(self.call('/api/routers/import', 'id,name\nfresh,Fresh\n', confirmed=False)[0], 403)

    def test_import_assigns_free_pairs_and_distinct_tls_identities(self):
        with self.app.conn() as conn:
            conn.execute("update routers set entry_port=18080,ssh_entry_port=19080 where id='main'")
            conn.execute("update routers set entry_port=18090,ssh_entry_port=19090,tachyon_entry_port=18100 where id='other'")
        foreign = socket.socket()
        self.addCleanup(foreign.close)
        for port in range(18110, 18200, 10):
            try:
                foreign.bind(('127.0.0.1', port))
                break
            except OSError:
                continue
        else:
            self.fail('No local test listener available')
        source = 'id,name,role,vps_host\nnew-one,Офис,node,hub.example\nnew-two,Дом,node,hub.example\n'
        status, _, raw = self.call('/api/routers/import', source)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['created'], ['new-one', 'new-two'])
        with self.app.conn() as conn:
            rows = [dict(hub.get_router(conn, ident)) for ident in ('new-one', 'new-two')]
        ports = {row[key] for row in rows for key in ('entry_port', 'ssh_entry_port')}
        self.assertEqual(len(ports), 4)
        self.assertTrue(ports.isdisjoint({18080,19080,18090,19090,18100,port}))
        self.assertTrue(all(r['ssh_entry_port'] == r['entry_port']+1000 and r['transport_security']=='tls' for r in rows))
        self.assertEqual(len({r[key] for r in rows for key in ('vless_uuid','ssh_vless_uuid')}), 4)
        with mock.patch.object(hub, 'server_transport_settings', return_value={'security':'tls'}):
            config = hub.make_server_xray_config(rows)
        self.assertTrue(ports.issubset({i['port'] for i in config['inbounds']}))

    def test_duplicate_or_exhausted_ports_roll_back_entire_import(self):
        status, _, _ = self.call('/api/routers/import', 'id,name\nnew-one,Fresh\nmain,Duplicate\n')
        self.assertEqual(status, 400)
        with self.app.conn() as conn:
            self.assertIsNone(hub.get_router(conn, 'new-one'))
            self.assertEqual(hub.get_router(conn, 'main')['name'], 'Test router')
        with mock.patch.object(hub, 'signed_component', return_value=csv_tools), mock.patch.object(csv_tools, 'port_available', return_value=False):
            self.assertEqual(self.call('/api/routers/import', 'id\nnew-one\nnew-two\n')[0], 400)
        with self.app.conn() as conn:
            self.assertIsNone(hub.get_router(conn, 'new-one'))
            self.assertIsNone(hub.get_router(conn, 'new-two'))

    def test_deleted_id_can_be_imported_again(self):
        with self.app.conn() as conn:
            old = hub.upsert_router(conn, {'id':'reuse','vps_host':'hub.example'})['vless_uuid']
            hub.delete_router(conn, 'reuse')
        self.assertEqual(self.call('/api/routers/import', 'id,name\nreuse,Reused\n')[0], 200)
        with self.app.conn() as conn:
            row = hub.get_router(conn, 'reuse')
            self.assertEqual(row['deleted_at'], 0)
            self.assertGreater(row['entry_port'], 0)
            self.assertNotEqual(row['vless_uuid'], old)

    def test_export_formula_cells_are_text_and_empty_export_is_a_template(self):
        raw = csv_tools.export_routers([{'id':'one','name':'=HYPERLINK("example")','vps_host':'hub.example'}])
        values = list(csv.reader(io.StringIO(raw.decode('utf-8-sig'))))
        self.assertTrue(values[1][1].startswith("'="))
        self.assertEqual(list(csv.reader(io.StringIO(csv_tools.export_routers([]).decode('utf-8-sig')))), [list(csv_tools.FIELDS)])

    def test_csv_trigger_is_first_in_add_form_and_panel_starts_hidden(self):
        raw, _ = self.request('/')
        self.assertIn(b'id="routerFormWrap" hidden', raw)
        self.assertIn(b'class="routerCsvPanel"', raw)
        self.assertIn(b'id="routerCsvExport"', raw)
        form = raw.split(b'id="routerForm">', 1)[1].split(b'</form>', 1)[0]
        self.assertLess(form.index(b'id="routerCsvToggle"'), form.index(b'name="id"'))
        self.assertIn(b'aria-label="'+ 'Импорт роутеров CSV'.encode() + b'" hidden', raw)
        self.assertNotIn('<summary>Импорт роутеров CSV'.encode(), raw)
