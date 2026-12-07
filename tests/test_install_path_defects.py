"""Регрессии пути установки VPS, найденные приёмкой в VM (VM-ACCEPT §5-7).

Каждый дефект здесь закреплён проверкой, которая воспроизводится без VM:

* F1 — guard действующего HTTPS-vhost обязан видеть vhost за симлинком
  ``sites-enabled/…`` (``grep -r`` по симлинку не идёт);
* дубли nginx — установка не имеет права оставлять второй
  ``listen 80 default_server``, второй stream на 443 и второй блок на 9443;
* F3 — отчёт установщика не должен рапортовать «порт 80 не ответил», когда
  проверка шла до подъёма nginx;
* F5 — без доверенного сертификата reverse TLS юнит Xray не уходит в цикл
  рестартов, а падает один раз с внятным сообщением;
* F7 — если установщик трогает ufw, SSH открывается до включения firewall;
* F4 — чужой ``xray.service`` официального установщика не конкурирует с
  ``owrt-remote-xray``;
* D1 — без env режим TLS получает дефолт, а не падает под ``set -u``;
* D2 — ``render-xray`` получает сертификат reverse TLS и Reality-ключи, даже
  если они лежат только в drop-in и hub.env;
* D3 — порты TLS-терминатора и камуфляжа присвоены во всех режимах, поэтому
  `install` в managed (дефолт) не падает на шаге HTTPS;
* D4 — чужой ``xray.service`` маскируется симлинком на /dev/null с копией
  оригинала, а не через ``systemctl mask``, который не работает при готовом
  файле юнита;
* D5 — откат nginx не возвращает дубли из снапшота, а за прогон nginx
  стартует не больше двух раз (без ``stop`` и ``enable --now``);
* D6 — Reality-ключи генерируются после установки Xray, hub.env — после ключей;
* D7 — uninstall уносит /etc/owrt-remote (вернув чужой xray.service), а явное
  окружение сильнее hub.env от прошлой установки;
* D8 — разбор ``xray x25519`` принимает и «PrivateKey:»/«Password (PublicKey):»
  Xray 26.x, и прежние «Private key:»/«Public key:»;
* D10 — строка «Панель:» не печатает https://, когда HTTPS не включён;
* R13c — бинарник Xray нужен только для генерации Reality-ключей (явная пара
  из env/hub.env работает без Xray), а маска чужого xray.service записывается
  маркером /etc/owrt-remote/xray.service.mask, по которому uninstall снимает
  ровно нашу маску и не трогает админскую.
* D12 — uninstall закрывает в ufw порты текущей установки (их открывал
  установщик по hub.env), а не захардкоженный набор: в external это 8447, в
  none — порт панели (на приёмке в VM 8089). Порты читаются до
  ``rm -rf /etc/owrt-remote``, SSH-порт не закрывается никогда.
"""
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = (ROOT / 'vps/install.sh').read_text(encoding='utf-8')
HTTPS = (ROOT / 'vps/enable-https.sh').read_text(encoding='utf-8')
UNINSTALL = (ROOT / 'vps/uninstall-vps.sh').read_text(encoding='utf-8')
HUB = ROOT / 'vps/owrt-remote-hub.py'


def posix_shell():
    shell = shutil.which('sh')
    if shell:
        return shell
    if os.name == 'nt':
        candidate = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin/sh.exe'
        if candidate.is_file():
            return str(candidate)
    return None


SH = posix_shell()


