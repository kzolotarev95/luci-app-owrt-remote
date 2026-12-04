import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.hub_http_fixture import hub


class ReverseRealityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / "hub.db"
        settings = mock.patch.multiple(
            hub, REALITY_SNI="status.example.test", REALITY_PRIVATE_KEY="fixture-private",
            REALITY_PUBLIC_KEY="fixture-public", REALITY_SHORT_ID="a1b2",
            REALITY_PROXY_PROTOCOL=True,
        )
        settings.start()
        self.addCleanup(settings.stop)

    def test_existing_tls_and_new_reality_profiles_use_distinct_listeners(self):
        with hub.connect(self.db) as conn:
            hub.init_db(conn)
            tls = hub.upsert_router(conn, {"id": "tls", "entry_port": 18080, "vps_host": "hub.example.test"})
            with mock.patch.object(hub, "DEFAULT_REVERSE_TRANSPORT", "reality"):
                reality = hub.upsert_router(conn, {"id": "reality", "entry_port": 18081, "vps_host": "hub.example.test"})

        with mock.patch.object(hub.Path, "is_file", return_value=True):
            config = hub.make_server_xray_config([tls, reality])
        listeners = {i["port"]: i for i in config["inbounds"] if i["protocol"] == "vless"}
        self.assertEqual(listeners[8445]["streamSettings"]["security"], "tls")
        self.assertEqual(listeners[8443]["listen"], "127.0.0.1")
        self.assertTrue(listeners[8443]["streamSettings"]["sockopt"]["acceptProxyProtocol"])
        self.assertEqual(hub.reverse_listener_ports(config), [8445])

        script = hub.make_openwrt_config(reality, "https://hub.example.test")
        self.assertIn("transport_security='reality'", script)
        self.assertIn("reality_server_name='status.example.test'", script)
        self.assertIn("reality_public_key='fixture-public'", script)
        self.assertIn("vps_port='443'", script)
        self.assertNotIn("fixture-private", script)
