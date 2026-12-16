"""Local emulation tests for the owrt-veil OpenWrt package (client).

These run entirely on the development machine: a mock gateway (tests/veil_mock_gateway.py)
plays the VPS side while the real /usr/sbin/owrt-veil daemon runs as a subprocess
against local TCP echo servers for the SSH and LuCI streams. Nothing touches the
router 192.168.2.1 and no Xray configuration is modified.
"""
from __future__ import annotations

import gzip
import io
import json
import os
import socket
import struct
import subprocess
import sys
import tarfile
import threading
import time

import pytest

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DAEMON = os.path.join(ROOT, "package", "owrt-veil", "root", "usr", "sbin", "owrt-veil")
BUNDLED_VEIL = os.path.join(ROOT, "package", "owrt-veil", "root", "usr", "lib", "owrt-veil")

sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from veil import ed25519_keypair, ed25519_public  # noqa: E402
from veil_mock_gateway import MockGateway  # noqa: E402
import scripts.owrt_veil_package as veil_pkg  # noqa: E402


class EchoServer:
    """Minimal TCP echo server standing in for dropbear (SSH) and uhttpd (LuCI)."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop.is_set():
            try:
                self.sock.settimeout(0.2)
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._echo, args=(conn,), daemon=True).start()

    @staticmethod
    def _echo(conn):
        conn.settimeout(3)
        try:
            while True:
                data = conn.recv(16384)
                if not data:
                    break
                conn.sendall(data)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self.stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def write_keys(tmp, device_id):
    """Write a device keypair and a gateway public key into a key directory."""
    keydir = os.path.join(str(tmp), "keys")
    os.makedirs(keydir, exist_ok=True)
    device_priv, device_pub = ed25519_keypair()
    gateway_priv, gateway_pub = ed25519_keypair()
    with open(os.path.join(keydir, "device.key"), "wb") as f:
        f.write(device_priv)
    with open(os.path.join(keydir, "device.pub"), "wb") as f:
        f.write(device_pub)
    with open(os.path.join(keydir, "hub.pub"), "wb") as f:
        f.write(gateway_pub)
    return keydir, device_priv, device_pub, gateway_priv


def daemon_env(tmp, keydir, gateway, extra_config=None):
    state = os.path.join(str(tmp), "state")
    os.makedirs(state, exist_ok=True)
    config = {
        "enabled": "1",
        "device_id": "test-device",
        "hub_host": "127.0.0.1",
        "hub_port": str(gateway.port),
        "ping_interval": "2",
        "ping_timeout": "3",
        "connect_timeout": "5",
        "reconnect_min": "1",
        "reconnect_max": "2",
        "ssh_host": "127.0.0.1",
        "ssh_port": "22",
        "luci_host": "127.0.0.1",
        "luci_port": "80",
        "restart_xray_cmd": "echo owrt-veil-test-ok",
    }
    if extra_config:
        config.update(extra_config)
    config_path = os.path.join(str(tmp), "config.json")
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(config, f)
    env = dict(os.environ)
    env.update({
        "OWRT_VEIL_LIB": BUNDLED_VEIL,
        "OWRT_VEIL_DIR": keydir,
        "OWRT_VEIL_STATE_DIR": state,
        "OWRT_VEIL_CONFIG": config_path,
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env, state


def start_daemon(tmp, env):
    proc = subprocess.Popen(
        [sys.executable, DAEMON, "run"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    # Wait for the pid file, then for a connected state.
    pid_file = os.path.join(env["OWRT_VEIL_STATE_DIR"], "pid")
    deadline = time.time() + 10
    while time.time() < deadline and not os.path.exists(pid_file):
        time.sleep(0.05)
    return proc, pid_file


def read_state(state_dir):
    path = os.path.join(state_dir, "status.json")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def wait_state(state_dir, expected, timeout=8.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = read_state(state_dir).get("state")
        except Exception:
            last = None
        if last == expected:
            return last
        time.sleep(0.05)
    raise AssertionError(f"state {expected!r} not seen; last={last!r}")


# ---------------------------------------------------------------------------
# Package structure
# ---------------------------------------------------------------------------

def test_payload_complete_and_modes():
    files = veil_pkg.payload()
    required = {
        "usr/sbin/owrt-veil": 0o755,
        "etc/init.d/owrt-veil": 0o755,
        "etc/config/owrtveil": 0o600,
        "usr/lib/owrt-veil/package.sh": 0o755,
        "usr/lib/owrt-veil/veil/__init__.py": 0o644,
        "usr/lib/owrt-veil/veil/crypto.py": 0o644,
        "usr/lib/owrt-veil/veil/frames.py": 0o644,
        "usr/lib/owrt-veil/veil/handshake.py": 0o644,
        "usr/lib/owrt-veil/veil/session.py": 0o644,
    }
    for name, mode in required.items():
        assert name in files, f"missing payload file {name}"
        assert files[name][1] == mode, f"wrong mode for {name}: {oct(files[name][1])}"
    # device.key and hub.pub are NOT shipped: device.key is generated at
    # install time (0600) and hub.pub is a 0-byte placeholder created by
    # postinst only when absent, so opkg install/upgrade never overwrites the
    # operator-provisioned trusted gateway key.
    assert "etc/owrt-veil/device.key" not in files
    assert "etc/owrt-veil/hub.pub" not in files


def test_bundled_veil_module_identical_to_reference():
    # frames/handshake/session/__init__ stay byte-identical to the reference.
    # crypto.py intentionally differs: the client uses PyNaCl (libsodium) while
    # the reference and the VPS gateway use cryptography. Both backends share the
    # same public API and produce byte-identical output (tests/test_owrt_veil_pynacl.py).
    for name in ("__init__.py", "frames.py", "handshake.py", "session.py"):
        ref = os.path.join(ROOT, "veil", name)
        bundled = os.path.join(BUNDLED_VEIL, "veil", name)
        with open(ref, "rb") as a, open(bundled, "rb") as b:
            assert a.read() == b.read(), f"bundled {name} drifted from reference"


def test_build_ipk(tmp_path):
    out = tmp_path / "owrt-veil_1-r1_all.ipk"
    _, files = veil_pkg.build_ipk(str(out), "1")
    data = out.read_bytes()
    # OpenWrt opkg 24.10 uses a gzip-compressed TAR outer container (verified
    # against a real 24.10.4 feed IPK), not an ar archive.
    assert data[:2] == b"\x1f\x8b"
    outer = gzip.decompress(data)
    names = set()
    with tarfile.open(fileobj=io.BytesIO(outer), mode="r:") as tf:
        for member in tf.getmembers():
            names.add(member.name)
    assert "./debian-binary" in names
    assert "./control.tar.gz" in names
    assert "./data.tar.gz" in names
    installed = sum(len(d) for d, _ in files.values())
    assert installed > 0
    assert out.stat().st_size > 0


def test_gen_keys_creates_keypair(tmp_path):
    env = dict(os.environ)
    env.update({"OWRT_VEIL_LIB": BUNDLED_VEIL, "OWRT_VEIL_DIR": os.path.join(str(tmp_path), "keys"),
                "PYTHONDONTWRITEBYTECODE": "1"})
    subprocess.run([sys.executable, DAEMON, "gen-keys"], env=env, check=True, capture_output=True)
    keydir = env["OWRT_VEIL_DIR"]
    with open(os.path.join(keydir, "device.key"), "rb") as f:
        priv = f.read()
    with open(os.path.join(keydir, "device.pub"), "rb") as f:
        pub = f.read()
    assert len(priv) == 32
    assert ed25519_public(priv) == pub


def test_status_command(tmp_path):
    env = dict(os.environ)
    env.update({"OWRT_VEIL_LIB": BUNDLED_VEIL, "OWRT_VEIL_DIR": os.path.join(str(tmp_path), "keys"),
                "OWRT_VEIL_STATE_DIR": os.path.join(str(tmp_path), "state"),
                "PYTHONDONTWRITEBYTECODE": "1"})
    proc = subprocess.run([sys.executable, DAEMON, "status"], env=env, capture_output=True, text=True)
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert set(payload) >= {"running", "enabled", "device_id", "hub", "keys", "state"}


def test_error_state_when_hub_pub_invalid(tmp_path):
    keydir, device_priv, device_pub, gateway_priv = write_keys(tmp_path, "test-device")
    # Unprovisioned hub.pub (0 bytes) → the daemon must report "error" (not
    # "online" and not "not-installed"), mapping to the mandatory state set.
    with open(os.path.join(keydir, "hub.pub"), "wb") as f:
        f.write(b"")
    state = os.path.join(str(tmp_path), "state")
    os.makedirs(state, exist_ok=True)
    config_path = os.path.join(str(tmp_path), "config.json")
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump({"enabled": "1", "device_id": "test-device",
                   "hub_host": "127.0.0.1", "hub_port": "9999"}, f)
    env = dict(os.environ)
    env.update({
        "OWRT_VEIL_LIB": BUNDLED_VEIL,
        "OWRT_VEIL_DIR": keydir,
        "OWRT_VEIL_STATE_DIR": state,
        "OWRT_VEIL_CONFIG": config_path,
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    proc = subprocess.Popen([sys.executable, DAEMON, "run"],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        wait_state(state, "error", timeout=8)
        last = read_state(state)
        assert last["device_id"] == "test-device"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


# ---------------------------------------------------------------------------
# End-to-end emulation
# ---------------------------------------------------------------------------

@pytest.fixture()
def harness(tmp_path):
    keydir, device_priv, device_pub, gateway_priv = write_keys(tmp_path, "test-device")
    ssh_echo = EchoServer()
    luci_echo = EchoServer()
    gateway = MockGateway(gateway_priv, {"test-device": device_pub})
    gateway.start()
    env, state_dir = daemon_env(
        tmp_path, keydir, gateway,
        extra_config={"ssh_port": str(ssh_echo.port), "luci_port": str(luci_echo.port)},
    )
    proc, pid_file = start_daemon(tmp_path, env)
    try:
        gateway.wait_event("connected", timeout=10)
        yield {
            "gateway": gateway,
            "proc": proc,
            "pid_file": pid_file,
            "state_dir": state_dir,
            "ssh_echo": ssh_echo,
            "luci_echo": luci_echo,
            "tmp": tmp_path,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        gateway.shutdown()
        ssh_echo.close()
        luci_echo.close()


def test_handshake_and_heartbeat(harness):
    gateway = harness["gateway"]
    # Device auto-pings after ping_interval (2s).
    ping = gateway.wait_event("ping_received", timeout=6)
    assert ping[1] >= 1
    # Gateway-initiated ping must be answered with PONG.
    gateway.send_ping(42)
    pong = gateway.wait_event("pong_received", timeout=6)
    assert pong[1] == 42
    state = read_state(harness["state_dir"])
    assert state["state"] == "online"
    assert state["device_id"] == "test-device"


def test_command_restart_xray_idempotent(harness):
    gateway = harness["gateway"]
    command_id = b"\x01" * 16
    gateway.send_command(command_id, "restart-xray")
    first = gateway.wait_event("command_result", timeout=8)
    assert first[1] == command_id
    assert first[2] == 0
    assert b"owrt-veil-test-ok" in first[3]
    # Same command_id must return the cached result (idempotency, no re-run).
    gateway.send_command(command_id, "restart-xray")
    second = gateway.wait_event("command_result", timeout=8)
    assert second[1] == command_id
    assert second[3] == first[3]


def test_ssh_and_luci_stream_forwarding(harness):
    gateway = harness["gateway"]
    # SSH stream (stream_id 0x8000..0xFFFE) -> ssh echo server.
    ssh_id = 0x8000
    gateway.send_open(ssh_id)
    time.sleep(0.3)
    gateway.send_data(ssh_id, b"ssh-hello")
    ssh = gateway.wait_event("data", timeout=8)
    assert ssh[1] == ssh_id
    assert ssh[2] == b"ssh-hello"
    # LuCI stream (stream_id 1..0x7FFF) -> luci echo server.
    luci_id = 1
    gateway.send_open(luci_id)
    time.sleep(0.3)
    gateway.send_data(luci_id, b"GET /cgi-bin/luci")
    luci = gateway.wait_event("data", timeout=8)
    assert luci[1] == luci_id
    assert luci[2] == b"GET /cgi-bin/luci"
    gateway.send_close(ssh_id)
    gateway.send_close(luci_id)


def test_reconnect(harness):
    gateway = harness["gateway"]
    assert gateway.connect_count == 1
    gateway.drop_connection()
    # Daemon must reconnect within reconnect_min + slack.
    gateway.wait_connect_count(2, timeout=10)
    assert gateway.connect_count >= 2
    # State returns to "online" after reconnect (mandatory vocabulary).
    wait_state(harness["state_dir"], "online", timeout=8)


def test_ram_and_cpu_measurement(harness):
    if psutil is None:
        pytest.skip("psutil not available")
    gateway = harness["gateway"]
    gateway.send_command(b"\x02" * 16, "status")
    gateway.wait_event("command_result", timeout=8)
    time.sleep(1.0)
    with open(harness["pid_file"], "r", encoding="utf-8") as f:
        pid = int(f.read().strip())
    process = psutil.Process(pid)
    rss = process.memory_info().rss
    cpu = process.cpu_times()
    print(f"\n[veil-rss-bytes] {rss}")
    print(f"[veil-cpu-user-sec] {cpu.user:.3f}")
    print(f"[veil-cpu-system-sec] {cpu.system:.3f}")
    assert rss < 256 * 1024 * 1024, f"daemon RSS too high: {rss}"
