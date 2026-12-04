from cryptography.fernet import Fernet

from app.core.config import settings


def _f() -> Fernet:
    if not settings.token_encryption_key:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY is not set")
    return Fernet(settings.token_encryption_key.encode())


def encrypt_token(plain: str) -> str:
    """Encrypt a token before it is stored in the database."""
    return _f().encrypt(plain.encode()).decode()


def decrypt_token(enc: str) -> str:
    """Decrypt a stored token. Call this only inside integration adapters."""
    return _f().decrypt(enc.encode()).decode()
