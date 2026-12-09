"""Encryption at rest for the SynovAI class key pasted in the control panel.

The key is encrypted with Fernet (AES-128-CBC + HMAC-SHA256, authenticated). The encryption key is
derived with HKDF from KEY_ENCRYPTION_KEY if set, otherwise from SESSION_SECRET. Both live only in the
server's environment, never in the database, so a copy of the database file alone can't reveal the key.

If the secret it was derived from changes, the stored key can no longer be unlocked. The panel then
says so and asks for the key to be pasted again; nothing crashes.
"""
from __future__ import annotations

import base64

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_INFO = b"synovaibridge synovai-class-key v1"


class SecretBox:
    def __init__(self, secret: str):
        if not secret:
            raise ValueError("no secret to derive the encryption key from")
        raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"synovaibridge", info=_INFO).derive(secret.encode())
        self._f = Fernet(base64.urlsafe_b64encode(raw))

    def encrypt(self, plain: str) -> str:
        return self._f.encrypt(plain.encode()).decode()

    def decrypt(self, token: str) -> str | None:
        """None when the token was made with another secret or was tampered with."""
        try:
            return self._f.decrypt(token.encode()).decode()
        except (InvalidToken, ValueError):
            return None
