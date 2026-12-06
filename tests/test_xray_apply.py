"""Authenticated CGI configuration import executes a fixed allowlist only."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.parse import urlencode

ROOT=Path(__file__).resolve().parents[1]
SH=str(Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Git/usr/bin/sh.exe') if os.name=='nt' else 'sh'

class XrayApplyPostTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.tools=self.root/'bin'; self.tools.mkdir()
        self.key='test-web-key'
        (self.root/'key').write_text(self.key)
        self.env=dict(os.environ, TMPDIR=self.root.as_posix(), TEST_ROOT=self.root.as_posix(),
            KEY_FILE=(self.root/'key').as_posix(),
            CONFIG_APPLIER=(ROOT/'files/usr/lib/owrt-remote/apply-config.sh').as_posix(),
            OWRT_REMOTE_SERVICE_SCRIPT=(self.tools/'service').as_posix())
        self.env['PATH']=str(self.tools)+os.pathsep+str(Path(SH).parent)+os.pathsep+self.env['PATH']
        self.tool('uci', '#!/bin/sh\n[ "$1" != -q ] || shift\ncase "$1" in\n export) echo saved;;\n get) exit 1;;\n set|commit|import) printf "%s\\n" "$1" >>"$TEST_ROOT/operations";;\nesac\n')
        self.tool('owrt-remote', '#!/bin/sh\n[ "$1" != render-client ] || [ "${FAIL_RENDER:-0}" = 0 ] || exit 7\nprintf "%s\\n" "$1" >>"$TEST_ROOT/operations"\n')
        self.tool('service', '#!/bin/sh\nprintf "%s\\n" "$1" >>"$TEST_ROOT/operations"\n')
        cgi=(ROOT/'files/www/cgi-bin/owrt-remote').read_text(encoding='utf-8')
        cgi=cgi.replace('\nread_request\n', '\nrender_page() { printf "KIND=%s\\nTITLE=%s\\n" "$RESULT_KIND" "$RESULT_TITLE"; }\nread_request\n',1)
        self.cgi=self.root/'cgi'; self.cgi.write_text(cgi,encoding='utf-8',newline='\n')

    def tool(self,name,text):
        p=self.tools/name; p.write_text(text,encoding='utf-8',newline='\n'); p.chmod(0o755)

    def post(self,script,authenticated=True,proof=True):
        fields={'key':self.key if authenticated else 'wrong','action':'apply_xray_settings','xray_settings_script':script}
        if proof: fields['panel_update_token']=hashlib.sha256(('owrt-remote:panel-update:v1:'+self.key).encode()).hexdigest()
        body=urlencode(fields).encode()
        result=subprocess.run([SH,str(self.cgi)],input=body,capture_output=True,timeout=20,
            env=dict(self.env,REQUEST_METHOD='POST',CONTENT_LENGTH=str(len(body)),CONTENT_TYPE='application/x-www-form-urlencoded'))
        self.assertEqual(result.returncode,0,result.stderr)
        return result.stdout.decode('utf-8')

    def test_valid_literal_uci_export_and_crlf(self):
        result=self.post("uci set owrtremote.main.router_name='Router'\r\nuci commit owrtremote\r\nowrt-remote render-client\r\n")
        self.assertIn('KIND=ok',result)
        operations=(self.root/'operations').read_text()
        self.assertIn('render-client',operations)
        self.assertIn('restart',operations)
        self.assertIn('heartbeat',operations)

    def test_unknown_commands_are_rejected_before_first_mutation(self):
        result=self.post("uci set owrtremote.main.router_name='Safe'\ntouch /tmp/not-allowed\n")
        self.assertIn('KIND=bad',result)
        self.assertFalse((self.root/'operations').exists())

    def test_shell_expansion_is_never_evaluated(self):
        result=self.post("uci set owrtremote.main.router_name='$(touch /tmp/not-allowed)'\n")
        self.assertIn('KIND=ok',result)

    def test_render_failure_restores_uci_without_restart(self):
        self.env['FAIL_RENDER']='1'
        self.assertIn('KIND=bad',self.post("uci set owrtremote.main.router_name='Router'\n"))
        operations=(self.root/'operations').read_text()
        self.assertIn('import',operations)
        self.assertNotIn('restart',operations)

    def test_remote_provision_restores_previous_uci_if_hub_ignores_heartbeat(self):
        config = self.root / 'provision.conf'
        values = dict(enabled='1', router_id='test-router', hub_url='https://hub.example',
                      hub_token='test-token', vless_uuid='test-uuid', vps_host='hub.example',
                      vps_port='443', reality_public_key='example')
        config.write_text(''.join(f"uci set owrtremote.main.{name}='{value}'\n"
                                  for name, value in values.items()))
        target = self.root / 'xray.json'
        target.write_text('previous')
        self.tool('uci', '#!/bin/sh\ncase "$1" in\n'
                  'export) echo saved;;\n'
                  '-q) printf "%s\n" "$TEST_ROOT/xray.json";;\n'
                  '*) printf "%s\n" "$1" >>"$TEST_ROOT/operations";;\nesac\n')
        self.tool('ubus', '#!/bin/sh\necho "{}"\n')
        self.tool('jsonfilter', '#!/bin/sh\necho true\n')
        self.tool('sleep', '#!/bin/sh\nexit 0\n')
        self.tool('owrt-remote', '#!/bin/sh\ncase "$1" in\n'
                  'render-client) echo candidate >"$TEST_ROOT/xray.json";;\n'
                  'heartbeat) exit 3;;\nesac\n')
        result = subprocess.run([SH, self.env['CONFIG_APPLIER'], '--provision', str(config), 'test-router'],
                                capture_output=True, timeout=20, env=self.env)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(target.read_text(), 'previous')
        operations = (self.root / 'operations').read_text().splitlines()
        self.assertIn('import', operations)
        self.assertNotIn('enable', operations)
        self.assertEqual(operations.count('restart'), 2)

    def test_wrong_key_and_missing_post_proof_do_not_change_config(self):
        self.post("uci set owrtremote.main.router_name='Router'\n",authenticated=False)
        self.assertFalse((self.root/'operations').exists())
        self.assertIn('403 Forbidden',self.post("uci set owrtremote.main.router_name='Router'\n",proof=False))
        self.assertFalse((self.root/'operations').exists())

if __name__=='__main__': unittest.main()
