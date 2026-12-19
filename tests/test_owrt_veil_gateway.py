"""Тесты серверной части OWRT Veil (VPS gateway).

Покрывают: реестр устройств, очередь команд, backup/rollback, а также полный
loopback-интеграционный сценарий (регистрация → handshake → command → SSH proxy
→ LuCI proxy) с фейковым устройством.

Запуск:
    python -m pytest tests/test_owrt_veil_gateway.py -v
    python -m unittest tests.test_owrt_veil_gateway -v
"""
from __future__ import annotations

import base64
import errno
import http.client
import json
import os
import random
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "vps") not in sys.path:
    sys.path.insert(0, str(REPO / "vps"))

from veil import (  # noqa: E402
    DeviceHandshake,
    Peer,
    Session,
    device_registration_request,
    device_verify_grant,
    ed25519_keypair,
    ed25519_public,
)
from veil.frames import decode_frame  # noqa: E402

import importlib.util  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("owrt_veil_gateway", REPO / "vps" / "owrt-veil-gateway.py")
assert _SPEC is not None and _SPEC.loader is not None
gw = importlib.util.module_from_spec(_SPEC)
sys.modules["owrt_veil_gateway"] = gw
_SPEC.loader.exec_module(gw)


def _read_all(sock: socket.socket) -> bytes:
    buf = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf


def _read_exact(sock: socket.socket, size: int) -> bytes:
    buf = b""
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("closed before exact read")
        buf += chunk
    return buf


def _read_frame(sock: socket.socket) -> bytes:
    return gw.read_frame(sock)


def _wait_until(predicate, timeout: float = 10.0, interval: float = 0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


# ---------------------------------------------------------------------------
# Мок-серверы (цели на «роутере»)
# ---------------------------------------------------------------------------


class MockTCPServer:
    def __init__(self, handler):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.handler = handler
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self._stop.is_set():
            try:
                client, _ = self.sock.accept()
            except OSError:
                break
            threading.Thread(target=self.handler, args=(client,), daemon=True).start()

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def _ssh_echo_handler(client: socket.socket) -> None:
    try:
        while True:
            data = client.recv(4096)
            if not data:
                break
            client.sendall(data)
    except OSError:
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass


def _luci_handler(client: socket.socket) -> None:
    try:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = client.recv(4096)
            if not chunk:
                break
            buf += chunk
        body = b"hello-veil"
        response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/plain\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"\r\n" + body
        )
        client.sendall(response)
    except OSError:
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass


def _luci_cookie_handler(client: socket.socket) -> None:
    """Ответ LuCI с несколькими Set-Cookie и Location (как при входе/редиректе)."""
    try:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = client.recv(4096)
            if not chunk:
                break
            buf += chunk
        body = b"redirect-body"
        response = (
            b"HTTP/1.1 302 Found\r\n"
            b"Location: /cgi-bin/luci/\r\n"
            b"Set-Cookie: sysauth=abc123; Path=/\r\n"
            b"Set-Cookie: sysauth_https=xyz; Path=/; Secure\r\n"
            b"Content-Type: text/html\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"\r\n" + body
        )
        client.sendall(response)
    except OSError:
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass


def _luci_chunked_handler(client: socket.socket) -> None:
    """Ответ LuCI как у uhttpd CGI: Transfer-Encoding: chunked (без Content-Length)."""
    try:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = client.recv(4096)
            if not chunk:
                break
            buf += chunk
        payload = b"hello-veil-chunked"
        size = format(len(payload), "x").encode()
        response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/plain\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"\r\n"
            + size + b"\r\n" + payload + b"\r\n"
            + b"0\r\n\r\n"
        )
        client.sendall(response)
    except OSError:
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass


def _tachyon_handler(client: socket.socket) -> None:
    """Standalone-панель Tachyon на 127.0.0.1:1680: простой GET-ответ."""
    try:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = client.recv(4096)
            if not chunk:
                break
            buf += chunk
        body = b"tachyon-veil"
        response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/html\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"\r\n" + body
        )
        client.sendall(response)
    except OSError:
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass


def _tachyon_post_handler(client: socket.socket) -> None:
    """Tachyon API: читает тело POST (управление службами) и отдаёт его обратно."""
    try:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = client.recv(4096)
            if not chunk:
                break
            buf += chunk
        head, _, body = buf.partition(b"\r\n\r\n")
        clen = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                clen = int(line.split(b":", 1)[1].strip())
        while len(body) < clen:
            chunk = client.recv(4096)
            if not chunk:
                break
            body += chunk
        payload = b"posted:" + body[:clen]
        response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/plain\r\n"
            b"Content-Length: " + str(len(payload)).encode() + b"\r\n"
            b"\r\n" + payload
        )
        client.sendall(response)
    except OSError:
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Фейковое устройство (роутер) — сторона Veil для проверки gateway
# ---------------------------------------------------------------------------


class FakeDevice:
    def __init__(self, device_id: str, control_port: int, ssh_port: int, luci_port: int, hub_pub: bytes, tachyon_port: int | None = None):
        self.device_id = device_id
        self.control_port = control_port
        self.ssh_addr = ("127.0.0.1", ssh_port)
        self.luci_addr = ("127.0.0.1", luci_port)
        self.tachyon_addr = ("127.0.0.1", tachyon_port) if tachyon_port else None
        self.hub_pub = hub_pub
        self.device_priv, self.device_pub = ed25519_keypair()
        self.commands: list[tuple[str, bytes]] = []
        self._targets: dict[int, socket.socket] = {}
        self._send_lock = threading.Lock()
        self.stop = threading.Event()
        self.sock: socket.socket | None = None

    def _seal(self, factory):
        with self._send_lock:
            frame = factory()
            self.sock.sendall(frame)
            return frame

    def register(self) -> None:
        reg = device_registration_request(self.device_priv, self.device_id)
        sock = socket.create_connection(("127.0.0.1", self.control_port), timeout=5)
        sock.sendall(reg)
        grant = _read_all(sock)
        sock.close()
        assert device_verify_grant(grant, ed25519_public(self.device_priv), self.hub_pub)

    def run(self) -> None:
        device = DeviceHandshake(self.device_priv, self.device_id)
        self.sock = socket.create_connection(("127.0.0.1", self.control_port), timeout=5)
        self.sock.settimeout(5)
        self.sock.sendall(device.hello_frame)
        ack = _read_frame(self.sock)
        _session_id, keys = device.finish(ack, self.hub_pub)
        self.peer = Peer(Session(keys, "device"), "device", self.device_id, _session_id)
        while not self.stop.is_set():
            try:
                frame = _read_frame(self.sock)
            except socket.timeout:
                continue
            except (ConnectionError, OSError):
                break
            events = self.peer.feed(frame)
            for event in events:
                self._handle(event)

    def _handle(self, event) -> None:
        kind = event[0]
        if kind == "ping":
            self._seal(lambda: self.peer.send_pong(event[1]))
        elif kind == "open":
            self._open_target(event[1])
        elif kind == "data":
            target = self._targets.get(event[1])
            if target is not None:
                try:
                    target.sendall(event[2])
                except OSError:
                    pass
        elif kind == "close":
            target = self._targets.pop(event[1], None)
            if target is not None:
                try:
                    target.close()
                except OSError:
                    pass
        elif kind == "command":
            self.commands.append((event[2], event[3]))
            self._seal(lambda: self.peer.send_command_result(event[1], 0, b"ok"))

    def _open_target(self, stream_id: int) -> None:
        if stream_id == gw.TACHYON_STREAM:
            addr = self.tachyon_addr
        elif stream_id >= gw.SSH_STREAM_MIN:
            addr = self.ssh_addr
        else:
            addr = self.luci_addr
        if addr is None:
            self._seal(lambda: self.peer.send_close(stream_id))
            return
        target = socket.create_connection(addr, timeout=5)
        target.settimeout(5)
        self._targets[stream_id] = target
        self._seal(lambda: self.peer.send_open_ack(stream_id))
        threading.Thread(target=self._forward, args=(stream_id, target), daemon=True).start()

    def _forward(self, stream_id: int, target: socket.socket) -> None:
        try:
            while True:
                data = target.recv(4096)
                if not data:
                    break
                self._seal(lambda: self.peer.send_data(stream_id, data))
        except OSError:
            pass
        finally:
            self._targets.pop(stream_id, None)
            try:
                self._seal(lambda: self.peer.send_close(stream_id))
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Unit-тесты реестра и очереди
# ---------------------------------------------------------------------------