def wsl_shell():
    """WSL даёт настоящие симлинки и Linux-grep там, где Windows их не умеет."""
    if os.name != 'nt' or not shutil.which('wsl'):
        return None
    try:
        result = subprocess.run(['wsl', '-e', 'sh', '-c', 'PATH=/usr/bin:/bin; export PATH; echo ok'],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return ['wsl', '-e', 'sh', '-s'] if result.returncode == 0 and 'ok' in result.stdout else None


WSL = wsl_shell() if SH else None


HEREDOC = re.compile(r"<<-?\s*'?([A-Za-z_][A-Za-z0-9_]*)'?")


def extract(source, *names):
    """Вытащить определения функций из sh-скрипта как есть.

    Закрывающая `}` функции ищется вне heredoc: внутри nginx-конфигов есть
    строки `}` в первой колонке, и простой regex обрезал бы функцию.
    """
    lines = source.splitlines()
    chunks = []
    for name in names:
        start = None
        for index, line in enumerate(lines):
            if line.startswith(name + '() {'):
                start = index
                break
        if start is None:
            raise AssertionError('функция не найдена: ' + name)
        heredoc = None
        index = start + 1
        while index < len(lines):
            line = lines[index]
            if heredoc is not None:
                if line.strip() == heredoc:
                    heredoc = None
                index += 1
                continue
            match = HEREDOC.search(line)
            if match:
                heredoc = match.group(1)
                index += 1
                continue
            if line == '}':
                break
            index += 1
        else:
            raise AssertionError('не закрыта функция: ' + name)
        chunks.append('\n'.join(lines[start:index + 1]) + '\n')
    return '\n'.join(chunks)


def retarget(code):
    """Перенаправить абсолютные пути в тестовый ROOT (без правки продукта)."""
    for prefix in ('/etc/nginx', '/var/www', '/etc/systemd', '/etc/xray',
                   '/etc/letsencrypt', '/run/owrt-remote-xray', '/opt/owrt-remote',
                   '/etc/owrt-remote'):
        code = code.replace(prefix, '"$ROOT' + prefix + '"')
    return code


PRELUDE = r'''
info() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
SUDO=""
ROOT=$(mktemp -d) || exit 3
trap 'rm -rf "$ROOT"' EXIT
'''

STUB_PRELUDE = r'''
mkdir -p "$ROOT/bin"
export ROOT
PATH="$ROOT/bin:$PATH"
export PATH
'''

STUB = r'''cat > "$ROOT/bin/{name}" <<'STUB'
#!/bin/sh
{body}
STUB
chmod +x "$ROOT/bin/{name}"
'''


def stub(name, body):
    return STUB.format(name=name, body=body)


def run(script, wsl=False, timeout=180):
    """Скрипт подаётся в stdin байтами: text=True на Windows превращает \\n
    в \\r\\n, а CRLF ломает и heredoc, и `export`."""
    if wsl:
        argv = WSL
        env = dict(os.environ)
    else:
        argv = [SH, '-s']
        env = dict(os.environ)
        env['PATH'] = str(Path(SH).parent) + os.pathsep + env.get('PATH', '')
    result = subprocess.run(argv, input=script.encode('utf-8'),
                            capture_output=True, env=env, timeout=timeout)
    return subprocess.CompletedProcess(
        result.args, result.returncode,
        result.stdout.decode('utf-8', 'replace'), result.stderr.decode('utf-8', 'replace'))


def value(output, key):
    match = re.search(r'(?m)^' + re.escape(key) + r'=(\S*)', output)
    return match.group(1).strip() if match else None


def line_value(output, key):
    """Значение с пробелами (лог вызовов, человекочитаемый статус)."""
    match = re.search(r'(?m)^' + re.escape(key) + r'=(.*)$', output)
    return match.group(1).strip() if match else None


def sh_quote(value):
    """Путь как один аргумент POSIX-шелла (в путях Windows пробелы и диск)."""
    return "'" + str(value).replace("'", "'\\''") + "'"


def shell_prelude():
    """Заголовок тестового скрипта: под WSL — чистый Linux PATH.

    Наследованный из Windows PATH под WSL подсунул бы `ln`/`readlink`/`grep`
    из Git for Windows и сломал симлинки, поэтому там PATH заменяется, а не
    дополняется.
    """
    if WSL:
        return ('PATH=/usr/bin:/bin:/usr/sbin:/sbin; export PATH\n'
                'info() { printf "%s\\n" "$*"; }\n'
                'warn() { printf "WARN: %s\\n" "$*" >&2; }\n'
                'die()  { printf "ERROR: %s\\n" "$*" >&2; exit 1; }\n'
                'SUDO=""\n'
                'ROOT=$(mktemp -d) || exit 3\n'
                "trap 'rm -rf \"$ROOT\"' EXIT\n")
    return PRELUDE


def strip_heredocs(source):
    """Строки скрипта вне heredoc: внутри пишутся конфиги и хуки, не команды."""
    kept = []
    heredoc = None
    for line in source.splitlines():
        if heredoc is not None:
            if line.strip() == heredoc:
                heredoc = None
            continue
        match = HEREDOC.search(line)
        if match:
            heredoc = match.group(1)
            continue
        kept.append(line)
    return kept


CLEAN_INSTALLER_ENV = r'''
# Чистая VM: ни одной переменной установщика в окружении.
for v in $(env | sed -n 's/^\(OWRT_REMOTE_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset HUB_CONFIRM AUTO_HTTPS RESET_LOGIN VPS_HOST 2>/dev/null
'''


class NginxLayoutTests(unittest.TestCase):
    """Дубли nginx: один владелец на каждый порт (VM-ACCEPT §6)."""

    def cleanup_script(self, reality_host):
        functions = retarget(extract(HTTPS, 'remove_stale_nginx_file', 'cleanup_stale_nginx_configs'))
        return (PRELUDE + '\nHTTP_PORT=80\nHTTPS_PORT=443\nPANEL_TLS_PORT=8444\n'
                'XRAY_LISTEN_PORT=8443\nCAMO_PORT=9443\nREALITY_HOST="%s"\n' % reality_host +
                '\nmkdir -p "$ROOT/etc/nginx/conf.d" "$ROOT/etc/nginx/sites-available" '
                '"$ROOT/etc/nginx/sites-enabled" "$ROOT/etc/nginx/modules-enabled" '
                '"$ROOT/etc/nginx/stream.d"\n' +
                # канонические файлы текущего установщика
                'printf "server {\\n\\tlisten 80 default_server;\\n}\\n" '
                '> "$ROOT/etc/nginx/sites-available/owrt-remote"\n'
                'ln -sf "$ROOT/etc/nginx/sites-available/owrt-remote" '
                '"$ROOT/etc/nginx/sites-enabled/owrt-remote"\n'
                'printf "server {\\n\\tlisten 127.0.0.1:9443 ssl;\\n}\\n" '
                '> "$ROOT/etc/nginx/conf.d/owrt-remote-status.conf"\n'
                'printf "stream {\\n\\tserver {\\n\\t\\tlisten 443;\\n\\t}\\n}\\n" '
                '> "$ROOT/etc/nginx/modules-enabled/99-owrt-remote-stream.conf"\n' +
                # дубли раннего установщика 201-1
                'printf "server {\\n\\tlisten 80 default_server;\\n}\\n" '
                '> "$ROOT/etc/nginx/conf.d/owrt-remote.conf"\n'
                'printf "stream {\\n\\tserver {\\n\\t\\tlisten 443;\\n\\t}\\n}\\n" '
                '> "$ROOT/etc/nginx/stream.d/owrt-remote.conf"\n'
                'printf "server {\\n\\tlisten 127.0.0.1:9443 ssl;\\n}\\n" '
                '> "$ROOT/etc/nginx/conf.d/status-camouflage.conf"\n' +
                functions + '\n' +
                r'''
has() { if [ -e "$1" ] || [ -L "$1" ]; then printf 'yes'; else printf 'no'; fi; }
cleanup_stale_nginx_configs
printf 'conf_d_legacy=%s\n' "$(has "$ROOT/etc/nginx/conf.d/owrt-remote.conf")"
printf 'stream_d_legacy=%s\n' "$(has "$ROOT/etc/nginx/stream.d/owrt-remote.conf")"
printf 'camouflage_legacy=%s\n' "$(has "$ROOT/etc/nginx/conf.d/status-camouflage.conf")"
printf 'canonical_vhost=%s\n' "$(has "$ROOT/etc/nginx/sites-enabled/owrt-remote")"
printf 'canonical_stream=%s\n' "$(has "$ROOT/etc/nginx/modules-enabled/99-owrt-remote-stream.conf")"
printf 'canonical_status=%s\n' "$(has "$ROOT/etc/nginx/conf.d/owrt-remote-status.conf")"
printf 'default_servers=%s\n' "$(cat "$ROOT"/etc/nginx/conf.d/*.conf "$ROOT"/etc/nginx/sites-enabled/* 2>/dev/null | grep -c 'default_server')"
printf 'stream_blocks=%s\n' "$(cat "$ROOT"/etc/nginx/conf.d/*.conf "$ROOT"/etc/nginx/modules-enabled/*.conf "$ROOT"/etc/nginx/stream.d/*.conf "$ROOT"/etc/nginx/sites-enabled/* 2>/dev/null | grep -c '^stream {')"
printf 'listen_9443=%s\n' "$(cat "$ROOT"/etc/nginx/conf.d/*.conf 2>/dev/null | grep -c 'listen 127.0.0.1:9443')"
''')

    def test_sni_mux_keeps_one_stream_and_one_camouflage_block(self):
        result = run(self.cleanup_script('status.example'))
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout
        self.assertEqual(value(output, 'conf_d_legacy'), 'no')
        self.assertEqual(value(output, 'stream_d_legacy'), 'no')
        self.assertEqual(value(output, 'camouflage_legacy'), 'no')
        self.assertEqual(value(output, 'canonical_vhost'), 'yes')
        self.assertEqual(value(output, 'canonical_stream'), 'yes')
        self.assertEqual(value(output, 'canonical_status'), 'yes')
        self.assertEqual(value(output, 'default_servers'), '1', output)
        self.assertEqual(value(output, 'stream_blocks'), '1', output)
        self.assertEqual(value(output, 'listen_9443'), '1', output)
        self.assertIn('Удалён устаревший конфиг nginx', output)

    def test_managed_mode_drops_stale_sni_mux_files(self):
        result = run(self.cleanup_script(''))
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout
        self.assertEqual(value(output, 'canonical_stream'), 'no', output)
        self.assertEqual(value(output, 'canonical_status'), 'no', output)
        self.assertEqual(value(output, 'stream_blocks'), '0', output)
        self.assertEqual(value(output, 'listen_9443'), '0', output)
        # 443/tcp снова принадлежит TLS-панели, а не stream-блоку
        self.assertEqual(value(output, 'canonical_vhost'), 'yes')

    @unittest.skipUnless(WSL or os.name != 'nt', 'нужны настоящие симлинки (WSL/NTFS-привилегия)')
    def test_guard_sees_https_vhost_behind_sites_enabled_symlink(self):
        """F1: `grep -r` симлинк не открывает, `-R` — открывает."""
        functions = retarget(extract(HTTPS, 'has_working_https_vhost'))
        script = (('PATH=/usr/bin:/bin:/usr/sbin:/sbin; export PATH\n' if WSL else PRELUDE) +
                  'ROOT=$(mktemp -d) || exit 3\ntrap \'rm -rf "$ROOT"\' EXIT\n' +
                  'SUDO=""\n' + functions + '\n' +
                  r'''
mkdir -p "$ROOT/etc/nginx/sites-available" "$ROOT/etc/nginx/sites-enabled" "$ROOT/etc/nginx/conf.d"
printf 'server {\n\tlisten 443 ssl;\n\tserver_name hub.example;\n}\n' > "$ROOT/etc/nginx/sites-available/owrt-remote"
ln -s "$ROOT/etc/nginx/sites-available/owrt-remote" "$ROOT/etc/nginx/sites-enabled/owrt-remote"
if has_working_https_vhost; then printf 'guard=found\n'; else printf 'guard=missed\n'; fi
rm -f "$ROOT/etc/nginx/sites-enabled/owrt-remote" "$ROOT/etc/nginx/sites-available/owrt-remote"
printf '# listen 443 ssl;\nserver { listen 80; }\n' > "$ROOT/etc/nginx/conf.d/owrt-remote.conf"
if has_working_https_vhost; then printf 'control=found\n'; else printf 'control=missed\n'; fi
''')
        result = run(script, wsl=bool(WSL))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'guard'), 'found', result.stdout)
        self.assertEqual(value(result.stdout, 'control'), 'missed', result.stdout)

    def test_written_vhosts_use_the_configured_ports(self):
        functions = retarget(extract(HTTPS, 'write_nginx_http_bootstrap_config'))
        script = (PRELUDE + '\nHTTP_PORT=8080\nACME_WEBROOT="$ROOT/state/acme-webroot"\n' +
                  functions + '\nmkdir -p "$ROOT/etc/nginx"\n' +
                  'write_nginx_http_bootstrap_config hub.example\n' +
                  r'''
cat "$ROOT/etc/nginx/sites-available/owrt-remote"
if [ -e "$ROOT/etc/nginx/sites-enabled/owrt-remote" ]; then printf 'enabled=yes\n'; else printf 'enabled=no\n'; fi
''')
        result = run(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('listen 8080 default_server;', result.stdout)
        self.assertIn('server_name hub.example _;', result.stdout)
        self.assertIn('enabled=yes', result.stdout)

    def test_source_uses_recursive_grep_and_cleans_before_guarding(self):
        self.assertIn('grep -REl', HTTPS)
        self.assertNotIn('grep -rEl', HTTPS)
        main = HTTPS.split('main() {', 1)[1]
        self.assertIn('Действующий HTTPS-vhost найден', main)
        self.assertLess(main.index('cleanup_stale_nginx_configs'),
                        main.index('if has_working_https_vhost; then'))
        self.assertLess(main.index('install_nginx'), main.index('cleanup_stale_nginx_configs'))
        # проверка рантайма, а не только nginx -t
        self.assertIn('verify_nginx_runtime', main)
        self.assertLess(main.index('verify_nginx_runtime'), main.index('HTTPS_FINAL_OK=1'))


class WebEntryReportTests(unittest.TestCase):
    """F3: отчёт о публичном входе строится на измеренных кодах ответа."""

    def web_entry_script(self, http_code, https_code):
        functions = extract(INSTALL, 'check_web_entry')
        return (PRELUDE + STUB_PRELUDE +
                stub('curl', '\ncase "$*" in\n  *http://*) printf %s "' + http_code + '" ;;\n'
                              '  *https://*) printf %s "' + https_code + '" ;;\n  *) printf %s "000" ;;\nesac') +
                '\nOWRT_REMOTE_TLS_MODE=managed\nHTTPS_OK=1\nOWRT_REMOTE_DOMAIN=hub.example\n'
                'OWRT_REMOTE_HTTP_PORT=80\nOWRT_REMOTE_HTTPS_PORT=443\nOWRT_REMOTE_PORT=8088\n' +
                functions + '\ncheck_web_entry\n' +
                'printf "state=%s http=%s https=%s\\n" "$WEB_ENTRY_STATE" "$WEB_ENTRY_HTTP" "$WEB_ENTRY_HTTPS"\n')

    def test_working_entry_is_reported_as_ok(self):
        result = run(self.web_entry_script('301', '200'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'state'), 'ok', result.stdout)

    def test_broken_entry_is_reported_as_failed(self):
        result = run(self.web_entry_script('000', '000'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'state'), 'failed', result.stdout)

    def test_missing_https_is_not_reported_as_port_80_failure(self):
        functions = extract(INSTALL, 'check_web_entry')
        result = run(PRELUDE + 'OWRT_REMOTE_TLS_MODE=managed\nHTTPS_OK=0\nOWRT_REMOTE_DOMAIN=hub.example\n' +
                     'OWRT_REMOTE_HTTP_PORT=80\nOWRT_REMOTE_HTTPS_PORT=443\n' + functions +
                     '\ncheck_web_entry\nprintf "state=%s\\n" "$WEB_ENTRY_STATE"\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'state'), 'https-not-configured')

    def test_report_prints_only_measured_facts(self):
        functions = extract(INSTALL, 'print_result')
        common = (PRELUDE + 'APP_NAME="OWRT Hub"\nINSTALLER_VERSION="201-2"\nTLS_MODE=managed\n'
                  'OWRT_REMOTE_TLS_MODE=managed\nOWRT_REMOTE_DOMAIN=hub.example\nOWRT_REMOTE_CAMO_DOMAIN=\n'
                  'OWRT_REMOTE_PORT=8088\nOWRT_REMOTE_BIND=127.0.0.1\nOWRT_REMOTE_HTTP_PORT=80\n'
                  'OWRT_REMOTE_HTTPS_PORT=443\nOWRT_REMOTE_VLESS_PUBLIC_PORT=8445\nHUB_ENV=/etc/owrt-remote/hub.env\n'
                  'HUB_LOGIN=admin\nHUB_PASSWORD=secret\nHTTPS_OK=1\n' + functions)
        ok = run(common + '\nWEB_ENTRY_STATE=ok\nWEB_ENTRY_HTTP=301\nWEB_ENTRY_HTTPS=200\n'
                 'XRAY_STATE=active\nUFW_STATE=active\nprint_result\n')
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn('http :80 -> 301', ok.stdout)
        self.assertNotIn('не ответил', ok.stdout)
        self.assertIn('Xray reverse: active', ok.stdout)
        self.assertIn('UFW: active', ok.stdout)
        # Ложная тревога установщика формулировалась именно так.
        failed = run(common + '\nWEB_ENTRY_STATE=failed\nWEB_ENTRY_HTTP=000\nWEB_ENTRY_HTTPS=000\nprint_result\n')
        self.assertIn('не отвечает как ожидалось', failed.stdout + failed.stderr)
        skipped = run(common + '\nWEB_ENTRY_STATE=https-not-configured\nHTTPS_OK=0\nprint_result\n')
        self.assertIn('HTTPS не включён', skipped.stdout)

    def test_order_probe_runs_after_nginx_is_up(self):
        install_body = INSTALL.split('do_install() {', 1)[1]
        self.assertLess(install_body.index('enable_https'),
                        install_body.index('check_web_entry'))
        self.assertLess(install_body.index('check_web_entry'),
                        install_body.index('open_firewall'))
        # проба порта 80 из check_hub убрана: она шла до установки nginx
        check_hub = INSTALL.split('check_hub() {', 1)[1].split('\n}\n', 1)[0]
        self.assertNotIn('127.0.0.1/health', check_hub)
        self.assertNotIn('HUB_PORT80_OK', INSTALL)


class XrayWithoutCertificateTests(unittest.TestCase):
    """F5: чистое падение без цикла рестартов."""

    def prepare_script(self):
        match = re.search(r"prepare-xray-runtime\.py >/dev/null <<'PY'\n(.*?)\nPY\n", INSTALL, re.S)
        self.assertIsNotNone(match, 'prepare-xray-runtime.py не найден в install.sh')
        return match.group(1)

    def run_prepare(self, config, runtime):
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / 'prepare.py'
            script.write_text(self.prepare_script(), encoding='utf-8')
            env = dict(os.environ)
            env['OWRT_REMOTE_XRAY_CONFIG'] = str(config)
            env['OWRT_REMOTE_XRAY_RUNTIME'] = str(runtime)
            return subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                                  env=env, timeout=60)

    def test_missing_config_fails_once_with_a_readable_message(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary) / 'run/owrt-remote.json'
            result = self.run_prepare(Path(temporary) / 'absent.json', runtime)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('OWRT-XRAY-CONFIG', result.stderr)
            self.assertIn('render-xray', result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            self.assertFalse(runtime.exists())

    def test_missing_certificate_names_the_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            certificate = Path(temporary) / 'tls/fullchain.pem'
            config = Path(temporary) / 'owrt-remote.json'
            config.write_text(
                '{"inbounds": [{"protocol": "vless", "streamSettings": {"tlsSettings": '
                '{"certificates": [{"certificateFile": "%s", "keyFile": "%s"}]}}}]}'
                % (certificate.as_posix(), certificate.as_posix()), encoding='utf-8')
            result = self.run_prepare(config, Path(temporary) / 'run/owrt-remote.json')
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('fullchain.pem', result.stderr)
            self.assertIn('OWRT_REMOTE_REVERSE_TLS_CERT', result.stderr)
            self.assertNotIn('Traceback', result.stderr)

    def test_invalid_json_is_a_clean_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / 'owrt-remote.json'
            config.write_text('{not json', encoding='utf-8')
            result = self.run_prepare(config, Path(temporary) / 'run/owrt-remote.json')
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('OWRT-XRAY-CONFIG', result.stderr)
            self.assertNotIn('Traceback', result.stderr)

    def test_unit_is_skipped_without_config_and_does_not_loop(self):
        unit = INSTALL.split('${OWRT_REMOTE_XRAY_SERVICE}.service" >/dev/null <<EOF', 1)[1].split('\nEOF', 1)[0]
        self.assertIn('ConditionPathExists=$OWRT_REMOTE_XRAY_CONFIG', unit)
        self.assertIn('StartLimitBurst=3', unit)
        self.assertIn('StartLimitIntervalSec=60', unit)
        self.assertIn('RestartPreventExitStatus=2', unit)
        # принятое приёмкой поведение не изменилось
        self.assertIn('User=xray', unit)
        self.assertIn('Group=xray', unit)
        self.assertIn('CapabilityBoundingSet=', unit)
        self.assertIn('AmbientCapabilities=', unit)
        self.assertIn('ProtectSystem=strict', unit)
        self.assertIn('RuntimeDirectoryMode=0700', unit)

    def test_installer_renders_xray_only_with_trusted_certificate(self):
        start_xray = INSTALL.split('start_xray() {', 1)[1].split('\n}\n', 1)[0]
        self.assertIn('reverse_tls_ready', start_xray)
        self.assertIn('render-xray', INSTALL)
        self.assertIn('render-xray', start_xray)
        self.assertIn('run -test', start_xray)
        ready = INSTALL.split('reverse_tls_ready() {', 1)[1].split('\n}\n', 1)[0]
        self.assertIn('transport_value', ready)
        self.assertIn('OWRT_REMOTE_REVERSE_TLS_CERT', ready)
        install_body = INSTALL.split('do_install() {', 1)[1]
        self.assertLess(install_body.index('start_xray'),
                        install_body.index('open_firewall'))

    def test_certificate_renewal_starts_the_skipped_unit(self):
        hook = HTTPS.split("renewal-hooks/deploy/owrt-remote-restart.sh >/dev/null <<'EOF'", 1)[1].split('\nEOF', 1)[0]
        self.assertIn('systemctl start owrt-remote-xray', hook)
        self.assertIn('/etc/xray/owrt-remote.json', hook)


class FirewallTests(unittest.TestCase):
    """F7: SSH открывается до включения ufw."""

    def firewall_script(self, mode='auto', sshd_output='port 2222'):
        functions = extract(INSTALL, 'ssh_listen_ports', 'open_firewall')
        return (PRELUDE + STUB_PRELUDE +
                stub('ufw', '\nprintf "%s\\n" "$*" >> "$ROOT/ufw.log"\n'
                            'case "$1" in\n'
                            '  status) if [ -e "$ROOT/ufw.enabled" ]; then printf "Status: active\\n"; '
                            'else printf "Status: inactive\\n"; fi ;;\n'
                            '  --force) : > "$ROOT/ufw.enabled" ;;\n'
                            '  *) : ;;\nesac\nexit 0') +
                (stub('sshd', '\nprintf "%s\\n" "' + sshd_output + '"\nexit 0') if sshd_output else '') +
                '\nOWRT_REMOTE_UFW=' + mode + '\nOWRT_REMOTE_TLS_MODE=managed\n'
                'OWRT_REMOTE_HTTP_PORT=80\nOWRT_REMOTE_HTTPS_PORT=443\n'
                'OWRT_REMOTE_VLESS_PUBLIC_PORT=8445\nOWRT_REMOTE_PORT=8088\n'
                'HUB_DIR="$ROOT/absent"\n' + functions +
                '\nopen_firewall\nprintf "ufw_state=%s\\n" "${UFW_STATE:-}"\n'
                'printf "calls=%s\\n" "$(cat "$ROOT/ufw.log" 2>/dev/null | tr "\\n" "|")"\n')

    def test_none_only_opens_panel_port_for_explicit_external_bind(self):
        for bind, expected in [('127.0.0.1', False), ('0.0.0.0', True)]:
            with self.subTest(bind=bind):
                script = self.firewall_script().replace(
                    'OWRT_REMOTE_TLS_MODE=managed',
                    'OWRT_REMOTE_TLS_MODE=none\nOWRT_REMOTE_BIND=' + bind,
                )
                result = run(script)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual('allow 8088/tcp' in result.stdout, expected)

    def test_ssh_is_opened_before_firewall_is_enabled(self):
        result = run(self.firewall_script())
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = line_value(result.stdout, 'calls')
        self.assertTrue(calls, result.stdout)
        self.assertIn('allow 2222/tcp', calls)
        self.assertIn('--force enable', calls)
        self.assertLess(calls.index('allow 2222/tcp'), calls.index('--force enable'),
                        'SSH обязан быть открыт до ufw --force enable')
        self.assertEqual(line_value(result.stdout, 'ufw_state'), 'active', result.stdout)

    def test_active_firewall_is_not_reenabled(self):
        # включённый firewall: маркер уже есть, повторный enable не нужен
        script = self.firewall_script().replace(
            '\nopen_firewall\n', '\n: > "$ROOT/ufw.enabled"\nopen_firewall\n')
        result = run(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = line_value(result.stdout, 'calls')
        self.assertIn('allow 2222/tcp', calls)
        self.assertNotIn('--force enable', calls)

    def test_opted_out_installer_does_not_touch_ufw_at_all(self):
        result = run(self.firewall_script(mode='off'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(line_value(result.stdout, 'calls'), '', result.stdout)
        self.assertIn('OWRT_REMOTE_UFW=off', result.stdout + result.stderr)
        self.assertIn('ufw allow 22/tcp', result.stderr)

    def test_keep_mode_leaves_a_disabled_firewall_disabled(self):
        result = run(self.firewall_script(mode='keep'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('--force enable', line_value(result.stdout, 'calls') or '')
        self.assertIn('OWRT_REMOTE_UFW=keep', line_value(result.stdout, 'ufw_state') or '')

    def test_ufw_allow_rules_never_hide_the_ssh_port(self):
        # Пустой ответ sshd → консервативный дефолт 22, а не «ничего».
        result = run(self.firewall_script(sshd_output=''))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('allow 22/tcp', line_value(result.stdout, 'calls') or '')

    def test_reverse_firewall_keeps_opening_only_the_actual_port(self):
        # Принятое приёмкой поведение: установщик зовёт штатный
        # `reverse-firewall --apply`, который открывает только порт из
        # /etc/xray/owrt-remote.json (8445 по умолчанию), а не 8088.
        firewall = INSTALL.split('open_firewall() {', 1)[1].split('\n}\n', 1)[0]
        self.assertIn('reverse-firewall --apply', firewall)
        self.assertNotIn('ufw allow "${OWRT_REMOTE_PORT}/tcp"', firewall.split('managed|sni-mux', 1)[0])


@unittest.skipUnless(WSL or os.name != 'nt', 'нужны настоящие симлинки (WSL или Linux)')
class ForeignXrayUnitTests(unittest.TestCase):
    """F4/D4: чужой xray.service маскируется симлинком на /dev/null.

    ``systemctl mask`` отказывается маскировать юнит, который официальный
    установщик XTLS положил обычным файлом в /etc/systemd/system:
    «Failed to mask unit: File ... already exists». Прежний тест этого не
    видел, потому что стаб systemctl всегда отвечал 0 на mask, а установщик
    считал успехом сам вызов, а не факт маскировки (VM-ACCEPT D4).
    """

    MASK_BY_LINK = '$SUDO ln -sf /dev/null "$unit" 2>/dev/null'

    def systemctl_stub(self, cat_rc=0):
        # Стаб ведёт себя как настоящий systemctl: mask падает, если файл
        # юнита уже существует.
        return r'''
printf '%s\n' "$*" >> "$ROOT/systemctl.log"
if [ "$1" = cat ]; then exit CAT_RC; fi
if [ "$1" = mask ]; then
	if [ -e "$ROOT/etc/systemd/system/xray.service" ]; then
		printf 'Failed to mask unit: File %s already exists.\n' \
			"$ROOT/etc/systemd/system/xray.service" >&2
		exit 1
	fi
	mkdir -p "$ROOT/etc/systemd/system"
	ln -sf /dev/null "$ROOT/etc/systemd/system/xray.service"
	exit 0
fi
exit 0
'''.replace('CAT_RC', str(cat_rc))

    UNITS = {
        'regular': ('mkdir -p "$ROOT/etc/systemd/system"\n'
                    'printf "[Unit]\\nDescription=foreign\\n" '
                    '> "$ROOT/etc/systemd/system/xray.service"\n'),
        'package': ('mkdir -p "$ROOT/etc/systemd/system" "$ROOT/lib/systemd/system"\n'
                    'printf "[Unit]\\nDescription=packaged\\n" '
                    '> "$ROOT/lib/systemd/system/xray.service"\n'
                    'ln -s "$ROOT/lib/systemd/system/xray.service" '
                    '"$ROOT/etc/systemd/system/xray.service"\n'),
        'absent': '',
    }

    def take_over_script(self, mode, cat_rc=0, unit='regular', systemctl_mask=False):
        functions = retarget(extract(INSTALL, 'take_over_foreign_xray_unit'))
        if systemctl_mask:
            # До-фиксовое поведение: успех маскировки = код возврата
            # `systemctl mask`, а не состояние файла юнита.
            self.assertIn(self.MASK_BY_LINK, functions)
            functions = functions.replace(
                self.MASK_BY_LINK, '$SUDO systemctl mask xray >/dev/null 2>&1')
        probes = r'''
unit="$ROOT/etc/systemd/system/xray.service"
printf 'is_link=%s\n' "$(if [ -L "$unit" ]; then printf yes; else printf no; fi)"
printf 'mask_target=%s\n' "$(readlink "$unit" 2>/dev/null || true)"
printf 'backup=%s\n' "$(if [ -s "$ROOT/etc/owrt-remote/xray.service.foreign" ]; then printf yes; else printf no; fi)"
printf 'backup_first_line=%s\n' "$(sed -n 1p "$ROOT/etc/owrt-remote/xray.service.foreign" 2>/dev/null || true)"
printf 'unit_mode=%s\n' "$(stat -c %a "$ROOT/etc/owrt-remote/xray.service.foreign" 2>/dev/null || true)"
printf 'marker=%s\n' "$(if [ -s "$ROOT/etc/owrt-remote/xray.service.mask" ]; then printf yes; else printf no; fi)"
printf 'marker_unit=%s\n' "$(sed -n 's/^unit=//p' "$ROOT/etc/owrt-remote/xray.service.mask" 2>/dev/null || true)"
printf 'marker_copy=%s\n' "$(sed -n 's/^copy=//p' "$ROOT/etc/owrt-remote/xray.service.mask" 2>/dev/null || true)"
printf 'calls=%s\n' "$(cat "$ROOT/systemctl.log" 2>/dev/null | tr '\n' '|')"
'''
        script = (shell_prelude() + STUB_PRELUDE +
                  stub('systemctl', self.systemctl_stub(cat_rc)) +
                  'OWRT_REMOTE_XRAY_MODE=' + mode + '\n'
                  'OWRT_REMOTE_XRAY_SERVICE=owrt-remote-xray\n' +
                  self.UNITS[unit] + functions +
                  '\ntake_over_foreign_xray_unit\n' + probes)
        return run(script, wsl=bool(WSL))

    def test_managed_mode_masks_the_foreign_unit_with_a_dev_null_symlink(self):
        result = self.take_over_script('managed')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = line_value(result.stdout, 'calls')
        self.assertIn('disable --now xray', calls)
        self.assertLess(calls.index('disable --now xray'), calls.index('daemon-reload'))
        # Факт маскировки, а не код возврата чужой команды.
        self.assertEqual(value(result.stdout, 'is_link'), 'yes', result.stdout)
        self.assertEqual(value(result.stdout, 'mask_target'), '/dev/null', result.stdout)
        self.assertIn('daemon-reload', calls)

    def test_foreign_unit_original_is_saved_and_restore_is_printed(self):
        result = self.take_over_script('managed', unit='regular')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'backup'), 'yes', result.stdout)
        self.assertEqual(value(result.stdout, 'backup_first_line'), '[Unit]', result.stdout)
        self.assertEqual(value(result.stdout, 'unit_mode'), '644', result.stdout)
        # Без копии возвращать нечего: `systemctl unmask` удаляет только линк.
        self.assertIn('sudo cp', result.stdout)
        self.assertIn('systemctl daemon-reload', result.stdout)
        self.assertIn('sudo rm -f', result.stdout)
        self.assertIn('systemctl enable --now xray', result.stdout)

    def test_package_unit_symlink_is_masked_without_a_copy(self):
        # Пакетный юнит живёт в /lib/systemd/system: копия не нужна, файл
        # восстановится из пакета, а маска всё равно по /etc/systemd/system.
        result = self.take_over_script('managed', unit='package')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'is_link'), 'yes', result.stdout)
        self.assertEqual(value(result.stdout, 'mask_target'), '/dev/null', result.stdout)
        self.assertEqual(value(result.stdout, 'backup'), 'no', result.stdout)
        self.assertNotIn('sudo cp', result.stdout)

    def test_mask_marker_records_the_unit_and_the_copy(self):
        # R13c: маркер — единственный способ для uninstall отличить нашу маску
        # от админской и узнать, есть ли копия оригинала.
        result = self.take_over_script('managed', unit='regular')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'marker'), 'yes', result.stdout)
        self.assertTrue(value(result.stdout, 'marker_unit').endswith(
            '/etc/systemd/system/xray.service'), result.stdout)
        self.assertEqual(value(result.stdout, 'marker_copy'), '1', result.stdout)

    def test_package_unit_marker_does_not_claim_a_copy(self):
        result = self.take_over_script('managed', unit='package')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'marker'), 'yes', result.stdout)
        self.assertEqual(value(result.stdout, 'marker_copy'), '0', result.stdout)

    def test_stub_systemctl_refuses_to_mask_an_existing_file(self):
        """Честность стаба: он повторяет поведение systemd из VM-ACCEPT."""
        script = (shell_prelude() + STUB_PRELUDE +
                  stub('systemctl', self.systemctl_stub()) +
                  'mkdir -p "$ROOT/etc/systemd/system"\n'
                  'printf "[Unit]\\n" > "$ROOT/etc/systemd/system/xray.service"\n'
                  'systemctl mask xray 2>/dev/null\nprintf "direct_mask_rc=%s\\n" "$?"\n')
        result = run(script, wsl=bool(WSL))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'direct_mask_rc'), '1', result.stdout)

    def test_negative_control_systemctl_mask_does_not_mask_an_existing_file(self):
        # Негативный контроль: те же утверждения на до-фиксовом теле
        # (успех = код возврата `systemctl mask`) краснеют.
        result = self.take_over_script('managed', systemctl_mask=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'is_link'), 'no', result.stdout)
        self.assertEqual(value(result.stdout, 'mask_target'), '', result.stdout)
        # Причина видна в stderr: маскировки нет, юнит остался обычным файлом.
        self.assertIn('не смог замаскировать', result.stderr)
        self.assertIn('mask xray', line_value(result.stdout, 'calls'))

    def test_reuse_mode_leaves_the_foreign_unit_alone(self):
        result = self.take_over_script('reuse')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'calls'), '')
        self.assertEqual(value(result.stdout, 'is_link'), 'no', result.stdout)

    def test_absent_unit_is_not_touched(self):
        result = self.take_over_script('managed', cat_rc=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = line_value(result.stdout, 'calls') or ''
        self.assertNotIn('mask', calls)
        self.assertNotIn('disable', calls)
        self.assertEqual(value(result.stdout, 'is_link'), 'no', result.stdout)

    def test_installer_calls_take_over_only_for_managed_mode(self):
        block = INSTALL.split('install_xray() {', 1)[1].split('\n}\n', 1)[0]
        managed = block.split('managed)', 1)[1]
        self.assertIn('take_over_foreign_xray_unit', managed)
        reuse = block.split('reuse)', 1)[1].split('managed)', 1)[0]
        self.assertNotIn('take_over_foreign_xray_unit', reuse)
        self.assertIn('чужой xray.service', reuse)


class UninstallTests(unittest.TestCase):
    def test_uninstall_removes_every_nginx_config_the_installer_writes(self):
        for name in ('/etc/nginx/conf.d/owrt-remote-map.conf',
                     '/etc/nginx/conf.d/owrt-remote-status.conf',
                     '/etc/nginx/modules-enabled/99-owrt-remote-stream.conf',
                     '/etc/nginx/conf.d/owrt-remote.conf',
                     '/etc/nginx/stream.d/owrt-remote.conf',
                     '/etc/nginx/conf.d/status-camouflage.conf',
                     '/etc/nginx/sites-enabled/owrt-remote',
                     '/etc/nginx/sites-available/owrt-remote'):
            self.assertIn(name, UNINSTALL, name)


class ModeDefaultUnderSetUTests(unittest.TestCase):
    """D1: без env режим TLS получает дефолт, а не падает под `set -u`.

    Приёмка в VM воспроизвела на чистой машине:

        sh vps/install.sh preflight
        vps/install.sh: 132: OWRT_REMOTE_TLS_MODE: parameter not set   (rc=2)

    Дефолт в `case "${OWRT_REMOTE_TLS_MODE:-managed}"` выбирал ветку, но самой
    переменной не присваивал, а следующие строки читали её без `:-`.
    """

    DEFAULT_LINE = '\tOWRT_REMOTE_TLS_MODE="${OWRT_REMOTE_TLS_MODE:-managed}"\n'

    def install_copy(self, temporary, *, with_default=True):
        """Настоящий install.sh с единственной правкой — путём hub.env.

        Боевой ``/etc/owrt-remote/hub.env`` на машине проверки может
        существовать, поэтому прогон изолирован от него; остальной текст
        скрипта не меняется.
        """
        source = INSTALL
        needle = 'HUB_ENV="/etc/owrt-remote/hub.env"'
        self.assertIn(needle, source)
        source = source.replace(
            needle, 'HUB_ENV="%s"' % (Path(temporary) / 'absent-hub.env').as_posix())
        if not with_default:
            self.assertIn(self.DEFAULT_LINE, source)
            source = source.replace(self.DEFAULT_LINE,
                                    '\t# до фикса режим здесь не присваивался\n')
        path = Path(temporary) / 'install.sh'
        # bytes: text-режим на Windows превратил бы \n в \r\n и сломал скрипт
        path.write_bytes(source.encode('utf-8'))
        return path

    def run_preflight(self, temporary, *, with_default=True):
        install = self.install_copy(temporary, with_default=with_default)
        script = (PRELUDE + STUB_PRELUDE +
                  stub('sudo', 'exec "$@"') +
                  stub('ss', 'exit 0') +
                  CLEAN_INSTALLER_ENV +
                  '\nsh ' + sh_quote(install) + ' preflight\n')
        return run(script)

    def test_preflight_without_env_uses_the_managed_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = self.run_preflight(temporary)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Префлайт портов: OK (режим managed)', result.stdout)
        self.assertNotIn('parameter not set', result.stderr)
        self.assertNotIn('unbound variable', result.stderr)

    def test_negative_control_without_the_default_dies_on_the_mode_read(self):
        # Негативный контроль: та же копия без присваивания дефолта — ровно тот
        # отказ, который воспроизвела приёмка.
        with tempfile.TemporaryDirectory() as temporary:
            result = self.run_preflight(temporary, with_default=False)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertRegex(result.stderr,
                         r'OWRT_REMOTE_TLS_MODE: (parameter not set|unbound variable)')

    def test_non_interactive_install_configuration_phase_survives_set_u(self):
        """`HUB_CONFIRM=1 install` без TLS_MODE: мастер → префлайт → hub.env.

        Сама установка пакетов здесь не нужна: падало до неё, на первой же
        подстановке дефолтов режима.
        """
        functions = retarget(extract(
            INSTALL, 'prompt', 'configure_wizard', 'apply_mode_defaults',
            'check_tls_port_compatibility', 'port_conflict', 'check_port',
            'preflight', 'write_hub_env'))
        script = (PRELUDE + STUB_PRELUDE + stub('ss', 'exit 0') +
                  'set -u\nSUDO=""\n' +
                  'INSTALLER_VERSION=201-2\n'
                  'STATE_DIR=/var/lib/owrt-remote\n'
                  'HUB_ENV="$ROOT/etc/owrt-remote/hub.env"\n'
                  'HUB_CONFIRM=1\nOWRT_REMOTE_UFW=auto\n' +
                  functions +
                  '\nconfigure_wizard\npreflight\nwrite_hub_env\n' +
                  'grep -E "^OWRT_REMOTE_TLS_MODE=" "$HUB_ENV"\n')
        result = run(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'OWRT_REMOTE_TLS_MODE'), 'managed',
                         result.stdout)
        self.assertIn('Префлайт портов: OK (режим managed)', result.stdout)

    def test_mode_is_assigned_before_the_first_bare_read(self):
        body = INSTALL.split('apply_mode_defaults() {', 1)[1].split('\n}\n', 1)[0]
        self.assertLess(body.index(self.DEFAULT_LINE.strip()),
                        body.index('case "$OWRT_REMOTE_TLS_MODE" in'))
        # Ни один case внутри функции больше не подставляет `:-managed`.
        for chunk in body.split('\n')[1:]:
            if 'case ' in chunk:
                self.assertNotIn('${OWRT_REMOTE_TLS_MODE:-', chunk)


