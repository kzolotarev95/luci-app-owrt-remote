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
import tempfile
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
    def test_migrate_download_failure_stops_before_installing(self):
        shell = posix_shell()
        if not shell:
            self.skipTest('POSIX shell unavailable')
        migrate = INSTALL.split('do_migrate() (', 1)[1].split('\ncase "${1:-install}"', 1)[0]
        harness = """
set -eu
PATH="/usr/bin:$PATH"
INSTALLER_VERSION=test
RAW_BASE=https://example.invalid
SUDO=guard
info() { :; }
load_env_file() { :; }
need_cmd() { :; }
die() { echo "$*" >&2; exit 1; }
warn() { :; }
key_is_ed25519() { return 1; }
verifier_api_ok() { return 1; }
check_selector_releases() { :; }
rollback_verifier() { :; }
guard() {
    if [ "$1" != mkdir ]; then
        echo "unexpected change: $1" >&2
        exit 99
    fi
}
wget() {
    case "$2" in
        */"$FAIL_ASSET") return 1 ;;
        *) printf '%s\\n' '# downloaded' > "$2" ;;
    esac
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / 'app'
            app.mkdir()
            original = app / 'hub_selector.py'
            original.write_text('installed', encoding='utf-8')
            migrate = migrate.replace('/opt/owrt-remote', app.as_posix())
            for asset in ('hub-selector-widget.js', 'update-public-key.pem'):
                with self.subTest(asset=asset):
                    result = subprocess.run(
                        [shell], input=harness + '\ndo_migrate() (' + migrate + '\ndo_migrate\n',
                        env={**os.environ, 'FAIL_ASSET': asset},
                        encoding='utf-8', capture_output=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(asset, result.stderr)
                    self.assertEqual(list(app.iterdir()), [original])
                    self.assertEqual(original.read_text(encoding='utf-8'), 'installed')

    def test_install_files_downloads_selector_bootstrap_and_start_selector_enables(self):
        # Новый VPS получает селектор сразу: install_files() качает 4 файла
        # селектора + unit, а start_selector() включает сервис через enable --now.
        install_files = INSTALL.split('install_files() {', 1)[1].split('\ninstall_python_deps()', 1)[0]
        for asset in ('hub_selector.py', 'owrt-remote-selector.service',
                      'hub-selector-widget.js', 'hub-selector-widget.css'):
            self.assertIn(asset, install_files, asset)
        start = INSTALL.split('start_selector() {', 1)[1].split('\n}', 1)[0]
        self.assertIn('systemctl enable --now owrt-remote-selector', start)
        self.assertIn('systemctl daemon-reload', start)
        # Вызывается и в полной установке, и в догоняющей миграции.
        self.assertIn('\tstart_selector\n', INSTALL.split('do_install() {', 1)[1])
        self.assertIn('\tstart_selector\n', INSTALL.split('do_migrate() (', 1)[1])

    def test_migrate_success_installs_selector_files_and_unit(self):
        shell = posix_shell()
        if not shell:
            self.skipTest('POSIX shell unavailable')
        migrate = INSTALL.split('do_migrate() (', 1)[1].split('\ncase "${1:-install}"', 1)[0]
        harness = """
