"""WAN recommendations are bounded and never modify saved/router routing state."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
GIT=Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Git/usr/bin'
SH=str(GIT/'sh.exe') if os.name=='nt' else shutil.which('sh')


@unittest.skipUnless(SH,'POSIX shell required')
class WanConnectionCheckTests(unittest.TestCase):
    def probe(self,reason='tls',interface=True,route=True):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            mock_binary=root/'xray'
            mock_binary.write_text('#!/bin/sh\nexec sleep 20\n',newline='\n');mock_binary.chmod(0o755)
            mocks=r'''
json_string() { printf '"%s"' "$1"; }
uci_get() { case "$1" in xray_bin) printf '%s' "$PROBE_BINARY";; vps_host|tls_server_name) printf hub.test;; vps_port) echo 8444;; transport_security) echo tls;; *) printf '%s' "$2";;esac; }
wan_interface_device() { [ "$HAS_INTERFACE" = 1 ] && echo pppoe-wan; }
wan_interface_ready() { [ "$HAS_ROUTE" = 1 ]; }
wan_resolve_host() { echo 203.0.113.10; }
wan_probe_memory() { echo 1048576; }
safe_num() { echo "$1"; }
curl() {
 printf '%s\n' "$*" >"$CASE_ROOT/curl-args"
 case "$CASE_REASON" in
   tls) echo '0.15 0';return 16;;
   wrong_name) echo '0.0 0';echo 'The certificate Common Name does not match with the expected CN' >&2;return 60;;
   timeout) echo '0.0 0';return 28;;
 esac
}
uci() { echo FORBIDDEN_UCI_WRITE >&2;exit 97; }
ip() { echo FORBIDDEN_ROUTE_WRITE >&2;exit 98; }
nft() { echo FORBIDDEN_FIREWALL_WRITE >&2;exit 99; }
mkdir "$CASE_ROOT/scratch"
wan_probe_one wan "$CASE_ROOT/scratch" "$CASE_ROOT/result"
cat "$CASE_ROOT/result"
'''
            source=(ROOT/'files/usr/lib/owrt-remote/wan.sh').read_text(encoding='utf-8')
            script=root/'test.sh';script.write_text(source+'\n'+mocks,newline='\n')
            env=dict(os.environ,CASE_ROOT=root.as_posix(),PROBE_BINARY=mock_binary.as_posix(),CASE_REASON=reason,
                     HAS_INTERFACE='1' if interface else '0',HAS_ROUTE='1' if route else '0')
            if os.name=='nt':env['PATH']=str(GIT)+os.pathsep+env['PATH']
            p=subprocess.run([SH,script.as_posix()],capture_output=True,timeout=12,env=env)
            self.assertEqual(p.returncode,0,p.stderr.decode())
            result=json.loads(p.stdout)
            args=(root/'curl-args').read_text() if (root/'curl-args').exists() else ''
            return result,args

    def test_verified_tls_can_enable_even_when_vless_does_not_speak_http(self):
        result,args=self.probe()
        self.assertEqual((result['reason'],result['recommendation']),('tls_verified','can_enable'))
        self.assertIn('--proxytunnel',args)
        self.assertNotIn('--insecure',args)
        self.assertIn('https://hub.test:8444/',args)

    def test_wrong_certificate_name_is_server_conflict_not_xray_running_success(self):
        result,_=self.probe('wrong_name')
        self.assertEqual((result['reason'],result['recommendation']),('tls_wrong_name','fix_server'))

    def test_invalid_wan_and_timeout_do_not_recommend_enabling(self):
        for options,expected in (({'interface':False},'interface_unavailable'),({'route':False},'no_default_route'),({'reason':'timeout'},'connection_timeout')):
            result,_=self.probe(**options)
            self.assertEqual(result['reason'],expected)
            self.assertNotEqual(result['recommendation'],'can_enable')


if __name__=='__main__':unittest.main()