class SniMuxWizardTests(unittest.TestCase):
    def test_noninteractive_address_validation(self):
        functions = extract(INSTALL, 'apply_mode_defaults', 'configure_wizard')
        for mode, panel, reality, accepted in [
            ('sni-mux', 'hub.example.com', 'cover.example.com', True),
            ('sni-mux', '192.0.2.10', 'cover.example.com', False),
            ('sni-mux', 'hub', 'cover.example.com', False),
            ('sni-mux', 'hub..example.com', 'cover.example.com', False),
            ('sni-mux', 'hub.example.com', '192.0.2.10', False),
            ('sni-mux', 'hub.example.com', 'hub.example.com', False),
            ('managed', '192.0.2.10', '', True),
        ]:
            with self.subTest(mode=mode, panel=panel, reality=reality):
                result = run(PRELUDE + functions +
                             f'\nHUB_CONFIRM=1\nOWRT_REMOTE_TLS_MODE={mode}\n'
                             f'OWRT_REMOTE_DOMAIN={panel}\nOWRT_REMOTE_CAMO_DOMAIN={reality}\n'
                             'configure_wizard\n')
                self.assertEqual(result.returncode == 0, accepted,
                                 result.stdout + result.stderr)


class HubEnvModeTests(unittest.TestCase):
    """Режим попадает в hub.env значением, а не пустой строкой."""

    EXPECTED = {
        'managed': {'BIND': '127.0.0.1', 'XRAY_LISTEN_PORT': '8445',
                    'HTTP_PORT': '80', 'HTTPS_PORT': '443',
                    'PANEL_TLS_PORT': '8444', 'REALITY_CAMO_PORT': '9443'},
        'sni-mux': {'BIND': '127.0.0.1', 'XRAY_LISTEN_PORT': '8443',
                    'HTTP_PORT': '80', 'HTTPS_PORT': '443',
                    'PANEL_TLS_PORT': '8444', 'REALITY_CAMO_PORT': '9443'},
        'external': {'BIND': '127.0.0.1', 'XRAY_LISTEN_PORT': '8447',
                     'HTTP_PORT': '', 'HTTPS_PORT': '',
                     'PANEL_TLS_PORT': '8444', 'REALITY_CAMO_PORT': '9443'},
        'none': {'BIND': '127.0.0.1', 'XRAY_LISTEN_PORT': '8445',
                 'HTTP_PORT': '', 'HTTPS_PORT': '',
                 'PANEL_TLS_PORT': '8444', 'REALITY_CAMO_PORT': '9443'},
    }

    KEYS = ('OWRT_REMOTE_TLS_MODE', 'OWRT_REMOTE_BIND', 'OWRT_REMOTE_PORT',
            'OWRT_REMOTE_XRAY_LISTEN_PORT', 'OWRT_REMOTE_HTTP_PORT',
            'OWRT_REMOTE_HTTPS_PORT', 'OWRT_REMOTE_PANEL_TLS_PORT',
            'OWRT_REMOTE_REALITY_CAMO_PORT')

    def run_mode(self, mode):
        functions = retarget(extract(INSTALL, 'apply_mode_defaults', 'write_hub_env'))
        return run(PRELUDE + 'SUDO=""\nOWRT_REMOTE_UFW=auto\n' +
                   'HUB_ENV="$ROOT/etc/owrt-remote/hub.env"\n' +
                   'OWRT_REMOTE_TLS_MODE=' + mode + '\n' + functions +
                   '\napply_mode_defaults\nwrite_hub_env\n' +
                   'grep -E "^(' + '|'.join(self.KEYS) + ')=" "$HUB_ENV"\n')

    def test_every_mode_is_written_to_hub_env(self):
        for mode, expected in self.EXPECTED.items():
            with self.subTest(mode=mode):
                result = self.run_mode(mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn('parameter not set', result.stderr)
                self.assertNotIn('unbound variable', result.stderr)
                self.assertEqual(value(result.stdout, 'OWRT_REMOTE_TLS_MODE'), mode,
                                 result.stdout)
                self.assertNotIn('\nOWRT_REMOTE_TLS_MODE=\n', '\n' + result.stdout)
                self.assertEqual(value(result.stdout, 'OWRT_REMOTE_PORT'), '8088',
                                 result.stdout)
                self.assertEqual(value(result.stdout, 'OWRT_REMOTE_BIND'),
                                 expected['BIND'], result.stdout)
                self.assertEqual(value(result.stdout, 'OWRT_REMOTE_XRAY_LISTEN_PORT'),
                                 expected['XRAY_LISTEN_PORT'], result.stdout)
                self.assertEqual(value(result.stdout, 'OWRT_REMOTE_HTTP_PORT'),
                                 expected['HTTP_PORT'], result.stdout)
                self.assertEqual(value(result.stdout, 'OWRT_REMOTE_HTTPS_PORT'),
                                 expected['HTTPS_PORT'], result.stdout)
                self.assertEqual(value(result.stdout, 'OWRT_REMOTE_PANEL_TLS_PORT'),
                                 expected['PANEL_TLS_PORT'], result.stdout)
                self.assertEqual(value(result.stdout, 'OWRT_REMOTE_REALITY_CAMO_PORT'),
                                 expected['REALITY_CAMO_PORT'], result.stdout)


class RenderXrayEnvTests(unittest.TestCase):
    """D2: render-xray получает сертификат reverse TLS и Reality из установки.

    hub.py читает `OWRT_REMOTE_REVERSE_TLS_*` и `OWRT_REMOTE_REALITY_*` из
    окружения процесса: hub.env он сам не читает, drop-in reverse-tls.conf
    видит только systemd-юнит Hub. Раньше render-xray вызывался без этих
    значений и на первом же роутере падал с
    ``ValueError: Нужен сертификат reverse TLS`` — конфиг не создавался.
    """

    REALITY_PRIVATE_KEY = 'k' * 43
    REALITY_PUBLIC_KEY = 'p' * 43

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / 'tls').mkdir()
        self.cert = self.root / 'tls' / 'fullchain.pem'
        self.key = self.root / 'tls' / 'privkey.pem'
        self.cert.write_text('CERT\n', encoding='utf-8')
        self.key.write_text('KEY\n', encoding='utf-8')
        self.drop_in = (self.root / 'etc/systemd/system/owrt-remote.service.d'
                        / 'reverse-tls.conf')
        self.drop_in.parent.mkdir(parents=True)
        self.hub_env = self.root / 'etc/owrt-remote/hub.env'
        self.hub_env.parent.mkdir(parents=True)
        self.hub_env.write_text('OWRT_REMOTE_TLS_MODE=managed\n', encoding='utf-8')
        self.hub_dir = self.root / 'opt/owrt-remote'
        self.hub_dir.mkdir(parents=True)
        self.config = self.root / 'etc/xray/owrt-remote.json'
        (self.root / 'state').mkdir()
        self.db = self.root / 'state/hub.db'
        env = dict(os.environ)
        env['OWRT_REMOTE_STATE_DIR'] = str(self.root / 'state')
        result = subprocess.run(
            [sys.executable, str(HUB), '--db', str(self.db), 'add-router',
             '--id', 'r1', '--name', 'r1', '--entry-port', '10001',
             '--vps-host', '203.0.113.10'],
            capture_output=True, text=True, env=env, timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Тот же вход, которым пользуется установщик, — настоящий render-xray.
        runner = self.hub_dir / 'owrt-remote-run.sh'
        runner.write_text('#!/bin/sh\nexec %s %s --db %s "$@"\n' % (
            sh_quote(sys.executable), sh_quote(HUB.as_posix()),
            sh_quote(self.db.as_posix())), encoding='utf-8')
        runner.chmod(0o755)

    def tearDown(self):
        self.temporary.cleanup()

    def write_drop_in(self, with_certificate=True):
        if with_certificate:
            self.drop_in.write_text(
                'Environment=OWRT_REMOTE_REVERSE_TLS_CERT=%s\n'
                'Environment=OWRT_REMOTE_REVERSE_TLS_KEY=%s\n'
                % (self.cert.as_posix(), self.key.as_posix()), encoding='utf-8')
        else:
            self.drop_in.write_text('Environment=OWRT_REMOTE_UFW=auto\n',
                                    encoding='utf-8')

    def render(self):
        functions = extract(INSTALL, 'env_file_value', 'transport_value',
                            'reverse_tls_ready', 'render_xray_config')
        script = (CLEAN_INSTALLER_ENV +
                  'info() { printf "%s\\n" "$*"; }\n'
                  'warn() { printf "WARN: %s\\n" "$*" >&2; }\n'
                  'die()  { printf "ERROR: %s\\n" "$*" >&2; exit 1; }\n'
                  'SUDO=""\n' +
                  'HUB_ENV=' + sh_quote(self.hub_env.as_posix()) + '\n' +
                  'REVERSE_TLS_DROP_IN=' + sh_quote(self.drop_in.as_posix()) + '\n' +
                  'HUB_DIR=' + sh_quote(self.hub_dir.as_posix()) + '\n' +
                  'OWRT_REMOTE_XRAY_LISTEN_HOST=127.0.0.1\n'
                  'OWRT_REMOTE_XRAY_LISTEN_PORT=8443\n' +
                  'OWRT_REMOTE_XRAY_CONFIG=' + sh_quote(self.config.as_posix()) + '\n' +
                  functions +
                  '\nif reverse_tls_ready; then printf "ready=yes\\n";'
                  ' else printf "ready=no\\n"; fi\n'
                  'render_xray_config\nprintf "render_rc=%s\\n" "$?"\n')
        return run(script)

    def test_drop_in_certificate_reaches_render_without_any_env(self):
        self.write_drop_in()
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'ready'), 'yes', result.stdout)
        self.assertEqual(value(result.stdout, 'render_rc'), '0', result.stdout)
        self.assertTrue(self.config.is_file(), result.stdout)
        config = json.loads(self.config.read_text(encoding='utf-8'))
        tls = config['inbounds'][0]['streamSettings']
        self.assertEqual(tls['security'], 'tls')
        certificate = tls['tlsSettings']['certificates'][0]
        # Значение пришло именно из drop-in: без передачи hub.py падает.
        self.assertEqual(Path(certificate['certificateFile']), self.cert)
        self.assertEqual(Path(certificate['keyFile']), self.key)
        if os.name != 'nt':
            self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)

    def test_negative_control_without_certificate_fails_with_reason(self):
        self.write_drop_in(with_certificate=False)
        result = self.render()
        self.assertEqual(value(result.stdout, 'ready'), 'no', result.stdout)
        self.assertEqual(value(result.stdout, 'render_rc'), '2', result.stdout)
        self.assertIn('нет сертификата reverse TLS', result.stderr)
        self.assertIn('OWRT_REMOTE_REVERSE_TLS_CERT', result.stderr)
        self.assertFalse(self.config.exists())

    def test_certificate_from_hub_env_is_used_for_external_mode(self):
        # external/none: drop-in пишет только Certbot, сертификат задаёт оператор.
        self.hub_env.write_text(
            'OWRT_REMOTE_TLS_MODE=external\n'
            'OWRT_REMOTE_REVERSE_TLS_CERT=%s\n'
            'OWRT_REMOTE_REVERSE_TLS_KEY=%s\n'
            % (self.cert.as_posix(), self.key.as_posix()), encoding='utf-8')
        result = self.render()
        self.assertEqual(value(result.stdout, 'render_rc'), '0', result.stdout + result.stderr)
        self.assertTrue(self.config.is_file())

    def set_reality_transport(self):
        """Перевести роутер на Reality: без ключей render обязан сказать причину."""
        connection = sqlite3.connect(self.db)
        try:
            connection.execute("update routers set transport_security='reality'")
            connection.commit()
        finally:
            connection.close()

    def test_reality_keys_are_passed_from_hub_env(self):
        self.set_reality_transport()
        self.write_drop_in()
        self.hub_env.write_text(
            'OWRT_REMOTE_TLS_MODE=sni-mux\n'
            'OWRT_REMOTE_REALITY_SNI=status.example\n'
            'OWRT_REMOTE_REALITY_PRIVATE_KEY=%s\n'
            'OWRT_REMOTE_REALITY_PUBLIC_KEY=%s\n'
            'OWRT_REMOTE_REALITY_SHORT_ID=0123456789abcdef\n'
            % (self.REALITY_PRIVATE_KEY, self.REALITY_PUBLIC_KEY), encoding='utf-8')
        result = self.render()
        self.assertEqual(value(result.stdout, 'render_rc'), '0', result.stdout + result.stderr)
        config = json.loads(self.config.read_text(encoding='utf-8'))
        reality = config['inbounds'][0]['streamSettings']
        self.assertEqual(reality['security'], 'reality')
        self.assertEqual(reality['realitySettings']['serverNames'], ['status.example'])
        self.assertEqual(reality['realitySettings']['privateKey'], self.REALITY_PRIVATE_KEY)

    def test_missing_reality_keys_are_reported_not_silent(self):
        self.set_reality_transport()
        self.write_drop_in()
        result = self.render()
        self.assertNotEqual(value(result.stdout, 'render_rc'), '0', result.stdout)
        self.assertIn('OWRT_REMOTE_REALITY_SNI', result.stderr)

    def test_render_passes_the_documented_environment_to_the_hub(self):
        body = INSTALL.split('render_xray_config() {', 1)[1].split('\n}\n', 1)[0]
        for name in ('OWRT_REMOTE_REVERSE_TLS_CERT="$render_cert"',
                     'OWRT_REMOTE_REVERSE_TLS_KEY="$render_key"',
                     'OWRT_REMOTE_REVERSE_TLS_SERVER_NAME=',
                     'OWRT_REMOTE_REALITY_SNI=',
                     'OWRT_REMOTE_REALITY_PRIVATE_KEY=',
                     'OWRT_REMOTE_REALITY_SHORT_ID=',
                     'OWRT_REMOTE_REALITY_TARGET='):
            self.assertIn(name, body, name)
        # без сертификата — код 2 и причина, а не молчаливый inactive
        self.assertIn('return 2', body)
        self.assertIn('tail -n 3', body)
        start_xray = INSTALL.split('start_xray() {', 1)[1].split('\n}\n', 1)[0]
        self.assertIn('render_xray_config', start_xray)
        self.assertIn('причина', start_xray)
        self.assertIn('tail -n 3', start_xray)


