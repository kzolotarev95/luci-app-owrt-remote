"""Тесты CLI `enqueue` и общего пути очереди/доставки команд OWRT Veil.

Проверяют, что CLI `enqueue` больше не создаёт собственный ``Gateway`` без
сессий, а эмулирует ``POST /api/devices/{id}/commands`` к работающему демону,
поэтому доставка идёт через живой ``pump_commands`` так же, как у API:

1. активная сессия — команда доставляется онлайн-устройству и завершается
   ``succeeded``;
2. offline-устройство — команда остаётся ``queued`` и не падает;
3. повторная доставка — тот же ``command_id`` (идемпотентность);
4. ошибочный device ID — понятная ошибка 404, без падения;
5. результат выполнения — ``succeeded``/``failed``;
6. CLI и API дают одинаковое поведение.

Запуск:
    python -m pytest tests/test_veil_gateway_enqueue.py -v
    python -m unittest tests.test_veil_gateway_enqueue -v
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import random
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import importlib.util  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "vps") not in sys.path:
    sys.path.insert(0, str(REPO / "vps"))

_SPEC = importlib.util.spec_from_file_location("owrt_veil_gateway", REPO / "vps" / "owrt-veil-gateway.py")
assert _SPEC is not None and _SPEC.loader is not None
gw = importlib.util.module_from_spec(_SPEC)
sys.modules["owrt_veil_gateway"] = gw
_SPEC.loader.exec_module(gw)


def _config(state_dir: Path, api_port: int = 0, api_token: str = "") -> gw.Config:
    return gw.Config(
        state_dir=state_dir,
        db_path=state_dir / "veil.db",
        bind="127.0.0.1", port=0,
        api_bind="127.0.0.1", api_port=api_port, api_token=api_token,
        ssh_proxy_bind="127.0.0.1", ssh_proxy_base=random.randint(20000, 50000),
        allowlist_path="", auto_register=False,
        ping_interval=60, ping_timeout=5, command_timeout=120,
        connect_timeout=10, stream_timeout=10,
    )


class MockSession:
    """Минимальная сессия для проверки pump_commands без полного handshake."""

    def __init__(self, device_id: str, gateway: gw.Gateway, auto_result=None, auto_text: bytes = b"ok"):
        self.device_id = device_id
        self.gateway = gateway
        self._alive = threading.Event()
        self._alive.set()
        self.sent: list[tuple[bytes, str, bytes]] = []
        self.auto_result = auto_result
        self.auto_text = auto_text

    def send_command(self, command_id: bytes, command: str, params: bytes) -> None:
        self.sent.append((command_id, command, params))
        if self.auto_result is not None:
            self.gateway.on_command_result(self, command_id, self.auto_result, self.auto_text)

    def shutdown(self) -> None:
        self._alive.clear()


class TestSubmitCommand(unittest.TestCase):
    """Unit-тесты общего пути постановки/доставки (submit_command + pump_commands)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="owrt-veil-enq-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.gateway = gw.Gateway(_config(self.tmp / "state"))

    def tearDown(self):
        self.gateway.shutdown()

    def _register(self, device_id: str) -> None:
        self.gateway.registry.upsert_device(device_id, "", allowed=1)

    def test_online_delivery_succeeded(self):
        self._register("dev-1")
        session = MockSession("dev-1", self.gateway, auto_result=0)
        self.gateway.sessions["dev-1"] = session

        cid = self.gateway.enqueue("dev-1", "restart-xray", b"{}")

        self.assertEqual(session.sent, [(bytes.fromhex(cid), "restart-xray", b"{}")])
        self.assertEqual(self.gateway.registry.get_command(cid)["status"], "succeeded")

    def test_offline_stays_queued(self):
        self._register("dev-1")
        cid = self.gateway.enqueue("dev-1", "restart-xray", b"")
        row = self.gateway.registry.get_command(cid)
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["device_id"], "dev-1")

    def test_unknown_device_returns_404(self):
        status, payload = gw.submit_command(self.gateway, "nope", "restart-xray", b"")
        self.assertEqual(status, 404)
        self.assertEqual(payload["ok"], False)
        self.assertIn("unknown device", payload["error"])

    def test_empty_command_returns_400(self):
        self._register("dev-1")
        status, payload = gw.submit_command(self.gateway, "dev-1", "  ", b"")
        self.assertEqual(status, 400)
        self.assertEqual(payload["ok"], False)

    def test_command_result_failed(self):
        self._register("dev-1")
        session = MockSession("dev-1", self.gateway, auto_result=1, auto_text=b"boom")
        self.gateway.sessions["dev-1"] = session
        cid = self.gateway.enqueue("dev-1", "restart-xray", b"")
        row = self.gateway.registry.get_command(cid)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["result"], "boom")

    def test_idempotent_command_id_on_redelivery(self):
        self._register("dev-1")
        session = MockSession("dev-1", self.gateway, auto_result=None)
        self.gateway.sessions["dev-1"] = session

        cid = self.gateway.enqueue("dev-1", "restart-xray", b"{}")
        self.assertEqual(self.gateway.registry.get_command(cid)["status"], "delivered")
        self.assertEqual(len(session.sent), 1)

        # Повторный pump в момент in-flight не доставляет команду второй раз.
        self.gateway.pump_commands("dev-1")
        self.assertEqual(len(session.sent), 1)

        # Имитация таймаута (unconfirmed) и повторной доставки при reconnect:
        # команда пересылается с тем же command_id (идемпотентный ключ).
        self.gateway.registry.mark_unconfirmed(cid)
        with self.gateway._inflight_lock:
            self.gateway._in_flight.pop("dev-1", None)
        self.gateway.pump_commands("dev-1")
        self.assertEqual(len(session.sent), 2)
        self.assertEqual(session.sent[0][0], session.sent[1][0])
        self.assertEqual(session.sent[1][0], bytes.fromhex(cid))

    def test_distinct_command_ids_for_two_commands(self):
        self._register("dev-1")
        session = MockSession("dev-1", self.gateway, auto_result=0)
        self.gateway.sessions["dev-1"] = session
        cid1 = self.gateway.enqueue("dev-1", "a", b"")
        cid2 = self.gateway.enqueue("dev-1", "b", b"")
        self.assertNotEqual(cid1, cid2)
        self.assertEqual({row["status"] for row in self.gateway.registry.list_commands("dev-1")}, {"succeeded"})


