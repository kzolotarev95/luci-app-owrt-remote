"""Unit-тесты протокола OWRT Veil.

Покрывают: регистрацию, session handshake, шифрование (AEAD), replay-защиту,
повреждённые пакеты, reconnect/forward-secrecy, ping/pong, multiplexing и
идемпотентность команд.

Запуск:
    python -m unittest tests.test_veil_protocol -v
или:
    python -m pytest tests/test_veil_protocol.py -v
"""
import unittest

from veil import (
    COMMAND,
    CONTROL_STREAM,
    DATA,
    HELLO,
    HELLO_ACK,
    OPEN,
    OPEN_ACK,
    PING,
    PONG,
    AntiReplay,
    DeviceHandshake,
    GatewayHandshake,
    Peer,
    Session,
    SessionKeys,
    device_registration_request,
    device_verify_grant,
    ed25519_keypair,
    ed25519_public,
    encode_command_result,
    gateway_accept_registration,
    gateway_verify_registration,
    make_nonce,
    x25519_dh,
)
from veil.crypto import derive_session_keys, sha256
from veil.frames import decode_frame, encode_frame, frame_aad
from veil.session import ReplayError, decode_command, decode_command_result


def _pair():
    """Выполняет регистрацию + рукопожатие; возвращает (device_peer, gateway_peer)."""
    hub_priv, hub_pub = ed25519_keypair()
    dev_priv, dev_pub = ed25519_keypair()

    # Регистрация
    reg = device_registration_request(dev_priv, "router-1")
    request = gateway_verify_registration(reg)
    grant = gateway_accept_registration(hub_priv, request)
    self_pub = ed25519_public(dev_priv)
    assert device_verify_grant(grant, self_pub, hub_pub)

    registry = {"router-1": dev_pub}

    # Handshake
    device = DeviceHandshake(dev_priv, "router-1")
    gateway = GatewayHandshake(hub_priv, lambda did: registry.get(did))
    session_id, ack_frame, gw_keys = gateway.respond(device.hello_frame)
    got_session_id, dev_keys = device.finish(ack_frame, hub_pub)
    assert got_session_id == session_id

    dev_peer = Peer(Session(dev_keys, "device"), "device", "router-1", session_id)
    gw_peer = Peer(Session(gw_keys, "gateway"), "gateway", "router-1", session_id)
    return dev_peer, gw_peer


class TestRegistration(unittest.TestCase):
    def test_registration_round_trip(self):
        hub_priv, hub_pub = ed25519_keypair()
        dev_priv, dev_pub = ed25519_keypair()

        reg = device_registration_request(dev_priv, "router-1")
        request = gateway_verify_registration(reg)
        self.assertEqual(request.device_id, "router-1")
        self.assertEqual(request.device_pub, dev_pub)

        grant = gateway_accept_registration(hub_priv, request)
        self.assertTrue(device_verify_grant(grant, dev_pub, hub_pub))

    def test_registration_rejects_bad_signature(self):
        dev_priv, _ = ed25519_keypair()
        reg = bytearray(device_registration_request(dev_priv, "router-1"))
        reg[-1] ^= 0x01  # портим подпись
        with self.assertRaises(ValueError):
            gateway_verify_registration(bytes(reg))

    def test_registration_grant_rejects_wrong_hub_key(self):
        hub_priv, hub_pub = ed25519_keypair()
        _, other_hub_pub = ed25519_keypair()
        dev_priv, dev_pub = ed25519_keypair()

        reg = device_registration_request(dev_priv, "router-1")
        request = gateway_verify_registration(reg)
        grant = gateway_accept_registration(hub_priv, request)
        self.assertFalse(device_verify_grant(grant, dev_pub, other_hub_pub))


