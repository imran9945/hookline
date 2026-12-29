from __future__ import annotations

from cryptography.fernet import Fernet

from hookline.settings import Settings


class Vault:
    """Encrypts signing secrets. They can't be hashed like API keys, because signing needs the original."""

    def __init__(self, settings: Settings) -> None:
        self._fernet = Fernet(settings.encryption_key.get_secret_value())

    def seal(self, secret: str) -> bytes:
        return self._fernet.encrypt(secret.encode())

    def open(self, sealed: bytes) -> str:
        return self._fernet.decrypt(bytes(sealed)).decode()
