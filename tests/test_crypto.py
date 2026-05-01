"""Tests for src/crypto.py"""
import os
import pytest
from cryptography.fernet import Fernet


def test_encrypt_decrypt_roundtrip(monkeypatch):
    """Encrypt then decrypt returns original plaintext."""
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("GATEWAY_ENCRYPTION_KEY", key)

    # Reset module-level state so it picks up the new env var
    import src.crypto as crypto
    crypto._fernet = None

    token = "sk-ant-oat01-test-token-value"
    enc = crypto.encrypt_token(token)
    assert enc != token
    assert crypto.decrypt_token(enc) == token


def test_ephemeral_key_generates_on_missing_env(monkeypatch):
    """When env var is absent, an ephemeral key is generated without error."""
    monkeypatch.delenv("GATEWAY_ENCRYPTION_KEY", raising=False)

    import src.crypto as crypto
    crypto._fernet = None

    token = "sk-ant-test"
    enc = crypto.encrypt_token(token)
    assert crypto.decrypt_token(enc) == token


def test_invalid_ciphertext_raises(monkeypatch):
    """Decrypting garbage raises an error."""
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("GATEWAY_ENCRYPTION_KEY", key)

    import src.crypto as crypto
    crypto._fernet = None

    from cryptography.fernet import InvalidToken
    with pytest.raises((InvalidToken, Exception)):
        crypto.decrypt_token("not-a-valid-ciphertext")
