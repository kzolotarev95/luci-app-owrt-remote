"""Cross-check: PyNaCl (libsodium) crypto layer vs the cryptography reference.

The OWRT Veil client uses ``python3-pynacl`` (bundled ``veil/crypto.py`` inside
the package) while the reference implementation and the already-deployed VPS
gateway use ``python3-cryptography``. This test proves the two backends produce
byte-identical derived keys, ciphertext, signatures and hashes for identical
inputs, so the client and the unchanged gateway stay wire-compatible.

Wire compatibility is also exercised end-to-end in
tests/test_owrt_veil_package.py, where the pynacl daemon handshakes and streams
against the cryptography mock gateway.
"""
from __future__ import annotations

import importlib.util
import os
import sys

sys.dont_write_bytecode = True  # never drop .pyc into the package tree

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUNDLED_CRYPTO = os.path.join(ROOT, "package", "owrt-veil", "root", "usr", "lib", "owrt-veil", "veil", "crypto.py")
REF_CRYPTO = os.path.join(ROOT, "veil", "crypto.py")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # register so dataclass annotation resolution works
    spec.loader.exec_module(module)
    return module


def _keys_equal(a, b) -> bool:
    return (a.key_d2g, a.key_g2d, a.nonce_d2g, a.nonce_g2d) == (
        b.key_d2g, b.key_g2d, b.nonce_d2g, b.nonce_g2d,
    )


def test_pynacl_matches_cryptography_vectors():
    nacl_crypto = _load("veil_nacl_crypto", BUNDLED_CRYPTO)
    ref_crypto = _load("veil_ref_crypto", REF_CRYPTO)

    # SHA-256
    assert nacl_crypto.sha256(b"owrt-veil") == ref_crypto.sha256(b"owrt-veil")

    # X25519: fixed scalar -> same public key, same DH secret.
    scalar = bytes(range(32))
    assert nacl_crypto.x25519_public(scalar) == ref_crypto.x25519_public(scalar)
    peer_scalar = bytes((i * 7 + 1) % 256 for i in range(32))
    peer_pub = ref_crypto.x25519_public(peer_scalar)
    assert nacl_crypto.x25519_dh(scalar, peer_pub) == ref_crypto.x25519_dh(scalar, peer_pub)

    # Ed25519: same 32-byte seed -> same public key, same (deterministic) signature.
    seed = bytes(range(32))
    assert nacl_crypto.ed25519_public(seed) == ref_crypto.ed25519_public(seed)
    message = b"VEIL-HELLO\x01 test-device"
    sig_nacl = nacl_crypto.ed25519_sign(seed, message)
    sig_ref = ref_crypto.ed25519_sign(seed, message)
    assert sig_nacl == sig_ref
    assert nacl_crypto.ed25519_verify(ref_crypto.ed25519_public(seed), message, sig_ref)
    assert ref_crypto.ed25519_verify(nacl_crypto.ed25519_public(seed), message, sig_nacl)

    # ChaCha20-Poly1305 AEAD: same key/nonce/plaintext/aad -> same ciphertext.
    key = bytes(range(32))
    nonce = bytes(range(12))
    plaintext = b"attack at dawn"
    aad = b"VE" + b"\x01\x05" + b"\x01\x00" + b"\x00" * 8 + b"\x10\x00"
    ct_nacl = nacl_crypto.aead_encrypt(key, nonce, plaintext, aad)
    ct_ref = ref_crypto.aead_encrypt(key, nonce, plaintext, aad)
    assert ct_nacl == ct_ref
    assert nacl_crypto.aead_decrypt(key, nonce, ct_ref, aad) == plaintext
    assert ref_crypto.aead_decrypt(key, nonce, ct_nacl, aad) == plaintext

    # HKDF-SHA256 / session key derivation -> identical material.
    shared = bytes(range(32))
    transcript = bytes((i * 3) % 256 for i in range(32))
    keys_nacl = nacl_crypto.derive_session_keys(shared, transcript)
    keys_ref = ref_crypto.derive_session_keys(shared, transcript)
    assert _keys_equal(keys_nacl, keys_ref)

    # Explicit HKDF length sweep (exercise the expand loop over multiple blocks).
    for length in (1, 31, 32, 33, 63, 64, 65, 88):
        assert nacl_crypto.hkdf_derive(shared, transcript, b"OWRT-VEIL-v1:session-keys", length) == \
            ref_crypto.hkdf_derive(shared, transcript, b"OWRT-VEIL-v1:session-keys", length)


def test_pynacl_rejects_bad_signature_and_ciphertext():
    nacl_crypto = _load("veil_nacl_crypto", BUNDLED_CRYPTO)
    seed = bytes(range(32))
    pub = nacl_crypto.ed25519_public(seed)
    sig = nacl_crypto.ed25519_sign(seed, b"msg")
    assert not nacl_crypto.ed25519_verify(pub, b"other", sig)
    bad = bytearray(sig)
    bad[0] ^= 1
    assert not nacl_crypto.ed25519_verify(pub, b"msg", bytes(bad))

    key = bytes(range(32))
    nonce = bytes(range(12))
    ct = nacl_crypto.aead_encrypt(key, nonce, b"plain", b"aad")
    tampered = bytearray(ct)
    tampered[-1] ^= 1
    try:
        nacl_crypto.aead_decrypt(key, nonce, bytes(tampered), b"aad")
    except Exception:
        pass
    else:
        raise AssertionError("tampered ciphertext must be rejected")