class TestHandshake(unittest.TestCase):
    def test_handshake_derives_matching_keys(self):
        dev_peer, gw_peer = _pair()
        self.assertEqual(
            dev_peer.session.keys.key_d2g, gw_peer.session.keys.key_d2g
        )
        self.assertEqual(
            dev_peer.session.keys.key_g2d, gw_peer.session.keys.key_g2d
        )

    def test_handshake_rejects_tampered_hello(self):
        hub_priv, hub_pub = ed25519_keypair()
        dev_priv, dev_pub = ed25519_keypair()
        registry = {"router-1": dev_pub}
        device = DeviceHandshake(dev_priv, "router-1")
        gateway = GatewayHandshake(hub_priv, lambda did: registry.get(did))
        tampered = bytearray(device.hello_frame)
        tampered[30] ^= 0xFF  # портим тело hello (после 28-байтного заголовка)
        with self.assertRaises(ValueError):
            gateway.respond(bytes(tampered))

    def test_handshake_rejects_unknown_device(self):
        hub_priv, _ = ed25519_keypair()
        dev_priv, _ = ed25519_keypair()
        device = DeviceHandshake(dev_priv, "router-unknown")
        gateway = GatewayHandshake(hub_priv, lambda did: None)
        with self.assertRaises(ValueError):
            gateway.respond(device.hello_frame)

    def test_device_rejects_ack_signed_by_wrong_hub(self):
        hub_priv, hub_pub = ed25519_keypair()
        other_hub_priv, other_hub_pub = ed25519_keypair()
        dev_priv, dev_pub = ed25519_keypair()
        registry = {"router-1": dev_pub}
        device = DeviceHandshake(dev_priv, "router-1")
        # Подписываем ack "чужим" ключом.
        gateway = GatewayHandshake(other_hub_priv, lambda did: registry.get(did))
        _, ack_frame, _ = gateway.respond(device.hello_frame)
        with self.assertRaises(ValueError):
            device.finish(ack_frame, hub_pub)

    def test_forward_secrecy_distinct_keys_per_session(self):
        """Каждое соединение даёт новые ключи (ephemeral X25519)."""
        hub_priv, hub_pub = ed25519_keypair()
        dev_priv, dev_pub = ed25519_keypair()
        registry = {"router-1": dev_pub}

        def handshake_keys():
            device = DeviceHandshake(dev_priv, "router-1")
            gateway = GatewayHandshake(hub_priv, lambda did: registry.get(did))
            _, ack, gw = gateway.respond(device.hello_frame)
            _, dv = device.finish(ack, hub_pub)
            return dv

        keys1 = handshake_keys()
        keys2 = handshake_keys()
        self.assertNotEqual(keys1.key_d2g, keys2.key_d2g)
        self.assertNotEqual(keys1.key_g2d, keys2.key_g2d)


class TestEncryption(unittest.TestCase):
    def test_round_trip(self):
        dev_peer, gw_peer = _pair()
        payload = b"hello veil"
        frame = dev_peer.send_data(7, payload)
        events = gw_peer.feed(frame)
        self.assertEqual(events, [("data", 7, payload)])

    def test_tampered_ciphertext_rejected(self):
        dev_peer, gw_peer = _pair()
        frame = bytearray(dev_peer.send_data(7, b"secret"))
        frame[-1] ^= 0x01
        with self.assertRaises(Exception):
            gw_peer.feed(bytes(frame))

    def test_tampered_header_rejected(self):
        dev_peer, gw_peer = _pair()
        frame = bytearray(dev_peer.send_data(7, b"secret"))
        # Меняем stream_id в заголовке (входит в AAD).
        frame[4] ^= 0x01
        with self.assertRaises(Exception):
            gw_peer.feed(bytes(frame))

    def test_truncated_frame_rejected(self):
        dev_peer, gw_peer = _pair()
        frame = dev_peer.send_data(7, b"secret")
        with self.assertRaises(ValueError):
            gw_peer.session.open(frame[:-4])

    def test_cross_direction_keys(self):
        """Ключи направлений независимы: расшифровка ключом чужого направления падает."""
        dev_peer, gw_peer = _pair()
        self.assertNotEqual(dev_peer.session.keys.key_d2g, dev_peer.session.keys.key_g2d)
        # gateway -> device зашифровано ключом key_g2d. Роль "gateway" на приёме
        # использует key_d2d (key_d2g), т.е. неверный ключ — расшифровка падает.
        frame = gw_peer.send_data(9, b"x")
        wrong = Session(gw_peer.session.keys, "gateway")
        with self.assertRaises(Exception):
            wrong.open(frame)


class TestReplay(unittest.TestCase):
    def test_replay_same_frame_rejected(self):
        dev_peer, gw_peer = _pair()
        frame = dev_peer.send_data(7, b"once")
        self.assertEqual(gw_peer.feed(frame)[0][0], "data")
        with self.assertRaises(ReplayError):
            gw_peer.feed(frame)

    def test_old_sequence_rejected(self):
        dev_peer, gw_peer = _pair()
        f1 = dev_peer.send_data(7, b"a")
        f2 = dev_peer.send_data(7, b"b")
        gw_peer.feed(f1)
        gw_peer.feed(f2)
        with self.assertRaises(ReplayError):
            gw_peer.feed(f1)

    def test_out_of_order_within_window_accepted(self):
        dev_peer, gw_peer = _pair()
        f1 = dev_peer.send_data(7, b"a")
        f2 = dev_peer.send_data(7, b"b")
        f3 = dev_peer.send_data(7, b"c")
        # Доставляем в порядке 1,3,2 — окно допускает перестановку.
        self.assertEqual(gw_peer.feed(f1)[0][0], "data")
        self.assertEqual(gw_peer.feed(f3)[0][0], "data")
        self.assertEqual(gw_peer.feed(f2)[0][0], "data")

    def test_anti_replay_window(self):
        window = AntiReplay(window_size=8)
        self.assertTrue(window.check_and_advance(10))
        self.assertTrue(window.check_and_advance(9))
        self.assertFalse(window.check_and_advance(9))  # повтор
        self.assertFalse(window.check_and_advance(2))  # за окном
        self.assertTrue(window.check_and_advance(11))


class TestPingPong(unittest.TestCase):
    def test_ping_pong(self):
        dev_peer, gw_peer = _pair()
        ping_id, frame = dev_peer.send_ping(42)
        events = gw_peer.feed(frame)
        self.assertEqual(events, [("ping", 42)])
        pong = gw_peer.send_pong(42)
        events = dev_peer.feed(pong)
        self.assertEqual(events, [("pong", 42)])
        self.assertEqual(ping_id, 42)