class TestRegistry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="owrt-veil-registry-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.registry = gw.Registry(Path(self.tmp) / "veil.db")
        self.registry._open()

    def tearDown(self):
        self.registry.close()

    def test_device_round_trip(self):
        pub = ed25519_keypair()[1]
        self.registry.upsert_device("router-1", gw._hex(pub), allowed=1)
        self.assertEqual(self.registry.get_device_pub("router-1"), pub)
        device = self.registry.get_device("router-1")
        self.assertEqual(device["allowed"], 1)

    def test_next_ssh_port_monotonic(self):
        self.registry.upsert_device("a", "", allowed=1)
        self.registry.set_ssh_port("a", 22100)
        self.registry.upsert_device("b", "", allowed=1)
        self.assertEqual(self.registry.next_ssh_port(22100), 22101)

    def test_command_queue_lifecycle(self):
        self.registry.upsert_device("router-1", "", allowed=1)
        cid = self.registry.enqueue("router-1", "restart-xray", b"{}")
        row = self.registry.next_pending("router-1")
        self.assertEqual(row["id"], cid)
        self.assertEqual(row["status"], "queued")
        self.registry.mark_delivered(cid)
        self.assertEqual(self.registry.get_command(cid)["status"], "delivered")
        self.registry.mark_result(cid, 0, "ok")
        self.assertEqual(self.registry.get_command(cid)["status"], "succeeded")
        self.assertIsNone(self.registry.next_pending("router-1"))


# ---------------------------------------------------------------------------
# Unit-тесты backup/rollback
# ---------------------------------------------------------------------------


class TestBackupRollback(unittest.TestCase):
    def test_backup_rollback_round_trip(self):
        workspace = tempfile.TemporaryDirectory(prefix="owrt-veil-br-")
        self.addCleanup(workspace.cleanup)
        backup_dir = Path(workspace.name)
        state_dir = backup_dir / "state"
        config = gw.Config(
            state_dir=state_dir,
            db_path=state_dir / "veil.db",
            bind="127.0.0.1", port=0,
            api_bind="127.0.0.1", api_port=0, api_token="",
            ssh_proxy_bind="127.0.0.1", ssh_proxy_base=22100,
            allowlist_path="", auto_register=False,
            ping_interval=30, ping_timeout=10, command_timeout=120,
            connect_timeout=15, stream_timeout=20,
        )
        gateway = gw.Gateway(config)
        pub = ed25519_keypair()[1]
        gateway.registry.upsert_device("router-1", gw._hex(pub), allowed=1)
        gateway.registry.close()

        archive = backup_dir / "backup.tar.gz"
        result = gw.cmd_backup(config, str(archive))
        self.assertTrue(Path(result["path"]).is_file())

        # Повреждаем состояние.
        (state_dir / "veil.db").unlink()
        (state_dir / "hub.key").unlink()

        gw.cmd_rollback(config, str(archive))
        self.assertTrue((state_dir / "veil.db").is_file())
        self.assertTrue((state_dir / "hub.key").is_file())

        registry = gw.Registry(config.db_path)
        registry._open()
        self.addCleanup(registry.close)
        self.assertEqual(registry.get_device_pub("router-1"), pub)


class TestChunkedDecode(unittest.TestCase):
    def test_decode_chunked_single(self):
        self.assertEqual(gw._decode_chunked(b"a\r\nhello-veil\r\n0\r\n\r\n"), b"hello-veil")

    def test_decode_chunked_multiple(self):
        self.assertEqual(gw._decode_chunked(b"5\r\nhello\r\n5\r\n-veil\r\n0\r\n\r\n"), b"hello-veil")

    def test_decode_chunked_truncated(self):
        # Обрезанное тело не должно падать и терять уже прочитанные данные.
        self.assertEqual(gw._decode_chunked(b"8\r\nhello-ve"), b"hello-ve")


class _StubPeer:
    def send_open(self, stream_id):
        return b"OPEN:" + stream_id.to_bytes(2, "big")


class _StubSock:
    def __init__(self):
        self.sent = []

    def sendall(self, frame):
        self.sent.append(frame)


