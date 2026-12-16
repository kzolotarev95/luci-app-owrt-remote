"""Client-side tests for the Tachyon stream mapping (t36).

Проверяет, что демон устройства (`/usr/sbin/owrt-veil`) закрепляет за
standalone-панелью Tachyon выделенный stream_id `0xFFFF` (см.
docs/OWRT-VEIL-PROTOCOL.md §11) и маппит его на `127.0.0.1:1680` только на
loopback роутера, не меняя маппинг LuCI/SSH (wire-совместимость).

Запуск:
    python -m pytest tests/test_veil_client_tachyon.py -v
    python -m unittest tests.test_veil_client_tachyon -v
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
CLIENT = REPO / "package" / "owrt-veil" / "root" / "usr" / "sbin" / "owrt-veil"


def _load_client():
    loader = SourceFileLoader("owrt_veil_client", str(CLIENT))
    spec = importlib.util.spec_from_loader("owrt_veil_client", loader)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["owrt_veil_client"] = module
    loader.exec_module(module)
    return module


client = _load_client()


def _cfg(**overrides):
    cfg = dict(client.DEFAULTS)
    for key, value in overrides.items():
        cfg[key] = str(value)
    return cfg


class TestTachyonStreamMapping(unittest.TestCase):
    def test_tachyon_stream_constant_is_0xffff(self):
        self.assertEqual(client.TACHYON_STREAM, 0xFFFF)

    def test_tachyon_stream_does_not_overlap_luci_or_ssh(self):
        tid = client.TACHYON_STREAM
        self.assertFalse(client.LUCI_STREAM_MIN <= tid <= client.LUCI_STREAM_MAX)
        self.assertFalse(client.SSH_STREAM_MIN <= tid <= client.SSH_STREAM_MAX)

    def test_tachyon_maps_to_loopback_1680(self):
        self.assertEqual(client.stream_target(_cfg(), client.TACHYON_STREAM), "127.0.0.1:1680")

    def test_tachyon_host_is_always_loopback(self):
        # Даже при попытке сменить host через конфигурацию Tachyon остаётся на loopback.
        cfg = _cfg(tachyon_port="9999")
        self.assertEqual(client.stream_target(cfg, client.TACHYON_STREAM), "127.0.0.1:9999")

    def test_default_tachyon_port_is_1680(self):
        self.assertEqual(client.DEFAULTS["tachyon_port"], "1680")

    def test_luci_mapping_unchanged(self):
        cfg = _cfg()
        self.assertEqual(client.stream_target(cfg, 1), "127.0.0.1:80")
        self.assertEqual(client.stream_target(cfg, client.LUCI_STREAM_MAX), "127.0.0.1:80")

    def test_ssh_mapping_unchanged(self):
        cfg = _cfg()
        self.assertEqual(client.stream_target(cfg, client.SSH_STREAM_MIN), "127.0.0.1:22")
        self.assertEqual(client.stream_target(cfg, client.SSH_STREAM_MAX), "127.0.0.1:22")

    def test_control_and_out_of_range_return_none(self):
        cfg = _cfg()
        self.assertIsNone(client.stream_target(cfg, 0))       # управляющий канал
        self.assertIsNone(client.stream_target(cfg, 0x10000))  # за пределами uint16


if __name__ == "__main__":
    unittest.main()