class ManagedHttpsPortDefaultTests(unittest.TestCase):
    """D3: `install` в managed (дефолт) доходит до HTTPS, а не падает на порту.

    Приёмка в VM на 464ba3e: `install.sh install` с дефолтным managed падал
    строкой «OWRT_REMOTE_PANEL_TLS_PORT: parameter not set» на шаге
    «Включаю HTTPS/SSL (managed)…», установка оставалась половинчатой (Hub
    жив, nginx не поставлен). Дефолты портов стояли только в ветке sni-mux,
    а enable_https() читает их без `:-` во всех режимах.
    """

    PRE_CASE = ('\tOWRT_REMOTE_PANEL_TLS_PORT="${OWRT_REMOTE_PANEL_TLS_PORT:-8444}"\n'
                '\tOWRT_REMOTE_REALITY_CAMO_PORT="${OWRT_REMOTE_REALITY_CAMO_PORT:-9443}"\n')
    SNI_ANCHOR = ('\t\t\tOWRT_REMOTE_REALITY_TARGET='
                  '"${OWRT_REMOTE_REALITY_TARGET:-127.0.0.1:$OWRT_REMOTE_REALITY_CAMO_PORT}"\n')

    ENABLE_HTTPS_STUB = r'''
mkdir -p "$ROOT/opt/owrt-remote"
cat > "$ROOT/opt/owrt-remote/enable-https.sh" <<'STUB'
#!/bin/sh
{
	printf 'http=%s\n' "$OWRT_REMOTE_HTTP_PORT"
	printf 'https=%s\n' "$OWRT_REMOTE_HTTPS_PORT"
	printf 'panel=%s\n' "$OWRT_REMOTE_PANEL_TLS_PORT"
	printf 'camo=%s\n' "$OWRT_REMOTE_REALITY_CAMO_PORT"
	printf 'xray=%s\n' "$OWRT_REMOTE_XRAY_LISTEN_PORT"
	printf 'raw=%s\n' "$RAW_URL"
} > "$ROOT/enable-https.env"
exit 0
STUB
chmod +x "$ROOT/opt/owrt-remote/enable-https.sh"
'''

    def https_script(self, old_placement=False):
        source = INSTALL
        if old_placement:
            # До-фиксовое размещение дефолтов: только в ветке sni-mux.
            self.assertIn(self.PRE_CASE, source)
            self.assertIn(self.SNI_ANCHOR, source)
            source = source.replace(self.PRE_CASE, '')
            source = source.replace(self.SNI_ANCHOR, self.PRE_CASE + self.SNI_ANCHOR)
        functions = retarget(extract(source, 'apply_mode_defaults', 'enable_https'))
        script = (shell_prelude() + 'export ROOT\nset -u\n' + CLEAN_INSTALLER_ENV +
                  'AUTO_HTTPS=1\nRAW_BASE=https://example.invalid\n'
                  'OWRT_REMOTE_DOMAIN=hub.example\n'
                  'OWRT_REMOTE_CAMO_DOMAIN=\nHTTPS_OK=0\n' +
                  self.ENABLE_HTTPS_STUB + functions +
                  '\napply_mode_defaults\nenable_https\nprintf "rc=%s\\n" "$?"\n'
                  'cat "$ROOT/enable-https.env" 2>/dev/null\n')
        return run(script, wsl=bool(WSL))

    def test_managed_install_passes_both_port_defaults_to_enable_https(self):
        result = self.https_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('parameter not set', result.stderr)
        self.assertEqual(value(result.stdout, 'rc'), '0', result.stdout)
        self.assertEqual(value(result.stdout, 'panel'), '8444', result.stdout)
        self.assertEqual(value(result.stdout, 'camo'), '9443', result.stdout)
        self.assertEqual(value(result.stdout, 'http'), '80', result.stdout)
        self.assertEqual(value(result.stdout, 'https'), '443', result.stdout)
        self.assertEqual(value(result.stdout, 'xray'), '8445', result.stdout)

    def test_negative_control_with_ports_only_in_sni_mux_dies_on_the_port_read(self):
        result = self.https_script(old_placement=True)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertRegex(result.stderr,
                         r'OWRT_REMOTE_(PANEL_TLS_PORT|REALITY_CAMO_PORT): '
                         r'(parameter not set|unbound variable)')
        # Стуб так и не запустился: падение случилось на подстановке порта.
        self.assertNotIn('panel=', result.stdout)

    def test_ports_are_assigned_once_before_the_mode_case(self):
        body = INSTALL.split('apply_mode_defaults() {', 1)[1].split('\n}\n', 1)[0]
        for assignment in (
                'OWRT_REMOTE_PANEL_TLS_PORT="${OWRT_REMOTE_PANEL_TLS_PORT:-8444}"',
                'OWRT_REMOTE_REALITY_CAMO_PORT="${OWRT_REMOTE_REALITY_CAMO_PORT:-9443}"'):
            self.assertEqual(body.count(assignment), 1, assignment)
            self.assertLess(body.index(assignment),
                            body.index('case "$OWRT_REMOTE_TLS_MODE" in'), assignment)
        # REALITY_TARGET строится из уже присвоенного порта камуфляжа.
        self.assertLess(body.index('OWRT_REMOTE_REALITY_CAMO_PORT="${'),
                        body.index('OWRT_REMOTE_REALITY_TARGET='))