set -eu
PATH="/usr/bin:$PATH"
INSTALLER_VERSION=test
RAW_BASE=https://example.invalid
SUDO=guard
info() { :; }
load_env_file() { :; }
need_cmd() { :; }
die() { echo "$*" >&2; exit 1; }
wget() { printf 'WGET:%s\\n' "${2##*/}"; printf '# downloaded\\n' > "$2"; }
python3() { :; }
guard() { printf 'SUDO:%s\\n' "$*"; }
warn() { :; }
key_is_ed25519() { return 1; }
verifier_api_ok() { return 1; }
check_selector_releases() { :; }
rollback_verifier() { :; }
start_selector() { printf 'START_SELECTOR\\n'; }
check_selector_health() { printf 'CHECK_SELECTOR_HEALTH\\n'; }
configure_selector_nginx() { printf 'NGINX_CONFIGURED\\n'; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / 'app'
            systemd = Path(tmp) / 'systemd'
            migrate_redirected = (migrate
                                  .replace('/etc/systemd/system', systemd.as_posix())
                                  .replace('/opt/owrt-remote', app.as_posix()))
            result = subprocess.run(
                [shell], input=harness + '\ndo_migrate() (' + migrate_redirected + '\ndo_migrate\n',
                env=os.environ, encoding='utf-8', capture_output=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            stdout = result.stdout
            # На свежем VPS качаются 5 bootstrap-файлов селектора/nginx и два
            # bootstrap-файла верификатора (их ещё нет).
            for asset in ('hub_selector.py', 'hub-selector-widget.js', 'hub-selector-widget.css',
                          'owrt-remote-selector.service', 'enable-https.sh',
                          'hub_release.py', 'update-public-key.pem'):
                self.assertIn('WGET:' + asset, stdout, asset)
            # Селекторные файлы ставятся в /opt/owrt-remote, unit — в systemd.
            self.assertIn('SUDO:install -m 644', stdout)
            self.assertIn('owrt-remote-selector.service ' + systemd.as_posix(), stdout)
            self.assertIn(app.as_posix() + '/', stdout)
            # Сервис включается и перезапускается, затем настраивается nginx.
            self.assertIn('START_SELECTOR', stdout)
            self.assertIn('SUDO:systemctl restart owrt-remote-selector', stdout)
            self.assertIn('CHECK_SELECTOR_HEALTH', stdout)
            self.assertIn('NGINX_CONFIGURED', stdout)
            # health-проверка селектора (127.0.0.1:8089) идёт ДО правки nginx.
            self.assertLess(stdout.index('CHECK_SELECTOR_HEALTH'),
                            stdout.index('NGINX_CONFIGURED'))

    def test_migrate_rerun_does_not_overwrite_compatible_verifier_and_valid_key(self):
        shell = posix_shell()
        if not shell:
            self.skipTest('POSIX shell unavailable')
        migrate = INSTALL.split('do_migrate() (', 1)[1].split('\ncase "${1:-install}"', 1)[0]
        harness = """
set -eu
PATH="/usr/bin:$PATH"
INSTALLER_VERSION=test
RAW_BASE=https://example.invalid
SUDO=guard
info() { :; }
load_env_file() { :; }
need_cmd() { :; }
die() { echo "$*" >&2; exit 1; }
wget() { printf 'WGET:%s\\n' "${2##*/}"; printf '# downloaded\\n' > "$2"; }
python3() { :; }
guard() { printf 'SUDO:%s\\n' "$*"; }
warn() { :; }
key_is_ed25519() { return 0; }
verifier_api_ok() { return 0; }
check_selector_releases() { :; }
rollback_verifier() { :; }
start_selector() { :; }
check_selector_health() { :; }
configure_selector_nginx() { :; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / 'app'
            app.mkdir()
            # Повторная миграция: доверенный ключ уже валиден (Ed25519), а
            # установленный верификатор совместим с селектором. Ключ не
            # перекачивается; hub_release.py скачивается как эталон в staging,
            # но совместимый установленный файл не заменяется.
            (app / 'hub_release.py').write_text('existing-verifier', encoding='utf-8')
            (app / 'update-public-key.pem').write_text('existing-key', encoding='utf-8')
            systemd = Path(tmp) / 'systemd'
            migrate_redirected = (migrate
                                  .replace('/etc/systemd/system', systemd.as_posix())
                                  .replace('/opt/owrt-remote', app.as_posix()))
            result = subprocess.run(
                [shell], input=harness + '\ndo_migrate() (' + migrate_redirected + '\ndo_migrate\n',
                env=os.environ, encoding='utf-8', capture_output=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            stdout = result.stdout
            for asset in ('hub_selector.py', 'hub-selector-widget.js', 'hub-selector-widget.css',
                          'owrt-remote-selector.service', 'enable-https.sh'):
                self.assertIn('WGET:' + asset, stdout, asset)
            self.assertIn('WGET:hub_release.py', stdout)
            self.assertNotIn('WGET:update-public-key.pem', stdout)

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
