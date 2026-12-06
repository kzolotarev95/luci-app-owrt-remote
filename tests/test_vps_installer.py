"""The branch has exactly one VPS installer: vps/install.sh.

``vps/install-vps.sh`` stays as the compatibility entry point for commands that
were already published, but it must delegate instead of installing by itself.
The features required by PORT-CONFIG-DEV-SPEC are pinned here so a later edit
cannot silently drop them again.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = (ROOT / 'vps/install.sh').read_text(encoding='utf-8')
LEGACY = (ROOT / 'vps/install-vps.sh').read_text(encoding='utf-8')


def posix_shell():
    shell = shutil.which('sh')
    if shell:
        return shell
    if os.name == 'nt':
        candidate = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin/sh.exe'
        if candidate.is_file():
            return str(candidate)
    return None


class SingleInstallerTests(unittest.TestCase):
    def test_legacy_name_only_delegates(self):
        self.assertIn('vps/install.sh', LEGACY)
        self.assertIn('sh "$tmp" "$SUBCOMMAND"', LEGACY)
        for definition in ('apt_get()', 'install_packages()', 'install_files()',
                           'configure_sni_mux()', 'write_hub_env()', 'open_firewall()'):
            self.assertNotIn(definition, LEGACY, definition)

    def test_legacy_entry_maps_published_arguments_to_the_domain(self):
        self.assertIn('VPS_HOST', LEGACY)
        self.assertIn('OWRT_REMOTE_DOMAIN', LEGACY)
        self.assertIn('AUTO_HTTPS', LEGACY)
        for name in ('install|configure|preflight',):
            self.assertIn(name, LEGACY)

    def test_service_expects_the_env_file_the_installer_writes(self):
        unit = (ROOT / 'vps/owrt-remote.service').read_text(encoding='utf-8')
        self.assertIn('EnvironmentFile=-/etc/owrt-remote/hub.env', unit)
        self.assertIn('HUB_ENV="/etc/owrt-remote/hub.env"', INSTALL)
        self.assertIn('tee "$HUB_ENV"', INSTALL)
        self.assertIn('write_hub_env', INSTALL.split('case "${1:-install}" in', 1)[0])


class PortConfigFeatureTests(unittest.TestCase):
    def test_all_four_tls_modes_are_implemented_and_validated(self):
        for mode in ('managed', 'sni-mux', 'external', 'none'):
            self.assertRegex(INSTALL, r'(?m)^\t\t' + re.escape(mode) + r'\)')
        self.assertIn('должен быть managed|sni-mux|external|none', INSTALL)

    def test_sni_mux_generates_reality_keys_and_deploys_camouflage(self):
        self.assertIn('generate_reality_keys()', INSTALL)
        self.assertIn('x25519', INSTALL)
        self.assertIn('install_camouflage_site()', INSTALL)
        self.assertIn('$RAW_BASE/camouflage/$asset', INSTALL)
        self.assertIn('/var/www/owrt-remote-status', INSTALL)

    def test_managed_and_sni_mux_use_the_tested_https_provisioner(self):
        # enable-https.sh выпускает сертификат (в т.ч. IP-сертификат), откатывает
        # nginx при сбое и выставляет OWRT_REMOTE_REVERSE_TLS_* для роутеров.
        self.assertIn('enable-https.sh', INSTALL)
        self.assertIn('"$OWRT_REMOTE_DOMAIN" "${OWRT_REMOTE_CAMO_DOMAIN:-}"', INSTALL)
        block = INSTALL.split('enable_https() {', 1)[1].split('\n}', 1)[0]
        self.assertIn('AUTO_HTTPS', block)

    def test_xray_reuse_mode_reuses_an_existing_binary(self):
        block = INSTALL.split('install_xray() {', 1)[1].split('\n}', 1)[0]
        self.assertIn('reuse)', block)
        self.assertIn('OWRT_REMOTE_XRAY_BIN', block)
        self.assertIn('xray_binary_path', block)
        self.assertIn('managed|reuse', INSTALL)

    def test_preflight_rejects_busy_ports_before_writing_configs(self):
        self.assertIn('port_conflict()', INSTALL)
        self.assertIn('check_port()', INSTALL)
        # -t обязателен: смешанный вывод `ss -Hln` (iproute2 6.1) добавляет
        # колонку Netid, и awk берёт Send-Q вместо локального адреса.
        self.assertIn("ss -Hltn", INSTALL)
        self.assertNotIn("ss -Hln ", INSTALL)
        install_body = INSTALL.split('do_install() {', 1)[1]
        self.assertLess(install_body.index('\tpreflight\n'),
                        install_body.index('\twrite_hub_env\n'))

    def test_preflight_refuses_unsupported_tls_ports_explicitly(self):
        block = INSTALL.split('check_tls_port_compatibility() {', 1)[1].split('\n}', 1)[0]
        self.assertIn('managed|sni-mux', block)
        self.assertIn('managed', block)
        self.assertIn('external', block)

    def test_external_mode_ships_a_reverse_proxy_snippet_that_rewrites_forwarded_for(self):
        block = INSTALL.split('configure_external() {', 1)[1].split('\n}', 1)[0]
        self.assertIn('reverse-proxy-snippet.conf', block)
        self.assertIn('X-Forwarded-For   \\$remote_addr', block)
        # Перезапись, а не $proxy_add_x_forwarded_for: иначе клиент подделает адрес.
        self.assertIn('\\$proxy_add_x_forwarded_for', block)
        for line in block.splitlines():
            if 'proxy_set_header X-Forwarded-For' in line:
                self.assertNotIn('proxy_add_x_forwarded_for', line)

    def test_custom_panel_and_xray_ports_are_honoured(self):
        for name in ('OWRT_REMOTE_PORT=', 'OWRT_REMOTE_XRAY_LISTEN_PORT=',
                     'OWRT_REMOTE_VLESS_PORT=', 'OWRT_REMOTE_XRAY_CONFIG='):
            self.assertIn(name, INSTALL, name)

    def test_installer_still_refuses_to_overwrite_a_live_installation(self):
        self.assertIn('require_new_installation() {', INSTALL)
        self.assertIn('do_install() {\n\trequire_new_installation', INSTALL)


@unittest.skipUnless(posix_shell(), 'POSIX shell required')
class ShellSyntaxTests(unittest.TestCase):
    def check(self, relative):
        result = subprocess.run([posix_shell(), '-n', str(ROOT / relative)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_installers_parse_in_a_posix_shell(self):
        for relative in ('vps/install.sh', 'vps/install-vps.sh', 'vps/enable-https.sh',
                         'vps/uninstall-vps.sh'):
            with self.subTest(relative=relative):
                self.check(relative)


if __name__ == '__main__':
    unittest.main()