class NginxRollbackTests(unittest.TestCase):
    """D5: откат nginx не возвращает дубли и не оставляет красный `nginx -t`.

    Снапшот снимается до чистки дублей, поэтому restore_nginx_state
    распаковывал обратно старые conf.d/owrt-remote.conf,
    stream.d/owrt-remote.conf и status-camouflage.conf: `nginx -t` красный
    (duplicate default server), HTTPS не поднимался.
    """

    TAR_STUB = r'''
printf '%s\n' "$*" >> "$ROOT/tar.log"
case " $* " in
	*" -xf "*)
		mkdir -p "$ROOT/etc/nginx/conf.d" "$ROOT/etc/nginx/stream.d" \
			"$ROOT/etc/nginx/sites-available" "$ROOT/etc/nginx/sites-enabled"
		printf 'server {\n\tlisten 80 default_server;\n}\n' \
			> "$ROOT/etc/nginx/conf.d/owrt-remote.conf"
		printf 'stream {\n\tserver {\n\t\tlisten 443;\n\t}\n}\n' \
			> "$ROOT/etc/nginx/stream.d/owrt-remote.conf"
		printf 'server {\n\tlisten 127.0.0.1:9443 ssl;\n}\n' \
			> "$ROOT/etc/nginx/conf.d/status-camouflage.conf"
		;;
esac
exit 0
'''
    # Стаб nginx ведёт себя как настоящий: второй default_server — emerg.
    NGINX_STUB = r'''
printf '%s\n' "$*" >> "$ROOT/nginx.log"
if [ "$1" = "-t" ]; then
	owners=$(grep -rl "listen 80 default_server" "$ROOT/etc/nginx" 2>/dev/null | wc -l)
	if [ "$owners" -gt 1 ]; then
		printf 'nginx: [emerg] duplicate default server for 0.0.0.0:80\n' >&2
		exit 1
	fi
fi
exit 0
'''

    CLEANUP_CALL = '\t\tcleanup_stale_nginx_configs\n'

    def rollback_script(self, with_cleanup=True):
        functions = retarget(extract(HTTPS, 'restore_nginx_state',
                                     'remove_stale_nginx_file',
                                     'cleanup_stale_nginx_configs'))
        if not with_cleanup:
            # До-фиксовый откат: снапшот распакован, дубли никто не убрал.
            self.assertIn(self.CLEANUP_CALL, functions)
            functions = functions.replace(self.CLEANUP_CALL, '')
        script = (shell_prelude() + STUB_PRELUDE +
                  stub('tar', self.TAR_STUB) + stub('nginx', self.NGINX_STUB) +
                  stub('systemctl', 'printf "%s\\n" "$*" >> "$ROOT/systemctl.log"\nexit 0\n') +
                  r'''
mkdir -p "$ROOT/etc/nginx/conf.d" "$ROOT/etc/nginx/sites-available" "$ROOT/etc/nginx/sites-enabled"
printf 'server {\n\tlisten 80 default_server;\n\tserver_name hub;\n}\n' \
	> "$ROOT/etc/nginx/sites-available/owrt-remote"
mkdir -p "$ROOT/state/snapshot"
: > "$ROOT/state/snapshot/nginx-config.tar"
printf 'active\n' > "$ROOT/state/snapshot/nginx-was-active"
''' + 'SNAPSHOT_DIR="$ROOT/state/snapshot"\nREALITY_HOST=""\n' + functions +
                  r'''
restore_nginx_state
printf 'rc=%s\n' "$?"
printf 'stale_conf_d=%s\n' "$(if [ -e "$ROOT/etc/nginx/conf.d/owrt-remote.conf" ]; then printf yes; else printf no; fi)"
printf 'stale_stream_d=%s\n' "$(if [ -e "$ROOT/etc/nginx/stream.d/owrt-remote.conf" ]; then printf yes; else printf no; fi)"
printf 'default_servers=%s\n' "$(grep -rl 'listen 80 default_server' "$ROOT/etc/nginx" 2>/dev/null | wc -l)"
printf 'nginx_calls=%s\n' "$(cat "$ROOT/nginx.log" 2>/dev/null | tr '\n' '|')"
printf 'systemctl_calls=%s\n' "$(cat "$ROOT/systemctl.log" 2>/dev/null | tr '\n' '|')"
''')
        return run(script, wsl=bool(WSL))

    def test_rollback_removes_the_duplicates_the_snapshot_brings_back(self):
        result = self.rollback_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'stale_conf_d'), 'no', result.stdout)
        self.assertEqual(value(result.stdout, 'stale_stream_d'), 'no', result.stdout)
        self.assertEqual(value(result.stdout, 'default_servers'), '1', result.stdout)
        self.assertIn('Конфигурация nginx восстановлена.', result.stdout)
        self.assertNotIn('nginx не прошёл проверку после отката', result.stderr)
        calls = line_value(result.stdout, 'systemctl_calls')
        self.assertIn('restart nginx', calls)
        self.assertIn('reset-failed nginx', calls)
        self.assertLess(calls.index('reset-failed nginx'), calls.index('restart nginx'))

    def test_negative_control_rollback_without_cleanup_returns_the_duplicates(self):
        result = self.rollback_script(with_cleanup=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'stale_conf_d'), 'yes', result.stdout)
        self.assertEqual(value(result.stdout, 'default_servers'), '2', result.stdout)
        self.assertIn('nginx не прошёл проверку после отката', result.stderr)
        self.assertNotIn('Конфигурация nginx восстановлена.', result.stdout)


