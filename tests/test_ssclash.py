"""SSClash-Go agent discovery and heartbeat status (t3 [agent-detect]).

Discovery contract (SSCLASH-GO-INTEGRATION-CONTRACT.md §1–§2):
  installed == True only when a confirmed package name is present in the
  apk/opkg inventory OR the pair /etc/init.d/ssclash + executable binary from
  the install directory exists. An open port 9091 or a Mihomo process alone is
  never proof of installation.
"""
import json
import unittest
from pathlib import Path

import test_host_policy as base

ROOT = base.ROOT


@unittest.skipUnless(base.SH, "POSIX shell required")
class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.harness = base.RouterShellTests()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.harness.config(vps_host="hub.example", vless_uuid="11111111-1111-4111-8111-111111111111")
        self.root = self.harness.directory
        self.init = self.root / "etc/init.d/ssclash"
        self.binary = self.root / "ssclash-root/bin/ssclash"
        self.harness.env.update(
            OWRT_REMOTE_SSCLASH_HELPER=(ROOT / "files/usr/lib/owrt-remote/ssclash.sh").as_posix().replace("\\", "/"),
            OWRT_REMOTE_SSCLASH_RUNTIME=(self.root / "ssclash-runtime").as_posix(),
            OWRT_REMOTE_SSCLASH_INIT=self.init.as_posix(),
        )
        # Default inventory is opkg (the apk case overrides `apk` in the command).
        self.mocks = r'''
opkg() {
    [ ! -e "$TEST_ROOT/inventory-error" ] || return 1
    [ "$1" = list-installed ] || return 1
    [ ! -e "$TEST_ROOT/absent" ] || { printf 'base-files - 1.0\n'; return 0; }
    printf 'base-files - 1.0\nssclash - 8.2.0\n'
}
curl() {
    [ "$TEST_HTTP" != fail ] || return 7
    printf '%s' "$TEST_HTTP"
}
ubus() {
    [ "$TEST_SERVICE" != none ] || { printf '{}'; return 0; }
    printf '{"running":%s}' "$TEST_SERVICE"
}
jsonfilter() {
    "$TEST_PYTHON" -c 'import sys,json
data=json.load(sys.stdin)
path=sys.argv[-1]
if "instances" in path:
    value=data.get("running")
    value="" if value is None else value
else:
    value=data
    for key in path.removeprefix("@.").split("."):
        value=value.get(key,"") if isinstance(value,dict) else ""
print(str(value).lower() if isinstance(value,bool) else value)' "$@"
}
'''

    def run_shell(self, command, **env):
        defaults = {"TEST_HTTP": "303", "TEST_SERVICE": "true"}
        defaults.update(env)
        return self.harness.run_shell(self.mocks + command, **defaults)

    def state(self, command="ssclash_json force", **env):
        result = self.run_shell(command, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def install_pair(self):
        self.init.parent.mkdir(parents=True, exist_ok=True)
        self.init.write_text('ROOT=/opt/clash\nPROG="$ROOT/bin/ssclash"\n', encoding="utf-8")
        self.binary.parent.mkdir(parents=True, exist_ok=True)
        self.binary.write_text("#!/bin/sh\n", encoding="utf-8")
        self.binary.chmod(0o755)

    # Windows paths carry a drive letter, which the production `case /*)` guard
    # must (correctly) reject. Route the binary through a POSIX temp path for
    # the pair tests; the guard itself is covered by test_binary_path_reads_*.
    PAIR = 'ssclash_binary_path() { printf "%s" "$TEST_ROOT/ssclash-root/bin/ssclash"; }\n'

    def test_pair_install_running_and_available(self):
        self.install_pair()
        state = self.state(command=self.PAIR + "ssclash_json force")
        self.assertTrue(state["installed"])
        self.assertEqual(state["service"], "running")
        self.assertTrue(state["available"])
        self.assertEqual(state["port"], 9091)
        self.assertTrue(state["checked"])

    def test_pair_install_stopped_service_is_unavailable(self):
        self.install_pair()
        state = self.state(command=self.PAIR + "ssclash_json force", TEST_SERVICE="false", TEST_HTTP="fail")
        self.assertTrue(state["installed"])
        self.assertEqual(state["service"], "stopped")
        self.assertFalse(state["available"])

    def test_pair_install_service_unknown_when_not_registered(self):
        self.install_pair()
        state = self.state(command=self.PAIR + "ssclash_json force", TEST_SERVICE="none", TEST_HTTP="fail")
        self.assertTrue(state["installed"])
        self.assertEqual(state["service"], "unknown")
        self.assertFalse(state["available"])

    def test_apk_package_detected_without_pair(self):
        code = r'''
apk() {
    [ ! -e "$TEST_ROOT/inventory-error" ] || return 1
    [ "$1" = info ] || return 1
    [ ! -e "$TEST_ROOT/absent" ] || { printf 'base-files\n'; return 0; }
    printf 'base-files\nssclash\n'
}
ssclash_json force
'''
        state = self.state(command=code)
        self.assertTrue(state["installed"])
        self.assertEqual(state["service"], "running")
        self.assertTrue(state["available"])

    def test_opkg_package_detected_without_pair(self):
        state = self.state()
        self.assertTrue(state["installed"])

    def test_package_absent_and_no_pair_is_not_installed(self):
        self.root.joinpath("absent").touch()
        state = self.state()
        self.assertTrue(state["checked"])
        self.assertFalse(state["installed"])
        self.assertEqual(state["service"], "unknown")
        self.assertFalse(state["available"])

    def test_inventory_error_without_pair_is_unchecked(self):
        self.root.joinpath("inventory-error").touch()
        state = self.state()
        self.assertFalse(state["checked"])

    def test_open_port_alone_is_not_install(self):
        # curl answers 303 (open port) but no package and no init+binary pair.
        self.root.joinpath("absent").touch()
        state = self.state(TEST_HTTP="303")
        self.assertTrue(state["checked"])
        self.assertFalse(state["installed"])

    def test_init_without_binary_is_not_install(self):
        # Real logic: ROOT=/opt/clash resolves but the binary does not exist.
        self.init.parent.mkdir(parents=True, exist_ok=True)
        self.init.write_text("ROOT=/opt/clash\n", encoding="utf-8")
        self.root.joinpath("absent").touch()
        state = self.state()
        self.assertFalse(state["installed"])

    def test_binary_without_init_is_not_install(self):
        # Binary present (via override) but init script missing.
        self.binary.parent.mkdir(parents=True, exist_ok=True)
        self.binary.write_text("#!/bin/sh\n", encoding="utf-8")
        self.binary.chmod(0o755)
        self.root.joinpath("absent").touch()
        state = self.state(command=self.PAIR + "ssclash_json force")
        self.assertFalse(state["installed"])

    def test_binary_path_reads_root_and_rejects_variable_prog(self):
        self.init.parent.mkdir(parents=True, exist_ok=True)
        # ROOT + variable PROG -> $ROOT/bin/ssclash.
        self.init.write_text('ROOT=/opt/clash\nPROG="$ROOT/bin/ssclash"\n', encoding="utf-8")
        result = self.run_shell("ssclash_binary_path")
        self.assertEqual(result.stdout.strip(), "/opt/clash/bin/ssclash")
        # Literal absolute PROG wins.
        self.init.write_text('ROOT=/opt/clash\nPROG=/usr/bin/ssclash\n', encoding="utf-8")
        result = self.run_shell("ssclash_binary_path")
        self.assertEqual(result.stdout.strip(), "/usr/bin/ssclash")
        # No init script -> stock default.
        self.init.unlink()
        result = self.run_shell("ssclash_binary_path")
        self.assertEqual(result.stdout.strip(), "/opt/clash/bin/ssclash")

    def test_binary_version_accepts_only_ssclash_semver(self):
        command = r'''
ssclash_binary_path() { printf '%s' "$TEST_ROOT/ssclash-version-bin"; }
timeout() { printf '%s\n' "$TEST_BINARY_OUTPUT"; }
ssclash_binary_version
'''
        binpath = self.root / "ssclash-version-bin"
        binpath.write_text("#!/bin/sh\n", encoding="utf-8")
        binpath.chmod(0o755)
        for output, expected in [("ssclash v8.2.0", "8.2.0"),
                                 ("ssclash 8.2.0", "8.2.0"),
                                 ("ssclash v8.2.0-beta.1", "8.2.0-beta.1"),
                                 ("mihomo v1.19.0", ""),
                                 ("ssclash invalid", ""),
                                 ("panic: permission denied", "")]:
            with self.subTest(output=output):
                result = self.run_shell(command, TEST_BINARY_OUTPUT=output)
                self.assertEqual(result.stdout.strip(), expected, result.stderr)

    def test_heartbeat_json_includes_ssclash_object(self):
        self.install_pair()
        result = self.run_shell(self.PAIR + "heartbeat_json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertIn("ssclash", payload)
        self.assertTrue(payload["ssclash"]["installed"])

    def test_heartbeat_json_without_helper_still_emits_checked_false(self):
        # A missing/unreadable helper must not crash the heartbeat; it emits a
        # checked:false object so the Hub can hide the button (old-agent case).
        self.harness.env["OWRT_REMOTE_SSCLASH_HELPER"] = "/nonexistent/ssclash.sh"
        result = self.run_shell("heartbeat_json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["ssclash"], {"checked": False})


if __name__ == "__main__":
    unittest.main()
