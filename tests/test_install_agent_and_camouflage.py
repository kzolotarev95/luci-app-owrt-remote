"""Роутерный установщик по токену и камуфляжный сайт — релизная форма 201-4.

`install-agent.sh` ставит агент на роутер по токену из панели; `camouflage/`
разворачивает установщик VPS для режима sni-mux.
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
AGENT = (ROOT / 'install-agent.sh').read_text(encoding='utf-8')
VPS_INSTALL = (ROOT / 'vps/install.sh').read_text(encoding='utf-8')

CAMOUFLAGE_ASSETS = ('index.html', 'history.html', 'robots.txt', 'sitemap.xml',
                     '404.html', 'favicon.svg', 'favicon.ico', 'favicon.png')


class InstallAgentTests(unittest.TestCase):
    def test_accepts_the_four_panel_variables(self):
        for name in ('OWRT_HUB_TOKEN', 'OWRT_ROUTER_ID', 'OWRT_ROUTER_NAME', 'OWRT_HUB_URL'):
            with self.subTest(name=name):
                self.assertIn(name + '="${' + name + ':-', AGENT)
        self.assertIn('нет OWRT_HUB_TOKEN', AGENT)

    def test_provisions_only_after_config_validation(self):
        check = AGENT.index(' --check "$config_file" "$OWRT_ROUTER_ID"')
        self.assertLess(check, AGENT.index('mv -f "$tmp" "$dst"'))
        self.assertIn('apply-config.sh --provision "$config_file" "$OWRT_ROUTER_ID"', AGENT)
        self.assertIn("trap '' HUP", AGENT)
        self.assertIn('chmod 0600 /etc/owrt-remote/web.key', AGENT)

    def test_fetches_from_the_fork_and_never_from_upstream(self):
        self.assertIn('kzolotarev95/luci-app-owrt-remote', AGENT)
        self.assertNotIn('Blackorange0110', AGENT)

    def test_downloads_only_files_that_exist_in_the_tree(self):
        block = AGENT.split("<<'MANIFEST'", 1)[1].split('MANIFEST', 1)[0]
        paths = [line.split('|')[0] for line in block.splitlines()
                 if line.strip() and not line.startswith('#')]
        self.assertTrue(paths)
        for relative in paths:
            with self.subTest(path=relative):
                self.assertTrue((ROOT / relative).is_file(), relative)

    def test_possible_without_a_config_url_because_the_hub_serves_it(self):
        self.assertIn('/api/agent/config', AGENT)
        self.assertIn('OWRT_CONFIG_FILE', AGENT)
        self.assertIn('OWRT_CONFIG_URL', AGENT)


class CamouflageTests(unittest.TestCase):
    def test_all_assets_are_restored(self):
        for asset in CAMOUFLAGE_ASSETS:
            with self.subTest(asset=asset):
                self.assertTrue((ROOT / 'camouflage' / asset).is_file(), asset)

    def test_index_is_a_real_page_with_navigation(self):
        index = (ROOT / 'camouflage/index.html').read_text(encoding='utf-8')
        self.assertGreaterEqual(len(index.splitlines()), 60)
        self.assertIn('history.html', index)
        self.assertIn('<title>', index)

    def test_no_personal_domains_or_paths_in_the_decoy_site(self):
        allowed = {'www.sitemaps.org', 'status.example.com', 'www.w3.org'}
        for asset in CAMOUFLAGE_ASSETS:
            text = (ROOT / 'camouflage' / asset).read_text(encoding='utf-8', errors='ignore')
            with self.subTest(asset=asset):
                self.assertNotIn('kzolotarev', text)
                self.assertNotRegex(text, r'C:\\\\Users|/home/[a-z]+/')
                for url in re.findall(r'https?://([^/"\' <]+)', text):
                    self.assertIn(url, allowed, url)

    def test_installer_deploys_every_restored_asset(self):
        block = VPS_INSTALL.split('install_camouflage_site() {', 1)[1].split('\n}', 1)[0]
        for asset in ('index.html', 'history.html', 'robots.txt', 'sitemap.xml',
                      '404.html', 'favicon.svg', 'favicon.ico'):
            with self.subTest(asset=asset):
                self.assertIn(asset, block)


class FirmwareOutOfScopeTests(unittest.TestCase):
    def test_firmware_prototype_is_absent_from_the_tree(self):
        for relative in ('files/usr/lib/owrt-remote/firmware-control.sh',
                         'files/usr/lib/owrt-remote/firmware-update.sh',
                         'files/usr/lib/owrt-remote/owrt-owut.sh',
                         'files/usr/lib/owrt-remote/first-boot-recovery.sh',
                         'docs/REMOTE-FIRMWARE-UPDATE.md'):
            with self.subTest(path=relative):
                self.assertFalse((ROOT / relative).exists(), relative)

    def test_docs_state_the_exclusion_explicitly(self):
        document = (ROOT / 'docs/FIRMWARE-NOT-IN-RELEASE.md').read_text(encoding='utf-8')
        self.assertIn('не входит', document)
        self.assertIn('firmware-control-worker', document)
        self.assertIn('owut', document)
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertIn('docs/FIRMWARE-NOT-IN-RELEASE.md', readme)


if __name__ == '__main__':
    unittest.main()