class NginxStartBudgetTests(unittest.TestCase):
    """D5: за прогон не больше двух стартов nginx и ни одного `stop nginx`.

    Прогон 2 в VM: `stop` в install_nginx плюс `enable --now` и `restart` в
    каждой ветке давали 5 стартов, systemd отдавал start-limit-hit, откат
    возвращал дубли.
    """

    def budget_problems(self, source):
        lines = strip_heredocs(source)
        problems = []
        restarts = 0
        for index, line in enumerate(lines):
            if 'systemctl stop nginx' in line:
                problems.append('stop nginx: ' + line.strip())
            if 'systemctl enable --now nginx' in line:
                problems.append('enable --now nginx: ' + line.strip())
            if 'systemctl restart nginx' in line:
                restarts += 1
                window = lines[max(0, index - 3):index]
                if not any('reset-failed nginx' in earlier for earlier in window):
                    problems.append('restart без reset-failed: ' + line.strip())
        return problems, restarts

    def test_install_run_starts_nginx_at_most_twice_without_stopping_it(self):
        problems, restarts = self.budget_problems(HTTPS)
        self.assertEqual(problems, [])
        # Два места: общий старт (start_nginx_unit) и откат в restore.
        self.assertEqual(restarts, 2)
        self.assertIn('systemctl enable nginx', HTTPS)
        self.assertIn('reset-failed nginx', HTTPS)
        # Хук Certbot пишет reload/restart в отдельный файл — это не старты
        # установщика; он остаётся в heredoc и в бюджет не попадает.
        self.assertIn('systemctl reload nginx', HTTPS)

    def test_every_installer_start_goes_through_the_budgeted_helper(self):
        for name in ('start_nginx_http_bootstrap', 'enable_nginx_tls'):
            self.assertIn('start_nginx_unit', extract(HTTPS, name), name)
        main_body = HTTPS.split('main() {', 1)[1]
        self.assertIn('start_nginx_unit', main_body)
        self.assertNotIn('enable --now nginx', main_body)

    def test_negative_control_with_the_old_stop_and_double_start(self):
        mutated = HTTPS.replace(
            '\tstart_nginx_unit || die "не удалось запустить nginx"',
            '\t$SUDO systemctl enable --now nginx\n\t$SUDO systemctl restart nginx')
        old_tail = ('\t$SUDO rm -f /etc/nginx/sites-enabled/default '
                    '/etc/nginx/sites-available/default\n}' + '\n')
        self.assertIn(old_tail, mutated)
        mutated = mutated.replace(
            old_tail,
            '\t$SUDO rm -f /etc/nginx/sites-enabled/default '
            '/etc/nginx/sites-available/default\n'
            '\t$SUDO systemctl stop nginx >/dev/null 2>&1 || true\n}' + '\n', 1)
        self.assertNotEqual(mutated, HTTPS)
        problems, restarts = self.budget_problems(mutated)
        self.assertTrue(any('stop nginx' in problem for problem in problems), problems)
        self.assertTrue(any('enable --now' in problem for problem in problems), problems)
        self.assertGreater(restarts, 2, problems)

    def test_negative_control_without_reset_failed_before_restart(self):
        line = '\t$SUDO systemctl reset-failed nginx >/dev/null 2>&1 || true\n'
        self.assertIn(line, HTTPS)
        problems, _ = self.budget_problems(HTTPS.replace(line, '', 1))
        self.assertTrue(any('reset-failed' in problem for problem in problems), problems)


class InstallOrderTests(unittest.TestCase):
    """D6: ключи Reality генерируются после установки Xray, hub.env — после ключей.

    На чистой VM sni-mux падал rc=1 с «для Reality нужен бинарник Xray»:
    generate_reality_keys стоял до install_packages/install_xray, а ключи
    делает сам `xray x25519`.
    """

    ORDER = ('install_packages', 'install_xray', 'generate_reality_keys',
             'write_hub_env')

    def order_problems(self, source):
        body = source.split('do_install() {', 1)[1].split('\n}\n', 1)[0]
        problems = []
        positions = []
        for name in self.ORDER:
            if name not in body:
                problems.append('нет шага: ' + name)
                continue
            positions.append((body.index(name), name))
        if problems:
            return problems
        if positions != sorted(positions):
            problems.append('порядок: ' + ' < '.join(name for _, name in positions))
        return problems

    # До-фиксовый порядок: ключи до установки Xray.
    OLD_BLOCK = ('\tpreflight\n'
                 '\t[ "$OWRT_REMOTE_TLS_MODE" = "sni-mux" ] && generate_reality_keys\n'
                 '\twrite_hub_env\n'
                 '\tinstall_packages\n'
                 '\tneed_cmd curl\n'
                 '\tneed_cmd wget\n'
                 '\tneed_cmd python3\n'
                 '\tinstall_xray\n')

    def test_keys_are_generated_after_xray_is_installed_and_before_hub_env(self):
        self.assertEqual(self.order_problems(INSTALL), [])
        body = INSTALL.split('do_install() {', 1)[1].split('\n}\n', 1)[0]
        # Ключи в hub.env: запись файла строго после генерации.
        self.assertLess(body.index('generate_reality_keys'), body.index('write_hub_env'))
        self.assertLess(body.index('install_xray\n'), body.index('generate_reality_keys'))
        # install_files по-прежнему сразу после hub.env.
        self.assertLess(body.index('write_hub_env'), body.index('install_files'))

    def test_negative_control_with_the_old_order_is_reported(self):
        new_block = INSTALL.split('do_install() {', 1)[1]
        marker = '\tinstall_packages\n\tneed_cmd curl\n'
        self.assertIn(marker, new_block)
        # Собираем до-фиксовый фрагмент из текущего тела, не трогая продукт.
        start = new_block.index('\tpreflight\n')
        end = new_block.index('\tinstall_xray\n', start) + len('\tinstall_xray\n')
        current = new_block[start:end]
        mutated = INSTALL.replace(current, self.OLD_BLOCK, 1)
        self.assertNotEqual(mutated, INSTALL)
        problems = self.order_problems(mutated)
        self.assertTrue(problems, 'мутация не поймана')
        self.assertTrue(any('порядок' in problem for problem in problems), problems)


class RealityKeyFormatTests(unittest.TestCase):
    """D8: `xray x25519` 26.x печатает другой формат ключей.

    Прежний sed ждал «Private key:» / «Public key:», поэтому на Xray 26.11.9
    («PrivateKey:» / «Password (PublicKey):») ключи оставались пустыми.
    """

    PRIVATE = 'PRI' + 'a' * 40
    PUBLIC = 'PUB' + 'b' * 40

    NEW_FORMAT = ("printf 'PrivateKey: {private}\\n'\n"
                  "printf 'Password (PublicKey): {public}\\n'\n")
    OLD_FORMAT = ("printf 'Private key: {private}\\n'\n"
                  "printf 'Public key: {public}\\n'\n")

    def x25519_body(self, text, stderr_text=''):
        body = text.format(private=self.PRIVATE, public=self.PUBLIC)
        if stderr_text:
            body += "printf '%s\\n' " + sh_quote(stderr_text) + " >&2\n"
        return body

    def keys_script(self, body, old_sed=False):
        functions = extract(INSTALL, 'xray_binary_path', 'generate_reality_keys')
        if old_sed:
            pattern = re.compile(
                r"\t\tOWRT_REMOTE_REALITY_PRIVATE_KEY=.*?"
                r"OWRT_REMOTE_REALITY_PUBLIC_KEY=.*?\)\"\n", re.S)
            old_block = (
                '\t\tOWRT_REMOTE_REALITY_PRIVATE_KEY="$(printf \'%s\\n\' "$pair" '
                '| sed -n \'s/^Private key: //p\')"\n'
                '\t\tOWRT_REMOTE_REALITY_PUBLIC_KEY="$(printf \'%s\\n\' "$pair" '
                '| sed -n \'s/^Public key: //p\')"\n')
            functions, count = pattern.subn(old_block, functions, count=1)
            self.assertEqual(count, 1, 'мутация не нашла свой блок')
        script = (shell_prelude() + 'export ROOT\n' + STUB_PRELUDE +
                  stub('xray', body) +
                  'OWRT_REMOTE_TLS_MODE=sni-mux\n'
                  'OWRT_REMOTE_CAMO_DOMAIN=camo.example\n' +
                  functions + '\nset -u\ngenerate_reality_keys\n'
                  'printf "rc=%s\\n" "$?"\n'
                  'printf "private_len=%s\\n" "${#OWRT_REMOTE_REALITY_PRIVATE_KEY}"\n'
                  'printf "public=%s\\n" "$OWRT_REMOTE_REALITY_PUBLIC_KEY"\n'
                  'printf "short_len=%s\\n" "${#OWRT_REMOTE_REALITY_SHORT_ID}"\n'
                  'printf "sni=%s\\n" "$OWRT_REMOTE_REALITY_SNI"\n')
        return run(script, wsl=bool(WSL))

    def test_new_xray_26_output_is_parsed(self):
        result = self.keys_script(self.x25519_body(self.NEW_FORMAT))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'rc'), '0', result.stdout)
        self.assertEqual(int(value(result.stdout, 'private_len')), len(self.PRIVATE))
        self.assertEqual(value(result.stdout, 'public'), self.PUBLIC, result.stdout)
        self.assertEqual(value(result.stdout, 'short_len'), '16')
        self.assertEqual(value(result.stdout, 'sni'), 'camo.example')
        # Приватный ключ не печатается в лог.
        self.assertNotIn(self.PRIVATE, result.stdout)

    def test_legacy_xray_output_is_still_parsed(self):
        result = self.keys_script(self.x25519_body(self.OLD_FORMAT))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(int(value(result.stdout, 'private_len')), len(self.PRIVATE))
        self.assertEqual(value(result.stdout, 'public'), self.PUBLIC, result.stdout)

    def test_negative_control_with_the_old_sed_pattern_fails_on_xray_26(self):
        # Негативный контроль: до-фиксовый разбор на новом выводе даёт пустые
        # ключи — ровно дефект D8.
        result = self.keys_script(self.x25519_body(self.NEW_FORMAT), old_sed=True)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('не удалось сгенерировать Reality-ключи', result.stderr)
        # Установщик упал до записи ключей: пустых значений в hub.env не будет.
        self.assertNotIn('public=', result.stdout)

    def test_unparsable_output_reports_stderr_instead_of_silence(self):
        result = self.keys_script(
            self.x25519_body('printf "unexpected output\\n"\n',
                             stderr_text='x25519: cannot read /dev/urandom'),
            )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('не удалось сгенерировать Reality-ключи', result.stderr)
        # stderr самого xray больше не глотается: причина видна.
        self.assertIn('x25519: cannot read /dev/urandom', result.stderr)

    # ---- R13c: бинарник нужен только там, где ключи действительно нет -----
    # Явная пара ключей (env или hub.env) обязана работать без Xray: иначе
    # `configure`/`install` в sni-mux падал на машине без бинарника, хотя
    # ключи уже заданы.

    OLD_BINARY_GUARD = ('\tbin="$(xray_binary_path)"\n'
                        '\t[ -n "$bin" ] || die "для Reality нужен бинарник Xray (xray x25519)"\n')

    def keys_script_without_xray(self, keys=True, old_order=False):
        functions = extract(INSTALL, 'generate_reality_keys')
        anchor = '\tif [ -z "${OWRT_REMOTE_REALITY_PRIVATE_KEY:-}" ]'
        if old_order:
            # До-фиксовое тело: проверка бинарника стоит до ветки генерации,
            # поэтому явные ключи всё равно упирались в отсутствие Xray.
            self.assertIn(anchor, functions)
            functions = functions.replace(anchor, self.OLD_BINARY_GUARD + anchor, 1)
        # Бинарника Xray нет ни в PATH, ни по стандартным путям: проверка не
        # зависит от того, что установлено у разработчика.
        key_env = ''
        if keys:
            key_env = ('OWRT_REMOTE_REALITY_PRIVATE_KEY=' + sh_quote(self.PRIVATE) + '\n'
                       'OWRT_REMOTE_REALITY_PUBLIC_KEY=' + sh_quote(self.PUBLIC) + '\n')
        script = (shell_prelude() + 'export ROOT\n' + STUB_PRELUDE +
                  'xray_binary_path() { :; }\n' +
                  key_env +
                  'OWRT_REMOTE_CAMO_DOMAIN=camo.example\n' + functions +
                  '\nset -u\ngenerate_reality_keys\nprintf "rc=%s\\n" "$?"\n'
                  'printf "private=%s\\n" "$OWRT_REMOTE_REALITY_PRIVATE_KEY"\n'
                  'printf "public=%s\\n" "$OWRT_REMOTE_REALITY_PUBLIC_KEY"\n')
        return run(script, wsl=bool(WSL))

    def test_explicit_keys_work_without_the_xray_binary(self):
        result = self.keys_script_without_xray(keys=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'rc'), '0', result.stdout)
        # Ключи не перегенерированы и не потеряны: взяты переданные.
        self.assertEqual(line_value(result.stdout, 'private'), self.PRIVATE, result.stdout)
        self.assertEqual(line_value(result.stdout, 'public'), self.PUBLIC, result.stdout)
        self.assertNotIn('x25519', result.stdout)

    def test_missing_keys_and_binary_name_both_ways_out(self):
        result = self.keys_script_without_xray(keys=False)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('нет ключей Reality и нет бинарника Xray', result.stderr)
        # Сообщение называет обе переменные, которыми можно обойтись без Xray.
        self.assertIn('OWRT_REMOTE_REALITY_PRIVATE_KEY', result.stderr)
        self.assertIn('OWRT_REMOTE_REALITY_PUBLIC_KEY', result.stderr)

    def test_negative_control_old_binary_guard_breaks_explicit_keys(self):
        # Тот же сценарий на до-фиксовом теле: явные ключи есть, бинарника нет
        # — die «для Reality нужен бинарник Xray».
        result = self.keys_script_without_xray(keys=True, old_order=True)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('нужен бинарник Xray', result.stderr)
        self.assertNotIn('private=', result.stdout)


