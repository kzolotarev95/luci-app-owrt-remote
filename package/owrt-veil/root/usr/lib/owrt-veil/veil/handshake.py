"""OWRT Veil — регистрация устройства и session handshake.

Регистрация:
  устройство доказывает владение долговременным ключом Ed25519 (device.key),
  подписывая запрос; шлюз проверяет подпись и возвращает подписанный грант,
  который устройство проверяет доверенным ключом hub.pub.

Session handshake (на каждое соединение, с forward secrecy):
  обе стороны генерируют ephemeral X25519-ключи, обмениваются ими в кадрах
  HELLO / HELLO_ACK, подписанных долговременными ключами Ed25519, и выводят
  общие ключи сессии через X25519-DH + HKDF от хэша транскрипта рукопожатия.

Приватные ключи наружу не экспортируются; в коде фигурируют только raw bytes
и операции над ними.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from .crypto import (
    ED25519_PUB_LEN,
    ED25519_SIG_LEN,
    X25519_PUB_LEN,
    SessionKeys,
    derive_session_keys,
    ed25519_public,
    ed25519_sign,
    ed25519_verify,
    sha256,
    x25519_dh,
    x25519_keypair,
)
from .frames import (
    CONTROL_STREAM,
    HELLO,
    HELLO_ACK,
    decode_frame,
    encode_frame,
)

VERSION = 1

HELLO_CTX = b"VEIL-HELLO\x01"
ACK_CTX = b"VEIL-ACK\x01"
REGISTER_CTX = b"VEIL-REGISTER\x01"
GRANT_CTX = b"VEIL-GRANT\x01"

NONCE_LEN = 16
SESSION_ID_LEN = 16
_ZERO_NONCE = b"\x00" * 12  # для незашифрованных кадров HELLO/HELLO_ACK


def _u64(value: int) -> bytes:
    if not 0 <= value <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("timestamp out of uint64 range")
    return value.to_bytes(8, "big")


def _blob(value: bytes) -> bytes:
    if len(value) > 0xFFFF:
        raise ValueError("blob too large")
    return len(value).to_bytes(2, "big") + value


def _read_blob(data: bytes, offset: int) -> tuple[bytes, int]:
    if offset + 2 > len(data):
        raise ValueError("truncated blob")
    length = int.from_bytes(data[offset : offset + 2], "big")
    offset += 2
    if offset + length > len(data):
        raise ValueError("truncated blob body")
    return data[offset : offset + length], offset + length


# ---------------------------------------------------------------------------
# Регистрация устройства
# ---------------------------------------------------------------------------


@dataclass
class RegistrationRequest:
    device_id: str
    device_pub: bytes
    nonce: bytes
    timestamp: int
    signature: bytes


@dataclass
class RegistrationGrant:
    device_id: str
    device_pub: bytes
    nonce: bytes
    timestamp: int
    hub_pub: bytes
    signature: bytes


def _registration_message(device_id: str, device_pub: bytes, nonce: bytes, timestamp: int) -> bytes:
    return (
        REGISTER_CTX
        + _blob(device_id.encode("utf-8"))
        + device_pub
        + nonce
        + _u64(timestamp)
    )


def _grant_message(device_id: str, device_pub: bytes, nonce: bytes, timestamp: int) -> bytes:
    return (
        GRANT_CTX
        + _blob(device_id.encode("utf-8"))
        + device_pub
        + nonce
        + _u64(timestamp)
    )


def device_registration_request(device_priv: bytes, device_id: str, timestamp: int | None = None) -> bytes:
    """Формирует подписанный запрос регистрации устройства."""
    device_pub = ed25519_public(device_priv)
    nonce = os.urandom(NONCE_LEN)
    ts = int(timestamp if timestamp is not None else _now())
    message = _registration_message(device_id, device_pub, nonce, ts)
    signature = ed25519_sign(device_priv, message)
    return _blob(device_id.encode("utf-8")) + device_pub + nonce + _u64(ts) + signature


def decode_registration_request(data: bytes) -> RegistrationRequest:
    device_id_bytes, offset = _read_blob(data, 0)
    device_pub = data[offset : offset + ED25519_PUB_LEN]
    offset += ED25519_PUB_LEN
    nonce = data[offset : offset + NONCE_LEN]
    offset += NONCE_LEN
    timestamp = int.from_bytes(data[offset : offset + 8], "big")
    offset += 8
    signature = data[offset : offset + ED25519_SIG_LEN]
    if len(data) != offset + ED25519_SIG_LEN:
        raise ValueError("trailing bytes in registration request")
    return RegistrationRequest(
        device_id=device_id_bytes.decode("utf-8"),
        device_pub=device_pub,
        nonce=nonce,
        timestamp=timestamp,
        signature=signature,
    )


def gateway_verify_registration(data: bytes) -> RegistrationRequest:
    """Проверяет подпись запроса регистрации; возвращает распарсенный запрос."""
    request = decode_registration_request(data)
    message = _registration_message(request.device_id, request.device_pub, request.nonce, request.timestamp)
    if not ed25519_verify(request.device_pub, message, request.signature):
        raise ValueError("registration signature invalid")
    return request


def gateway_accept_registration(
    gateway_priv: bytes,
    request: RegistrationRequest,
    timestamp: int | None = None,
) -> bytes:
    """Шлюз подписывает грант регистрации (удостоверяет доверие к устройству)."""
    # Грант подписывается ключом шлюза (hub.pub — доверенный якорь устройства).
    hub_pub = ed25519_public(gateway_priv)
    ts = int(timestamp if timestamp is not None else _now())
    message = _grant_message(request.device_id, request.device_pub, request.nonce, ts)
    signature = ed25519_sign(gateway_priv, message)
    return (
        _blob(request.device_id.encode("utf-8"))
        + request.device_pub
        + request.nonce
        + _u64(ts)
        + hub_pub
        + signature
    )


def decode_registration_grant(data: bytes) -> RegistrationGrant:
    device_id_bytes, offset = _read_blob(data, 0)
    device_pub = data[offset : offset + ED25519_PUB_LEN]
    offset += ED25519_PUB_LEN
    nonce = data[offset : offset + NONCE_LEN]
    offset += NONCE_LEN
    timestamp = int.from_bytes(data[offset : offset + 8], "big")
    offset += 8
    # hub_pub включён в грант, чтобы устройство могло проверить подпись без
    # внешнего канала (но в бою hub.pub поставляется доверенной установкой).
    hub_pub = data[offset : offset + ED25519_PUB_LEN]
    offset += ED25519_PUB_LEN
    signature = data[offset : offset + ED25519_SIG_LEN]
    if len(data) != offset + ED25519_SIG_LEN:
        raise ValueError("trailing bytes in registration grant")
    return RegistrationGrant(
        device_id=device_id_bytes.decode("utf-8"),
        device_pub=device_pub,
        nonce=nonce,
        timestamp=timestamp,
        hub_pub=hub_pub,
        signature=signature,
    )


def device_verify_grant(data: bytes, expected_device_pub: bytes, hub_pub: bytes) -> bool:
    """Устройство проверяет подпись гранта доверенным ключом hub.pub."""
    grant = decode_registration_grant(data)
    if grant.device_pub != expected_device_pub:
        return False
    if grant.hub_pub != hub_pub:
        return False
    message = _grant_message(grant.device_id, grant.device_pub, grant.nonce, grant.timestamp)
    return ed25519_verify(hub_pub, message, grant.signature)


# ---------------------------------------------------------------------------
# Session handshake
# ---------------------------------------------------------------------------


@dataclass
class DeviceHello:
    device_id: str
    device_epub: bytes
    nonce: bytes
    timestamp: int
    signature: bytes


@dataclass
class GatewayAck:
    session_id: bytes
    gateway_epub: bytes
    nonce: bytes
    timestamp: int
    signature: bytes


def _hello_message(device_id: str, device_epub: bytes, nonce: bytes, timestamp: int) -> bytes:
    return (
        HELLO_CTX
        + _blob(device_id.encode("utf-8"))
        + device_epub
        + nonce
        + _u64(timestamp)
    )


def _ack_message(device_epub: bytes, gateway_epub: bytes, session_id: bytes, nonce: bytes, timestamp: int) -> bytes:
    return (
        ACK_CTX
        + device_epub
        + gateway_epub
        + session_id
        + nonce
        + _u64(timestamp)
    )


def _now() -> int:
    import time

    return int(time.time())


def encode_device_hello(hello: DeviceHello) -> bytes:
    return (
        _blob(hello.device_id.encode("utf-8"))
        + hello.device_epub
        + hello.nonce
        + _u64(hello.timestamp)
        + hello.signature
    )


def decode_device_hello(data: bytes) -> DeviceHello:
    device_id_bytes, offset = _read_blob(data, 0)
    device_epub = data[offset : offset + X25519_PUB_LEN]
    offset += X25519_PUB_LEN
    nonce = data[offset : offset + NONCE_LEN]
    offset += NONCE_LEN
    timestamp = int.from_bytes(data[offset : offset + 8], "big")
    offset += 8
    signature = data[offset : offset + ED25519_SIG_LEN]
    if len(data) != offset + ED25519_SIG_LEN:
        raise ValueError("trailing bytes in hello")
    return DeviceHello(
        device_id=device_id_bytes.decode("utf-8"),
        device_epub=device_epub,
        nonce=nonce,
        timestamp=timestamp,
        signature=signature,
    )


def encode_gateway_ack(ack: GatewayAck) -> bytes:
    return (
        ack.session_id
        + ack.gateway_epub
        + ack.nonce
        + _u64(ack.timestamp)
        + ack.signature
    )


def decode_gateway_ack(data: bytes) -> GatewayAck:
    if len(data) < SESSION_ID_LEN + X25519_PUB_LEN + NONCE_LEN + 8 + ED25519_SIG_LEN:
        raise ValueError("short ack")
    session_id = data[:SESSION_ID_LEN]
    gateway_epub = data[SESSION_ID_LEN : SESSION_ID_LEN + X25519_PUB_LEN]
    offset = SESSION_ID_LEN + X25519_PUB_LEN
    nonce = data[offset : offset + NONCE_LEN]
    offset += NONCE_LEN
    timestamp = int.from_bytes(data[offset : offset + 8], "big")
    offset += 8
    signature = data[offset : offset + ED25519_SIG_LEN]
    if len(data) != offset + ED25519_SIG_LEN:
        raise ValueError("trailing bytes in ack")
    return GatewayAck(
        session_id=session_id,
        gateway_epub=gateway_epub,
        nonce=nonce,
        timestamp=timestamp,
        signature=signature,
    )


class DeviceHandshake:
    """Сторона устройства (роутера): инициирует рукопожатие."""

    def __init__(self, device_priv: bytes, device_id: str, timestamp: int | None = None):
        self.device_priv = device_priv
        self.device_id = device_id
        self.eph_priv, self.eph_pub = x25519_keypair()
        self.nonce = os.urandom(NONCE_LEN)
        self.timestamp = int(timestamp if timestamp is not None else _now())
        message = _hello_message(self.device_id, self.eph_pub, self.nonce, self.timestamp)
        self.signature = ed25519_sign(device_priv, message)
        hello = DeviceHello(
            device_id=self.device_id,
            device_epub=self.eph_pub,
            nonce=self.nonce,
            timestamp=self.timestamp,
            signature=self.signature,
        )
        self._hello_body = encode_device_hello(hello)
        self.hello_frame = encode_frame(HELLO, CONTROL_STREAM, 0, _ZERO_NONCE, self._hello_body)

    def finish(self, ack_frame: bytes, hub_pub: bytes) -> tuple[bytes, SessionKeys]:
        """Завершает рукопожатие; возвращает (session_id, SessionKeys)."""
        frame = decode_frame(ack_frame)
        if frame.type != HELLO_ACK:
            raise ValueError("expected HELLO_ACK")
        ack = decode_gateway_ack(frame.payload)
        message = _ack_message(self.eph_pub, ack.gateway_epub, ack.session_id, ack.nonce, ack.timestamp)
        if not ed25519_verify(hub_pub, message, ack.signature):
            raise ValueError("gateway ack signature invalid")
        shared = x25519_dh(self.eph_priv, ack.gateway_epub)
        transcript = sha256(self.hello_frame + ack_frame)
        keys = derive_session_keys(shared, transcript)
        return ack.session_id, keys


class GatewayHandshake:
    """Сторона шлюза (VPS): отвечает на рукопожатие устройства."""

    def __init__(self, gateway_priv: bytes, lookup_device_pub, timestamp: int | None = None):
        self.gateway_priv = gateway_priv
        self.lookup_device_pub = lookup_device_pub  # (device_id) -> device_pub | None
        self.timestamp = int(timestamp if timestamp is not None else _now())

    def respond(self, hello_frame: bytes) -> tuple[bytes, bytes, SessionKeys]:
        """Возвращает (session_id, ack_frame, SessionKeys)."""
        frame = decode_frame(hello_frame)
        if frame.type != HELLO:
            raise ValueError("expected HELLO")
        hello = decode_device_hello(frame.payload)
        device_pub = self.lookup_device_pub(hello.device_id)
        if device_pub is None:
            raise ValueError("unknown device")
        message = _hello_message(hello.device_id, hello.device_epub, hello.nonce, hello.timestamp)
        if not ed25519_verify(device_pub, message, hello.signature):
            raise ValueError("hello signature invalid")
        eph_priv, eph_pub = x25519_keypair()
        session_id = os.urandom(SESSION_ID_LEN)
        nonce = os.urandom(NONCE_LEN)
        ack_message = _ack_message(hello.device_epub, eph_pub, session_id, nonce, self.timestamp)
        signature = ed25519_sign(self.gateway_priv, ack_message)
        ack = GatewayAck(
            session_id=session_id,
            gateway_epub=eph_pub,
            nonce=nonce,
            timestamp=self.timestamp,
            signature=signature,
        )
        ack_body = encode_gateway_ack(ack)
        ack_frame = encode_frame(HELLO_ACK, CONTROL_STREAM, 0, _ZERO_NONCE, ack_body)
        shared = x25519_dh(eph_priv, hello.device_epub)
        transcript = sha256(hello_frame + ack_frame)
        keys = derive_session_keys(shared, transcript)
        return session_id, ack_frame, keys
