"""Actual agent shell: migration liveness and competing restart suppression."""
import unittest

from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
from tests import test_host_policy as base


@unittest.skipUnless(base.SH,'POSIX shell required')
@unittest.skipUnless((ROOT/'files/usr/lib/owrt-remote/heartbeat.sh').exists() and 'migration_protected' in (ROOT/'files/usr/lib/owrt-remote/heartbeat.sh').read_text(encoding='utf-8'), 'Legacy migration heartbeat was removed in v126')
class MigrationHeartbeatTests(unittest.TestCase):
    setUp=base.RouterShellTests.setUp
    config=base.RouterShellTests.config
    run_shell=base.RouterShellTests.run_shell

    setup=r'''
export OWRT_MIGRATION_ROOT="$TEST_ROOT"
mkdir -p "$TEST_ROOT/etc/owrt-remote/migration" "$TEST_ROOT/etc/owrt-remote/bootstrap"
jsonfilter() {
    "$TEST_PYTHON" -c 'import json,sys; print(json.load(open(sys.argv[1]))["phase"])' "$2"
}
state() { printf '{"phase":"%s"}' "$1" >"$TEST_ROOT/etc/owrt-remote/migration/state.json"; }
'''

    def test_trial_heartbeats_have_common_fresh_window_even_with_long_operator_interval(self):
        result=self.run_shell(self.setup+r'''
[ "$(heartbeat_sleep_interval 600)" = 600 ] || exit 11
state prepared
migration_protected || exit 12
[ "$(heartbeat_sleep_interval 600)" = 30 ] || exit 13
for phase in armed trial commit_pending committed; do
    state "$phase"
    [ "$(heartbeat_sleep_interval 600)" = 5 ] || exit 14
    [ "$(heartbeat_sleep_interval 3)" = 3 ] || exit 15
done
state retired
if migration_protected; then exit 16; fi
[ "$(heartbeat_sleep_interval 600)" = 600 ] || exit 17
''')
        self.assertEqual(result.returncode,0,result.stderr)

    def test_bootstrap_and_corrupt_journal_suppress_heartbeat_self_heal(self):
        result=self.run_shell(self.setup+r'''
printf incomplete >"$TEST_ROOT/etc/owrt-remote/bootstrap/ready.json"
migration_protected || exit 11
heartbeat_self_heal || exit 12
rm "$TEST_ROOT/etc/owrt-remote/bootstrap/ready.json"
printf corrupt >"$TEST_ROOT/etc/owrt-remote/migration/state.json"
migration_protected || exit 13
for number in 1 2 3 4; do heartbeat_self_heal || exit 14; done
test ! -e "$TEST_ROOT/owrt-remote-heartbeat.fail" || exit 15
test ! -e "$TEST_ROOT/owrt-remote-heartbeat.restart" || exit 16
''')
        self.assertEqual(result.returncode,0,result.stderr)

    def test_outbound_heartbeat_continues_without_wan_or_tachyon_xray_rewrites(self):
        self.config(hub_url='https://hub.example',hub_token='fixture-token',wan_direct='1')
        result=self.run_shell(self.setup+r'''
state trial
wan_prepare() { printf prepared >"$TEST_ROOT/wan-prepared"; }
wan_reconcile_xray() { printf unexpected >"$TEST_ROOT/competing-wan-restart"; return 92; }
tachyon_reconcile_xray() { printf unexpected >"$TEST_ROOT/competing-tachyon-restart"; return 93; }
heartbeat_json() { printf '{}'; }
post_json() { printf '{"ok":true}'; }
heartbeat_apply_hub_update() { return 0; }
xray_control_dispatch() { return 0; }
send_heartbeat >/dev/null || exit 11
test -s "$TEST_ROOT/wan-prepared" || exit 12
test ! -e "$TEST_ROOT/competing-wan-restart" || exit 13
test ! -e "$TEST_ROOT/competing-tachyon-restart" || exit 14
''')
        self.assertEqual(result.returncode,0,result.stderr)

    def test_verified_future_profile_runs_without_download_or_json_regeneration(self):
        self.config(enabled='1',wan_direct='1')
        config=self.directory/'verified.json'; config.write_text('{"verified":"future"}')
        helper=self.directory/'helper'
        helper.write_text('#!/bin/sh\nprintf "%s" "$TEST_ROOT/verified.json"\n',newline='\n')
        binary=self.directory/'xray'
        binary.write_text('#!/bin/sh\n[ "$1" != help ] || { echo run; exit; }\nprintf "%s" "$*" >"$TEST_ROOT/executed"\n',newline='\n')
        binary.chmod(0o755)
        result=self.run_shell(r'''
export OWRT_REMOTE_MIGRATION_HELPER="$TEST_ROOT/helper"
xray_control_stopped() { return 1; }
wait_for_selected_wan() { return 0; }
wan_prepare() { printf restored >"$TEST_ROOT/wan-restored"; }
migration_protected() { return 0; }
xray_bin_path() { printf '%s' "$TEST_ROOT/xray"; }
ensure_xray_available_with_retry() { printf bad >"$TEST_ROOT/download"; return 91; }
render_client_config() { printf bad >"$TEST_ROOT/render"; return 92; }
run_xray
''')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('run -config',self.directory.joinpath('executed').read_text())
        self.assertEqual(self.directory.joinpath('wan-restored').read_text(),'restored')
        self.assertFalse(self.directory.joinpath('download').exists()); self.assertFalse(self.directory.joinpath('render').exists())
        self.assertEqual(config.read_text(),'{"verified":"future"}')

    def test_unverified_protected_profile_never_falls_back_to_downloader(self):
        self.config(enabled='1')
        helper=self.directory/'helper'; helper.write_text('#!/bin/sh\nexit 1\n',newline='\n')
        result=self.run_shell(r'''
export OWRT_REMOTE_MIGRATION_HELPER="$TEST_ROOT/helper"
xray_control_stopped() { return 1; }
wait_for_selected_wan() { return 0; }
migration_protected() { return 0; }
ensure_xray_available_with_retry() { printf bad >"$TEST_ROOT/download"; return 91; }
render_client_config() { printf bad >"$TEST_ROOT/render"; return 92; }
run_xray
''')
        self.assertNotEqual(result.returncode,0)
        self.assertIn('existing files preserved',result.stderr)
        self.assertFalse(self.directory.joinpath('download').exists()); self.assertFalse(self.directory.joinpath('render').exists())


if __name__=='__main__': unittest.main()