class HubEnvPriorityTests(unittest.TestCase):
    """D7: явное окружение сильнее hub.env, оставшегося от прошлой установки.

    На живой VM переданный `OWRT_REMOTE_TLS_MODE=sni-mux` превращался в
    managed из файла: uninstall не удалял /etc/owrt-remote.
    """

    PASSWORD = 'p a"s$x'

    PLAIN = ('load_env_file() {\n'
             '\t[ -r "$HUB_ENV" ] || return 0\n'
             '\t. "$HUB_ENV"\n'
             '}\n')

    def priority_script(self, plain_source=False):
        functions = self.PLAIN if plain_source else extract(INSTALL, 'load_env_file')
        return (shell_prelude() + 'export ROOT\n' +
                'export OWRT_REMOTE_TLS_MODE=sni-mux\n'
                "export HUB_PASSWORD='" + self.PASSWORD + "'\n"
                'HUB_ENV="$ROOT/etc/owrt-remote/hub.env"\n'
                'mkdir -p "$ROOT/etc/owrt-remote"\n'
                "printf 'OWRT_REMOTE_TLS_MODE=managed\\nOWRT_REMOTE_PORT=9999\\n"
                "HUB_PASSWORD=fromfile\\n' > \"$HUB_ENV\"\n" +
                functions + '\nset -u\nload_env_file\n'
                'printf "mode=%s\\n" "$OWRT_REMOTE_TLS_MODE"\n'
                'printf "port=%s\\n" "$OWRT_REMOTE_PORT"\n'
                'printf "password=%s\\n" "$HUB_PASSWORD"\n')

    def test_explicit_environment_wins_over_the_stale_hub_env(self):
        result = run(self.priority_script(), wsl=bool(WSL))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'mode'), 'sni-mux', result.stdout)
        self.assertEqual(self.password_of(result.stdout), self.PASSWORD, result.stdout)
        # Значения, которых в окружении нет, по-прежнему берутся из файла.
        self.assertEqual(value(result.stdout, 'port'), '9999', result.stdout)

    def test_negative_control_plain_sourcing_lets_the_file_win(self):
        result = run(self.priority_script(plain_source=True), wsl=bool(WSL))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'mode'), 'managed', result.stdout)
        self.assertEqual(self.password_of(result.stdout), 'fromfile', result.stdout)

    def test_overridden_names_are_named_in_a_warning(self):
        # Видно, какие имена не приняты из файла, — но только имена: значение
        # пароля из файла (и из окружения) в лог не попадает.
        result = run(self.priority_script(), wsl=bool(WSL))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('WARN', result.stderr)
        self.assertIn('hub.env: значения из окружения важнее файла', result.stderr)
        self.assertIn('OWRT_REMOTE_TLS_MODE', result.stderr)
        self.assertIn('HUB_PASSWORD', result.stderr)
        self.assertNotIn('fromfile', result.stderr)
        self.assertNotIn(self.PASSWORD, result.stderr)

    def password_of(self, output):
        match = re.search(r'(?m)^password=(.*)$', output)
        return match.group(1) if match else None


@unittest.skipUnless(WSL or os.name != 'nt', 'нужны настоящие симлинки (WSL или Linux)')
class UninstallForeignUnitTests(unittest.TestCase):
    """D7: uninstall возвращает чужой xray.service и уносит /etc/owrt-remote.

    Копия оригинала (D4) лежит в /etc/owrt-remote, а каталог при удалении
    уходит целиком — без восстановления маска /dev/null осталась бы, а
    возвращать было бы нечего.
    """

    def restore_script(self, marker='copy'):
        """marker: 'copy' — наш маркер с копией, 'package' — с признаком copy=0,
        None — маркера нет (юнит замаскировал админ или прежний установщик)."""
        functions = retarget(extract(UNINSTALL, 'restore_foreign_xray_unit'))
        setup = ('mkdir -p "$ROOT/etc/systemd/system" "$ROOT/etc/owrt-remote"\n'
                 'ln -sf /dev/null "$ROOT/etc/systemd/system/xray.service"\n')
        if marker == 'copy':
            setup += ('printf "[Unit]\\nDescription=foreign\\n" '
                      '> "$ROOT/etc/owrt-remote/xray.service.foreign"\n'
                      "printf 'unit=%s\\ncopy=%s\\n' "
                      '"$ROOT/etc/systemd/system/xray.service" 1 '
                      '> "$ROOT/etc/owrt-remote/xray.service.mask"\n')
        elif marker == 'package':
            setup += ("printf 'unit=%s\\ncopy=%s\\n' "
                      '"$ROOT/etc/systemd/system/xray.service" 0 '
                      '> "$ROOT/etc/owrt-remote/xray.service.mask"\n')
        probes = r'''
unit="$ROOT/etc/systemd/system/xray.service"
printf 'is_link=%s\n' "$(if [ -L "$unit" ]; then printf yes; else printf no; fi)"
printf 'unit_exists=%s\n' "$(if [ -e "$unit" ]; then printf yes; else printf no; fi)"
printf 'mask_target=%s\n' "$(readlink "$unit" 2>/dev/null || true)"
printf 'first_line=%s\n' "$(sed -n 1p "$unit" 2>/dev/null || true)"
'''
        script = (shell_prelude() + 'export ROOT\n' + setup + functions +
                  '\nrestore_foreign_xray_unit\n' + probes)
        return run(script, wsl=bool(WSL))

    def test_masked_foreign_unit_is_restored_before_the_directory_goes(self):
        result = self.restore_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'is_link'), 'no', result.stdout)
        self.assertEqual(value(result.stdout, 'first_line'), '[Unit]', result.stdout)
        self.assertIn('Возвращён прежний xray.service', result.stdout)

    def test_package_unit_mask_is_removed_by_the_marker(self):
        # R13c: пакетный юнит замаскирован нашим линком, копии нет (copy=0).
        # Uninstall обязан снять ровно нашу маску, иначе xray навсегда masked.
        result = self.restore_script(marker='package')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'is_link'), 'no', result.stdout)
        self.assertEqual(value(result.stdout, 'unit_exists'), 'no', result.stdout)
        self.assertIn('Маска снята', result.stdout)
        self.assertIn('systemctl enable --now xray', result.stdout)
        self.assertNotIn('Возвращён прежний xray.service', result.stdout)

    def test_negative_control_without_a_marker_leaves_the_mask(self):
        # Без маркера маска может быть админской: чужой линк не трогаем.
        result = self.restore_script(marker=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'is_link'), 'yes', result.stdout)
        self.assertEqual(value(result.stdout, 'mask_target'), '/dev/null', result.stdout)
        self.assertNotIn('Возвращён прежний xray.service', result.stdout)
        self.assertNotIn('Маска снята', result.stdout)

    def test_uninstall_removes_the_hub_config_directory(self):
        main_body = UNINSTALL.split('main() {', 1)[1]
        self.assertIn('rm -rf /etc/owrt-remote', main_body)
        self.assertLess(main_body.index('restore_foreign_xray_unit'),
                        main_body.index('rm -rf /etc/owrt-remote'))


