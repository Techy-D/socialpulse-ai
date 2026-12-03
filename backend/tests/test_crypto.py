import pytest
from cryptography.fernet import Fernet, InvalidToken

from app.core import config
from app.core.crypto import decrypt_token, encrypt_token


def _set_key(monkeypatch, key: str) -> None:
    monkeypatch.setattr(config.settings, "token_encryption_key", key)


def test_roundtrip(monkeypatch):
    _set_key(monkeypatch, Fernet.generate_key().decode())
    enc = encrypt_token("secret-token")
    assert enc != "secret-token"
    assert "secret" not in enc
    assert decrypt_token(enc) == "secret-token"


def test_wrong_key_fails(monkeypatch):
    _set_key(monkeypatch, Fernet.generate_key().decode())
    enc = encrypt_token("x")
    _set_key(monkeypatch, Fernet.generate_key().decode())
    with pytest.raises(InvalidToken):
        decrypt_token(enc)


def test_missing_key(monkeypatch):
    _set_key(monkeypatch, "")
    with pytest.raises(RuntimeError):
        encrypt_token("x")
