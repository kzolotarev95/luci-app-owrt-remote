"""Security boundaries of the reusable, real-QEMU fleet test runner.

The two complete VM scenarios are executed by fleet-migration-check.yml.
These fast tests ensure its temporary keys/source/downloads cannot weaken the
project's signing trust or treat an incomplete result as a successful check.
"""
import hashlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace
from cryptography.hazmat.primitives import serialization

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('fleet_ci_test',ROOT/'scripts/run-fleet-ci.py')
runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)


class IsolatedSourceTests(unittest.TestCase):
    def test_disposable_key_and_inventory_do_not_change_source_trust_or_code(self):
        paths=['vps/update-public-key.pem','vps/owrt-remote-hub.py','vps/hub_legacy_bridge.py',
               'router-update.manifest','router-update.manifest.sig','files/etc/owrt-remote/panel-update-public-key.pem']
        before={name:(ROOT/name).read_bytes() for name in paths}
        with tempfile.TemporaryDirectory(prefix='fleet-ci-isolation-') as temporary:
            copy=Path(temporary)/'source';key=runner.prepare_source(ROOT,copy)
            public=(copy/'vps/update-public-key.pem').read_bytes()
            self.assertNotEqual(public,before['vps/update-public-key.pem'])
            verifier=serialization.load_pem_public_key(public)
            verifier.verify((copy/'router-update.manifest.sig').read_bytes(),(copy/'router-update.manifest').read_bytes())
            self.assertTrue(key.is_file())
            for name in ('hub_fleet_driver.py','hub_fleet_api.py','hub_fleet_bootstrap.py','hub_fleet_migration.py'):
                self.assertEqual((copy/'vps'/name).read_bytes(),(ROOT/'vps'/name).read_bytes())
            spec=importlib.util.spec_from_file_location('isolated_fixture_reader',copy/'scripts/test-fleet-end-to-end-vm.py')
            harness=importlib.util.module_from_spec(spec);spec.loader.exec_module(harness)
            # The copied historical fixture must work without any Git history
            # lookup, and corruption must fail rather than reading current code.
            with mock.patch.object(harness.subprocess,'check_output',side_effect=AssertionError('Git fixture lookup')):
                value=harness.Harness.git_file(SimpleNamespace(git_env={}), 'vps/owrt-remote-hub.py')
                self.assertEqual(runner.sha(value),harness.REFERENCE_SHA)
                legacy=copy/'tests/fixtures/published-v125/vps/owrt-remote-hub.py'
                legacy.write_bytes(value+b'\nchanged')
                with self.assertRaisesRegex(AssertionError,'checksum mismatch'):
                    harness.Harness.git_file(SimpleNamespace(git_env={}), 'vps/owrt-remote-hub.py')
            self.assertEqual({name:(ROOT/name).read_bytes() for name in paths},before)


class FixtureDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.file=Path(self.temp.name)/'fixture'

    def reply(self,data,url='https://fixture.invalid/archive'):
        stream=io.BytesIO(data);stream.geturl=lambda:url
        return stream

    def test_valid_cached_bytes_are_used_without_network(self):
        self.file.write_bytes(b'verified')
        with mock.patch.object(runner.urllib.request,'urlopen') as request:
            runner.download('https://fixture.invalid/archive',runner.sha(b'verified'),self.file,20)
        request.assert_not_called()

    def test_corrupt_cache_is_replaced_only_after_real_content_hash_matches(self):
        self.file.write_bytes(b'broken')
        with mock.patch.object(runner.urllib.request,'urlopen',return_value=self.reply(b'verified')):
            runner.download('https://fixture.invalid/archive',runner.sha(b'verified'),self.file,20)
        self.assertEqual(self.file.read_bytes(),b'verified')

    def test_wrong_hash_oversized_or_plain_http_never_become_an_accepted_fixture(self):
        for value,url,limit in ((b'tampered','https://fixture.invalid/archive',30),
                                (b'over size','https://fixture.invalid/archive',2),
                                (b'verified','http://fixture.invalid/archive',30)):
            with self.subTest(url=url,limit=limit):
                self.file.unlink(missing_ok=True)
                with mock.patch.object(runner.urllib.request,'urlopen',return_value=self.reply(value,url)):
                    with self.assertRaises(ValueError):runner.download('https://fixture.invalid/archive',runner.sha(b'verified'),self.file,limit)
                self.assertFalse(self.file.exists())
                self.assertFalse(self.file.with_suffix('.download').exists())


class ReceiptTests(unittest.TestCase):
    def test_public_fixture_error_never_contains_uuid_or_long_credentials(self):
        spec=importlib.util.spec_from_file_location('public_fixture_error_test',ROOT/'scripts/test-fleet-end-to-end-vm.py')
        harness=importlib.util.module_from_spec(spec);spec.loader.exec_module(harness)
        ident='12345678-1234-1234-1234-123456789abc';secret='a'*64
        value=harness.public_fixture_error(('Failed to start: invalid UUID '+ident+' token='+secret).encode())
        self.assertIn('Failed to start',value);self.assertNotIn(ident,value);self.assertNotIn(secret,value)

    def test_lock_scenario_accepts_its_real_single_router_receipt(self):
        value=dict(ok=True,actual_openwrt=True,actual_flock=True,old_flock_w_failure_reproduced=True,
                   portable_thirty_second_wait_passed=True,working_uci_preserved=True)
        runner.validate_receipt(value,'rearm-lock')
        for name in value:
            with self.assertRaises(ValueError):runner.validate_receipt(dict(value,**{name:False}),'rearm-lock')

    def test_two_router_scenarios_require_actual_xray_and_scenario_proofs(self):
        value=dict(ok=True,actual_openwrt=True,actual_xray=True,routers=2)
        runner.validate_receipt(value,'complete');runner.validate_receipt(value,'rollback')
        for scenario in ('selection','recovery'):
            with self.assertRaises(ValueError):runner.validate_receipt(value,scenario)
        runner.validate_receipt(dict(value,empty_cards_skipped=4),'selection')
        runner.validate_receipt(dict(value,recovered_failed_trial=True),'recovery')


if __name__=='__main__':unittest.main()
