import os
from cryptography.fernet import Fernet


def _get_fernet() -> Fernet:
    key = os.getenv("DB_CONFIG_ENCRYPTION_KEY", "").strip()
    if not key:
        raise ValueError("DB_CONFIG_ENCRYPTION_KEY is required")
    return Fernet(key.encode())


def encrypt_secret(value: str) -> str:
    if value is None:
        return ""
    token = _get_fernet().encrypt(value.encode("utf-8"))
    return token.decode("utf-8")


def decrypt_secret(token: str) -> str:
    if not token:
        return ""
    plain = _get_fernet().decrypt(token.encode("utf-8"))
    return plain.decode("utf-8")
