"""Unit + integration tests for Hub-side OWRT Veil integration (t7).

Проверяет: normalизацию статуса Veil из heartbeat, клиента Veil-гейтвея,
Xray-first → Veil fallback для LuCI-прокси (`proxy_access`) и SSH
(`resolve_ssh_port`/`ssh_check`), ручную проверку `/api/veil/check`, а также
выдачу локального адреса `192.168.2.1` при недоступности обоих каналов.
"""
import json
import socket
import threading
import time
import unittest
import urllib.error
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from tests.hub_http_fixture import HubHttpFixture, hub


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class MockVeilHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_HEAD(self):
        self._handle("HEAD")

    def _handle(self, method):
        gw = self.server.gateway
        gw.requests.append((method, self.path))
        path = self.path
        if path == "/health":
            self._json(200, {
                "ok": True,
                "app": "OWRT Veil Gateway",
                "version": "test",
                "sessions": sum(1 for d in gw.devices.values() if d.get("online")),
                "devices": len(gw.devices),
            })
            return
        if path.startswith("/api/devices/"):
            device_id = path.split("/")[3]
            dev = gw.devices.get(device_id)
            if dev is None:
                self._json(404, {"ok": False, "error": "unknown device"})
            else:
                self._json(200, {
                    "ok": True,
                    "device_id": device_id,
                    "online": bool(dev.get("online")),
                    "ssh_proxy_port": int(dev.get("ssh_proxy_port") or 0),
                    "last_heartbeat": int(dev.get("last_heartbeat") or 0),
                    "device_pub": "00" * 32,
                })
            return
        if path.startswith("/access/"):
            body = ('<html><head><title>LuCI</title></head><body>'
                    '<a href="/cgi-bin/luci/admin/status/overview">Status</a>'
                    '</body></html>').encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/tachyon/"):
            if method in ("POST", "PUT", "DELETE"):
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.dumps({
                    "path": path,
                    "method": method,
                    "body": self.rfile.read(length).decode("utf-8", "replace"),
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            body = ('<html><head><title>Tachyon</title></head><body>'
                    '<a href="/api/agent/v1/health">Health</a>'
                    '<img src="/assets/icon.png">'
                    '<form action="/login" method="post"></form>'
                    '</body></html>').encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "tachyon_session=veil-private; Path=/; HttpOnly")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._json(404, {"ok": False, "error": "not found"})


class MockVeilGateway:
    def __init__(self):
        self.devices = {}
        self.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockVeilHandler)
        self.server.gateway = self
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _BannerServer:
    """Однопоточный TCP-сервер, отдающий фиксированный баннер (dropbear/SSH)."""

    def __init__(self, banner):
        self.banner = banner
        self._srv = socket.socket()
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(1)
        self.port = self._srv.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        try:
            conn, _ = self._srv.accept()
            with conn:
                conn.sendall(self.banner)
        except OSError:
            pass

    def close(self):
        try:
            self._srv.close()
        except OSError:
            pass


@contextmanager
def ssh_banner_server(banner):
    server = _BannerServer(banner)
    try:
        yield server.port
    finally:
        server.close()


class _MarkerHttpHandler(BaseHTTPRequestHandler):
    """Отдаёт фиксированный маркер на любой метод — живой Xray-бэкенд в тестах."""

    def log_message(self, *args):
        pass

    def _respond(self):
        body = self.server.marker
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._respond()

    def do_POST(self):
        self._respond()

    def do_HEAD(self):
        self._respond()


