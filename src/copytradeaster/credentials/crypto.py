"""AES-256-GCM encryption for credential blobs.

Blob layout: nonce(12B) || ciphertext+tag(>=16B). Key must be exactly 32 bytes.
"""

from __future__ import annotations

import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_NONCE_LEN = 12
_TAG_LEN = 16
_MIN_BLOB_LEN = _NONCE_LEN + _TAG_LEN


def encrypt(key: bytes, plaintext: bytes, *, aad: bytes | None = None) -> bytes:
    if len(key) != 32:
        raise ValueError("encryption key must be 32 bytes")
    nonce = os.urandom(_NONCE_LEN)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def decrypt(key: bytes, blob: bytes, *, aad: bytes | None = None) -> bytes:
    if len(key) != 32:
        raise ValueError("encryption key must be 32 bytes")
    if len(blob) < _MIN_BLOB_LEN:
        raise ValueError("encrypted blob is truncated")
    nonce, ct = blob[:_NONCE_LEN], blob[_NONCE_LEN:]
    return AESGCM(key).decrypt(nonce, ct, aad)