class TestTachyonStreamId(unittest.TestCase):
    def test_tachyon_stream_constant(self):
        self.assertEqual(gw.TACHYON_STREAM, 0xFFFF)

    def test_tachyon_stream_does_not_overlap(self):
        self.assertFalse(gw.LUCI_STREAM_MIN <= gw.TACHYON_STREAM <= gw.LUCI_STREAM_MAX)
        self.assertFalse(gw.SSH_STREAM_MIN <= gw.TACHYON_STREAM <= gw.SSH_STREAM_MAX)

    def _session(self):
        return gw.DeviceSession(None, "tachyon-unit", b"0" * 16, _StubSock(), _StubPeer())

    def test_open_tachyon_uses_dedicated_id(self):
        session = self._session()
        stream_id, _channel = session.open_stream("tachyon")
        self.assertEqual(stream_id, gw.TACHYON_STREAM)

    def test_open_tachyon_rejects_second_stream(self):
        session = self._session()
        session.open_stream("tachyon")
        with self.assertRaises(RuntimeError):
            session.open_stream("tachyon")

    def test_open_stream_rejects_unknown_kind(self):
        session = self._session()
        with self.assertRaises(ValueError):
            session.open_stream("bogus")

    def test_open_luci_and_ssh_unchanged(self):
        session = self._session()
        luci_id, _ = session.open_stream("luci")
        ssh_id, _ = session.open_stream("ssh")
        self.assertIn(luci_id, range(gw.LUCI_STREAM_MIN, gw.LUCI_STREAM_MAX + 1))
        self.assertIn(ssh_id, range(gw.SSH_STREAM_MIN, gw.SSH_STREAM_MAX + 1))


# ---------------------------------------------------------------------------
# Reconnect: заменённая сессия не должна затирать состояние новой
# ---------------------------------------------------------------------------