class _MarkerHttpServer:
    def __init__(self, marker=b"XRAY_MARKER"):
        self.marker = marker
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _MarkerHttpHandler)
        self.server.marker = marker
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class NormalizeVeilTest(unittest.TestCase):
    def test_connected_states(self):
        for state in ("connected", "online", "registered", "running", "up", "ready"):
            self.assertTrue(hub.normalize_veil({"veil": state})["connected"], state)
            self.assertTrue(hub.normalize_veil({"veil": state})["enabled"], state)

    def test_not_installed_and_disabled(self):
        self.assertFalse(hub.normalize_veil({"veil": "not-installed"})["installed"])
        self.assertFalse(hub.normalize_veil({"veil": "disabled"})["enabled"])
        self.assertFalse(hub.normalize_veil({"veil": "unknown"})["connected"])

    def test_canonical_states(self):
        # Канонический набор Hub (NEXT-ACTIONS-OWRT-VEIL-BUGFIX.md, этап 2).
        expected = {
            "not-installed": {"installed": False, "enabled": False, "connected": False},
            "disabled": {"installed": True, "enabled": False, "connected": False},
            "starting": {"installed": True, "enabled": True, "connected": False},
            "connecting": {"installed": True, "enabled": True, "connected": False},
            "online": {"installed": True, "enabled": True, "connected": True},
            "offline": {"installed": True, "enabled": True, "connected": False},
            "error": {"installed": True, "enabled": True, "connected": False},
        }
        for raw, flags in expected.items():
            normalized = hub.normalize_veil({"veil": raw})
            self.assertEqual(normalized["state"], raw, raw)
            for key, value in flags.items():
                self.assertEqual(normalized[key], value, f"{raw}:{key}")

    def test_state_aliases(self):
        # Сырые состояния демона приводятся к каноническим.
        self.assertEqual(hub.normalize_veil({"veil": "connected"})["state"], "online")
        self.assertEqual(hub.normalize_veil({"veil": "disconnected"})["state"], "offline")
        self.assertEqual(hub.normalize_veil({"veil": "unknown"})["state"], "error")
        self.assertEqual(hub.normalize_veil({"veil": "failed"})["state"], "error")
        self.assertEqual(hub.normalize_veil({"veil": "reconnecting"})["state"], "connecting")

    def test_missing_field(self):
        status = hub.normalize_veil({})
        self.assertEqual(status["state"], "not-installed")
        self.assertFalse(status["installed"])

    def test_row_to_router_exposes_veil(self):
        data = {"id": "main", "status_json": json.dumps({"xray": "running", "veil": "connected"})}
        router = hub.row_to_router(data)
        self.assertEqual(router["status"]["xray"], "running")
        self.assertTrue(router["veil"]["connected"])
        self.assertEqual(router["veil"]["state"], "online")

    def test_row_to_router_exposes_last_check_fields(self):
        # Поля последней проверки Veil присутствуют в API карточки всегда,
        # даже до первой проверки (0 / пустые значения).
        data = {"id": "main", "status_json": json.dumps({"veil": "online"})}
        router = hub.row_to_router(data)
        self.assertEqual(router["veil_last_check_at"], 0)
        self.assertEqual(router["veil_last_check_status"], "")
        self.assertEqual(router["veil_last_check_error"], "")

    def test_row_to_router_keeps_persisted_last_check(self):
        data = {
            "id": "main",
            "status_json": json.dumps({"veil": "online"}),
            "veil_last_check_at": 1700000000,
            "veil_last_check_status": "online",
            "veil_last_check_error": "",
        }
        router = hub.row_to_router(data)
        self.assertEqual(router["veil_last_check_at"], 1700000000)
        self.assertEqual(router["veil_last_check_status"], "online")
        self.assertEqual(router["veil_last_check_error"], "")

    def test_row_to_router_veil_online_requires_fresh_heartbeat(self):
        now = int(time.time())
        fresh = {"id": "main", "last_seen": now,
                 "status_json": json.dumps({"xray": "running", "veil": "online", "heartbeat_interval": 30})}
        router = hub.row_to_router(fresh)
        self.assertTrue(router["online"])
        self.assertTrue(router["veil"]["online"])
        self.assertEqual(router["veil"]["state"], "online")

        # Протухший heartbeat: состояние демона осталось «online», но признак
        # online=False — Hub не показывает Online без реального heartbeat.
        stale = {"id": "main", "last_seen": now - 3600,
                 "status_json": json.dumps({"xray": "running", "veil": "online", "heartbeat_interval": 30})}
        router = hub.row_to_router(stale)
        self.assertFalse(router["online"])
        self.assertFalse(router["veil"]["online"])
        self.assertEqual(router["veil"]["state"], "online")

    def test_row_to_router_veil_online_via_heartbeat_independent_of_agent(self):
        # veil_heartbeat (живая сессия гейтвея) держит Veil Online, даже когда
        # heartbeat основного агента протух (Xray остановлен). Но общий статус
        # карточки привязан к Xray и остаётся offline.
        now = int(time.time())
        data = {
            "id": "main",
            "last_seen": now - 3600,
            "status_json": json.dumps({"veil": "online", "heartbeat_interval": 30}),
            "veil_last_heartbeat_at": now,
        }
        router = hub.row_to_router(data)
        self.assertFalse(router["agent_online"])
        self.assertTrue(router["veil"]["online"])
        self.assertTrue(router["veil"]["heartbeat_online"])
        self.assertTrue(router["veil_online"])
        self.assertFalse(router["online"])  # Veil не переводит карточку в «Онлайн»

    def test_row_to_router_veil_online_via_channel_probe(self):
        # Успешный channel_probe (SSH/LuCI через Veil) тоже держит Veil Online.
        now = int(time.time())
        data = {
            "id": "main",
            "last_seen": now - 3600,
            "status_json": json.dumps({"veil": "offline", "heartbeat_interval": 30}),
            "veil_last_probe_at": now,
            "veil_last_probe_status": "ok",
        }
        router = hub.row_to_router(data)
        self.assertTrue(router["veil"]["online"])
        self.assertTrue(router["veil"]["probe_online"])
        self.assertTrue(router["veil_online"])
        self.assertFalse(router["online"])

    def test_row_to_router_stale_veil_heartbeat_is_offline(self):
        now = int(time.time())
        data = {
            "id": "main",
            "last_seen": now - 3600,
            "status_json": json.dumps({"veil": "online", "heartbeat_interval": 30}),
            "veil_last_heartbeat_at": now - 3600,
        }
        router = hub.row_to_router(data)
        self.assertFalse(router["veil"]["online"])
        self.assertFalse(router["veil_online"])
        self.assertFalse(router["online"])

    def test_row_to_router_exposes_split_state_fields(self):
        data = {
            "id": "main",
            "status_json": json.dumps({"veil": "online"}),
            "veil_last_heartbeat_at": 1700000001,
            "veil_last_probe_at": 1700000002,
            "veil_last_probe_status": "ok",
            "veil_last_probe_error": "",
        }
        router = hub.row_to_router(data)
        self.assertEqual(router["veil_last_heartbeat_at"], 1700000001)
        self.assertEqual(router["veil_last_probe_at"], 1700000002)
        self.assertEqual(router["veil_last_probe_status"], "ok")
        self.assertEqual(router["veil_last_probe_error"], "")
        self.assertIn("agent_online", router)
        self.assertIn("veil_online", router)

    def test_row_to_router_exposes_admin_url_with_via_xray(self):
        # Кнопка «Админка» несёт видимый признак выбранного канала ?via=xray
        # (Xray-first → Veil fallback), а базовый access_url остаётся без него.
        router = hub.row_to_router({"id": "main", "status_json": json.dumps({"xray": "running"})})
        self.assertEqual(router["access_url"], "/access/main/")
        self.assertEqual(router["admin_url"], "/access/main/?via=xray")

    def test_row_to_router_exposes_tachyon_veil_url(self):
        # Standalone Tachyon: Xray-маршрут /tachyon/{id}/ + резервный Veil-маршрут
        # /veil-tachyon/{id}/ (публичный адрес :1680 не выдаётся — только
        # внутренние относительные маршруты Hub).
        data = {"id": "main", "status_json": json.dumps({
            "tachyon": {"checked": True, "installed": True, "mode": "standalone",
                        "port": 1680, "version": "2.0.1", "available": True}})}
        router = hub.row_to_router(data)
        self.assertEqual(router["tachyon"]["url"], "/tachyon/main/")
        self.assertEqual(router["tachyon"]["veil_url"], "/veil-tachyon/main/")
        for url in (router["tachyon"]["url"], router["tachyon"]["veil_url"]):
            self.assertNotIn("://", url)
            self.assertNotIn("1680", url)

    def test_admin_url_via_xray_when_agent_online_and_xray_running(self):
        # Xray работает (свежий heartbeat агента + xray=running) → Админка через Xray.
        now = int(time.time())
        router = hub.row_to_router({
            "id": "main",
            "last_seen": now,
            "status_json": json.dumps({"xray": "running", "veil": "online", "heartbeat_interval": 30}),
        })
        self.assertTrue(router["agent_online"])
        self.assertEqual(router["admin_url"], "/access/main/?via=xray")

    def test_admin_url_via_xray_when_xray_stopped_and_veil_online(self):
        # Xray остановлен, но Veil доступен (живая сессия гейтвея). Кнопка «Админка»
        # НЕ переключается молча на Veil: URL остаётся ?via=xray, а сама карточка
        # показывает «Офлайн» (online=False) и отключает кнопку.
        now = int(time.time())
        router = hub.row_to_router({
            "id": "main",
            "last_seen": now - 3600,
            "status_json": json.dumps({"xray": "stopped", "veil": "offline", "heartbeat_interval": 30}),
            "veil_last_heartbeat_at": now,
        })
        self.assertFalse(router["agent_online"])
        self.assertTrue(router["veil_online"])
        self.assertFalse(router["online"])
        self.assertFalse(router["xray_running"])
        self.assertEqual(router["admin_url"], "/access/main/?via=xray")

    def test_admin_url_via_xray_when_both_down(self):
        # Оба канала недоступны → карточка offline (кнопка отключена), признак
        # via=xray остаётся как дефолт, аварийный адрес показывается в карточке Veil.
        router = hub.row_to_router({
            "id": "main",
            "last_seen": 0,
            "status_json": json.dumps({"xray": "stopped", "veil": "offline", "heartbeat_interval": 30}),
        })
        self.assertFalse(router["online"])
        self.assertFalse(router["veil_online"])
        self.assertEqual(router["admin_url"], "/access/main/?via=xray")

    def test_card_status_is_bound_to_xray_not_veil(self):
        # Матрица приёмки: общий статус карточки привязан к Xray (xray_running),
        # а не к Veil и не к свежему heartbeat агента.
        now = int(time.time())
        # Xray Online + Veil Online → Онлайн, Veil Online.
        router = hub.row_to_router({
            "id": "main", "last_seen": now,
            "status_json": json.dumps({"xray": "running", "veil": "online", "heartbeat_interval": 30}),
            "veil_last_heartbeat_at": now,
        })
        self.assertTrue(router["online"])
        self.assertTrue(router["xray_running"])
        self.assertTrue(router["veil_online"])
        # Xray Stopped + Veil Online, но heartbeat агента свежий (wan_direct=1) →
        # карточка «Офлайн», Veil Online. Именно этот случай не должен быть «Онлайн».
        router = hub.row_to_router({
            "id": "main", "last_seen": now,
            "status_json": json.dumps({"xray": "stopped", "veil": "online", "heartbeat_interval": 30}),
            "veil_last_heartbeat_at": now,
        })
        self.assertTrue(router["agent_online"])
        self.assertTrue(router["veil_online"])
        self.assertFalse(router["xray_running"])
        self.assertFalse(router["online"])
        # Всё offline → Офлайн, Veil offline.
        router = hub.row_to_router({
            "id": "main", "last_seen": 0,
            "status_json": json.dumps({"xray": "stopped", "veil": "offline", "heartbeat_interval": 30}),
        })
        self.assertFalse(router["online"])
        self.assertFalse(router["veil_online"])
        self.assertEqual(router["admin_url"], "/access/main/?via=xray")

    def test_persist_veil_heartbeat_and_probe(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "hub.db"
            with hub.connect(db_path) as conn:
                hub.init_db(conn)
                hub.upsert_router(conn, {"id": "main", "name": "Main"})
                hub.persist_veil_heartbeat(conn, "main", 1700000000)
                hub.persist_veil_probe(conn, "main", 1700000001, "ok", "")
                conn.commit()
            with hub.connect(db_path) as conn:
                hub.init_db(conn)
                row = hub.get_router(conn, "main")
                self.assertEqual(int(row["veil_last_heartbeat_at"]), 1700000000)
                self.assertEqual(int(row["veil_last_probe_at"]), 1700000001)
                self.assertEqual(row["veil_last_probe_status"], "ok")
                self.assertEqual(row["veil_last_probe_error"], "")


class VeilClientTest(unittest.TestCase):
    def setUp(self):
        self.gw = MockVeilGateway()
        self.addCleanup(self.gw.close)
        self.client = hub.VeilClient(base_url=self.gw.url(), timeout=2, cache_ttl=0)
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22123}

    def test_health_and_check(self):
        health = self.client.health()
        self.assertTrue(health["ok"])
        check = self.client.check()
        self.assertTrue(check["ok"])
        self.assertEqual(check["app"], "OWRT Veil Gateway")

    def test_device_snapshot_and_ssh_port(self):
        self.assertTrue(self.client.device_online("main"))
        self.assertEqual(self.client.ssh_port("main"), 22123)
        self.assertEqual(self.client.device_snapshot("main")["ssh_proxy_port"], 22123)

    def test_missing_and_offline_devices(self):
        self.assertFalse(self.client.device_online("missing"))
        self.assertEqual(self.client.ssh_port("missing"), 0)
        self.gw.devices["offline"] = {"online": False, "ssh_proxy_port": 22124}
        self.assertFalse(self.client.device_online("offline"))
        self.assertEqual(self.client.ssh_port("offline"), 0)

    def test_luci_path(self):
        self.assertEqual(self.client.luci_path("main", "/cgi-bin/luci/"), "/access/main/cgi-bin/luci/")

    def test_tachyon_path(self):
        self.assertEqual(self.client.tachyon_path("main", "/"), "/tachyon/main/")
        self.assertEqual(self.client.tachyon_path("main", "/api/status"), "/tachyon/main/api/status")

    def test_check_unavailable(self):
        client = hub.VeilClient(base_url="http://127.0.0.1:1", timeout=1)
        self.assertFalse(client.check()["ok"])


