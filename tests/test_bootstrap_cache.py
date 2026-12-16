"""Real shell/files/gzip with little free Flash; no device is touched."""
import gzip
import hashlib
import json
import unittest
from tests import test_host_policy as base


BOOTSTRAP = base.ROOT / 'files/usr/lib/owrt-remote/bootstrap.sh'
BOOTSTRAP_SOURCE = BOOTSTRAP.read_text(encoding='utf-8')


@unittest.skipUnless('Bootstrap was retired.' not in BOOTSTRAP_SOURCE,
                     'Legacy bootstrap cache was retired in v126')
@unittest.skipUnless(base.SH,'POSIX shell required')
class BootstrapCacheTests(unittest.TestCase):
    setUpBase=base.RouterShellTests.setUp
    run_shell=base.RouterShellTests.run_shell

    def setUp(self):
        self.setUpBase()
        self.agent=BOOTSTRAP_SOURCE.rsplit('case "${1:-}" in',1)[0]
        self.env['OWRT_MIGRATION_ROOT']=self.directory.as_posix()
        binary=b"#!/bin/sh\nprintf 'Xray cache fixture\\n'\nexit 0\n#"+b'x'*2097152+b'\n'
        self.binary=self.directory/'tmp/owrt-xray/xray';self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(binary);self.binary.chmod(0o755)
        self.cache=self.directory/('etc/owrt-remote/xray-cache/xray-test.'+hashlib.sha256(binary).hexdigest()+'.gz')
        self.cache.parent.mkdir(parents=True);self.cache.write_bytes(gzip.compress(binary,mtime=0))
        self.config=self.directory/'etc/config/owrtremote';self.config.parent.mkdir(parents=True);self.config.write_bytes(b'owner config must not change\n')
        xray=self.directory/'etc/xray/owrt-remote-client.json';xray.parent.mkdir(parents=True);xray.write_bytes(b'{"outbounds":[{"streamSettings":{"security":"none"}}]}\n')
        self.bridge={'schema':1,'operation':'a'*32,'router_id':'node-1','hub_url':'https://hub.test',
                     'hub_token':'b'*64,'vless_uuid':'old-http','ssh_vless_uuid':'old-ssh'}
        self.future=dict(self.bridge,hub_token='c'*64)
        for name,data in (('bridge.json',self.bridge),('future.json',self.future)):
            (self.directory/name).write_text(json.dumps(data))

    mocks=r'''
uci() {
    while [ "$#" -gt 0 ]; do
        case "$1" in -c|-t) shift 2;; -q) shift;; *) break;; esac
    done
    [ "$1" != changes ] || return 0
    [ "$1" != get ] || {
        case "$2" in
            *.router_id) printf node-1;;
            *.vless_uuid) printf old-http;;
            *.ssh_vless_uuid) printf old-ssh;;
            *.xray_bin) printf /tmp/owrt-xray/xray;;
            *.xray_config) printf /etc/xray/owrt-remote-client.json;;
            *) return 1;;
        esac
    }
    return 0
}
jsonfilter() {
    if [ "$4" = '@.outbounds[*].streamSettings.security' ]; then printf 'none\n'; return; fi
    "$TEST_PYTHON" -c 'import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2].lstrip("@.")])' "$2" "$4"
}
df() { printf 'Filesystem 1K-blocks Used Available Use%% Mounted\nfixture 1024 256 768 25%% /\n'; }
gzip() {
    [ "$1" != -c ] || touch "$TEST_ROOT/unnecessary-recompression"
    command gzip "$@"
}
ln() {
    [ "${FAIL_LINK:-0}" != 1 ] || return 1
    command ln "$@"
}
mkdir -p "$BASE" "$RUNTIME"
save "$TEST_ROOT/bridge.json" "$(digest "$TEST_ROOT/bridge.json")" "$TEST_ROOT/future.json" "$(digest "$TEST_ROOT/future.json")"
'''

    def test_existing_boot_copy_is_verified_and_hardlinked_with_little_free_flash(self):
        result=self.run_shell(self.mocks)
        self.assertEqual(result.returncode,0,result.stderr)
        saved=self.directory/'etc/owrt-remote/bootstrap/xray.gz'
        self.assertTrue(saved.samefile(self.cache))
        self.assertEqual(gzip.decompress(saved.read_bytes()),self.binary.read_bytes())
        self.assertFalse((self.directory/'unnecessary-recompression').exists())
        self.assertEqual(self.config.read_bytes(),b'owner config must not change\n')

    def test_cross_filesystem_link_failure_copies_only_compressed_verified_bytes(self):
        result=self.run_shell(self.mocks,FAIL_LINK='1')
        self.assertEqual(result.returncode,0,result.stderr)
        saved=self.directory/'etc/owrt-remote/bootstrap/xray.gz'
        self.assertFalse(saved.samefile(self.cache))
        self.assertEqual(saved.read_bytes(),self.cache.read_bytes())
        self.assertFalse((self.directory/'unnecessary-recompression').exists())

    def test_corrupt_gzip_or_changed_content_never_become_a_valid_snapshot(self):
        self.cache.write_bytes(b'bad compressed data')
        result=self.run_shell(self.mocks)
        self.assertNotEqual(result.returncode,0)
        self.assertFalse((self.directory/'etc/owrt-remote/bootstrap/ready.json').exists())
        self.assertEqual(self.config.read_bytes(),b'owner config must not change\n')

    def test_valid_gzip_with_a_forged_cache_filename_fails_the_content_hash(self):
        self.cache.write_bytes(gzip.compress(b'unrelated binary',mtime=0))
        result=self.run_shell(self.mocks)
        self.assertNotEqual(result.returncode,0)
        self.assertFalse((self.directory/'etc/owrt-remote/bootstrap/ready.json').exists())
        self.assertFalse((self.directory/'unnecessary-recompression').exists())
        self.assertEqual(self.config.read_bytes(),b'owner config must not change\n')

    def test_retirement_unlinks_our_snapshot_and_preserves_the_canonical_boot_copy(self):
        result=self.run_shell(self.mocks+r'''
mkdir -p "$(dirname "$JOURNAL")"
printf '{"id":"%s","profile_sha256":"%s","phase":"retired"}' aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa "$(digest "$TEST_ROOT/future.json")" >"$JOURNAL"
clear
''')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue(self.cache.exists())
        self.assertEqual(gzip.decompress(self.cache.read_bytes()),self.binary.read_bytes())
        self.assertFalse((self.directory/'etc/owrt-remote/bootstrap/xray.gz').exists())


if __name__=='__main__':unittest.main()
