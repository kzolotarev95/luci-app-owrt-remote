import tempfile
from pathlib import Path
import unittest
import subprocess
from types import SimpleNamespace
from unittest import mock
import importlib.util
spec=importlib.util.spec_from_file_location('port_ownership_driver',Path(__file__).resolve().parents[1]/'vps/hub_fleet_driver.py')
driver_module=importlib.util.module_from_spec(spec);spec.loader.exec_module(driver_module)
from tests import hub_http_fixture as base


class PortOwnershipTests(unittest.TestCase):
    def test_reuseport_detects_both_processes_on_same_port_across_ipv4_ipv6(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc = Path(temporary)
            (proc / 'net').mkdir()
            header = 'sl local_address rem_address st tx rx tr tm retr uid timeout inode\n'
            # /proc uses inode in column ten, not the last whitespace field.
            row = ' 0: 00000000:20FB 00000000:0000 0A 0:0 00:0 0 0 0 {} 1\n'
            (proc / 'net/tcp').write_text(header + row.format(101))
            (proc / 'net/tcp6').write_text(header + row.format(102))
            links = {}
            for pid, inode in ((400, 101), (500, 102)):
                fd = proc / str(pid) / 'fd/6'
                fd.parent.mkdir(parents=True)
                fd.touch()
                links[str(fd)] = 'socket:[' + str(inode) + ']'
            with mock.patch.object(driver_module.os, 'readlink', side_effect=lambda path: links[str(path)]):
                self.assertEqual(driver_module.listener_owners(8443, proc), {400, 500})
                self.assertEqual(driver_module.listener_owners(8444, proc), set())

    def test_unattributed_listener_is_not_treated_as_free(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc = Path(temporary)
            (proc / 'net').mkdir()
            (proc / 'net/tcp').write_text('header\n0: 00000000:20FB 0:0 0A 0 0 0 0 0 101\n')
            with self.assertRaisesRegex(ValueError, 'владельца порта'):
                driver_module.listener_owners(8443, proc)

    def test_unrelated_inaccessible_pid1_descriptor_does_not_block_verified_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc=Path(temporary);(proc/'net').mkdir()
            (proc/'net/tcp').write_text('header\n0: 00000000:20FD 0:0 0A 0 0 0 0 0 101\n')
            for pid in (1,400):
                (proc/str(pid)/'fd').mkdir(parents=True)
                (proc/str(pid)/'fd/0').touch()
            def readlink(path):
                if path.parent.parent.name=='1':raise PermissionError(13,'Permission denied',str(path))
                return 'socket:[101]'
            with mock.patch.object(driver_module.os,'readlink',side_effect=readlink):
                self.assertEqual(driver_module.listener_owners(8445,proc),{400})

    def test_inaccessible_listener_is_still_not_treated_as_free(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc=Path(temporary);(proc/'net').mkdir()
            (proc/'net/tcp').write_text('header\n0: 00000000:20FD 0:0 0A 0 0 0 0 0 101\n')
            (proc/'500/fd').mkdir(parents=True);(proc/'500/fd/0').touch()
            with mock.patch.object(driver_module.os,'readlink',side_effect=PermissionError(13,'Permission denied')):
                with self.assertRaisesRegex(ValueError,'владельца порта'):
                    driver_module.listener_owners(8445,proc)

    def test_inaccessible_process_directory_does_not_block_another_verified_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc=Path(temporary);(proc/'net').mkdir()
            (proc/'net/tcp').write_text('header\n0: 00000000:20FD 0:0 0A 0 0 0 0 0 101\n')
            for pid in (1,400):
                (proc/str(pid)/'fd').mkdir(parents=True);(proc/str(pid)/'fd/0').touch()
            original=Path.iterdir
            def iterdir(path):
                if path==proc/'1/fd':raise PermissionError(13,'Permission denied',str(path))
                return original(path)
            with mock.patch.object(Path,'iterdir',iterdir),mock.patch.object(driver_module.os,'readlink',return_value='socket:[101]'):
                self.assertEqual(driver_module.listener_owners(8445,proc),{400})

    def test_root_probe_is_used_if_target_socket_is_hidden_from_web_service(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc=Path(temporary);(proc/'net').mkdir()
            (proc/'net/tcp').write_text('header\n0: 00000000:20FD 0:0 0A 0 0 0 0 0 101\n')
            probe=mock.Mock(return_value={400,500})
            self.assertEqual(driver_module.listener_owners(8445,proc,privileged_probe=probe),{400,500})
            probe.assert_called_once_with(8445)
            probe.return_value=set()
            with self.assertRaisesRegex(ValueError,'владельца порта'):
                driver_module.listener_owners(8445,proc,privileged_probe=probe)

    def test_privileged_probe_runs_only_fixed_bounded_read_and_keeps_all_owners(self):
        output=b'LISTEN 0 4096 *:8445 *:* users:(("xray",pid=400,fd=7),("foreign",pid=500,fd=8))\n'
        with mock.patch.object(driver_module.subprocess,'run',return_value=subprocess.CompletedProcess([],0,output,b'')) as run:
            self.assertEqual(driver_module.privileged_listener_owners(8445),{400,500})
            args=run.call_args.args[0]
            self.assertEqual(args[-4:],['/usr/bin/ss','-H','-ltnp','sport = :8445'])
            self.assertIn('--property=RuntimeMaxSec=8',args)
            self.assertEqual(run.call_args.kwargs['timeout'],15)

    def test_privileged_probe_refuses_an_unattributed_or_failed_response(self):
        for code,output in [(0,b'LISTEN 0 4096 *:8445 *:*\n'),(1,b'')]:
            with self.subTest(code=code),mock.patch.object(driver_module.subprocess,'run',return_value=subprocess.CompletedProcess([],code,output,b'')):
                with self.assertRaises(ValueError):driver_module.privileged_listener_owners(8445)


class PerRouterPortTests(unittest.TestCase):
    def test_render_uses_saved_ports_without_opening_an_unused_default(self):
        hub = base.hub
        with mock.patch.object(hub, 'server_transport_settings', return_value={'security': 'tls'}):
            rows = [{'id': name, 'entry_port': 18080 + i, 'ssh_entry_port': 19080 + i,
                     'vless_port': port, 'vless_uuid': name + '-http', 'ssh_vless_uuid': name + '-ssh',
                     'vless_flow': '', 'admin_host': '127.0.0.1', 'admin_port': 80,
                     'ssh_host': '127.0.0.1', 'ssh_port': 22}
                    for i, (name, port) in enumerate((('a', 8444), ('b', 9443)))]
            config = hub.make_server_xray_config(rows, listen_port=8443)
            listeners = {v['port']: v for v in config['inbounds'] if v.get('protocol') == 'vless'}
            self.assertEqual(set(listeners), {8444, 9443})
            self.assertEqual([c['id'] for c in listeners[8444]['settings']['clients']], ['a-http', 'a-ssh'])
            self.assertEqual([c['id'] for c in listeners[9443]['settings']['clients']], ['b-http', 'b-ssh'])

    def test_linux_panel_guard_rejects_reuseport_foreign_process_before_restart(self):
        hub=base.hub
        process=subprocess.CompletedProcess([],0,b'400\n',b'')
        owners=mock.Mock(return_value={400,500})
        with mock.patch.object(hub.os,'name','posix'),mock.patch.object(hub.subprocess,'run',return_value=process) as run:
            with mock.patch.object(hub,'signed_component',return_value=SimpleNamespace(listener_owners=owners)):
                with self.assertRaisesRegex(ValueError,'занят другой службой'):
                    hub.check_vps_xray_ports({'inbounds':[{'port':8443}]})
                self.assertEqual(run.call_count,1)
                self.assertEqual(run.call_args.args[0][1],'show')
                owners.return_value={400}
                hub.check_vps_xray_ports({'inbounds':[{'port':8444}]})


if __name__ == '__main__':
    unittest.main()