class VeilHubIntegrationTest(HubHttpFixture):
    def setUp(self):
        super().setUp()
        self.gw = MockVeilGateway()
        self.addCleanup(self.gw.close)
        self.app.veil = hub.VeilClient(base_url=self.gw.url(), timeout=2, cache_ttl=0)
        self.dead_entry = free_port()
        self.dead_ssh = free_port()
        with self.app.conn() as conn:
            hub.upsert_router(conn, {
                "id": "main",
                "name": "Main router",
                "entry_port": self.dead_entry,
                "ssh_entry_port": self.dead_ssh,
                "admin_host": "127.0.0.1",
                "admin_port": 80,
            })

    def test_veil_check_api(self):
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22125}
        body, _headers = self.request("/api/veil/check")
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertTrue(data["gateway"]["ok"])
        self.assertTrue(any(r["id"] == "main" for r in data["routers"]))

    def test_veil_check_persists_timestamp_and_status(self):
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22128}
        body, _headers = self.request("/api/veil/check")
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        row = next(r for r in data["routers"] if r["id"] == "main")
        self.assertEqual(row["veil_last_check_status"], "online")
        self.assertEqual(row["veil_last_check_error"], "")
        self.assertGreater(row["veil_last_check_at"], 0)
        # Сохранено в БД и переживает повторную выборку (reload карточки).
        with self.app.conn() as conn:
            db_row = hub.get_router(conn, "main")
        self.assertEqual(int(db_row["veil_last_check_at"]), row["veil_last_check_at"])
        self.assertEqual(db_row["veil_last_check_status"], "online")
        self.assertEqual(db_row["veil_last_check_error"], "")
        # Поля возвращаются в API карточки (/api/routers).
        body, _headers = self.request("/api/routers")
        routers = json.loads(body.decode("utf-8"))["routers"]
        card = next(r for r in routers if r["id"] == "main")
        self.assertEqual(card["veil_last_check_at"], row["veil_last_check_at"])
        self.assertEqual(card["veil_last_check_status"], "online")
        self.assertEqual(card["veil_last_check_error"], "")

    def test_veil_check_offline_device_persists_offline(self):
        self.gw.devices["main"] = {"online": False, "ssh_proxy_port": 0}
        body, _headers = self.request("/api/veil/check")
        data = json.loads(body.decode("utf-8"))
        row = next(r for r in data["routers"] if r["id"] == "main")
        self.assertEqual(row["veil_last_check_status"], "offline")
        self.assertFalse(row["veil_online"])
        self.assertGreater(row["veil_last_check_at"], 0)

    def test_veil_check_gateway_error_keeps_timestamp(self):
        # Сначала успешная проверка записывает timestamp.
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22129}
        body, _headers = self.request("/api/veil/check")
        data = json.loads(body.decode("utf-8"))
        first_ts = next(r for r in data["routers"] if r["id"] == "main")["veil_last_check_at"]
        self.assertGreater(first_ts, 0)
        # Гейтвей падает: проверка завершается ошибкой, timestamp не обновляется.
        self.app.veil = hub.VeilClient(base_url="http://127.0.0.1:1", timeout=1, cache_ttl=0)
        body, _headers = self.request("/api/veil/check")
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertFalse(data["gateway"]["ok"])
        row = next(r for r in data["routers"] if r["id"] == "main")
        self.assertEqual(row["veil_last_check_status"], "error")
        self.assertTrue(row["veil_last_check_error"])
        with self.app.conn() as conn:
            db_row = hub.get_router(conn, "main")
        self.assertEqual(int(db_row["veil_last_check_at"]), first_ts)
        self.assertEqual(db_row["veil_last_check_status"], "error")
        self.assertTrue(db_row["veil_last_check_error"])

    def test_ssh_check_veil_fallback(self):
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22126}
        body, _headers = self.request("/api/ssh/main/check")
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["tcp_ok"], data)
        self.assertEqual(data["channel"], "veil")
        self.assertEqual(data["port"], 22126)

    def test_ssh_check_both_down_local_address(self):
        self.gw.devices["main"] = {"online": False, "ssh_proxy_port": 0}
        body, _headers = self.request("/api/ssh/main/check")
        data = json.loads(body.decode("utf-8"))
        self.assertFalse(data["tcp_ok"])
        self.assertEqual(data.get("local_address"), hub.VEIL_LOCAL_ADDRESS)

    def test_proxy_access_veil_fallback(self):
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22127}
        body, _headers = self.request("/access/main/")
        text = body.decode("utf-8")
        self.assertIn("LuCI", text)
        self.assertIn("/access/main/cgi-bin/luci", text)
        self.assertTrue(any(p.startswith("/access/main") for _m, p in self.gw.requests))

    def test_proxy_access_forced_veil(self):
        # `?via=veil` принудительно идёт через Veil-гейтвей, а сам параметр
        # не пересылается устройству/гейтвею.
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22127}
        body, _headers = self.request("/access/main/?via=veil")
        text = body.decode("utf-8")
        self.assertIn("LuCI", text)
        self.assertIn("/access/main/cgi-bin/luci", text)
        paths = [p for _m, p in self.gw.requests]
        self.assertTrue(any(p == "/access/main/" for p in paths))
        self.assertFalse(any("via=veil" in p for p in paths))

    def test_proxy_access_xray_first_marker(self):
        # `?via=xray` — видимый признак Xray-first: Xray-порт «мёртв», поэтому
        # запрос автоматически падает на Veil-гейтвей, а сам параметр `via`
        # не пересылается устройству/гейтвею.
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22127}
        body, _headers = self.request("/access/main/?via=xray")
        text = body.decode("utf-8")
        self.assertIn("LuCI", text)
        self.assertIn("/access/main/cgi-bin/luci", text)
        paths = [p for _m, p in self.gw.requests]
        self.assertTrue(any(p == "/access/main/" for p in paths))
        self.assertFalse(any("via=xray" in p for p in paths))

    def _request_cookie(self, path, cookie_header, method="GET", body=None):
        headers = {"Cookie": cookie_header}
        raw = None
        if body is not None:
            raw = body if isinstance(body, bytes) else body.encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            data=raw, headers=headers, method=method,
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.read(), response.headers

    def test_veil_cookie_persists_forced_routing(self):
        # «Открыть через Veil» (?via=veil) фиксирует per-router cookie, и ВСЕ
        # последующие LuCI-запросы выбранной сессии (подресурсы, POST/RPC)
        # идут через Veil, а НЕ переключаются на живой Xray-бэкенд.
        xray_srv = _MarkerHttpServer(b"XRAY_MARKER")
        self.addCleanup(xray_srv.close)
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22127}
        with self.app.conn() as conn:
            conn.execute(
                "update routers set entry_port = ? where id = 'main'",
                (xray_srv.port,),
            )
        # Первый GET с ?via=veil форсирует Veil и выставляет cookie.
        body, headers = self.request("/access/main/?via=veil")
        self.assertIn("LuCI", body.decode("utf-8"))
        set_cookies = headers.get_all("Set-Cookie") or []
        self.assertTrue(any("owrt_remote_via=veil" in c for c in set_cookies), set_cookies)
        # Последующий POST (/cgi-bin/ubus, без ?via) с cookie идёт через Veil,
        # а не через живой Xray-бэкенд.
        body2, _headers2 = self._request_cookie(
            "/access/main/cgi-bin/ubus",
            "owrt_remote_session=session-test; owrt_remote_via=veil",
            method="POST", body="{}",
        )
        text2 = body2.decode("utf-8")
        self.assertIn("LuCI", text2)
        self.assertNotIn("XRAY_MARKER", text2)
        # Явный ?via=xray сбрасывает cookie и возвращает Xray-first (живой Xray).
        body3, headers3 = self.request("/access/main/?via=xray")
        self.assertIn("XRAY_MARKER", body3.decode("utf-8"))
        set_cookies3 = headers3.get_all("Set-Cookie") or []
        self.assertTrue(any("owrt_remote_via=" in c and "veil" not in c for c in set_cookies3), set_cookies3)

    def test_veil_cookie_ignored_when_via_xray_explicit(self):
        # Даже с cookie=veil явный ?via=xray возвращает Xray-first (живой Xray).
        xray_srv = _MarkerHttpServer(b"XRAY_MARKER")
        self.addCleanup(xray_srv.close)
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22127}
        with self.app.conn() as conn:
            conn.execute(
                "update routers set entry_port = ? where id = 'main'",
                (xray_srv.port,),
            )
        body, _headers = self._request_cookie(
            "/access/main/?via=xray",
            "owrt_remote_session=session-test; owrt_remote_via=veil",
        )
        self.assertIn("XRAY_MARKER", body.decode("utf-8"))

    def test_proxy_access_both_down_local_address(self):
        self.gw.devices["main"] = {"online": False, "ssh_proxy_port": 0}
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("/access/main/")
        self.assertEqual(ctx.exception.code, 502)
        self.assertIn(hub.VEIL_LOCAL_ADDRESS, ctx.exception.read().decode("utf-8"))

    def _setup_standalone_tachyon(self, router_id="main"):
        with self.app.conn() as conn:
            conn.execute(
                "update routers set status_json=? where id=?",
                (json.dumps({"tachyon": {"checked": True, "installed": True,
                                         "mode": "standalone", "port": 1680,
                                         "version": "2.0.1", "available": True}}),
                 router_id),
            )

    def _tachyon_request(self, path, method="GET", origin=True, body=None, follow_redirects=True):
        headers = {"Cookie": "owrt_remote_session=session-test"}
        if origin:
            headers["Origin"] = f"http://127.0.0.1:{self.server.server_port}"
        raw = None
        if body is not None:
            raw = body if isinstance(body, bytes) else body.encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            data=raw, headers=headers, method=method,
        )
        opener = urllib.request.build_opener(
            urllib.request.HTTPHandler,
        ) if follow_redirects else urllib.request.build_opener(
            urllib.request.HTTPHandler, _NoRedirect,
        )
        try:
            with opener.open(req, timeout=5) as response:
                return response.status, response.read(), response.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers

    def test_proxy_tachyon_via_veil_standalone(self):
        # Xray остановлен, Veil online → /veil-tachyon/{id}/ проксирует
        # standalone-панель Tachyon через Veil-поток 0xFFFF (не через Xray).
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22150}
        self._setup_standalone_tachyon()
        status, body, headers = self._tachyon_request("/veil-tachyon/main/")
        self.assertEqual(status, 200, body)
        text = body.decode("utf-8")
        self.assertIn("Tachyon", text)
        self.assertIn("/veil-tachyon/main/api/agent/v1/health", text)
        self.assertIn("/veil-tachyon/main/assets/icon.png", text)
        self.assertIn("/veil-tachyon/main/login", text)
        self.assertIn('const prefix = "/veil-tachyon/main"', text)
        paths = [p for _m, p in self.gw.requests]
        self.assertTrue(any(p == "/tachyon/main/" for p in paths), paths)
        set_cookies = headers.get_all("Set-Cookie") or []
        self.assertTrue(any("Path=/veil-tachyon/main/" in c for c in set_cookies), set_cookies)

    def test_proxy_tachyon_via_veil_post_forwarded(self):
        # POST-запросы управления службами Tachyon идут через Veil-поток,
        # Origin не протекает на гейтвей/устройство, а параметр/тело доставлены.
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22151}
        self._setup_standalone_tachyon()
        status, body, _headers = self._tachyon_request(
            "/veil-tachyon/main/api/settings", method="POST", body='{"a":1}',
        )
        self.assertEqual(status, 200, body)
        result = json.loads(body.decode("utf-8"))
        self.assertEqual(result["method"], "POST")
        self.assertEqual(result["path"], "/tachyon/main/api/settings")
        self.assertEqual(result["body"], '{"a":1}')

    def test_proxy_tachyon_via_veil_rejects_foreign_origin(self):
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22152}
        self._setup_standalone_tachyon()
        status, body, _headers = self._tachyon_request(
            "/veil-tachyon/main/api/settings", method="POST", origin=False,
        )
        self.assertEqual(status, 403, body)
        self.assertIn("Недопустимый источник", body.decode("utf-8"))

    def test_proxy_tachyon_via_veil_offline(self):
        # Veil offline → честный 502 с локальным адресом (без fallback на Xray).
        self.gw.devices["main"] = {"online": False, "ssh_proxy_port": 0}
        self._setup_standalone_tachyon()
        status, body, _headers = self._tachyon_request("/veil-tachyon/main/")
        self.assertEqual(status, 502)
        self.assertIn(hub.VEIL_LOCAL_ADDRESS, body.decode("utf-8"))

    def test_proxy_tachyon_via_veil_luci_mode_redirects(self):
        # LuCI-режим Tachyon живёт внутри LuCI → редирект на LuCI через Veil.
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22153}
        with self.app.conn() as conn:
            conn.execute(
                "update routers set status_json=? where id='main'",
                (json.dumps({"tachyon": {"checked": True, "installed": True,
                                         "mode": "luci", "port": 0,
                                         "version": "1.3.13", "available": True}}),),
            )
        status, _body, headers = self._tachyon_request("/veil-tachyon/main/", follow_redirects=False)
        self.assertEqual(status, 302)
        self.assertEqual(
            headers.get("Location"),
            "/access/main/cgi-bin/luci/admin/services/tachyon?via=veil",
        )

    def test_proxy_tachyon_via_veil_not_installed(self):
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22154}
        with self.app.conn() as conn:
            conn.execute("update routers set status_json='{}' where id='main'")
        status, body, _headers = self._tachyon_request("/veil-tachyon/main/")
        self.assertEqual(status, 404)
        self.assertIn("Tachyon не обнаружен", body.decode("utf-8"))

    def test_ssh_page_forced_veil(self):
        # «SSH через Veil»: /ssh/{id}/?via=veil отдаёт терминал с via=veil
        # в путях websocket/check/session, чтобы все три пути принудительно шли
        # через Veil (Xray не используется).
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22130}
        body, _headers = self.request("/ssh/main/?via=veil")
        text = body.decode("utf-8")
        self.assertIn("&via=veil", text)
        self.assertIn("/ssh-ws/main", text)

    def test_ssh_page_forced_veil_unavailable(self):
        # Veil недоступен → понятная ошибка 502 с локальным адресом роутера.
        self.gw.devices["main"] = {"online": False, "ssh_proxy_port": 0}
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("/ssh/main/?via=veil")
        self.assertEqual(ctx.exception.code, 502)
        self.assertIn(hub.VEIL_LOCAL_ADDRESS, ctx.exception.read().decode("utf-8"))

    def test_ssh_check_forced_veil_ignores_xray(self):
        # Xray-порт «слушается» (TCP ok), но via=veil принудительно выбирает Veil.
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22131}
        with mock.patch.object(hub.Handler, "router_ssh_tcp_status", return_value=(True, 5001, "")):
            body, _headers = self.request("/api/ssh/main/check")
            self.assertEqual(json.loads(body.decode("utf-8"))["channel"], "xray")
            body, _headers = self.request("/api/ssh/main/check?via=veil")
            data = json.loads(body.decode("utf-8"))
            self.assertTrue(data["tcp_ok"], data)
            self.assertEqual(data["channel"], "veil")
            self.assertEqual(data["port"], 22131)

    def test_ssh_check_forced_veil_unavailable(self):
        self.gw.devices["main"] = {"online": False, "ssh_proxy_port": 0}
        body, _headers = self.request("/api/ssh/main/check?via=veil")
        data = json.loads(body.decode("utf-8"))
        self.assertFalse(data["tcp_ok"])
        self.assertIsNone(data.get("channel"))
        self.assertEqual(data.get("error"), "Veil недоступен")

    def test_ssh_check_veil_records_channel_probe(self):
        # Успешная проверка SSH через Veil (channel_probe) обновляет
        # veil_last_probe_at/status и veil_last_heartbeat_at.
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22140,
                                   "last_heartbeat": int(time.time())}
        body, _headers = self.request("/api/ssh/main/check?via=veil")
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["tcp_ok"], data)
        self.assertEqual(data["channel"], "veil")
        with self.app.conn() as conn:
            row = hub.get_router(conn, "main")
        self.assertGreater(int(row["veil_last_probe_at"]), 0)
        self.assertEqual(row["veil_last_probe_status"], "ok")
        self.assertEqual(row["veil_last_probe_error"], "")
        self.assertGreater(int(row["veil_last_heartbeat_at"]), 0)

    def test_offline_gated_by_live_veil_heartbeat(self):
        # Агент протух (Xray остановлен), но живая сессия Veil-гейтвея держит
        # Veil Online. Общий статус карточки остаётся «Офлайн» (привязан к Xray),
        # а Veil — отдельный независимый статус Online.
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22141,
                                   "last_heartbeat": int(time.time())}
        with self.app.conn() as conn:
            conn.execute(
                "update routers set last_seen = ?, status_json = ? where id = 'main'",
                (int(time.time()) - 3600, json.dumps({"veil": "online", "heartbeat_interval": 30})),
            )
        snapshot = self.app.snapshot_router_states()
        entry = snapshot["main"]
        self.assertFalse(entry["online"])
        router = entry["router"]
        self.assertTrue(router["veil"]["online"])
        self.assertFalse(router["agent_online"])
        self.assertTrue(router["veil_online"])

    def test_agent_timeout_notifies_primary_down_even_when_veil_online(self):
        # Основной агент просрочен (>180с), Veil остаётся online → уведомление
        # «Роутер пропал из сети» с текстом «Основной агент недоступен. OWRT Veil
        # продолжает работать.», а не молчание из-за живого Veil.
        self.gw.devices["main"] = {"online": True, "ssh_proxy_port": 22142,
                                   "last_heartbeat": int(time.time())}
        hub.save_notifications([])
        with self.app.conn() as conn:
            conn.execute(
                "update routers set last_seen = ?, status_json = ? where id = 'main'",
                (int(time.time()), json.dumps({"xray": "running", "veil": "online", "heartbeat_interval": 30})),
            )
        self.app.prime_router_state_snapshot()
        with self.app.conn() as conn:
            conn.execute(
                "update routers set last_seen = ? where id = 'main'",
                (int(time.time()) - 3600,),
            )
        self.app.check_router_state_changes()
        items = hub.load_notifications()
        offline = [i for i in items if i.get("kind") == "router_offline"
                   and (i.get("data") or {}).get("router_id") == "main"]
        self.assertTrue(offline, items)
        self.assertEqual(offline[0]["title"], "Роутер пропал из сети")
        self.assertIn("Основной агент недоступен", offline[0]["body"])
        self.assertIn("OWRT Veil продолжает работать", offline[0]["body"])

    def test_offline_when_both_agent_and_veil_down(self):
        # И агент, и Veil недоступны → роутер полностью offline.
        self.gw.devices["main"] = {"online": False, "ssh_proxy_port": 0}
        with self.app.conn() as conn:
            conn.execute(
                "update routers set last_seen = ? where id = 'main'",
                (int(time.time()) - 3600,),
            )
        snapshot = self.app.snapshot_router_states()
        entry = snapshot["main"]
        self.assertFalse(entry["online"])
        self.assertFalse(entry["router"]["agent_online"])
        self.assertFalse(entry["router"]["veil_online"])


