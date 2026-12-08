"""Регрессия дефолта reverse-транспорта для новых карточек (Reality vs TLS).

Закрепляет правило выбора транспорта профиля по режиму установки, а не по
одному лишь наличию Reality-ключей. Раньше ``OWRT_REMOTE_REVERSE_TRANSPORT``
без переключателя молча падал в ``tls`` на снабжённом sni-mux Hub; наивная
правка «есть Reality-ключи → reality» ломала обратный случай — managed-установку
с остатками ``OWRT_REMOTE_REALITY_*`` в окружении.

Новое правило (vps/owrt-remote-hub.py):

* явный ``OWRT_REMOTE_REVERSE_TRANSPORT`` выигрывает всегда (tls|reality|none);
* иначе sni-mux (``OWRT_REMOTE_TLS_MODE=sni-mux``) даёт Reality;
* иначе прежний TLS (managed/external/none).

Штатный путь здесь — те же вызовы, что делают HTTP-эндпоинты:

* ``upsert_router`` — создание карточки (POST /api/router);
* ``make_openwrt_config`` — скачивание UCI (GET /api/router/<id>/config).

Сценарии: новый уникальный ID; повторное создание удалённого ID main; явный
выбор TLS; managed с остатками Reality-ключей; обычный managed без Reality.
Все реквизиты и хосты — заглушки.
"""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

SNI_FIXTURE = "status.example.test"
PRIVATE_FIXTURE = "fixture-private-key"
PUBLIC_FIXTURE = "fixture-public-key"
SHORT_ID_FIXTURE = "deadbeef"
VPS_HOST_FIXTURE = "hub.example.test"
HUB_URL_FIXTURE = "https://hub.example.test"

# Ключи окружения, влияющие на импорт времени загрузки модуля. Каждый тест
# загружает свежую копию vps/owrt-remote-hub.py, поэтому сначала гасим всё,
# что могло бы протечь из окружения запуска.
_RELEVANT_ENV = (
    "OWRT_REMOTE_TLS_MODE",
    "OWRT_REMOTE_REVERSE_TRANSPORT",
    "OWRT_REMOTE_REALITY_SNI",
    "OWRT_REMOTE_REALITY_PRIVATE_KEY",
    "OWRT_REMOTE_REALITY_PUBLIC_KEY",
    "OWRT_REMOTE_REALITY_SHORT_ID",
    "OWRT_REMOTE_REALITY_FINGERPRINT",
    "OWRT_REMOTE_REALITY_SPIDER_X",
    "OWRT_REMOTE_REVERSE_TLS_SERVER_NAME",
    "OWRT_REMOTE_TLS_SERVER_NAME",
)