class TestSessionReplacement(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="owrt-veil-sess-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        state_dir = self.tmp / "state"
        self.config = gw.Config(
            state_dir=state_dir,
            db_path=state_dir / "veil.db",
            bind="127.0.0.1", port=0,
            api_bind="127.0.0.1", api_port=0, api_token="",
            ssh_proxy_bind="127.0.0.1", ssh_proxy_base=random.randint(20000, 50000),
            allowlist_path="", auto_register=True,
            ping_interval=60, ping_timeout=5, command_timeout=120,
            connect_timeout=10, stream_timeout=10,
        )
        self.gateway = gw.Gateway(self.config)
        self.gateway.registry.upsert_device("reconnect-1", "", allowed=1)

    def tearDown(self):
        self.gateway.shutdown()

    def _session(self, tag: bytes) -> "gw.DeviceSession":
        sock = mock.MagicMock()
        peer = mock.MagicMock()
        return gw.DeviceSession(self.gateway, "reconnect-1", tag * 16, sock, peer)

    def test_replaced_session_keeps_connected_status(self):
        session_a = self._session(b"a")
        self.gateway.register_session("reconnect-1", session_a)
        self.gateway.registry.touch_seen("reconnect-1", {"connected": True})

        # Новое подключение заменяет старую сессию и помечает connected.
        session_b = self._session(b"b")
        self.gateway.register_session("reconnect-1", session_b)
        self.gateway.registry.touch_seen("reconnect-1", {"connected": True})

        # Старая сессия закрывается ПОСЛЕ новой — статус не должен стать False.
        self.gateway.on_session_closed(session_a)
        status = json.loads(self.gateway.registry.get_device("reconnect-1")["status_json"])
        self.assertTrue(status.get("connected"))

        # Закрытие актуальной сессии переводит статус в False.
        self.gateway.on_session_closed(session_b)
        status = json.loads(self.gateway.registry.get_device("reconnect-1")["status_json"])
        self.assertFalse(status.get("connected"))

    def test_replaced_session_keeps_in_flight(self):
        session_a = self._session(b"a")
        self.gateway.register_session("reconnect-1", session_a)
        self.gateway._in_flight["reconnect-1"] = "cmd-1"

        session_b = self._session(b"b")
        self.gateway.register_session("reconnect-1", session_b)

        # Старая сессия не должна сбрасывать in-flight команду новой сессии.
        self.gateway.on_session_closed(session_a)
        self.assertEqual(self.gateway._in_flight.get("reconnect-1"), "cmd-1")


# ---------------------------------------------------------------------------
# Интеграционный тест (loopback)
# ---------------------------------------------------------------------------


class TestGatewayIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="owrt-veil-int-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.ssh_server = MockTCPServer(_ssh_echo_handler)
        self.luci_server = MockTCPServer(_luci_handler)
        self.addCleanup(self.ssh_server.close)
        self.addCleanup(self.luci_server.close)

        state_dir = self.tmp / "state"
        self.config = gw.Config(
            state_dir=state_dir,
            db_path=state_dir / "veil.db",
            bind="127.0.0.1", port=0,
            api_bind="127.0.0.1", api_port=0, api_token="testtoken",
            ssh_proxy_bind="127.0.0.1", ssh_proxy_base=random.randint(20000, 50000),
            allowlist_path="", auto_register=True,
            ping_interval=60, ping_timeout=5, command_timeout=120,
            connect_timeout=10, stream_timeout=10,
        )

        self.gateway = gw.Gateway(self.config)
        self._accept_thread = threading.Thread(target=self.gateway.start, daemon=True)
        self._accept_thread.start()
        assert _wait_until(lambda: self.gateway._server is not None and self.gateway._server.getsockname()[1] != 0, timeout=5)
        self.control_port = self.gateway._server.getsockname()[1]

        self.api_server = gw.VeilHTTPServer(("127.0.0.1", 0), gw.VeilAPIHandler, self.gateway)
        self.api_port = self.api_server.server_address[1]
        threading.Thread(target=self.api_server.serve_forever, daemon=True).start()

        self.device = FakeDevice(
            "router-test-1", self.control_port,
            self.ssh_server.port, self.luci_server.port,
            self.gateway.hub_pub,
        )
        self.device.register()

    def tearDown(self):
        self.device.stop.set()
        self.gateway.shutdown()
        self.api_server.shutdown()
        self.api_server.server_close()

    def _api(self, method: str, path: str, body: dict | None = None, token: bool = True):
        url = f"http://127.0.0.1:{self.api_port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if token:
            req.add_header("Authorization", "Bearer testtoken")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_enrollment_cannot_replace_or_reenable_existing_device(self):
        path = "/api/enrollment"
        payload = {"device_id": "new-device", "device_pub": "a" * 64}
        self.assertEqual(self._api("GET", path, token=False)[0], 401)
        self.assertEqual(self._api("POST", path, payload, token=False)[0], 401)
        self.assertEqual(self._api("POST", path, payload)[0], 200)
        self.assertEqual(self._api("POST", path, payload)[0], 200)
        self.assertEqual(self._api("POST", path, dict(payload, device_pub="b" * 64))[0], 409)
        self.gateway.registry.upsert_device("new-device", "a" * 64, allowed=0)
        self.assertEqual(self._api("POST", path, payload)[0], 409)
        self.assertEqual(self.gateway.registry.get_device_pub("new-device"), bytes.fromhex("a" * 64))

    def _start_device_session(self) -> None:
        self.device_thread = threading.Thread(target=self.device.run, daemon=True)
        self.device_thread.start()

        def online():
            _status, body = self._api("GET", "/status", token=False)
            data = json.loads(body.decode("utf-8"))
            return any(d["device_id"] == "router-test-1" and d["online"] for d in data.get("devices", []))

        assert _wait_until(online, timeout=10), "device did not come online"

    def _ssh_proxy_port(self) -> int:
        _status, body = self._api("GET", "/status", token=False)
        data = json.loads(body.decode("utf-8"))
        for d in data.get("devices", []):
            if d["device_id"] == "router-test-1":
                return d["ssh_proxy_port"]
        raise AssertionError("ssh_proxy_port missing")

    def test_health_and_status(self):
        status, body = self._api("GET", "/health", token=False)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])

        self._start_device_session()
        status, body = self._api("GET", "/status", token=False)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(any(d["device_id"] == "router-test-1" and d["online"] for d in data["devices"]))
        self.assertIn("hub_pub", data)

    def test_last_heartbeat_reported(self):
        # Гейтвей отдаёт wall-clock метку последнего принятого кадра (ping/pong/data)
        # как источник veil_heartbeat для Hub.
        self._start_device_session()
        status, body = self._api("GET", "/status", token=False)
        data = json.loads(body.decode("utf-8"))
        dev = next(d for d in data["devices"] if d["device_id"] == "router-test-1")
        self.assertTrue(dev["online"])
        self.assertGreater(int(dev["last_heartbeat"]), 0)

        status, body = self._api("GET", "/api/devices/router-test-1", token=False)
        detail = json.loads(body.decode("utf-8"))
        self.assertGreater(int(detail["last_heartbeat"]), 0)

    def test_command_queue_delivery(self):
        self._start_device_session()
        status, body = self._api("POST", "/api/devices/router-test-1/commands", {"command": "restart-xray"})
        self.assertEqual(status, 200)
        command_id = json.loads(body.decode("utf-8"))["id"]

        def delivered():
            _status, body2 = self._api("GET", "/api/devices/router-test-1/commands", token=False)
            for row in json.loads(body2.decode("utf-8"))["commands"]:
                if row["id"] == command_id and row["status"] == "succeeded":
                    return True
            return False

        self.assertTrue(_wait_until(delivered, timeout=10), "command was not completed")
        self.assertEqual(self.device.commands, [("restart-xray", b"")])

    def test_ssh_proxy(self):
        self._start_device_session()
        port = self._ssh_proxy_port()
        self.assertGreater(port, 0)
        client = socket.create_connection(("127.0.0.1", port), timeout=5)
        client.sendall(b"ping")
        data = _read_exact(client, 4)
        client.close()
        self.assertEqual(data, b"ping")

    def test_luci_proxy(self):
        self._start_device_session()
        status, body = self._api("GET", "/access/router-test-1/hello", token=False)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"hello-veil")

    def _start_device(self, device: "FakeDevice") -> None:
        threading.Thread(target=device.run, daemon=True).start()
        self.addCleanup(device.stop.set)

        def online():
            _status, body = self._api("GET", "/status", token=False)
            data = json.loads(body.decode("utf-8"))
            return any(d["device_id"] == device.device_id and d["online"] for d in data.get("devices", []))

        assert _wait_until(online, timeout=10), f"device {device.device_id} did not come online"

    def test_luci_proxy_forwards_response_headers(self):
        """Set-Cookie и Location от LuCI должны доходить до оператора (root cause 9C3/пустая страница)."""
        luci = MockTCPServer(_luci_cookie_handler)
        self.addCleanup(luci.close)
        device = FakeDevice(
            "router-headers-1", self.control_port,
            self.ssh_server.port, luci.port,
            self.gateway.hub_pub,
        )
        device.register()
        self._start_device(device)

        conn = http.client.HTTPConnection("127.0.0.1", self.api_port, timeout=10)
        conn.request("GET", "/access/router-headers-1/login")
        resp = conn.getresponse()
        try:
            self.assertEqual(resp.status, 302)
            set_cookies = resp.headers.get_all("Set-Cookie") or []
            self.assertIn("sysauth=abc123; Path=/", set_cookies)
            self.assertIn("sysauth_https=xyz; Path=/; Secure", set_cookies)
            self.assertEqual(resp.getheader("Location"), "/cgi-bin/luci/")
        finally:
            resp.close()
            conn.close()

    def test_luci_proxy_decodes_chunked_response(self):
        """uhttpd отдаёт CGI как chunked — гейтвей должен отдать декодированное тело."""
        luci = MockTCPServer(_luci_chunked_handler)
        self.addCleanup(luci.close)
        device = FakeDevice(
            "router-chunked-1", self.control_port,
            self.ssh_server.port, luci.port,
            self.gateway.hub_pub,
        )
        device.register()
        self._start_device(device)

        conn = http.client.HTTPConnection("127.0.0.1", self.api_port, timeout=10)
        conn.request("GET", "/access/router-chunked-1/hello")
        resp = conn.getresponse()
        try:
            self.assertEqual(resp.status, 200)
            body = resp.read()
            self.assertEqual(body, b"hello-veil-chunked")
            self.assertIsNone(resp.getheader("Transfer-Encoding"))
            self.assertEqual(resp.getheader("Content-Length"), str(len(b"hello-veil-chunked")))
        finally:
            resp.close()
            conn.close()

    def _start_tachyon_device(self, device_id: str, handler) -> None:
        tachyon = MockTCPServer(handler)
        self.addCleanup(tachyon.close)
        device = FakeDevice(
            device_id, self.control_port,
            self.ssh_server.port, self.luci_server.port,
            self.gateway.hub_pub, tachyon_port=tachyon.port,
        )
        device.register()
        self._start_device(device)

    def test_tachyon_proxy(self):
        """GET /tachyon/{device_id}/... должен идти в standalone-панель Tachyon (1680)."""
        self._start_tachyon_device("router-tachyon-1", _tachyon_handler)
        status, body = self._api("GET", "/tachyon/router-tachyon-1/", token=False)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"tachyon-veil")

    def test_tachyon_proxy_forwards_response_headers(self):
        """Set-Cookie и Location от Tachyon должны доходить до оператора."""
        self._start_tachyon_device("router-tachyon-2", _luci_cookie_handler)
        conn = http.client.HTTPConnection("127.0.0.1", self.api_port, timeout=10)
        conn.request("GET", "/tachyon/router-tachyon-2/login")
        resp = conn.getresponse()
        try:
            self.assertEqual(resp.status, 302)
            set_cookies = resp.headers.get_all("Set-Cookie") or []
            self.assertIn("sysauth=abc123; Path=/", set_cookies)
            self.assertEqual(resp.getheader("Location"), "/cgi-bin/luci/")
        finally:
            resp.close()
            conn.close()

    def test_tachyon_proxy_post(self):
        """POST (управление службами Tachyon) должен дойти до панели с телом."""
        self._start_tachyon_device("router-tachyon-3", _tachyon_post_handler)
        status, body = self._api(
            "POST", "/tachyon/router-tachyon-3/api/service",
            {"action": "restart", "unit": "tachyon"},
        )
        self.assertEqual(status, 200)
        # Обратно приходит ровно то тело, что получила панель.
        self.assertEqual(body, b'posted:{"action": "restart", "unit": "tachyon"}')

    def test_tachyon_proxy_device_offline(self):
        """Tachyon-прокси на офлайн-устройство отдаёт 502."""
        status, body = self._api("GET", "/tachyon/router-offline-1/", token=False)
        self.assertEqual(status, 502)
        self.assertIn(b"device offline", body)


