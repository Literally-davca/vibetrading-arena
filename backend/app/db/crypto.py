from __future__ import annotations

import json
from typing import Any

from cryptography.fernet import Fernet

from app.config import get_settings


def _get_fernet() -> Fernet:
    settings = get_settings()
    return Fernet(settings.encryption_key.encode("ascii"))


def encrypt_secret_dict(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return _get_fernet().encrypt(raw).decode("ascii")


def decrypt_secret_dict(token: str) -> dict[str, Any]:
    raw = _get_fernet().decrypt(token.encode("ascii"))
    return json.loads(raw.decode("utf-8"))