class TestCLIAndAPIEquivalence(unittest.TestCase):
    """CLI `enqueue` (api_submit_command) и API POST идут одним путём."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="owrt-veil-cli-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.config = _config(self.tmp / "state")
        self.gateway = gw.Gateway(self.config)
        self.api_server = gw.VeilHTTPServer(("127.0.0.1", 0), gw.VeilAPIHandler, self.gateway)
        self.api_port = self.api_server.server_address[1]
        self.config.api_port = self.api_port  # CLI указывает на работающий демон
        threading.Thread(target=self.api_server.serve_forever, daemon=True).start()

        self.gateway.registry.upsert_device("dev-online", "", allowed=1)
        self.gateway.registry.upsert_device("dev-offline", "", allowed=1)
        self.online = MockSession("dev-online", self.gateway, auto_result=0)
        self.gateway.sessions["dev-online"] = self.online

    def tearDown(self):
        self.gateway.shutdown()
        self.api_server.shutdown()
        self.api_server.server_close()

    def _api_post(self, device_id: str, command: str) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.api_port}/api/devices/{urllib.parse.quote(device_id, safe='')}/commands"
        req = urllib.request.Request(url, data=json.dumps({"command": command}).encode("utf-8"), method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_api_and_cli_both_deliver_online(self):
        api_status, api_body = self._api_post("dev-online", "restart-xray")
        self.assertEqual(api_status, 200)
        self.assertTrue(api_body["ok"])
        self.assertEqual(self.gateway.registry.get_command(api_body["id"])["status"], "succeeded")

        cli = gw.api_submit_command(self.config, "dev-online", "reload-xray", b"")
        self.assertEqual(cli["status"], 200)
        self.assertTrue(cli["body"]["ok"])
        self.assertEqual(self.gateway.registry.get_command(cli["body"]["id"])["status"], "succeeded")

        self.assertEqual([c for _, c, _ in self.online.sent], ["restart-xray", "reload-xray"])

    def test_api_and_cli_both_keep_offline_queued(self):
        api_status, api_body = self._api_post("dev-offline", "restart-xray")
        self.assertEqual(api_status, 200)
        self.assertEqual(self.gateway.registry.get_command(api_body["id"])["status"], "queued")

        cli = gw.api_submit_command(self.config, "dev-offline", "reload-xray", b"")
        self.assertEqual(cli["status"], 200)
        self.assertEqual(self.gateway.registry.get_command(cli["body"]["id"])["status"], "queued")

    def test_api_and_cli_both_error_on_unknown_device(self):
        api_status, api_body = self._api_post("dev-unknown", "restart-xray")
        self.assertEqual(api_status, 404)
        self.assertIn("unknown device", api_body["error"])

        cli = gw.api_submit_command(self.config, "dev-unknown", "restart-xray", b"")
        self.assertEqual(cli["status"], 404)
        self.assertIn("unknown device", cli["body"]["error"])

    def test_cmd_enqueue_prints_ok_for_online(self):
        args = argparse.Namespace(device_id="dev-online", command="restart-xray", params="", params_b64="", params_file="")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gw._cmd_enqueue(self.config, args)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(self.gateway.registry.get_command(out["id"])["status"], "succeeded")

    def test_cmd_enqueue_exits_nonzero_for_unknown_device(self):
        args = argparse.Namespace(device_id="dev-unknown", command="restart-xray", params="", params_b64="", params_file="")
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as ctx:
            with contextlib.redirect_stdout(buf):
                gw._cmd_enqueue(self.config, args)
        self.assertEqual(ctx.exception.code, 1)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["ok"], False)
        self.assertEqual(out["status"], 404)


if __name__ == "__main__":
    unittest.main()
