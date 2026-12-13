"""Existing installation inspection preserves live files and never deploys."""
import importlib.util
import json
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'vps'))
import hub_fleet_driver

if not hasattr(hub_fleet_driver, 'ServerTransportDriver'):
    raise unittest.SkipTest('Legacy Fleet server transport was removed in v126')

spec=importlib.util.spec_from_file_location('fleet_preflight_test',ROOT/'vps/fleet-preflight.py')
preflight=importlib.util.module_from_spec(spec);spec.loader.exec_module(preflight)


class ExistingPreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);(self.root/'app').mkdir()
        self.source=self.root/'app/owrt-remote-hub.py';self.source.write_bytes(b'# existing Hub\n')
        self.xray=self.root/'xray.json'
        self.config={'inbounds':[{'tag':'owrt-remote-vless','protocol':'vless','streamSettings':{'security':'none'},
                    'settings':{'clients':[{'id':'old-http'},{'id':'old-ssh'}]}}]}
        self.xray.write_text(json.dumps(self.config))
        self.row={'id':'node-1','vless_uuid':'old-http','ssh_vless_uuid':'old-ssh','ssh_entry_port':19000}
        self.bridge=mock.Mock(app=self.source.parent,xray=self.xray)
        self.bridge.run.return_value=subprocess.CompletedProcess([],0,b'root\n',b'')
        self.bridge.environment.return_value=(b'','https://hub.test','/cert','/key','8088')
        self.bridge.path.side_effect=lambda value:self.root/value.lstrip('/')
        self.bridge.registry.return_value=[self.row]
        self.health=lambda:{'ok':True,'revision':preflight.sha(self.source.read_bytes())}

    def test_online_and_offline_are_reported_without_authentication_or_configuration_changes(self):
        before=self.xray.read_bytes();check_tls=mock.Mock()
        for online in (True,False):
            probe=mock.Mock(return_value=online)
            result=preflight.inspect(self.bridge,check_tls=check_tls,health=self.health,probe=probe)
            self.assertEqual(result['routers'][0]['reverse_ssh_available'],online)
            self.assertFalse(result['installed_or_changed'])
            probe.assert_called_once_with(19000)
        self.assertEqual(self.xray.read_bytes(),before)
        self.assertTrue(all(call.args[0]==['systemctl','show','--property=User','--value','owrt-remote'] for call in self.bridge.run.call_args_list))

    def test_bad_certificate_or_health_stops_before_probe(self):
        probe=mock.Mock()
        with self.assertRaises(ValueError):
            preflight.inspect(self.bridge,check_tls=mock.Mock(side_effect=ValueError('bad certificate')),health=self.health,probe=probe)
        with self.assertRaises(ValueError):
            preflight.inspect(self.bridge,check_tls=mock.Mock(),health=lambda:{'ok':True,'revision':'wrong'},probe=probe)
        probe.assert_not_called()

    def test_untracked_clients_and_invalid_registry_port_require_review(self):
        self.config['inbounds'][0]['settings']['clients'].append({'id':'untracked'})
        self.xray.write_text(json.dumps(self.config))
        with self.assertRaisesRegex(ValueError,'Untracked'):
            preflight.inspect(self.bridge,check_tls=mock.Mock(),health=self.health,probe=mock.Mock())
        self.config['inbounds'][0]['settings']['clients'].pop();self.xray.write_text(json.dumps(self.config))
        self.row['ssh_entry_port']=0
        with self.assertRaisesRegex(ValueError,'port'):
            preflight.inspect(self.bridge,check_tls=mock.Mock(),health=self.health,probe=mock.Mock())

    def test_concurrent_config_change_is_not_reported_as_a_stable_preflight(self):
        def probe(port):self.xray.write_bytes(b'changed independently');return True
        with self.assertRaisesRegex(ValueError,'changed during'):
            preflight.inspect(self.bridge,check_tls=mock.Mock(),health=self.health,probe=probe)

    def test_custom_unprivileged_service_is_not_silently_reconfigured(self):
        self.bridge.run.return_value=subprocess.CompletedProcess([],0,b'custom-hub-user\n',b'')
        with self.assertRaisesRegex(ValueError,'service user'):
            preflight.inspect(self.bridge,check_tls=mock.Mock(),health=self.health,probe=mock.Mock())


if __name__=='__main__':unittest.main()
