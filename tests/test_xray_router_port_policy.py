import copy
import importlib.util
from pathlib import Path
import unittest
import subprocess

spec = importlib.util.spec_from_file_location('port_policy', Path(__file__).resolve().parents[1] / 'scripts/xray-router-port-policy.py')
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


class PortPolicyTests(unittest.TestCase):
    def setUp(self):
        self.config = {'inbounds': [
            {'tag': 'owrt-remote-vless', 'port': 8443, 'listen': '0.0.0.0', 'protocol': 'vless',
             'streamSettings': {'security': 'tls', 'tlsSettings': {'certificates': [{'certificateFile': '/tls/cert', 'keyFile': '/tls/key'}]}},
             'settings': {'decryption': 'none', 'clients': [{'id': key, 'reverse': {'tag': key}} for key in ['main-http', 'main-ssh', 'other-http', 'other-ssh']]}},
            {'tag': 'operator-inbound', 'port': 443, 'protocol': 'vless', 'settings': {'clients': []}}],
            'routing': {'rules': [{'inboundTag': ['owrt-remote-vless'], 'outboundTag': 'direct'},
                                  {'inboundTag': ['entry-main'], 'outboundTag': 'reverse-main'}]}}
        self.rows = [{'id': 'main', 'vless_port': 8444, 'vless_uuid': 'main-http', 'ssh_vless_uuid': 'main-ssh'},
                     {'id': 'other', 'vless_port': 8443, 'vless_uuid': 'other-http', 'ssh_vless_uuid': 'other-ssh'}]

    def test_split_preserves_other_clients_tls_routes_and_foreign_inbounds(self):
        before = copy.deepcopy(self.config)
        result = policy.plan(self.config, self.rows)
        self.assertEqual(self.config, before)
        groups = {v['port']: v for v in result['inbounds']}
        self.assertEqual([v['id'] for v in groups[8444]['settings']['clients']], ['main-http', 'main-ssh'])
        self.assertEqual([v['id'] for v in groups[8443]['settings']['clients']], ['other-http', 'other-ssh'])
        self.assertEqual(groups[443], before['inbounds'][1])
        self.assertEqual(groups[8444]['streamSettings'], before['inbounds'][0]['streamSettings'])
        self.assertEqual(result['routing']['rules'][1], before['routing']['rules'][1])
        self.assertEqual(len(result['routing']['rules'][0]['inboundTag']), 2)
        self.assertEqual(policy.plan(result, self.rows), result)

    def test_no_plaintext_transition_or_duplicate_keys(self):
        self.config['inbounds'][0]['streamSettings']['security'] = 'none'
        with self.assertRaises(ValueError): policy.plan(self.config, self.rows)
        self.config['inbounds'][0]['streamSettings']['security'] = 'tls'
        self.rows[1]['vless_uuid'] = 'main-http'
        with self.assertRaises(ValueError): policy.plan(self.config, self.rows)

    def test_explicit_transition_accepts_old_and_new_ports_without_new_credentials(self):
        transition = {'target_port': 8444, 'router_ids': ['other'], 'legacy_ports': [8443]}
        result = policy.plan(self.config, self.rows, transition)
        groups = {v['port']: v for v in result['inbounds']}
        self.assertEqual(len(groups[8444]['settings']['clients']), 4)
        self.assertEqual(len(groups[8443]['settings']['clients']), 2)
        self.assertEqual(policy.plan(result, self.rows, transition), result)
        self.rows[1]['vless_port'] = 8444
        result['inbounds'].reverse()  # A config regeneration can change listener order.
        finished = policy.plan(result, self.rows, transition)
        self.assertNotIn(8443, {v['port'] for v in finished['inbounds']})

    def test_prestart_refuses_foreign_owner_on_target_even_with_valid_tls_config(self):
        config = policy.plan(self.config, self.rows)
        def run(args, **kwargs):
            output = b'400\n' if args[0] == 'systemctl' else b''
            if args[-1] == 'sport = :8444':
                output = b'LISTEN 0 4096 *:8444 *:* users:(("xray",pid=400,fd=6),("foreign",pid=500,fd=7))\n'
            return subprocess.CompletedProcess(args, 0, output, b'')
        with self.assertRaisesRegex(ValueError, 'another service: 8444'):
            policy.check_ports(config, {'target_port': 8444, 'router_ids': ['other'], 'legacy_ports': [8443]}, run)

    def test_server_profile_move_keeps_actual_old_device_ports_across_regeneration(self):
        rows = [dict(row, vless_port=8445) for row in self.rows]
        transition = {'target_port': 8445, 'router_ids': ['main', 'other'],
                      'legacy_ports': [8443, 8444], 'source_ports': {'main': 8444, 'other': 8443}}
        result = policy.plan(self.config, rows, transition)
        groups = {item['port']: item for item in result['inbounds']}
        clients = lambda port: {u['id'] for u in groups[port]['settings']['clients']}
        self.assertEqual(clients(8445), {'main-http', 'main-ssh', 'other-http', 'other-ssh'})
        self.assertEqual(clients(8444), {'main-http', 'main-ssh'})
        self.assertEqual(clients(8443), {'other-http', 'other-ssh'})
        self.assertEqual(policy.plan(result, rows, transition), result)
        # A deleted card must not be added back from the transition file.
        deleted = policy.plan(self.config, rows[:1], transition)
        self.assertNotIn('other-http', {u['id'] for i in deleted['inbounds'] if i['port'] == 8445
                                      for u in i['settings']['clients']})

    def test_empty_hub_listener_remains_restartable_after_last_card_is_deleted(self):
        self.config['inbounds'][0]['settings']['clients'] = []
        transition = {'target_port': 8445, 'router_ids': [], 'legacy_ports': [], 'source_ports': {}}
        result = policy.plan(self.config, [], transition)
        managed = result['inbounds'][0]
        self.assertEqual(managed['port'], 8445)
        self.assertEqual(managed['settings']['clients'], [])
        self.assertEqual(result['inbounds'][1], self.config['inbounds'][1])
        self.assertEqual(policy.plan(result, [], transition), result)


if __name__ == '__main__':
    unittest.main()