# ---------------------------------------------------------------------------
# Идемпотентность SSH-слушателя (g1, t49/t51)
# ---------------------------------------------------------------------------


class TestSSHListenerIdempotency(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="owrt-veil-ssh-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        state_dir = self.tmp / "state"
        self.config = gw.Config(
            state_dir=state_dir,
            db_path=state_dir / "veil.db",
            bind="127.0.0.1", port=0,
            api_bind="127.0.0.1", api_port=0, api_token="",
            ssh_proxy_bind="127.0.0.1", ssh_proxy_base=random.randint(20000, 50000),
            allowlist_path="", auto_register=True,
            ping_interval=60, ping_timeout=5, command_timeout=120,
            connect_timeout=10, stream_timeout=10,
        )
        self.gateway = gw.Gateway(self.config)

    def tearDown(self):
        self.gateway.shutdown()

    def test_repeated_ensure_is_idempotent(self):
        """Повторный ensure_ssh_listener для того же device_id не перебинживает и не сбрасывает порт."""
        device_id = "ssh-idem-1"
        self.gateway.registry.upsert_device(device_id, "", allowed=1)
        self.gateway.ensure_ssh_listener(device_id)
        first_port = self.gateway.registry.get_ssh_port(device_id)
        self.assertGreater(first_port, 0)
        self.assertIn(device_id, self.gateway.ssh_listeners)

        self.gateway.ensure_ssh_listener(device_id)
        self.assertEqual(self.gateway.registry.get_ssh_port(device_id), first_port)
        self.assertEqual(len(self.gateway.ssh_listeners), 1)

    def test_bind_conflict_does_not_reset_port(self):
        """EADDRINUSE (порт уже занят для этого устройства) не сбрасывает ssh_proxy_port в 0."""
        device_id = "ssh-conflict-1"
        self.gateway.registry.upsert_device(device_id, "", allowed=1)
        self.gateway.registry.set_ssh_port(device_id, 22101)

        class FakeServer:
            def setsockopt(self, *_a):
                pass

            def bind(self, _addr):
                raise OSError(errno.EADDRINUSE, "Address already in use")

            def listen(self, *_a):
                pass

            def close(self):
                pass

        with mock.patch.object(gw.socket, "socket", return_value=FakeServer()):
            self.gateway.ensure_ssh_listener(device_id)

        # Порт остаётся назначенным (не «Bad port ''»), слушатель не добавлен.
        self.assertEqual(self.gateway.registry.get_ssh_port(device_id), 22101)
        self.assertNotIn(device_id, self.gateway.ssh_listeners)


if __name__ == "__main__":
    unittest.main()
