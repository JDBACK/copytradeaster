import pytest
from cryptography.exceptions import InvalidTag

from copytradeaster.credentials import crypto

KEY, OTHER_KEY = bytes(range(32)), bytes(range(32, 64))


def test_roundtrip():
    assert (
        crypto.decrypt(KEY, crypto.encrypt(KEY, b'{"signer_key": "abc"}'))
        == b'{"signer_key": "abc"}'
    )


def test_blob_layout_nonce_12b():
    assert len(crypto.encrypt(KEY, b"x" * 100)) == 12 + 100 + 16


def test_tamper_raises_invalid_tag():
    blob = bytearray(crypto.encrypt(KEY, b"secret"))
    blob[-1] ^= 0xFF
    with pytest.raises(InvalidTag):
        crypto.decrypt(KEY, bytes(blob))


def test_wrong_key_raises_invalid_tag():
    with pytest.raises(InvalidTag):
        crypto.decrypt(OTHER_KEY, crypto.encrypt(KEY, b"secret"))


def test_unique_nonce_per_encryption():
    assert crypto.encrypt(KEY, b"same")[:12] != crypto.encrypt(KEY, b"same")[:12]


def test_key_length_validated():
    with pytest.raises(ValueError, match="32 bytes"):
        crypto.encrypt(b"short", b"x")
    with pytest.raises(ValueError, match="32 bytes"):
        crypto.decrypt(b"short", b"y" * 32)
