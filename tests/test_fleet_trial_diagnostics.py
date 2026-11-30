"""Diagnostic summaries expose fixed state, never credentials or raw logs."""
import importlib.util
import hashlib
import hmac
import json
from pathlib import Path
import unittest

spec=importlib.util.spec_from_file_location('fleet_trial_diagnostic',Path(__file__).resolve().parents[1]/'vps/fleet-trial-diagnostics.py')
diagnostic=importlib.util.module_from_spec(spec);spec.loader.exec_module(diagnostic)


class TrialDiagnosticTests(unittest.TestCase):
    def test_private_key_digests_are_compared_locally_and_only_booleans_are_returned(self):
        node={'id':'main','old_uuid':'old','uuid':'new'};master='private-master'
        def digest(identity):
            token=hmac.new(master.encode(),('owrt-agent-v2\0main\0'+identity).encode(),hashlib.sha256).hexdigest()
            return hashlib.sha256(token.encode()).hexdigest()
        before,future=digest('old'),digest('new')
        output=('__PRIVATE_previous_UCI_TOKEN_SHA256='+before+'\n__PRIVATE_future_UCI_TOKEN_SHA256='+future+
                '\n__PRIVATE_PROFILE_TOKEN_SHA256='+future+'\n__PRIVATE_LIVE_TOKEN_SHA256='+before).encode()
        result=diagnostic.key_checks(output,node,master)
        self.assertTrue(all(result.values()))
        self.assertNotIn(before,json.dumps(result));self.assertNotIn(future,json.dumps(result))
        broken=diagnostic.key_checks(output.replace(future.encode(),('a'*64).encode()),node,master)
        self.assertFalse(broken['future_key_matches_server']);self.assertFalse(broken['profile_key_matches_server'])

    def test_server_journal_counts_late_401_and_never_returns_messages(self):
        rows=[{'MESSAGE':'private source POST /api/heartbeat HTTP/1.1" 401 -','__REALTIME_TIMESTAMP':'121000000'},
              {'MESSAGE':'private source POST /api/heartbeat HTTP/1.1" 200 -','__REALTIME_TIMESTAMP':'105000000'}]
        value=diagnostic.classify_server_journal(('\n'.join(json.dumps(row) for row in rows)).encode(),100)
        self.assertEqual(value['heartbeat_401'],1)
        self.assertEqual(value['heartbeat_200'],1)
        self.assertEqual(value['heartbeat_timeline']['after_20s']['unauthorized'],1)
        self.assertEqual(value['heartbeat_timeline']['first_20s']['ok'],1)
        self.assertNotIn('private',json.dumps(value))
    def test_empty_cards_are_omitted_and_private_fields_never_reach_summary(self):
        state={'nodes':{'main':{'phase':'rolled_back','last_receipt':990,'verified_at':995,
                'uuid':'secret-uuid','op':'private-op','profile_sha256':'private-profile'},
            'empty':{'phase':'skipped_empty'}}}
        rows={'main':{'last_seen':980,'status_json':json.dumps({'transport_security':'none',
            'xray':'running','token':'secret-token','password':'secret-password'})}}
        value=diagnostic.public_nodes(state,rows,1000)
        self.assertEqual(len(value),1)
        self.assertEqual(value[0]['receipt_age'],10)
        self.assertEqual(value[0]['heartbeat_age'],20)
        self.assertTrue(value[0]['proved_during_trial'])
        self.assertNotIn('secret',json.dumps(value))
        self.assertNotIn('private',json.dumps(value))

    def test_untrusted_status_values_are_not_reflected(self):
        state={'nodes':{'main':{'phase':'rolled_back','last_receipt':0}}}
        for data in ('not json','[]',json.dumps({'xray':'secret','transport_security':'private'})):
            value=diagnostic.public_nodes(state,{'main':{'status_json':data}},1000)[0]
            self.assertEqual(value['live_transport'],'unknown')
            self.assertEqual(value['live_xray'],'unknown')

    def test_router_probe_has_no_service_restart_or_secret_config_dump(self):
        self.assertNotIn('/etc/init.d/',diagnostic.PROBE)
        self.assertNotIn('uci show',diagnostic.PROBE)
        self.assertNotIn('cat "$base/profile.json"',diagnostic.PROBE)
        self.assertNotIn('allowInsecure',diagnostic.PROBE)


if __name__=='__main__':unittest.main()
