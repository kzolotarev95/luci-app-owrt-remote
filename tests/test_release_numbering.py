"""Release numbering shape for the upstream channel (201-3).

The Hub reads its own version from the ``appBannerVersion`` marker and compares
it with the version installed next to it, so the banner, the router
``panel-version``, the OpenWrt recipe and the signed-release sequence have to
agree. This test pins that agreement and proves that 201-3 is accepted as an
upgrade over 130-2, over 201-1 and over 201-2.
"""
import importlib.util
import re
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_hub():
    if 'release_shape_hub' in sys.modules:
        return sys.modules['release_shape_hub']
    spec = importlib.util.spec_from_file_location('release_shape_hub', ROOT / 'vps/owrt-remote-hub.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    import tempfile
    with tempfile.TemporaryDirectory() as state, mock.patch.dict(
            'os.environ', {'OWRT_REMOTE_STATE_DIR': state}):
        spec.loader.exec_module(module)
    return module


class ReleaseNumberingTests(unittest.TestCase):
    version = '201'
    release = '3'
    previous_line = ('130', '2')

    def recipe(self):
        return (ROOT / 'package/luci-app-owrt-remote/Makefile').read_text(encoding='utf-8')

    def test_recipe_declares_201_2(self):
        recipe = self.recipe()
        self.assertEqual(re.search(r'^PKG_VERSION:=(\d+)$', recipe, re.M)[1], self.version)
        self.assertEqual(re.search(r'^PKG_RELEASE:=(\d+)$', recipe, re.M)[1], self.release)

    def test_panel_version_asset_matches_recipe(self):
        self.assertEqual((ROOT / 'files/usr/share/owrt-remote/panel-version').read_text(encoding='utf-8'),
                         self.version + ' ' + self.release + '\n')

    def test_hub_banner_and_package_release_match_recipe(self):
        source = (ROOT / 'vps/owrt-remote-hub.py').read_text(encoding='utf-8')
        self.assertEqual(re.findall(r'appBannerVersion[^>]*>v([0-9]+)', source), [self.version, self.version])
        self.assertEqual(re.search(r'^HUB_PACKAGE_RELEASE = ([0-9]+)$', source, re.M)[1], self.release)
        hub = load_hub()
        self.assertEqual(hub.HUB_LOADED_VERSION, 'v' + self.version)
        self.assertEqual(hub.HUB_LOADED_RELEASE, int(self.release))

    def test_release_sequence_covers_the_package_revision(self):
        sequence = (ROOT / 'vps/hub-release-sequence').read_text(encoding='utf-8').strip()
        self.assertTrue(sequence.isdecimal(), sequence)
        self.assertEqual(int(sequence), int(self.version) * 10000 + int(self.release))
        self.assertGreaterEqual(int(sequence), int(self.version) * 10000 + int(self.release))

    def test_manifest_declares_201_2(self):
        lines = (ROOT / 'router-update.manifest').read_text(encoding='utf-8').splitlines()
        self.assertEqual(lines[1], 'version ' + self.version)
        self.assertEqual(lines[2], 'release ' + self.release)

    def test_hub_accepts_201_3_over_130_2_201_1_and_201_2(self):
        hub = load_hub()
        newest = 'v' + self.version
        # (201, 3) > (130, 2): an installed 130-2 panel may be updated.
        self.assertFalse(hub.hub_update_older_version(newest, 'v130', 3, 2))
        # (201, 3) > (201, 1): the same panel version with a newer revision.
        self.assertFalse(hub.hub_update_older_version(newest, newest, 3, 1))
        # (201, 3) > (201, 2): the previous revision accepts the new one.
        self.assertFalse(hub.hub_update_older_version(newest, newest, 3, 2))
        # (201, 1) < (201, 3): a downgrade is still refused.
        self.assertTrue(hub.hub_update_older_version(newest, newest, 1, 3))
        # (201, 2) < (201, 3): the previous revision is older than the candidate.
        self.assertTrue(hub.hub_update_older_version(newest, newest, 2, 3))
        # The three-digit version never collapses into the previous line.
        self.assertFalse(hub.hub_update_older_version(newest, 'v126', 1, 1))

    def test_hub_require_version_reads_the_real_candidate(self):
        hub = load_hub()
        candidate = (ROOT / 'vps/owrt-remote-hub.py').read_bytes()
        hub.hub_update_require_version(candidate, 'v130', 2)
        hub.hub_update_require_version(candidate, 'v' + self.version, 1)
        hub.hub_update_require_version(candidate, 'v' + self.version, 2)
        with self.assertRaises(ValueError):
            hub.hub_update_require_version(candidate, 'v' + self.version, 4)

    def test_router_length_limits_accept_three_digit_versions(self):
        # panel-update.sh accepts at most six digits for version and release.
        self.assertLessEqual(len(self.version), 6)
        self.assertLessEqual(len(self.release), 6)
        # The fallback that reads the version out of the CGI title must also
        # accept a three-digit panel version.
        cgi = (ROOT / 'files/www/cgi-bin/owrt-remote').read_text(encoding='utf-8')
        title = re.search(r'<title>OWRT Hub v([0-9][0-9]*)</title>', cgi)
        self.assertIsNotNone(title)
        self.assertEqual(title[1], self.version)
        script = (ROOT / 'files/usr/lib/owrt-remote/panel-update.sh').read_text(encoding='utf-8')
        self.assertIn(r'OWRT Hub v\([0-9][0-9]*\)', script)

    def test_manifest_content_checks_pass_before_the_signature(self):
        """The only remaining gate is the channel signature, not the content."""
        script = ROOT / 'scripts/router-update-manifest.py'
        spec = importlib.util.spec_from_file_location('router_update_manifest', script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            import cryptography  # noqa: F401
        except ImportError:
            self.skipTest('cryptography is not installed')
        signature = ROOT / 'router-update.manifest.sig'
        if signature.exists():
            module.generate(check=True)
        else:
            with self.assertRaises(FileNotFoundError) as missing:
                module.generate(check=True)
            self.assertEqual(Path(missing.exception.filename), signature)


if __name__ == '__main__':
    unittest.main()