class PanelUrlReportTests(unittest.TestCase):
    """D10: строка «Панель:» не обещает HTTPS, которого не включили.

    При AUTO_HTTPS=0 (или сбое enable-https.sh) установщик печатал
    `Панель: https://<domain>/` для managed/sni-mux.
    """

    def panel_line(self, output):
        for line in output.splitlines():
            if line.startswith('Панель:'):
                return line
        return None

    def report(self, mode, https_ok, ignore_https_ok=False):
        functions = extract(INSTALL, 'print_result')
        if ignore_https_ok:
            self.assertIn('"${HTTPS_OK:-0}" = "1"', functions)
            functions = functions.replace('"${HTTPS_OK:-0}" = "1"', '"1" = "1"')
        env = ('APP_NAME="OWRT Hub"\nINSTALLER_VERSION=201-2\n'
               'HUB_ENV=/etc/owrt-remote/hub.env\n'
               'OWRT_REMOTE_TLS_MODE=' + mode + '\n'
               'OWRT_REMOTE_DOMAIN=hub.example\n'
               'OWRT_REMOTE_BIND=127.0.0.1\n'
               'OWRT_REMOTE_PORT=8088\n'
               'OWRT_REMOTE_CAMO_DOMAIN=camo.example\n'
               'OWRT_REMOTE_VLESS_PUBLIC_PORT=8445\n'
               'OWRT_REMOTE_HTTP_PORT=80\nOWRT_REMOTE_HTTPS_PORT=443\n'
               'HUB_LOGIN=admin\nHUB_PASSWORD=secret\n'
               'HTTPS_OK=' + https_ok + '\n'
               'WEB_ENTRY_STATE=https-not-configured\n')
        return run(shell_prelude() + env + functions + '\nset -u\nprint_result\n',
                   wsl=bool(WSL))

    def test_managed_without_https_reports_the_loopback_panel(self):
        result = self.report('managed', '0')
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.panel_line(result.stdout)
        self.assertIsNotNone(line, result.stdout)
        self.assertNotIn('https://', line)
        self.assertIn('127.0.0.1:8088', line)
        self.assertIn('HTTPS не включён', line)
        # Подсказка про ручной запуск остаётся.
        self.assertIn('Включить HTTPS вручную', result.stdout)

    def test_managed_with_https_reports_the_public_url(self):
        result = self.report('managed', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.panel_line(result.stdout)
        self.assertIn('https://hub.example/', line)
        self.assertNotIn('Включить HTTPS вручную', result.stdout)

    def test_sni_mux_without_https_does_not_promise_the_camouflage(self):
        line = self.panel_line(self.report('sni-mux', '0').stdout)
        self.assertNotIn('https://', line)
        self.assertIn('камуфляж не поднят', line)

    def test_negative_control_unconditional_https_line_reappears(self):
        # Если HTTPS_OK перестаёт учитываться, основное утверждение краснеет.
        line = self.panel_line(self.report('managed', '0', ignore_https_ok=True).stdout)
        self.assertIn('https://', line)
        self.assertNotIn('HTTPS не включён', line)


@unittest.skipUnless(SH, 'POSIX shell required')
class BusyPortPreflightTests(unittest.TestCase):
    """D11: префлайт не видел занятый TCP-порт и объявлял его свободным.

    Приёмка в VM на 802aba4 (Ubuntu 24.04, iproute2 6.1): `ss -Hln` печатает
    смешанный вывод tcp/udp/nl/u_str с колонкой Netid,

        tcp LISTEN 0      5          127.0.0.1:8445       0.0.0.0:*
        nl  UNCONN 0      0                rtnl:kernel                 *

    поэтому `awk '{print $4}'` отдаёт Send-Q (5), а не локальный адрес, и
    `grep -Eq '[:.]8445$'` не срабатывает. Стаб `ss` здесь ведёт себя как
    настоящий: с `-t` в аргументах печатает только TCP (без Netid), без `-t` —
    смешанный вывод с Netid, поэтому тест краснеет и на возврате бага.
    """

    SS_STUB = '''
tcp=0
for arg in "$@"; do
	case "$arg" in
		-*t*) tcp=1 ;;
	esac
done
if [ "$tcp" = 1 ]; then
	printf 'LISTEN 0 5 %(local)s 0.0.0.0:*\\n'
	printf 'LISTEN 0 128 0.0.0.0:2222 0.0.0.0:*\\n'
else
	printf 'tcp LISTEN 0 5 %(local)s 0.0.0.0:*\\n'
	printf 'udp UNCONN 0 0 0.0.0.0:68 0.0.0.0:*\\n'
	printf 'nl UNCONN 0 0 rtnl:kernel 0 0\\n'
fi
'''

    PORT = 8445

    def script(self, *, local='127.0.0.1:8445', port=PORT, netid_mutation=False):
        functions = extract(INSTALL, 'port_conflict', 'check_port')
        if netid_mutation:
            # Негативный контроль: ровно то, что было до фикса. Мутация
            # проверяется assertIn, чтобы она не выродилась в no-op.
            self.assertIn('ss -Hltn', functions)
            functions = functions.replace('ss -Hltn', 'ss -Hln')
        runner = '( check_port %d "слушатель Xray reverse" ); printf "rc=%%s\\n" "$?"\n' % port
        return (PRELUDE + STUB_PRELUDE +
                stub('ss', self.SS_STUB % {'local': local}) +
                functions + runner)

    def test_busy_port_is_reported_with_the_realistic_mixed_output(self):
        result = run(self.script())
        self.assertIn('rc=1', result.stdout, result.stdout + result.stderr)
        self.assertIn('порт 8445 занят другой службой', result.stderr)

    def test_free_port_is_not_reported_as_busy(self):
        # Стаб печатает чужой порт: проверяемый порт свободен.
        result = run(self.script(local='127.0.0.1:9999'))
        self.assertIn('rc=0', result.stdout, result.stdout + result.stderr)
        self.assertNotIn('занят другой службой', result.stderr)

    def test_negative_control_the_netid_column_hides_the_conflict(self):
        # Мутация продукта `-Hltn` → `-Hln`: занятый порт снова «свободен».
        result = run(self.script(netid_mutation=True))
        self.assertIn('rc=0', result.stdout, result.stdout + result.stderr)
        self.assertNotIn('занят другой службой', result.stderr)

    def test_ipv6_and_wildcard_listeners_still_match(self):
        for local in ('[::]:8445', ':::8445', '*:8445', '0.0.0.0:8445'):
            with self.subTest(local=local):
                result = run(self.script(local=local))
                self.assertIn('rc=1', result.stdout, local + result.stdout + result.stderr)
                self.assertIn('порт 8445 занят другой службой', result.stderr)

    def test_preflight_asks_ss_for_tcp_only(self):
        # Заголовок не нужен (-H), нужен только TCP (-t): иначе Netid сдвигает
        # колонки и awk берёт Send-Q.
        self.assertIn('ss -Hltn', INSTALL)
        self.assertNotIn('ss -Hln ', INSTALL)


@unittest.skipUnless(WSL or os.name != 'nt', 'нужны POSIX-пути и настоящие права (WSL или Linux)')
class UninstallUfwPortTests(unittest.TestCase):
    """D12: uninstall закрывает в ufw порты этой установки, а не хардкод.

    Установщик открывает в ufw порты из hub.env (install.sh, шаг UFW): в
    managed/sni-mux — HTTP/HTTPS, в external — публичный порт VLESS (8447), в
    none — порт панели (на приёмке в VM это был нестандартный 8089). Uninstall
    закрывал фиксированные 80/443/8088/8443/8445 и печатал в отчёте именно их,
    поэтому правила external/none оставались открытыми, а отчёт перечислял не
    то, что закрыто.

    Порты обязаны читаться ДО `rm -rf /etc/owrt-remote`: наивный фикс «дочитать
    hub.env рядом с remove_ufw_rule» работать не может — файла уже нет.
    """

    HUB_PORTS = ('OWRT_REMOTE_HTTP_PORT=2080\n'
                 'OWRT_REMOTE_HTTPS_PORT=2443\n'
                 'OWRT_REMOTE_VLESS_PORT=9447\n'
                 'OWRT_REMOTE_PORT=9088\n')

    LEGACY = [80, 443, 8088, 8443, 8445]

    UFW_STUB = '''
printf '%s\\n' "$*" >> "$ROOT/ufw.log"
exit 0
'''

    SSHD_STUB = '''
for arg in "$@"; do
	case "$arg" in
		-T) printf 'port %s\\n' "$SSHD_PORT"; exit 0 ;;
	esac
done
exit 1
'''

    def body(self, order_mutation=False):
        body = UNINSTALL
        if order_mutation:
            # Негативный контроль: ровно наивный фикс — читать hub.env там, где
            # снимаются правила, то есть уже после rm -rf. Оба assertIn не дают
            # мутации выродиться в no-op при переименовании строк.
            read = '\tufw_ports="$(ufw_port_list)"\n'
            anchor = '\t$SUDO rm -rf /etc/owrt-remote\n'
            self.assertIn(read, body, 'чтение портов не найдено — мутация выродится в no-op')
            self.assertIn(anchor, body, 'rm -rf каталога не найден — мутация выродится в no-op')
            body = body.replace(read, '').replace(anchor, anchor + read)
        return retarget(body)

    def uninstall(self, hub_env=None, sshd_port='22', order_mutation=False, twice=False):
        """Прогон настоящего uninstall в песочнице $ROOT.

        Все абсолютные пути перенаправлены в $ROOT, ufw/sshd/systemctl/id —
        стабы, поэтому ни одного правила хоста тест не трогает.
        """
        script = (shell_prelude() + STUB_PRELUDE +
                  stub('ufw', self.UFW_STUB) +
                  stub('sshd', self.SSHD_STUB) +
                  stub('systemctl', 'exit 0\n') +
                  stub('id', 'printf "0\\n"\n') +
                  "export SSHD_PORT='%s'\n" % sshd_port +
                  'export PURGE=0\n'
                  'export OWRT_REMOTE_STATE_DIR="$ROOT/state"\n'
                  'mkdir -p "$ROOT/etc/owrt-remote"\n')
        if hub_env is not None:
            script += ("cat > \"$ROOT/etc/owrt-remote/hub.env\" <<'HUBENV'\n" +
                       hub_env.rstrip('\n') + '\nHUBENV\n')
        body = self.body(order_mutation)
        marker = '\nmain "$@"\n'
        self.assertIn(marker, body)
        body = body[:body.rindex(marker)]
        script += body
        script += '\nmain "$@"; printf "run_rc=%s\\n" "$?"\n'
        script += 'printf "===UFW-LOG===\\n"\n'
        script += 'cat "$ROOT/ufw.log" 2>/dev/null || true\n'
        script += 'printf "===END===\\n"\n'
        if twice:
            # Повторный uninstall: hub.env уже удалён первым прогоном.
            script += ('rm -f "$ROOT/ufw.log"\n'
                       'main "$@"; printf "second_rc=%s\\n" "$?"\n'
                       'printf "===UFW-LOG===\\n"\n'
                       'cat "$ROOT/ufw.log" 2>/dev/null || true\n'
                       'printf "===END===\\n"\n')
        return run(script, wsl=bool(WSL))

    def logs(self, output):
        """Списки вызовов ufw по прогонам (лог стаба, не stdout отчёта)."""
        chunks = output.split('===UFW-LOG===\n')[1:]
        return [chunk.split('===END===')[0] for chunk in chunks]

    def closed_ports(self, log):
        ports = []
        for line in log.splitlines():
            match = re.match(r'--force delete allow (\d+)/tcp\s*$', line.strip())
            if match:
                ports.append(int(match.group(1)))
        return ports

    def report_line(self, output):
        for line in output.splitlines():
            if line.startswith('Порты ufw закрыты:'):
                return line
        return None

    def test_hub_env_ports_and_legacy_are_closed_without_duplicates(self):
        result = self.uninstall(hub_env=self.HUB_PORTS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'run_rc'), '0', result.stdout + result.stderr)
        log = self.logs(result.stdout)[0]
        self.assertEqual(self.closed_ports(log),
                         [2080, 2443, 9447, 9088] + self.LEGACY, log)
        # Networked: 80/443 из hub.env и они же legacy — одного вызова хватает.
        ports = self.closed_ports(log)
        self.assertEqual(len(ports), len(set(ports)), 'дубли в логе ufw: %s' % ports)

    def test_negative_control_naive_order_loses_the_hub_env_ports(self):
        # Чтение после rm -rf: hub.env удалён, набор вырождается в legacy.
        result = self.uninstall(hub_env=self.HUB_PORTS, order_mutation=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        ports = self.closed_ports(self.logs(result.stdout)[0])
        self.assertEqual(ports, self.LEGACY, result.stdout)
        self.assertNotIn(2080, ports)

    def test_without_hub_env_the_legacy_ports_are_still_closed(self):
        result = self.uninstall(hub_env=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'run_rc'), '0', result.stdout + result.stderr)
        self.assertEqual(self.closed_ports(self.logs(result.stdout)[0]), self.LEGACY)
        self.assertNotIn('parameter not set', result.stdout + result.stderr)

    def test_ssh_port_is_never_closed_even_when_hub_env_names_it(self):
        # Порт панели совпал с SSH-портом машины: снятие правила отрезало бы
        # администратора от сервера, поэтому он не должен попасть в набор.
        hub = 'OWRT_REMOTE_HTTP_PORT=2080\nOWRT_REMOTE_PORT=2222\n'
        result = self.uninstall(hub_env=hub, sshd_port='2222')
        self.assertEqual(result.returncode, 0, result.stderr)
        ports = self.closed_ports(self.logs(result.stdout)[0])
        self.assertNotIn(2222, ports, result.stdout)
        self.assertNotIn(22, ports, result.stdout)
        self.assertIn(2080, ports)
        self.assertIn(80, ports)
        for port in self.LEGACY:
            self.assertIn(port, ports)
        line = self.report_line(result.stdout)
        self.assertIsNotNone(line, result.stdout)
        self.assertNotIn('2222', line)

    def test_report_line_lists_the_ports_that_were_actually_closed(self):
        # external/none: веб-портов в hub.env нет, открыты 8447 и 8089.
        hub = ('OWRT_REMOTE_HTTP_PORT=\nOWRT_REMOTE_HTTPS_PORT=\n'
               'OWRT_REMOTE_VLESS_PORT=8447\nOWRT_REMOTE_PORT=8089\n')
        result = self.uninstall(hub_env=hub)
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.report_line(result.stdout)
        self.assertIsNotNone(line, result.stdout)
        self.assertIn('8447/tcp', line)
        self.assertIn('8089/tcp', line)
        expected = ', '.join('%d/tcp' % port for port in
                             self.closed_ports(self.logs(result.stdout)[0]))
        self.assertEqual(line.split(':', 1)[1].strip(), expected, line)

    def test_port_that_is_both_in_hub_env_and_legacy_is_closed_once(self):
        # managed: hub.env называет 80/443, они же в legacy-списке.
        hub = ('OWRT_REMOTE_HTTP_PORT=80\nOWRT_REMOTE_HTTPS_PORT=443\n'
               'OWRT_REMOTE_VLESS_PORT=8445\nOWRT_REMOTE_PORT=8088\n')
        result = self.uninstall(hub_env=hub)
        self.assertEqual(result.returncode, 0, result.stderr)
        ports = self.closed_ports(self.logs(result.stdout)[0])
        self.assertEqual(ports, [80, 443, 8445, 8088, 8443], ports)

    def test_second_uninstall_after_the_first_does_not_fail(self):
        # Идемпотентность: повторный uninstall идёт без hub.env и без падений
        # под set -u, набор — legacy.
        result = self.uninstall(hub_env=self.HUB_PORTS, twice=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value(result.stdout, 'run_rc'), '0', result.stdout)
        self.assertEqual(value(result.stdout, 'second_rc'), '0', result.stdout + result.stderr)
        logs = self.logs(result.stdout)
        self.assertEqual(len(logs), 2, result.stdout)
        self.assertEqual(self.closed_ports(logs[0]), [2080, 2443, 9447, 9088] + self.LEGACY)
        self.assertEqual(self.closed_ports(logs[1]), self.LEGACY)
        self.assertNotIn('parameter not set', result.stdout + result.stderr)

    def test_ports_are_read_before_the_config_directory_is_removed(self):
        main_body = UNINSTALL.split('main() {', 1)[1]
        self.assertIn('ufw_ports="$(ufw_port_list)"', main_body)
        self.assertLess(main_body.index('ufw_ports="$(ufw_port_list)"'),
                        main_body.index('$SUDO rm -rf /etc/owrt-remote'))

    def test_no_hardcoded_port_list_remains_and_ssh_is_not_in_it(self):
        for port in self.LEGACY:
            self.assertNotIn('remove_ufw_rule %d' % port, UNINSTALL)
        self.assertNotIn('remove_ufw_rule 22', UNINSTALL)
        assignment = re.search(r'(?m)^UFW_LEGACY_PORTS="([^"]*)"$', UNINSTALL)
        self.assertIsNotNone(assignment, 'legacy-набор портов не найден')
        self.assertEqual([int(p) for p in assignment.group(1).split()], self.LEGACY)

    def test_hub_env_is_parsed_as_text_not_sourced(self):
        # requirement: чужой файл не исполняется — uninstall идёт от root.
        block = extract(UNINSTALL, 'env_file_value')
        self.assertIn('sed -n', block)
        code = '\n'.join(line for line in block.splitlines()
                         if not line.lstrip().startswith('#'))
        self.assertNotIn('eval', code)
        self.assertNotIn('. "$HUB_ENV"', code)
        self.assertNotIn('. "$HUB_ENV"', UNINSTALL)


@unittest.skipUnless(SH, 'POSIX shell required')
class ShellSyntaxTests(unittest.TestCase):
    def test_touched_scripts_parse(self):
        for relative in ('vps/install.sh', 'vps/enable-https.sh', 'vps/uninstall-vps.sh'):
            with self.subTest(relative=relative):
                result = subprocess.run([SH, '-n', str(ROOT / relative)],
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
