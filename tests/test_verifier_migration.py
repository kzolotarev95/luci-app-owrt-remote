"""Миграция верификатора hub_release.py в ``vps/install.sh migrate``.

Ошибка ``module 'owrt_signed_release' has no attribute 'probe'`` возникает на
существующих VPS: ``hub_selector.py`` импортирует ``/opt/owrt-remote/hub_release.py``
как ``owrt_signed_release`` и вызывает ``probe``/``release_download_source`` без
fallback, а верификаторы до v202-r11 этих атрибутов не имели. ``do_migrate``
должен заменить устаревший/повреждённый/пустой верификатор эталоном поколения 3
(с резервной копией до замены и откатом), но НЕ трогать уже совместимый
верификатор и валидный доверенный ключ Ed25519. Эти тесты прогоняют реальный
код ``do_migrate``/``verifier_api_ok``/``key_is_ed25519`` в POSIX-шелл, подменяя
только сеть и systemd-команды, и проверяют результат по содержимому файлов.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
INSTALL = (ROOT / 'vps/install.sh').read_text(encoding='utf-8')
CURRENT_VERIFIER = (ROOT / 'vps/hub_release.py').read_text(encoding='utf-8')
R9_VERIFIER = (ROOT / 'tests/fixtures/hub_release_v125_r9.py').read_text(encoding='utf-8')
LEGACY_ENTRY = (ROOT / 'vps/install-vps.sh').read_text(encoding='utf-8')

# Минимальный верификатор поколения 3: импортируется, все обязательные атрибуты
# вызываемы, release_download_source возвращает HTTPS. Байты отличаются от
# эталона, поэтому тест «совместимый не перезаписывается» ловит реальную замену.
COMPATIBLE_SENTINEL = '''"""Minimal generation-3-compatible verifier for the migration test."""
RELEASE_SOURCE = 'https://github.com/kzolotarev95/luci-app-owrt-remote/releases/latest/download'


def release_download_source(tag):
    return 'https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/' + tag


def probe(source=RELEASE_SOURCE, public_key=None):
    return None, None, None


def download(source=RELEASE_SOURCE, public_key=None, minimum_sequence=0):
    return None, None, None, None


def verify(manifest, signature, public_key):
    return {}


def verify_files(info, files):
    pass
'''

HARNESS_HEADER = '''set -eu
INSTALLER_VERSION=test
RAW_BASE=https://example.invalid
SUDO=
OWRT_REMOTE_DOMAIN=test.example

info() { :; }
warn() { printf "WARN: %s\\n" "$*" >&2; }
die() { printf "ERROR: %s\\n" "$*" >&2; exit 1; }
need_cmd() { :; }
load_env_file() { :; }
python3() { python "$@"; }
wget() {
    asset="$(basename "$2")"
    cp "$REPO_VPS/$asset" "$2" || exit 1
}
systemctl() { :; }
start_selector() { :; }
configure_selector_nginx() { :; }

'''


def posix_shell():
    shell = shutil.which('sh')
    if shell:
        return shell
    if os.name == 'nt':
        candidate = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin/sh.exe'
        if candidate.is_file():
            return str(candidate)
    return None


def shell_env():
    env = dict(os.environ)
    if os.name == 'nt':
        git = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git'
        prepend = os.pathsep.join([str(git / 'usr/bin'), str(git / 'mingw64/bin')])
        env['PATH'] = prepend + os.pathsep + env.get('PATH', '')
    return env


def _prepend_git_bin_to_process_path():
    """Верификатор вызывает ``openssl pkeyutl`` как дочерний процесс."""
    if os.name == 'nt':
        git = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git'
        os.environ['PATH'] = os.pathsep.join(
            [str(git / 'usr/bin'), str(git / 'mingw64/bin'), os.environ.get('PATH', '')])


def load_module(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _api_ok(module):
    required = ('probe', 'release_download_source', 'download', 'verify', 'verify_files')
    missing = [name for name in required if not callable(getattr(module, name, None))]
    if missing:
        return False, missing
    try:
        source = module.release_download_source('v202-r13')
    except Exception as exc:  # noqa: BLE001
        return False, ['release_download_source raised: %s' % exc]
    if not (isinstance(source, str) and source.startswith('https://')):
        return False, ['release_download_source returned %r' % (source,)]
    return True, []


class VerifierCompatTests(unittest.TestCase):
    """Чистая Python-проверка API, который требует селектор."""

    def test_current_verifier_exposes_the_selector_api(self):
        ok, missing = _api_ok(load_module('hub_release_current_migration', 'vps/hub_release.py'))
        self.assertTrue(ok, 'missing/invalid: %s' % missing)

    def test_r9_verifier_misses_probe_and_release_download_source(self):
        ok, missing = _api_ok(load_module('hub_release_v125_r9_migration', 'tests/fixtures/hub_release_v125_r9.py'))
        self.assertFalse(ok)
        self.assertIn('probe', missing)
        self.assertIn('release_download_source', missing)

    def test_sentinel_verifier_is_compatible_but_distinct_from_reference(self):
        path = Path(tempfile.mkdtemp(prefix='owrt-sentinel-')) / 'hub_release.py'
        self.addCleanup(shutil.rmtree, path.parent, ignore_errors=True)
        path.write_text(COMPATIBLE_SENTINEL, encoding='utf-8')
        ok, missing = _api_ok(load_module('hub_release_sentinel', path.as_posix()))
        self.assertTrue(ok, 'missing/invalid: %s' % missing)
        self.assertNotEqual(COMPATIBLE_SENTINEL, CURRENT_VERIFIER)


class MigrateVerifierReplacementTests(unittest.TestCase):
    """End-to-end прогон ``do_migrate`` в POSIX-шелл на временном каталоге."""

    def setUp(self):
        self.shell = posix_shell()
        if not self.shell:
            self.skipTest('POSIX shell unavailable')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.app = root / 'app'
        self.app.mkdir()
        self.systemd = root / 'systemd'
        self.systemd.mkdir()
        self.key = (ROOT / 'vps/update-public-key.pem').read_bytes()

    def migrate_block(self):
        tail = INSTALL.split('check_selector_health() {', 1)[1].split('\ncase "${1:-install}" in', 1)[0]
        block = 'check_selector_health() {' + tail
        return (block
                .replace('/opt/owrt-remote', self.app.as_posix())
                .replace('/etc/systemd/system', self.systemd.as_posix()))

    def run_migrate(self, verifier_bytes, key_bytes):
        (self.app / 'hub_release.py').write_bytes(verifier_bytes)
        (self.app / 'update-public-key.pem').write_bytes(key_bytes)
        script = HARNESS_HEADER + self.migrate_block() + '\ncheck_selector_health() { return 0; }\ndo_migrate\n'
        env = shell_env()
        env['REPO_VPS'] = (ROOT / 'vps').as_posix()
        return subprocess.run(
            [self.shell], input=script, env=env, encoding='utf-8',
            capture_output=True, timeout=120,
        )

    def backups(self):
        return sorted(self.app.glob('hub_release.py.bak.*'))

    def test_old_verifier_without_probe_is_replaced_by_reference(self):
        result = self.run_migrate(R9_VERIFIER.encode('utf-8'), self.key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.app / 'hub_release.py').read_text(encoding='utf-8'), CURRENT_VERIFIER)

    def test_compatible_verifier_is_not_overwritten_and_not_backed_up(self):
        result = self.run_migrate(COMPATIBLE_SENTINEL.encode('utf-8'), self.key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.app / 'hub_release.py').read_text(encoding='utf-8'), COMPATIBLE_SENTINEL)
        self.assertEqual(self.backups(), [])

    def test_empty_verifier_is_replaced(self):
        result = self.run_migrate(b'', self.key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.app / 'hub_release.py').read_text(encoding='utf-8'), CURRENT_VERIFIER)

    def test_corrupted_verifier_is_replaced_with_backup(self):
        corrupted = b'this is not valid python, it must be replaced\n'
        result = self.run_migrate(corrupted, self.key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.app / 'hub_release.py').read_text(encoding='utf-8'), CURRENT_VERIFIER)
        self.assertEqual(self.backups()[0].read_bytes(), corrupted)

    def test_backup_holds_the_old_bytes_before_replacement(self):
        # Резервная копия обязана появиться до замены: её содержимое совпадает со
        # старым верификатором (r9), а установленный файл уже равен эталону.
        result = self.run_migrate(R9_VERIFIER.encode('utf-8'), self.key)
        self.assertEqual(result.returncode, 0, result.stderr)
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding='utf-8'), R9_VERIFIER)
        self.assertEqual((self.app / 'hub_release.py').read_text(encoding='utf-8'), CURRENT_VERIFIER)
        # Имя резервной копии — временная метка, а не исходный файл.
        self.assertTrue(backups[0].name.startswith('hub_release.py.bak.'))

    def test_valid_ed25519_key_is_not_replaced(self):
        result = self.run_migrate(R9_VERIFIER.encode('utf-8'), self.key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.app / 'update-public-key.pem').read_bytes(), self.key)


class ShellValidationTests(unittest.TestCase):
    """Синтаксис/компиляция/конфигурация, которые миграция обязана проходить."""

    def test_installer_shell_scripts_parse_in_a_posix_shell(self):
        shell = posix_shell()
        if not shell:
            self.skipTest('POSIX shell unavailable')
        for relative in ('vps/install.sh', 'vps/install-vps.sh', 'vps/enable-https.sh'):
            with self.subTest(relative=relative):
                result = subprocess.run([shell, '-n', str(ROOT / relative)],
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_verifier_and_selector_compile(self):
        for relative in ('vps/hub_release.py', 'vps/hub_selector.py'):
            with self.subTest(relative=relative):
                result = subprocess.run(
                    [sys.executable, '-m', 'py_compile', str(ROOT / relative)],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_selector_only_nginx_provisioner_runs_nginx_t(self):
        # nginx не ставится локально; контракт — enable-https.sh в selector-only
        # режиме обязан проверять конфигурацию через `nginx -t` (и до, и после
        # добавления маршрутов селектора), а configure_selector_nginx передаёт
        # OWRT_REMOTE_SELECTOR_ONLY=1.
        enable = (ROOT / 'vps/enable-https.sh').read_text(encoding='utf-8')
        self.assertIn('nginx -t', enable)
        self.assertIn('OWRT_REMOTE_SELECTOR_ONLY', enable)
        selector_only = enable.split('if [ "$SELECTOR_ONLY" = "1" ]; then', 1)[1].split('\nfi', 1)[0]
        self.assertIn('enable_selector_routes', selector_only)
        configure = INSTALL.split('configure_selector_nginx() {', 1)[1].split('\n}', 1)[0]
        self.assertIn('OWRT_REMOTE_SELECTOR_ONLY=1', configure)

    def test_current_verifier_validates_a_properly_signed_manifest(self):
        _prepend_git_bin_to_process_path()
        current = load_module('hub_release_manifest_migration', 'vps/hub_release.py')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        key = Ed25519PrivateKey.generate()
        key_path = Path(temp.name) / 'key.pem'
        key_path.write_bytes(key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        files = {name: ('data ' + name).encode() for name in ('owrt-remote-hub.py', 'mobile_api.py')}
        body = {
            'schema': 1,
            'sequence': 1,
            'files': {name: {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
                      for name, data in files.items()},
        }
        manifest = json.dumps(body, sort_keys=True).encode()
        info = current.verify(manifest, key.sign(manifest), str(key_path))
        self.assertEqual(set(info['files']), set(files))


class InstallVpsForwardingTests(unittest.TestCase):
    """vps/install-vps.sh обязан пробросить ``migrate`` в install.sh без изменений."""

    def test_legacy_entry_maps_migrate_as_a_first_class_subcommand(self):
        self.assertIn("''|install|configure|preflight|veil|migrate)", LEGACY_ENTRY)
        self.assertIn('SUBCOMMAND="$1"', LEGACY_ENTRY)
        self.assertIn('sh "$tmp" "$SUBCOMMAND"', LEGACY_ENTRY)

    def test_legacy_entry_runs_the_downloaded_installer_with_migrate(self):
        shell = posix_shell()
        if not shell:
            self.skipTest('POSIX shell unavailable')
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / 'bin'
            bin_dir.mkdir()
            # curl-заглушка пишет крошечный «install.sh», который печатает свой
            # первый аргумент; install-vps.sh обязан вызвать его как `migrate`.
            curl = bin_dir / 'curl'
            curl.write_text('#!/bin/sh\nprintf \'echo "SUBCOMMAND=$1"\\n\' > "$3"\n', encoding='utf-8')
            curl.chmod(0o755)
            env = shell_env()
            env['PATH'] = str(bin_dir) + os.pathsep + env.get('PATH', '')
            result = subprocess.run(
                [shell, str(ROOT / 'vps/install-vps.sh'), 'migrate'],
                env=env, encoding='utf-8', capture_output=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('SUBCOMMAND=migrate', result.stdout)


if __name__ == '__main__':
    unittest.main()
