"""Release gating never treats a manual migration installer as fleet readiness."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('security_publication', ROOT / 'scripts/check-security-publication.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'vps').mkdir()
        (self.root / 'vps/owrt-remote-hub.py').write_text('HUB_SECURITY_REVISION = 1\n')
        recipe = self.root / 'package/luci-app-owrt-remote/Makefile'
        recipe.parent.mkdir(parents=True)
        recipe.write_text('PKG_VERSION:=125\nPKG_RELEASE:=9\n', encoding='utf-8')
        self.policy = self.root / 'vps/automatic-migration-policy.json'

    def test_manual_test_build_is_blocked(self):
        self.policy.write_text(json.dumps({'schema': 1, 'automatic_fleet_migration_ready': False}))
        with self.assertRaisesRegex(ValueError, 'заблокирована'):
            gate.check(self.root)

    def test_ready_flag_without_implementation_and_tests_is_blocked(self):
        self.policy.write_text(json.dumps({'schema': 1, 'automatic_fleet_migration_ready': True}))
        with self.assertRaisesRegex(ValueError, 'hub_fleet_migration'):
            gate.check(self.root)
        (self.root / 'vps/hub_fleet_migration.py').write_text('# fixture\n')
        with self.assertRaisesRegex(ValueError, 'test_fleet_migration'):
            gate.check(self.root)

    def test_missing_or_corrupt_policy_fails_closed(self):
        with self.assertRaises(OSError): gate.check(self.root)
        self.policy.write_text('invalid JSON')
        with self.assertRaises(ValueError): gate.check(self.root)

    def test_current_repository_requires_an_explicit_consistent_policy(self):
        policy=json.loads((ROOT/'vps/automatic-migration-policy.json').read_text(encoding='utf-8'))
        if policy.get('automatic_fleet_migration_ready') is True:
            gate.check(ROOT)
        else:
            with self.assertRaisesRegex(ValueError, 'заблокирована'):gate.check(ROOT)

    def test_policy_flag_cannot_override_a_disabled_runtime(self):
        self.policy.write_text(json.dumps({'schema':1,'automatic_fleet_migration_ready':True}))
        for name in gate.REQUIRED_FILES:
            path=self.root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('# fixture\n')
        with self.assertRaisesRegex(ValueError,'исполняемый Hub'):gate.check(self.root)
        (self.root/'vps/owrt-remote-hub.py').write_text('HUB_SECURITY_REVISION = 1\nHUB_FLEET_MIGRATION_READY = True\n')
        gate.check(self.root)


if __name__ == '__main__': unittest.main()