def load_hub(name, overrides=None):
    """Загрузить свежую копию Hub с заданным окружением и изолированным state."""
    state = tempfile.TemporaryDirectory(prefix="hub-transport-default-")
    spec = importlib.util.spec_from_file_location(name, ROOT / "vps/owrt-remote-hub.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    env = {"OWRT_REMOTE_STATE_DIR": state.name}
    env.update({key: "" for key in _RELEVANT_ENV})
    env.update(overrides or {})
    with mock.patch.dict(os.environ, env):
        spec.loader.exec_module(module)
    return module, state


REALITY_ENV = {
    "OWRT_REMOTE_REALITY_SNI": SNI_FIXTURE,
    "OWRT_REMOTE_REALITY_PRIVATE_KEY": PRIVATE_FIXTURE,
    "OWRT_REMOTE_REALITY_PUBLIC_KEY": PUBLIC_FIXTURE,
    "OWRT_REMOTE_REALITY_SHORT_ID": SHORT_ID_FIXTURE,
}
SNI_MUX_ENV = dict(REALITY_ENV, OWRT_REMOTE_TLS_MODE="sni-mux")
# managed-установка, в окружении которой остались старые Reality-ключи.
MANAGED_STALE_ENV = dict(REALITY_ENV, OWRT_REMOTE_TLS_MODE="managed")


class TransportDefaultInferenceTests(unittest.TestCase):
    """Инференс DEFAULT_REVERSE_TRANSPORT в момент загрузки модуля."""

    def test_sni_mux_without_switch_infers_reality(self):
        module, state = load_hub("hub_infer_reality", SNI_MUX_ENV)
        self.addCleanup(state.cleanup)
        self.assertEqual(module.DEFAULT_REVERSE_TRANSPORT, "reality")

    def test_managed_with_stale_reality_keys_stays_tls(self):
        # Ключи Reality остались, но режим managed — транспорт должен быть TLS,
        # а не Reality. Ключи сами по себе не включают sni-mux.
        module, state = load_hub("hub_managed_stale", MANAGED_STALE_ENV)
        self.addCleanup(state.cleanup)
        self.assertEqual(module.DEFAULT_REVERSE_TRANSPORT, "tls")

    def test_explicit_tls_wins_over_sni_mux_and_reality_keys(self):
        module, state = load_hub("hub_explicit_tls", dict(SNI_MUX_ENV,
                                                          OWRT_REMOTE_REVERSE_TRANSPORT="tls"))
        self.addCleanup(state.cleanup)
        self.assertEqual(module.DEFAULT_REVERSE_TRANSPORT, "tls")

    def test_managed_mode_without_reality_keys_stays_tls(self):
        module, state = load_hub("hub_managed_tls", {"OWRT_REMOTE_TLS_MODE": "managed"})
        self.addCleanup(state.cleanup)
        self.assertEqual(module.DEFAULT_REVERSE_TRANSPORT, "tls")

    def test_incomplete_reality_fails_fast_on_new_card(self):
        # sni-mux с неполными Reality-ключами (нет PUBLIC+SHORT_ID): профиль
        # Reality нерабочий — создание обязано упасть, а не выдать пустой профиль.
        module, state = load_hub("hub_incomplete_reality", {
            "OWRT_REMOTE_TLS_MODE": "sni-mux",
            "OWRT_REMOTE_REALITY_SNI": SNI_FIXTURE,
            "OWRT_REMOTE_REALITY_PRIVATE_KEY": PRIVATE_FIXTURE,
        })
        self.addCleanup(state.cleanup)
        self.assertEqual(module.DEFAULT_REVERSE_TRANSPORT, "reality")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with module.connect(Path(directory.name) / "hub.db") as conn:
            module.init_db(conn)
            with self.assertRaises(ValueError):
                module.upsert_router(conn, {"id": "main", "entry_port": 18080,
                                            "vps_host": VPS_HOST_FIXTURE})


class RealityProfileScenarioTests(unittest.TestCase):
    """sni-mux: новые и пересозданные карточки получают Reality и рабочий UCI."""

    def setUp(self):
        self.module, self.state = load_hub("hub_reality_scenario", SNI_MUX_ENV)
        self.addCleanup(self.state.cleanup)

    def _create(self, values):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with self.module.connect(Path(directory.name) / "hub.db") as conn:
            self.module.init_db(conn)
            row = self.module.upsert_router(conn, values)
        return row

    def test_new_unique_id_gets_reality_and_reality_uci(self):
        row = self._create({"id": "node-2", "entry_port": 18080, "vps_host": VPS_HOST_FIXTURE})
        self.assertEqual(row["transport_security"], "reality")
        script = self.module.make_openwrt_config(row, HUB_URL_FIXTURE)
        self.assertIn("transport_security='reality'", script)
        self.assertIn(f"reality_server_name='{SNI_FIXTURE}'", script)
        self.assertIn(f"reality_public_key='{PUBLIC_FIXTURE}'", script)
        self.assertIn(f"reality_short_id='{SHORT_ID_FIXTURE}'", script)
        self.assertIn("vps_port='443'", script)
        self.assertNotIn(PRIVATE_FIXTURE, script)

    def test_recreated_deleted_main_gets_reality_and_fresh_credentials(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with self.module.connect(Path(directory.name) / "hub.db") as conn:
            self.module.init_db(conn)
            first = self.module.upsert_router(conn, {"id": "main", "entry_port": 18080,
                                                     "vps_host": VPS_HOST_FIXTURE})
            old_uuid = first["vless_uuid"]
            self.module.delete_router(conn, "main")
            recreated = self.module.upsert_router(conn, {"id": "main", "entry_port": 18080,
                                                         "vps_host": VPS_HOST_FIXTURE})
        self.assertEqual(recreated["transport_security"], "reality")
        self.assertNotEqual(recreated["vless_uuid"], old_uuid)
        script = self.module.make_openwrt_config(recreated, HUB_URL_FIXTURE)
        self.assertIn("transport_security='reality'", script)
        self.assertNotIn(PRIVATE_FIXTURE, script)

    def test_existing_active_card_keeps_its_transport(self):
        # Существующие активные карточки (current не None) не перезаписываются.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with self.module.connect(Path(directory.name) / "hub.db") as conn:
            self.module.init_db(conn)
            created = self.module.upsert_router(conn, {"id": "main", "entry_port": 18080,
                                                       "vps_host": VPS_HOST_FIXTURE})
            self.assertEqual(created["transport_security"], "reality")
            with mock.patch.object(self.module, "DEFAULT_REVERSE_TRANSPORT", "tls"):
                updated = self.module.upsert_router(conn, {"id": "main", "entry_port": 18081,
                                                           "vps_host": VPS_HOST_FIXTURE})
            self.assertEqual(updated["transport_security"], "reality")


class TlsProfileScenarioTests(unittest.TestCase):
    """Явный TLS и managed-режим (в т.ч. с остатками Reality-ключей): TLS."""

    def _assert_tls_uci(self, module, row):
        self.assertEqual(row["transport_security"], "tls")
        script = module.make_openwrt_config(row, HUB_URL_FIXTURE)
        self.assertIn("transport_security='tls'", script)
        self.assertIn(f"tls_server_name='{VPS_HOST_FIXTURE}'", script)
        self.assertIn("vps_port='8445'", script)
        self.assertNotIn(PUBLIC_FIXTURE, script)

    def test_explicit_tls_with_sni_mux_and_reality_keys_still_tls(self):
        module, state = load_hub("hub_scenario_explicit_tls", dict(SNI_MUX_ENV,
                                                                   OWRT_REMOTE_REVERSE_TRANSPORT="tls"))
        self.addCleanup(state.cleanup)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with module.connect(Path(directory.name) / "hub.db") as conn:
            module.init_db(conn)
            row = module.upsert_router(conn, {"id": "node-3", "entry_port": 18090,
                                              "vps_host": VPS_HOST_FIXTURE})
        self._assert_tls_uci(module, row)

    def test_managed_with_stale_reality_keys_is_tls(self):
        module, state = load_hub("hub_scenario_managed_stale", MANAGED_STALE_ENV)
        self.addCleanup(state.cleanup)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with module.connect(Path(directory.name) / "hub.db") as conn:
            module.init_db(conn)
            row = module.upsert_router(conn, {"id": "main", "entry_port": 18080,
                                              "vps_host": VPS_HOST_FIXTURE})
        self._assert_tls_uci(module, row)

    def test_managed_mode_without_reality_keys_is_tls(self):
        module, state = load_hub("hub_scenario_managed", {"OWRT_REMOTE_TLS_MODE": "managed"})
        self.addCleanup(state.cleanup)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with module.connect(Path(directory.name) / "hub.db") as conn:
            module.init_db(conn)
            row = module.upsert_router(conn, {"id": "main", "entry_port": 18080,
                                              "vps_host": VPS_HOST_FIXTURE})
        self._assert_tls_uci(module, row)


if __name__ == "__main__":
    unittest.main()