class ResolveSshPortTest(unittest.TestCase):
    """Проверка выбора канала SSH без полного HTTP-сервера Hub."""

    def _handler(self, row, xray_ok, veil_port):
        handler = hub.Handler.__new__(hub.Handler)
        server = mock.Mock()
        server.app = mock_app(veil_port)
        handler.server = server
        with mock.patch.object(
            handler, "router_ssh_tcp_status", return_value=(xray_ok, row["ssh_entry_port"] if xray_ok else 0, "")
        ):
            return handler.resolve_ssh_port(row)

    def test_xray_first(self):
        port, channel = self._handler({"id": "main", "ssh_entry_port": 5001}, xray_ok=True, veil_port=22100)
        self.assertEqual((port, channel), (5001, "xray"))

    def test_veil_fallback(self):
        port, channel = self._handler({"id": "main", "ssh_entry_port": 5001}, xray_ok=False, veil_port=22101)
        self.assertEqual((port, channel), (22101, "veil"))

    def test_both_down(self):
        port, channel = self._handler({"id": "main", "ssh_entry_port": 5001}, xray_ok=False, veil_port=0)
        self.assertEqual((port, channel), (0, ""))

    def test_force_veil_skips_xray(self):
        # «SSH через Veil»: Xray-порт не проверяется и не используется.
        handler = hub.Handler.__new__(hub.Handler)
        server = mock.Mock()
        server.app = mock_app(22102)
        handler.server = server
        with mock.patch.object(handler, "router_ssh_tcp_status", return_value=(True, 5001, "")) as probe:
            port, channel = handler.resolve_ssh_port({"id": "main", "ssh_entry_port": 5001}, force_veil=True)
        probe.assert_not_called()
        self.assertEqual((port, channel), (22102, "veil"))

    def test_force_veil_down(self):
        handler = hub.Handler.__new__(hub.Handler)
        server = mock.Mock()
        server.app = mock_app(0)
        handler.server = server
        port, channel = handler.resolve_ssh_port({"id": "main", "ssh_entry_port": 5001}, force_veil=True)
        self.assertEqual((port, channel), (0, ""))


