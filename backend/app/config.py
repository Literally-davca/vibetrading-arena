from __future__ import annotations

import base64
import hashlib
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

from cryptography.fernet import Fernet
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# Known/placeholder secret values that must never reach production. The
# built-in APP_SECRET default is public knowledge (it ships in this repo),
# so production and live trading refuse to start with it — or with anything
# short or obviously templated.
_PLACEHOLDER_MARKERS = (
    "changeme",
    "change-me",
    "change_in_production",
    "change-in-production",
    "replace_with",
    "replace-with",
    "dev-only",
    "dev_only",
    "placeholder",
    "example",
    "your-secret",
    "your_secret",
)
_KNOWN_WEAK_DB_PASSWORDS = {
    "changeme",
    "change-me",
    "password",
    "postgres",
    "vibetrading",
    "secret",
    "admin",
    "letmein",
}


def _looks_like_placeholder(value: str) -> bool:
    lowered = value.strip().strip("\"'").lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["development", "production", "test"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    app_secret: str = Field(default="dev-only-secret-change-in-production-32chars")
    encryption_key: str = Field(default="")

    database_url: str = Field(
        default="postgresql+asyncpg://vibetrading:changeme@localhost:5432/vibetrading"
    )

    # Authentik OIDC
    oidc_issuer_url: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_redirect_uri: str = "http://localhost:8080/api/auth/callback"
    frontend_url: str = "http://localhost:8080"

    # Trading 212
    t212_env: Literal["sandbox", "demo", "live"] = "sandbox"

    # Strictly forbidden in production or live T212
    dev_auth_bypass: bool = False

    # Paths
    agy_profiles_root: Path = Path("/data/agy")
    backup_dir: Path = Path("/data/backups")

    # Rate limits & safety thresholds
    global_yfinance_max_tickers: int = 30
    per_user_max_tickers: int = 15
    admission_max_utilization_pct: int = 80
    market_data_stale_minutes: int = 5
    split_breaker_gap_pct: float = 25.0
    log_retention_days: int = 90

    # Optional SMTP for e-mail notifications. Without SMTP_HOST the e-mail
    # channel is reported as unavailable instead of silently doing nothing.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_tls: bool = True

    # Internal MCP loopback URL
    internal_mcp_url: str = "http://127.0.0.1:8000/api/mcp"

    @model_validator(mode="after")
    def validate_security_invariants(self) -> "Settings":
        # Fail-fast: never allow DEV_AUTH_BYPASS on live T212 or outside development/test
        if self.dev_auth_bypass:
            if self.t212_env == "live":
                raise ValueError(
                    "FATAL SECURITY ERROR: DEV_AUTH_BYPASS=true is strictly forbidden when T212_ENV=live."
                )
            if self.app_env not in ("development", "test"):
                raise ValueError(
                    "FATAL SECURITY ERROR: DEV_AUTH_BYPASS=true is only allowed when APP_ENV=development."
                )

        # Fail-fast: production (or live T212) must not run on the known
        # default APP_SECRET, a short secret, a placeholder, or a database
        # URL still carrying the template "changeme" password. Development
        # and test keep the convenient defaults.
        if self.app_env == "production" or self.t212_env == "live":
            secret = (self.app_secret or "").strip().strip("\"'")
            if len(secret) < 32 or _looks_like_placeholder(secret):
                raise ValueError(
                    "FATAL SECURITY ERROR: APP_SECRET must be set to a unique random "
                    "value of at least 32 characters in production / live mode "
                    "(the built-in default and placeholders are refused). "
                    "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\""
                )
            try:
                db_password = unquote(urlsplit(self.database_url).password or "")
            except ValueError:
                db_password = ""
            if db_password and (
                db_password.lower() in _KNOWN_WEAK_DB_PASSWORDS
                or _looks_like_placeholder(db_password)
            ):
                raise ValueError(
                    "FATAL SECURITY ERROR: DATABASE_URL still contains a known/placeholder "
                    "database password in production / live mode. Set a strong "
                    "POSTGRES_PASSWORD and rebuild DATABASE_URL from it."
                )

        # Fail-fast: validate ENCRYPTION_KEY format
        if not self.encryption_key:
            if self.app_env in ("development", "test"):
                # Deterministic dev fallback only if unset in dev/test; prod must provide explicit key
                self.encryption_key = os.environ.get(
                    "ENCRYPTION_KEY",
                    Fernet.generate_key().decode("ascii"),
                )
            else:
                raise ValueError(
                    "FATAL SECURITY ERROR: ENCRYPTION_KEY must be set in production."
                )

        # Strip accidental surrounding quotes from Coolify / .env UI
        key_str = self.encryption_key.strip().strip('"').strip("'")
        if (
            not key_str
            or key_str.startswith("replace_with_")
            or "changeme" in key_str.lower()
            or len(key_str) < 32
        ):
            raise ValueError(
                "FATAL SECURITY ERROR: ENCRYPTION_KEY must be at least 32 characters (Fernet base64, 64-char hex, or strong random secret)."
            )

        # 1. Exact 64-char hex (32 raw bytes)
        if re.fullmatch(r"[0-9a-fA-F]{64}", key_str):
            self.encryption_key = base64.urlsafe_b64encode(bytes.fromhex(key_str)).decode("ascii")
        else:
            # 2. Check if already a valid 44-char url-safe base64 Fernet key
            try:
                Fernet(key_str.encode("ascii"))
                self.encryption_key = key_str
            except Exception:
                # 3. Deterministic 256-bit Fernet key derived from any >=32-char random secret (e.g. Coolify generator)
                derived = hashlib.sha256(key_str.encode("utf-8")).digest()
                self.encryption_key = base64.urlsafe_b64encode(derived).decode("ascii")

        try:
            Fernet(self.encryption_key.encode("ascii"))
        except Exception as exc:
            raise ValueError(
                "FATAL SECURITY ERROR: ENCRYPTION_KEY could not be initialized as a valid Fernet key."
            ) from exc

        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
