"""OWRT Veil — криптографические примитивы.

Только тонкие обёртки над проверенной библиотекой `cryptography`:
X25519 (обмен ключами), Ed25519 (подпись устройства/шлюза),
ChaCha20-Poly1305 IETF (AEAD), HKDF-SHA256 (деривация ключей) и SHA-256.

Собственной криптографии здесь нет: никаких самодельных шифров, хэшей,
MAC или KDF.
"""
from __future__ import annotations

from dataclasses import dataclass

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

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
    digest = hashes.Hash(hashes.SHA256())
    digest.update(data)
    return digest.finalize()


def x25519_keypair() -> tuple[bytes, bytes]:
    """Возвращает (приватный, публичный) ключ X25519."""
    priv = x25519.X25519PrivateKey.generate()
    return priv.private_bytes_raw(), priv.public_key().public_bytes_raw()


def x25519_public(priv_raw: bytes) -> bytes:
    return x25519.X25519PrivateKey.from_private_bytes(priv_raw).public_key().public_bytes_raw()


def x25519_dh(priv_raw: bytes, peer_pub_raw: bytes) -> bytes:
    """Вычисляет общий секрет DH между приватным и публичным ключом."""
    priv = x25519.X25519PrivateKey.from_private_bytes(priv_raw)
    peer = x25519.X25519PublicKey.from_public_bytes(peer_pub_raw)
    return priv.exchange(peer)


def ed25519_keypair() -> tuple[bytes, bytes]:
    """Возвращает (приватный, публичный) ключ Ed25519."""
    priv = ed25519.Ed25519PrivateKey.generate()
    return priv.private_bytes_raw(), priv.public_key().public_bytes_raw()


def ed25519_public(priv_raw: bytes) -> bytes:
    return ed25519.Ed25519PrivateKey.from_private_bytes(priv_raw).public_key().public_bytes_raw()


def ed25519_sign(priv_raw: bytes, message: bytes) -> bytes:
    return ed25519.Ed25519PrivateKey.from_private_bytes(priv_raw).sign(message)


def ed25519_verify(pub_raw: bytes, message: bytes, signature: bytes) -> bool:
    try:
        ed25519.Ed25519PublicKey.from_public_bytes(pub_raw).verify(signature, message)
        return True
    except Exception:
        return False


def hkdf_derive(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    hkdf = HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info)
    return hkdf.derive(ikm)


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
    """ChaCha20-Poly1305: возвращает ciphertext (ciphertext || tag)."""
    return ChaCha20Poly1305(key).encrypt(nonce, plaintext, aad)


def aead_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes = b"") -> bytes:
    """ChaCha20-Poly1305: возвращает открытый текст или бросает исключение."""
    return ChaCha20Poly1305(key).decrypt(nonce, ciphertext, aad)