class TestMultiplexing(unittest.TestCase):
    def test_two_streams_routed(self):
        dev_peer, gw_peer = _pair()
        received = {}
        gw_peer.stream_handlers[1] = lambda payload: received.update({1: payload})
        gw_peer.stream_handlers[2] = lambda payload: received.update({2: payload})

        gw_peer.feed(dev_peer.send_data(1, b"stream-one"))
        gw_peer.feed(dev_peer.send_data(2, b"stream-two"))
        gw_peer.feed(dev_peer.send_data(1, b"-more"))

        self.assertEqual(received[1], b"-more")
        self.assertEqual(received[2], b"stream-two")

    def test_stream_open_close(self):
        dev_peer, gw_peer = _pair()
        self.assertEqual(gw_peer.feed(dev_peer.send_open(3)), [("open", 3)])
        self.assertIn(3, gw_peer.open_streams)
        self.assertEqual(gw_peer.feed(dev_peer.send_close(3)), [("close", 3)])
        self.assertNotIn(3, gw_peer.open_streams)


class TestCommands(unittest.TestCase):
    def test_command_round_trip(self):
        dev_peer, gw_peer = _pair()
        command_id = b"0123456789abcdef"
        frame = gw_peer.send_command(command_id, "restart-xray", b"")
        events = dev_peer.feed(frame)
        self.assertEqual(events, [("command", command_id, "restart-xray", b"")])

        result_frame = dev_peer.send_command_result(command_id, 0, b"ok")
        events = gw_peer.feed(result_frame)
        self.assertEqual(events, [("command_result", command_id, 0, b"ok")])

    def test_command_idempotency(self):
        dev_peer, _ = _pair()
        command_id = b"abcdef0123456789"
        calls = []

        def handler(cid):
            calls.append(cid)
            return 0, b"done"

        status, result = dev_peer.execute_command(command_id, handler)
        self.assertEqual((status, result), (0, b"done"))
        # Повторное выполнение не вызывает handler повторно.
        status, result = dev_peer.execute_command(command_id, handler)
        self.assertEqual((status, result), (1, b"done"))
        self.assertEqual(len(calls), 1)

    def test_command_codec(self):
        from veil.session import encode_command

        encoded = encode_command(b"0123456789abcdef", "status", b"{}")
        command = decode_command(encoded)
        self.assertEqual(command.command_id, b"0123456789abcdef")
        self.assertEqual(command.command, "status")
        self.assertEqual(command.params, b"{}")

        encoded_result = encode_command_result(b"0123456789abcdef", 0, b"running")
        result = decode_command_result(encoded_result)
        self.assertEqual(result.status, 0)
        self.assertEqual(result.result, b"running")


class TestNonce(unittest.TestCase):
    def test_nonce_unique_and_monotonic(self):
        base = bytes(range(12))
        seen = set()
        for seq in range(1, 1000):
            nonce = make_nonce(base, seq)
            self.assertNotIn(nonce, seen)
            seen.add(nonce)
        self.assertEqual(len(seen), 999)


class TestTachyonStream(unittest.TestCase):
    """Tachyon-поток (docs/OWRT-VEIL-PROTOCOL.md §11).

    `0xFFFF` — единственный stream_id вне диапазонов LuCI и SSH. На уровне base
    протокола он обязан маршрутизироваться как обычный data-поток и не путаться
    с управляющим каналом `0`. Маппинг на 127.0.0.1:1680 проверяется отдельно
    клиентским тестом (tests/test_veil_client_tachyon.py).
    """

    TACHYON = 0xFFFF

    def test_stream_id_is_outside_luci_and_ssh_ranges(self):
        self.assertNotEqual(self.TACHYON, CONTROL_STREAM)      # не управление
        self.assertNotIn(self.TACHYON, range(1, 0x8000))       # не LuCI 1..0x7FFF
        self.assertNotIn(self.TACHYON, range(0x8000, 0xFFFF))  # не SSH 0x8000..0xFFFE

    def test_tachyon_stream_routes_as_data(self):
        dev_peer, gw_peer = _pair()
        received = {}
        gw_peer.stream_handlers[self.TACHYON] = lambda payload: received.update({self.TACHYON: payload})
        gw_peer.feed(dev_peer.send_data(self.TACHYON, b"tachyon"))
        self.assertEqual(received[self.TACHYON], b"tachyon")

    def test_tachyon_stream_open_close(self):
        dev_peer, gw_peer = _pair()
        self.assertEqual(gw_peer.feed(dev_peer.send_open(self.TACHYON)), [("open", self.TACHYON)])
        self.assertIn(self.TACHYON, gw_peer.open_streams)
        self.assertEqual(gw_peer.feed(dev_peer.send_close(self.TACHYON)), [("close", self.TACHYON)])
        self.assertNotIn(self.TACHYON, gw_peer.open_streams)


if __name__ == "__main__":
    unittest.main()
