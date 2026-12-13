"""OWRT Veil — криптографические примитивы (клиент, libsodium/PyNaCl).

Клиентская реализация крипто-слоя на базе ``python3-pynacl`` (привязка к
libsodium) вместо ``python3-cryptography``, которого нет в фидах OpenWrt
24.10.4 для архитектуры роутера.

Используются те же проверенные примитивы, что и в референсной реализации:
X25519 (обмен ключами), Ed25519 (подпись устройства/шлюза),
ChaCha20-Poly1305 IETF (AEAD) и SHA-256. HKDF-SHA256 (RFC 5869) собирается из
HMAC-SHA256 (стандартная композиция KDF, не собственный шифр).

Wire-формат байт-в-байт совместим с референсной реализацией на
``python3-cryptography`` (см. docs/OWRT-VEIL-PROTOCOL.md): все публичные
функции сохраняют имена, сигнатуры и поведение, а производные ключи,
шифротекст и подписи совпадают (проверяется кросс-тестом pynacl vs cryptography).

Собственной криптографии здесь нет.
"""
from __future__ import annotations

import hashlib
import hmac as _hmac
from dataclasses import dataclass

import nacl.bindings
import nacl.exceptions
import nacl.signing
import nacl.utils

PROTOCOL_NAME = b"OWRT-VEIL-v1"

KEY_LEN = 32
NONCE_LEN = 12
TAG_LEN = 16
X25519_PUB_LEN = 32
X25519_PRIV_LEN = 32
ED25519_PUB_LEN = 32
ED25519_SIG_LEN = 64


@dataclass(frozen=True)
class SessionKeys:
    """Деривированные ключи сессии (по направлению, а не по роли).

    key_d2g / nonce_d2g — device -> gateway;
    key_g2d / nonce_g2d — gateway -> device.
    """

    key_d2g: bytes
    key_g2d: bytes
    nonce_d2g: bytes
    nonce_g2d: bytes


def sha256(data: bytes) -> bytes:
    return nacl.bindings.crypto_hash_sha256(data)


def x25519_keypair() -> tuple[bytes, bytes]:
    """Возвращает (приватный, публичный) ключ X25519."""
    priv = nacl.utils.random(X25519_PRIV_LEN)
    return priv, nacl.bindings.crypto_scalarmult_base(priv)


def x25519_public(priv_raw: bytes) -> bytes:
    return nacl.bindings.crypto_scalarmult_base(priv_raw)


def x25519_dh(priv_raw: bytes, peer_pub_raw: bytes) -> bytes:
    """Вычисляет общий секрет DH между приватным и публичным ключом."""
    return nacl.bindings.crypto_scalarmult(priv_raw, peer_pub_raw)


def ed25519_keypair() -> tuple[bytes, bytes]:
    """Возвращает (приватный, публичный) ключ Ed25519.

    Приватный ключ — 32-байтный seed (как и в референсной реализации на
    cryptography); публичный ключ вычисляется по RFC 8032 и совпадает.
    """
    seed = nacl.utils.random(ED25519_PUB_LEN)
    signing_key = nacl.signing.SigningKey(seed)
    return seed, signing_key.verify_key.encode()


def ed25519_public(priv_raw: bytes) -> bytes:
    return nacl.signing.SigningKey(priv_raw).verify_key.encode()


def ed25519_sign(priv_raw: bytes, message: bytes) -> bytes:
    return nacl.signing.SigningKey(priv_raw).sign(message).signature


def ed25519_verify(pub_raw: bytes, message: bytes, signature: bytes) -> bool:
    try:
        nacl.signing.VerifyKey(pub_raw).verify(message, signature)
        return True
    except Exception:
        return False


def _hmac_sha256(key: bytes, data: bytes) -> bytes:
    # PyNaCl не публикует HMAC-SHA256 (только crypto_auth = HMAC-SHA512-256),
    # поэтому HMAC-SHA256 берётся из stdlib hmac+hashlib — проверенные
    # OpenSSL-примитивы, а не собственная криптография.
    return _hmac.new(key, data, hashlib.sha256).digest()


def hkdf_derive(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    """RFC 5869 HKDF-SHA256 (extract-and-expand) поверх HMAC-SHA256."""
    if length < 0 or length > 255 * 32:
        raise ValueError("derived key too long")
    prk = _hmac_sha256(salt, ikm)  # extract
    okm = b""
    t = b""
    counter = 1
    while len(okm) < length:
        t = _hmac_sha256(prk, t + info + bytes([counter]))  # expand
        okm += t
        counter += 1
    return okm[:length]


def derive_session_keys(shared_secret: bytes, transcript_hash: bytes) -> SessionKeys:
    """Деривирует ключи сессии из общего секрета и хэша транскрипта рукопожатия.

    Хэш транскрипта используется как salt, чтобы привязать ключи к конкретному
    рукопожатию (и к ephemeral-ключам, и к подписанным полям).
    """
    material = hkdf_derive(
        ikm=shared_secret,
        salt=transcript_hash,
        info=PROTOCOL_NAME + b":session-keys",
        length=2 * KEY_LEN + 2 * NONCE_LEN,
    )
    return SessionKeys(
        key_d2g=material[0:32],
        key_g2d=material[32:64],
        nonce_d2g=material[64:76],
        nonce_g2d=material[76:88],
    )


def aead_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    """ChaCha20-Poly1305 IETF: возвращает ciphertext (ciphertext || tag)."""
    return nacl.bindings.crypto_aead_chacha20poly1305_ietf_encrypt(plaintext, aad, nonce, key)


def aead_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes = b"") -> bytes:
    """ChaCha20-Poly1305 IETF: возвращает открытый текст или бросает исключение."""
    return nacl.bindings.crypto_aead_chacha20poly1305_ietf_decrypt(ciphertext, aad, nonce, key)
