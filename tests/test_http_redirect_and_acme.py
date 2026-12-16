"""Regression: HTTP host redirects, ACME HTTP-01, and the managed panel route.

`vps/enable-https.sh` writes two nginx HTTP server blocks:

* the panel block in ``sites-available/owrt-remote`` (``enable_nginx_tls``)
  is the ``default_server`` and redirects the *panel* host to its own HTTPS;
* the camouflage block in ``conf.d/owrt-remote-status.conf``
  (``write_reality_nginx``) redirects the *reality* host to its own HTTPS.

Before this fix, an HTTP request for the camouflage host fell through to the
panel's ``default_server`` and was redirected to the panel's HTTPS target.

The tests below pin the opposite: two hosts with two different HTTPS targets,
``$request_uri`` preserved (path and query string), the ACME HTTP-01 challenge
served without redirect on both names, and a ``managed`` (no ``REALITY_HOST``)
run that keeps the panel route on the public HTTPS port.
"""
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SH = shutil.which('sh')
if not SH and os.name == 'nt':
    candidate = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin/sh.exe'
    SH = str(candidate) if candidate.is_file() else None

PANEL = 'hostov1.duckdns.org'
CAMO = 'hostov22.duckdns.org'
ACME_WEBROOT = '/var/lib/owrt-remote/acme-webroot'


def _function(source, name):
    """Extract the body of a top-level ``name() { ... }`` function."""
    match = re.search(r'(?m)^' + name + r'\(\) \{\n.*?^\}', source, re.S)
    if match is None:
        raise AssertionError('function not found: %s' % name)
    return match[0]


def _heredoc_body(source, marker):
    """Return the body of the ``<<EOF ... EOF`` heredoc containing ``marker``."""
    pos = source.index(marker)
    heredoc = source.rfind('<<EOF', 0, pos)
    if heredoc == -1:
        raise AssertionError('no heredoc before marker: %r' % marker)
    body_start = source.index('\n', heredoc) + 1
    match = re.search(r'(?m)^EOF\s*$', source[body_start:])
    if match is None:
        raise AssertionError('no heredoc terminator for marker: %r' % marker)
    return source[body_start:body_start + match.start()]


class RedirectSourceGuards(unittest.TestCase):
    """Source-level guards that run even where POSIX sh is unavailable."""

    def setUp(self):
        self.source = (ROOT / 'vps/enable-https.sh').read_text(encoding='utf-8')

    def test_panel_and_camouflage_blocks_use_distinct_hosts(self):
        # The panel HTTP block is the default server and names the panel host;
        # the camouflage block names only the reality host. That is what stops
        # HTTP hostov22 from falling through to the panel's default server.
        self.assertIn('server_name $host _;', self.source)
        self.assertIn('server_name $REALITY_HOST;', self.source)

    def test_redirect_targets_differ_per_host(self):
        self.assertIn('return 301 https://$host\\$request_uri;', self.source)
        self.assertIn('return 301 https://$REALITY_HOST\\$request_uri;', self.source)

    def test_acme_challenge_location_has_no_redirect(self):
        camo = _heredoc_body(self.source, 'return 301 https://$REALITY_HOST\\$request_uri;')
        panel = _heredoc_body(self.source, 'proxy_pass http://127.0.0.1:8088;')
        for body in (camo, panel):
            self.assertIn('location /.well-known/acme-challenge/ {', body)
            self.assertIn('root $ACME_WEBROOT;', body)
            challenge = body.split('location /.well-known/acme-challenge/ {', 1)[1]
            challenge = challenge.split('location / {', 1)[0]
            self.assertNotIn('return 301', challenge)

    def test_managed_mode_keeps_the_panel_on_the_public_https_port(self):
        # managed (no REALITY_HOST) leaves panel_listen on the public HTTPS port;
        # only sni-mux moves the panel to the loopback TLS port.
        body = _function(self.source, 'enable_nginx_tls')
        self.assertIn('panel_listen="listen $HTTPS_PORT ssl;"', body)
        self.assertIn('panel_listen="listen 127.0.0.1:$PANEL_TLS_PORT ssl;"', body)
        self.assertLess(
            body.index('panel_listen="listen $HTTPS_PORT ssl;"'),
            body.index('if [ -n "$REALITY_HOST" ]; then'),
        )

    def test_managed_mode_removes_the_camouflage_http_config(self):
        # The camouflage HTTP block lives in owrt-remote-status.conf; a managed
        # run (no REALITY_HOST) deletes that file so the panel route stays intact.
        self.assertIn('/etc/nginx/conf.d/owrt-remote-status.conf', self.source)
        self.assertIn('if [ -z "$REALITY_HOST" ]; then', self.source)


