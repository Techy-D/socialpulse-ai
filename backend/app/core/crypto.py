from cryptography.fernet import Fernet

from app.core.config import settings


class TokenEncryptionConfigError(RuntimeError):
    """TOKEN_ENCRYPTION_KEY is missing or is not a valid Fernet key."""


def _f() -> Fernet:
    key = settings.token_encryption_key.strip()
    if not key:
        raise TokenEncryptionConfigError("TOKEN_ENCRYPTION_KEY is not set")
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError):
        # Never include the key (or the library's message) in the error.
        raise TokenEncryptionConfigError(
            "TOKEN_ENCRYPTION_KEY is invalid: it must be a 32-byte "
            "url-safe base64-encoded Fernet key"
        ) from None


def encrypt_token(plain: str) -> str:
    """Encrypt a token before it is stored in the database."""
    return _f().encrypt(plain.encode()).decode()


def decrypt_token(enc: str) -> str:
    """Decrypt a stored token. Call this only inside integration adapters."""
    return _f().decrypt(enc.encode()).decode()
