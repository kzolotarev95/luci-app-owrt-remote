"""Exercise the actual shell control helper with simulated procd and Xray."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests import test_host_policy as base

ROOT = base.ROOT
BUSYBOX = ROOT / '.test-output/busybox/busybox64.exe'
SHELL = str(BUSYBOX) if BUSYBOX.exists() else base.SH

MOCKS = r'''
jsonfilter() {
    if [ "$1" = -i ]; then source="$2"; expr="$4"; else source=-; expr="$2"; fi
    "$TEST_PYTHON" "$TEST_ROOT/jsonfilter.py" "$source" "$expr"
}
xray_running() { [ -e "$TEST_ROOT/xray-running" ]; }
xray_bin_path() { printf '%s/xray-fixture' "$TEST_ROOT"; }
render_client_config() {
    [ ! -f "$TEST_ROOT/invalid-config" ] || { printf 'Xray rejected configuration\n' >&2; return 23; }
    printf '%s/config.json' "$TEST_ROOT"
}
stop_xray() { rm -f "$TEST_ROOT/xray-running"; }
sleep() { :; }
vps_host_control_confirm_heartbeat() { return 0; }
uptime_seconds() { printf '%s' "${NOW:-100}"; }
timeout() { shift; shift; shift; xray_control_execute "$@"; }
ubus() {
    printf '%s\n' "$*" >>"$TEST_ROOT/ubus-calls"
    case "$3" in
        list) printf '{"owrt-remote":{"instances":{"heartbeat":{"running":true},"xray":{"running":true},"control":{"running":false}}}}' ;;
        add)
            case "$4" in *xray-control-worker*) : ;; *) touch "$TEST_ROOT/xray-running" ;; esac ;;
        delete)
            [ "$4" = '{"name":"owrt-remote","instance":"xray"}' ] || return 9
            rm -f "$TEST_ROOT/xray-running" ;;
    esac
}
'''


@unittest.skipUnless(SHELL, 'POSIX shell required')
class AgentTests(unittest.TestCase):
    setUp = base.RouterShellTests.setUp
    config = base.RouterShellTests.config

    def prepare(self, action='stop'):
        self.config(enabled='1', wan_direct='1')
        self.env.update(OWRT_REMOTE_CONTROL_HELPER=(ROOT / 'files/usr/lib/owrt-remote/control.sh').as_posix(),
                        OWRT_REMOTE_CONTROL_STATE=(self.directory / 'state').as_posix(),
                        OWRT_REMOTE_CONTROL_RUNTIME=(self.directory / 'runtime').as_posix())
        binary = self.directory / 'xray-fixture'
        binary.write_text('#!/bin/sh\nexit 0\n')
        binary.chmod(0o755)
        self.directory.joinpath('response').write_text(json.dumps({'ok': True, 'xray_command': {'id': 'a'*32, 'action': action}}))
        self.directory.joinpath('jsonfilter.py').write_text('''import json,re,sys
try:
    data=json.load(sys.stdin if sys.argv[1]=='-' else open(sys.argv[1]))
    for key in re.findall(r'[a-zA-Z_][a-zA-Z_0-9-]*', sys.argv[2][1:]): data=data[key]
    print(json.dumps(data) if isinstance(data,(dict,bool)) else data)
except (KeyError,ValueError,TypeError,FileNotFoundError): pass
''')

    def shell(self, commands):
        args = [SHELL, 'ash'] if 'busybox' in SHELL.lower() else [SHELL]
        return subprocess.run(args, input=self.agent + '\n' + base.MOCKS + '\n' + MOCKS + '\n' + commands,
                              encoding='utf-8', capture_output=True, cwd=ROOT, env=self.env, timeout=40)

    def test_stop_keeps_heartbeat_and_blocks_wan_auto_recovery(self):
        self.prepare()
        result = self.shell(r'''
touch "$TEST_ROOT/xray-running"
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_worker aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa stop || exit
xray_control_stopped || exit 5
wan_reconcile_xray || exit
xray_control_result_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual(value['status'], 'succeeded')
        self.assertEqual(value['xray'], 'stopped')
        calls = self.directory.joinpath('ubus-calls').read_text()
        self.assertIn('"instance":"xray"', calls)
        self.assertNotIn('"instance":"heartbeat"', calls)
        self.assertNotIn('wan-recovery', calls)

    def test_heartbeat_tags_snapshot_before_collecting_metrics(self):
        self.prepare()
        result = self.shell(r'''
remote_clock_ms() { printf 123456789; }
cat() {
  if [ "$1" = /proc/sys/kernel/random/boot_id ]; then printf '11111111-1111-4111-8111-111111111111'; else command cat "$@"; fi
}
host_model() { printf 'Test router'; }
board_name() { printf test; }
release_text() { printf 'OpenWrt'; }
hostname() { printf test; }
service_enabled() { return 0; }
ssh_running() { return 0; }
load_text() { printf 0; }
memory_text() { printf unknown; }
flash_text() { printf unknown; }
temperature_text() { printf unknown; }
tachyon_json() { printf '{"checked":false}'; }
heartbeat_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload['agent_boot_id'], '11111111-1111-4111-8111-111111111111')
        self.assertEqual(payload['sample_uptime_ms'], 123456789)
        self.assertEqual(payload['vps_host_control'], 1)

    def test_start_when_tunnel_and_ssh_are_down(self):
        self.prepare('start')
        result = self.shell(r'''
mkdir -p "$CONTROL_STATE"; touch "$CONTROL_STATE/stopped"
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_worker aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa start || exit
xray_control_result_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['xray'], 'running')
        self.assertFalse(self.directory.joinpath('state/stopped').exists())

    def test_replay_does_not_restart_again_and_bad_action_never_executes(self):
        self.prepare('restart')
        result = self.shell(r'''
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_worker aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa restart || exit
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_result_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.directory.joinpath('ubus-calls').read_text()
        self.assertEqual(calls.count('xray-control-worker'), 1)
        self.directory.joinpath('response').write_text(json.dumps({'xray_command': {'id': 'b'*32, 'action': 'stop; touch injected'}}))
        result = self.shell('xray_control_dispatch "$TEST_ROOT/response"')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('injected', self.directory.joinpath('ubus-calls').read_text())

    def test_invalid_config_preserves_running_tunnel_and_reports_real_error(self):
        self.prepare('restart')
        result = self.shell(r'''
touch "$TEST_ROOT/xray-running" "$TEST_ROOT/invalid-config"
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_worker aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa restart || exit
xray_control_result_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual(value['status'], 'failed')
        self.assertEqual(value['rc'], 23)
        self.assertIn('Xray rejected configuration', value['message'])
        self.assertTrue(self.directory.joinpath('xray-running').exists())
        self.assertFalse(self.directory.joinpath('state/stopped').exists())

    def test_dead_worker_is_reported_without_replay_and_stale_lock_is_recovered(self):
        self.prepare()
        result = self.shell(r'''
mkdir -p "$CONTROL_RUNTIME/dispatch-lock"
printf '99999999\n' >"$CONTROL_RUNTIME/dispatch-lock/pid"
xray_control_dispatch "$TEST_ROOT/response" || exit
NOW=120
xray_control_result_json
xray_control_dispatch "$TEST_ROOT/response" || exit
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'interrupted')
        self.assertEqual(self.directory.joinpath('ubus-calls').read_text().count('xray-control-worker'), 1)

    def shell_cli(self, command, prelude='', commands=''):
        # Запуск полного диспетчера CLI (`case "$cmd" in ...`) поверх тех же моков.
        full = (ROOT / 'files/usr/sbin/owrt-remote').read_text(encoding='utf-8')
        defs, dispatch = full.split('cmd="${1:-help}"', 1)
        dispatch = 'cmd="${1:-help}"' + dispatch
        script = defs + '\n' + base.MOCKS + '\n' + MOCKS + '\n' + prelude + '\nset -- ' + command + '\n' + dispatch + '\n' + commands + '\n'
        args = [SHELL, 'ash'] if 'busybox' in SHELL.lower() else [SHELL]
        return subprocess.run(args, input=script, encoding='utf-8', capture_output=True, cwd=ROOT, env=self.env, timeout=40)

    def test_cli_stop_xray_is_persistent_and_blocks_wan_recovery(self):
        self.prepare()
        result = self.shell_cli('stop-xray', prelude='touch "$TEST_ROOT/xray-running"', commands='''
xray_control_stopped || { echo MARKER_MISSING; exit 9; }
wan_reconcile_xray || { echo WAN_RECONCILE_FAILED; exit 8; }
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Xray остановлен', result.stdout)
        self.assertTrue(self.directory.joinpath('state/stopped').exists())
        calls = self.directory.joinpath('ubus-calls').read_text()
        self.assertIn('service delete', calls)
        self.assertIn('"instance":"xray"', calls)
        self.assertNotIn('service add', calls)
        self.assertFalse(self.directory.joinpath('xray-running').exists())

    def test_cli_restore_xray_clears_marker_and_starts_process(self):
        self.prepare()
        result = self.shell_cli('restore-xray', prelude='mkdir -p "$CONTROL_STATE"; touch "$CONTROL_STATE/stopped"', commands='''
xray_control_stopped && { echo MARKER_STILL_SET; exit 9; }
xray_running || { echo XRAY_NOT_RUNNING; exit 8; }
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Xray запущен', result.stdout)
        self.assertFalse(self.directory.joinpath('state/stopped').exists())
        self.assertTrue(self.directory.joinpath('xray-running').exists())
        calls = self.directory.joinpath('ubus-calls').read_text()
        self.assertIn('service add', calls)
        self.assertNotIn('service delete', calls)

    def prepare_host(self):
        self.prepare('set-host')
        self.config(enabled='1', vps_host='old.example', vps_host_mode='manual',
                    hub_url='https://heartbeat.example', xray_config=(self.directory/'config.json').as_posix())
        self.directory.joinpath('config.json').write_text('old-working-json\n')
        self.directory.joinpath('response').write_text(json.dumps({'xray_command': {'id': 'a'*32,
            'action': 'set-host', 'parameters': {'vps_host': 'new.example', 'vps_host_mode': 'auto'}}}))

    def test_host_change_uses_heartbeat_when_xray_is_stopped_and_survives_redelivery(self):
        self.prepare_host()
        result = self.shell(r'''
mkdir -p "$CONTROL_STATE"; touch "$CONTROL_STATE/stopped"
render_client_config() { printf '%s\n' "$(uci_get vps_host '')" >"$TEST_ROOT/config.json"; }
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_worker aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa set-host || exit
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_result_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual((value['status'], value['vps_host'], value['vps_host_mode'], value['xray']),
                         ('succeeded', 'new.example', 'auto', 'running'))
        self.assertIn('owrtremote.main.hub_url=https://heartbeat.example', self.directory.joinpath('uci').read_text())
        self.assertEqual(self.directory.joinpath('state/host-backup-'+'a'*32+'/config.json').read_text(), 'old-working-json\n')
        self.assertEqual(self.directory.joinpath('ubus-calls').read_text().count('xray-control-worker'), 1)

    def test_host_invalid_candidate_rolls_back_without_stopping_working_xray(self):
        self.prepare_host()
        result = self.shell(r'''
touch "$TEST_ROOT/xray-running"
render_client_config() { printf 'Candidate rejected\n' >&2; return 23; }
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_worker aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa set-host || exit
xray_control_result_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual((value['status'], value['rc'], value['vps_host']), ('failed', 23, 'old.example'))
        self.assertEqual(self.directory.joinpath('config.json').read_text(), 'old-working-json\n')
        self.assertTrue(self.directory.joinpath('xray-running').exists())
        self.assertNotIn('service delete', self.directory.joinpath('ubus-calls').read_text())

    def test_host_restart_failure_restores_previous_endpoint_and_running_process(self):
        self.prepare_host()
        result = self.shell(r'''
touch "$TEST_ROOT/xray-running"
render_client_config() { printf '%s\n' "$(uci_get vps_host '')" >"$TEST_ROOT/config.json"; }
ubus() {
  printf '%s\n' "$*" >>"$TEST_ROOT/ubus-calls"
  case "$3" in
    list) printf '{"owrt-remote":{"instances":{"xray":{"running":true}}}}' ;;
    delete) rm -f "$TEST_ROOT/xray-running" ;;
    add) case "$4" in *xray-control-worker*) return 0 ;; esac
         [ "$(uci_get vps_host '')" != new.example ] || return 9
         touch "$TEST_ROOT/xray-running" ;;
  esac
}
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_worker aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa set-host || exit
xray_control_result_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual((value['status'], value['rc'], value['vps_host'], value['xray']), ('failed', 1, 'old.example', 'running'))
        self.assertTrue(self.directory.joinpath('xray-running').exists())
        self.assertIn('восстановлены', value['message'])

    def test_host_failure_restores_absent_config_and_initial_stopped_state(self):
        self.prepare_host()
        self.directory.joinpath('config.json').unlink()
        result = self.shell(r'''
render_client_config() {
  printf '%s\n' "$(uci_get vps_host '')" >"$TEST_ROOT/config.json"
  return 23
}
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_worker aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa set-host || exit
xray_control_result_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'failed')
        self.assertFalse(self.directory.joinpath('config.json').exists())
        self.assertFalse(self.directory.joinpath('xray-running').exists())

    def test_host_change_rejects_unroutable_ipv6_before_writing_uci(self):
        self.prepare_host()
        before = self.directory.joinpath('uci').read_bytes()
        self.directory.joinpath('response').write_text(json.dumps({'xray_command': {'id': 'a'*32,
            'action': 'set-host', 'parameters': {'vps_host': '2001:db8::1', 'vps_host_mode': 'manual'}}}))
        result = self.shell(r'''
wan_device() { printf pppoe-wan; }
ip() { return 1; }
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_worker aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa set-host || exit
xray_control_result_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'failed')
        self.assertEqual(self.directory.joinpath('uci').read_bytes(), before)
        self.assertEqual(self.directory.joinpath('config.json').read_text(), 'old-working-json\n')

    def test_host_change_rolls_back_if_process_runs_but_management_path_fails(self):
        self.prepare_host()
        result = self.shell(r'''
touch "$TEST_ROOT/xray-running"
render_client_config() { printf '%s\n' "$(uci_get vps_host '')" >"$TEST_ROOT/config.json"; }
vps_host_control_confirm_heartbeat() { return 1; }
xray_control_dispatch "$TEST_ROOT/response" || exit
xray_control_worker aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa set-host || exit
xray_control_result_json
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual((value['status'], value['vps_host'], value['xray']), ('failed', 'old.example', 'running'))
        # Restart renders the restored endpoint; the candidate must not survive.
        self.assertEqual(self.directory.joinpath('config.json').read_text(), 'old.example\n')
        self.assertIn('восстановлены', value['message'])

    def test_shell_timeout_without_optional_applet_returns_result_and_reaps_child(self):
        helper = (ROOT / 'files/usr/lib/owrt-remote/control.sh').read_text(encoding='utf-8')
        # Shorten the watchdog ticks, without substituting the control flow.
        helper = helper.replace('[ "$ticks" -ge 45 ]', '[ "$ticks" -ge 2 ]')
        prefix = r'''
command() { return 1; }
sleep() { "$TEST_PYTHON" -c 'import time; time.sleep(0.05)'; }
'''
        args = [SHELL, 'ash'] if 'busybox' in SHELL.lower() else [SHELL]
        commands = '''
failcmd() { return 7; }
run_xray_control_limited failcmd
printf 'FAIL_RC=%s\\n' "$?"
'''
        result = subprocess.run(args, input=helper + prefix + '\n' + commands,
                                encoding='utf-8', capture_output=True, env={**self.env, 'TEST_PYTHON': os.environ.get('PYTHON', 'python')}, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('FAIL_RC=7', result.stdout)


if __name__ == '__main__':
    unittest.main()