@unittest.skipUnless(SH, 'POSIX shell required')
class RenderedNginxConfigTests(unittest.TestCase):
    """Render the actual heredocs through sh and assert the nginx output."""

    def setUp(self):
        self.source = (ROOT / 'vps/enable-https.sh').read_text(encoding='utf-8')

    def _render(self, body, variables):
        lines = ['set -u']
        for key, value in variables.items():
            lines.append('%s=%s' % (key, shlex.quote(value)))
        lines.append('cat > "$OWRT_TEST_OUT" <<EOF')
        lines.append(body)
        lines.append('EOF')
        lines.append('cat "$OWRT_TEST_OUT"')
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / 'rendered.conf'
            env = dict(os.environ, OWRT_TEST_OUT=str(out))
            # Git Bash's sh needs its own bin dir first to find cat/sed etc.
            env['PATH'] = str(Path(SH).parent) + os.pathsep + env.get('PATH', '')
            result = subprocess.run(
                [SH, '-s'],
                input=('\n'.join(lines) + '\n').encode('utf-8'),
                capture_output=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
            return out.read_text(encoding='utf-8')

    def _camo_http_config(self):
        body = _heredoc_body(self.source, 'return 301 https://$REALITY_HOST\\$request_uri;')
        return self._render(body, {
            'HTTP_PORT': '80',
            'REALITY_HOST': CAMO,
            'ACME_WEBROOT': ACME_WEBROOT,
            'CAMO_PORT': '9443',
        })

    def _panel_http_config(self, panel_listen='listen 443 ssl;'):
        body = _heredoc_body(self.source, 'proxy_pass http://127.0.0.1:8088;')
        return self._render(body, {
            'HTTP_PORT': '80',
            'host': PANEL,
            'ACME_WEBROOT': ACME_WEBROOT,
            'panel_listen': panel_listen,
            'cert_path': '/etc/letsencrypt/live/%s/fullchain.pem' % PANEL,
            'key_path': '/etc/letsencrypt/live/%s/privkey.pem' % PANEL,
            'hsts_line': '',
            'HTTPS_PORT': '443',
        })

    def test_two_http_hosts_redirect_to_their_own_https_targets(self):
        camo = self._camo_http_config()
        panel = self._panel_http_config()

        self.assertIn('server_name %s;' % CAMO, camo)
        self.assertNotIn(PANEL, camo)
        self.assertIn('return 301 https://%s$request_uri;' % CAMO, camo)

        self.assertIn('server_name %s _;' % PANEL, panel)
        self.assertIn('return 301 https://%s$request_uri;' % PANEL, panel)

    def test_redirect_preserves_request_uri_on_both_hosts(self):
        camo = self._camo_http_config()
        panel = self._panel_http_config()
        # `$request_uri` (path + query string) is carried over; the target must
        # not collapse to the bare origin.
        self.assertIn('$request_uri', camo)
        self.assertIn('$request_uri', panel)
        self.assertNotIn('return 301 https://%s/;' % CAMO, camo)
        self.assertNotIn('return 301 https://%s;' % CAMO, camo)
        self.assertNotIn('return 301 https://%s/;' % PANEL, panel)
        self.assertNotIn('return 301 https://%s;' % PANEL, panel)

    def test_acme_http01_served_without_redirect_on_both_hosts(self):
        for config in (self._camo_http_config(), self._panel_http_config()):
            self.assertIn('location /.well-known/acme-challenge/ {', config)
            self.assertIn('root %s;' % ACME_WEBROOT, config)
            # The ACME location carries no redirect directive; only `location /`
            # does, and the challenge comes before that catch-all.
            self.assertLess(
                config.index('location /.well-known/acme-challenge/ {'),
                config.index('return 301 https://'),
            )
            challenge = config.split('location /.well-known/acme-challenge/ {', 1)[1].split('}', 1)[0]
            self.assertNotIn('return 301', challenge)

    def test_managed_mode_keeps_panel_route_on_443_and_proxies_to_hub(self):
        # managed mode: panel_listen stays `listen 443 ssl;` and the panel vhost
        # still proxies to the Hub on 127.0.0.1:8088.
        panel = self._panel_http_config(panel_listen='listen 443 ssl;')
        self.assertIn('listen 443 ssl;', panel)
        self.assertIn('proxy_pass http://127.0.0.1:8088;', panel)
        self.assertNotIn('listen 127.0.0.1:8444 ssl;', panel)

    def test_sni_mux_stream_still_routes_panel_sni_to_the_loopback_tls_port(self):
        # In sni-mux the panel moves behind the stream map; the map must keep
        # routing the panel SNI to the loopback TLS port so the panel route is
        # preserved alongside the camouflage route.
        body = _heredoc_body(self.source, '$host 127.0.0.1:$PANEL_TLS_PORT;')
        stream = self._render(body, {
            'host': PANEL,
            'PANEL_TLS_PORT': '8444',
            'REALITY_HOST': CAMO,
            'XRAY_LISTEN_PORT': '8443',
            'HTTPS_PORT': '443',
            # Диагностический loopback-вход и default-ветка stream-мапа тоже
            # раскрываются heredoc'ом; при set -u они обязательны, иначе рендер
            # падает на unbound variable и map не проверяется.
            'SNI_TEST_PORT': '12443',
            'default_backend': '9444',
        })
        self.assertIn('%s 127.0.0.1:8444;' % PANEL, stream)
        self.assertIn('%s 127.0.0.1:8443;' % CAMO, stream)


if __name__ == '__main__':
    unittest.main()