class _FakeVeil:
    def __init__(self, port):
        self.port = port

    def ssh_port(self, device_id):
        return self.port


def mock_app(veil_port):
    app = mock.Mock()
    app.veil = _FakeVeil(veil_port)
    return app


class VeilSshProbeTest(unittest.TestCase):
    """«SSH через Veil»: channel_probe по фактическому SSH-баннеру (dropbear)."""

    def _handler(self):
        return hub.Handler.__new__(hub.Handler)

    def test_banner_ok_dropbear(self):
        handler = self._handler()
        with ssh_banner_server(b"SSH-2.0-dropbear_2022.82\r\n") as port:
            self.assertTrue(handler.veil_ssh_banner_ok(port))

    def test_banner_ok_generic_ssh(self):
        handler = self._handler()
        with ssh_banner_server(b"SSH-2.0-OpenSSH_9.6\r\n") as port:
            self.assertTrue(handler.veil_ssh_banner_ok(port))

    def test_banner_not_ssh(self):
        handler = self._handler()
        with ssh_banner_server(b"HTTP/1.1 200 OK\r\n") as port:
            self.assertFalse(handler.veil_ssh_banner_ok(port))

    def test_banner_closed_port(self):
        handler = self._handler()
        self.assertFalse(handler.veil_ssh_banner_ok(free_port()))

    def test_banner_zero_port(self):
        handler = self._handler()
        self.assertFalse(handler.veil_ssh_banner_ok(0))

    def test_record_probe_on_banner_ok(self):
        handler = self._handler()
        with mock.patch.object(handler, "veil_ssh_banner_ok", return_value=True), \
             mock.patch.object(handler, "record_veil_probe") as record:
            handler._record_veil_ssh_probe("main", "veil", 22100)
        record.assert_called_once_with("main", True)

    def test_no_record_when_banner_fails(self):
        # Баннер не подтвердился → channel_probe не пишется и статус не меняется.
        handler = self._handler()
        with mock.patch.object(handler, "veil_ssh_banner_ok", return_value=False), \
             mock.patch.object(handler, "record_veil_probe") as record:
            handler._record_veil_ssh_probe("main", "veil", 22100)
        record.assert_not_called()

    def test_no_record_when_not_veil(self):
        # Xray-канал (обычный SSH) не пишет channel_probe Veil и не трогает баннер.
        handler = self._handler()
        with mock.patch.object(handler, "record_veil_probe") as record, \
             mock.patch.object(handler, "veil_ssh_banner_ok") as banner:
            handler._record_veil_ssh_probe("main", "xray", 5001)
        record.assert_not_called()
        banner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
