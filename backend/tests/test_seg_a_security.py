"""Segment A security regressions: agy env isolation, production secrets, SSRF."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.agy_bridge import bridge
from app.config import Settings
from app.security.ssrf import (
    SSRFError,
    safe_get_sync,
    validate_discord_webhook_url,
    validate_public_url,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
STRONG_SECRET = "x" * 48
STRONG_DB_URL = "postgresql+asyncpg://vibetrading:Str0ng-Random-Passw0rd@postgres:5432/vibetrading"


def _settings(**overrides) -> Settings:
    kwargs = {
        "_env_file": None,
        "app_env": "production",
        "t212_env": "sandbox",
        "dev_auth_bypass": False,
        "encryption_key": Fernet.generate_key().decode("ascii"),
        "app_secret": STRONG_SECRET,
        "database_url": STRONG_DB_URL,
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


# --- 1: agy subprocess environment allowlist ---------------------------------


def test_agy_env_allowlist_excludes_backend_secrets(monkeypatch, tmp_path):
    for key in (
        "APP_SECRET",
        "ENCRYPTION_KEY",
        "DATABASE_URL",
        "OIDC_CLIENT_SECRET",
        "POSTGRES_PASSWORD",
        "SOME_RANDOM_TOKEN",
    ):
        monkeypatch.setenv(key, "must-not-leak")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("LANG", "cs_CZ.UTF-8")
    monkeypatch.setenv("LC_TIME", "cs_CZ.UTF-8")
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")

    env = bridge._build_isolated_env(
        tmp_path,
        extra_env={
            "VTA_MCP_URL": "http://127.0.0.1:8000/api/mcp",
            "VTA_MCP_TOKEN": "per-run-token",
            "APP_SECRET": "must-not-leak-either",
            "PATH": "/evil",
        },
    )

    for key in (
        "APP_SECRET",
        "ENCRYPTION_KEY",
        "DATABASE_URL",
        "OIDC_CLIENT_SECRET",
        "POSTGRES_PASSWORD",
        "SOME_RANDOM_TOKEN",
    ):
        assert key not in env
    assert env["HOME"] == str(tmp_path)
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["LANG"] == "cs_CZ.UTF-8"
    assert env["LC_TIME"] == "cs_CZ.UTF-8"
    assert env["SSL_CERT_FILE"] == "/etc/ssl/certs/ca-certificates.crt"
    # Real agy switch (verified in the 1.6.3 binary); the old
    # GEMINI_FORCE_FILE_STORAGE name does not exist in agy, so login tried
    # the OS keyring and could not persist the token in the container.
    assert env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert "GEMINI_FORCE_FILE_STORAGE" not in env
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "1"
    assert env["VTA_MCP_TOKEN"] == "per-run-token"
    assert env["VTA_MCP_URL"] == "http://127.0.0.1:8000/api/mcp"


@pytest.mark.parametrize(
    "bad_user_id",
    ["../evil", "..", "a/b", "a\\b", "/etc/passwd", "", ".hidden", "a..b", "x" * 200],
)
def test_ensure_user_agy_home_rejects_path_traversal(monkeypatch, tmp_path, bad_user_id):
    monkeypatch.setattr(
        bridge, "get_settings", lambda: SimpleNamespace(agy_profiles_root=tmp_path)
    )
    with pytest.raises(ValueError):
        bridge.ensure_user_agy_home(bad_user_id)


def test_ensure_user_agy_home_accepts_uuid(monkeypatch, tmp_path):
    monkeypatch.setattr(
        bridge, "get_settings", lambda: SimpleNamespace(agy_profiles_root=tmp_path)
    )
    home = bridge.ensure_user_agy_home("123e4567-e89b-12d3-a456-426614174000")
    assert home.parent == tmp_path.resolve()
    assert (home / ".gemini" / "settings.json").exists()


# --- 2: production refuses known/short/placeholder secrets -------------------


def test_production_rejects_default_app_secret(monkeypatch):
    monkeypatch.delenv("APP_SECRET", raising=False)
    with pytest.raises(ValidationError):
        # No app_secret passed -> built-in known default must be refused.
        Settings(
            _env_file=None,
            app_env="production",
            t212_env="sandbox",
            dev_auth_bypass=False,
            encryption_key=Fernet.generate_key().decode("ascii"),
            database_url=STRONG_DB_URL,
        )


@pytest.mark.parametrize(
    "bad_secret",
    ["short", "x" * 31, "replace_with_" + "x" * 40, "dev-only-" + "x" * 40],
)
def test_production_rejects_short_or_placeholder_app_secret(bad_secret):
    with pytest.raises(ValidationError):
        _settings(app_secret=bad_secret)


def test_live_t212_rejects_default_app_secret(monkeypatch):
    monkeypatch.delenv("APP_SECRET", raising=False)
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            app_env="development",
            t212_env="live",
            dev_auth_bypass=False,
            encryption_key=Fernet.generate_key().decode("ascii"),
            database_url=STRONG_DB_URL,
        )


def test_production_rejects_changeme_database_password():
    with pytest.raises(ValidationError):
        _settings(
            database_url="postgresql+asyncpg://vibetrading:changeme@postgres:5432/vibetrading"
        )


def test_production_accepts_strong_secrets():
    settings = _settings()
    assert settings.app_secret == STRONG_SECRET


def test_test_env_still_accepts_defaults(monkeypatch):
    monkeypatch.delenv("APP_SECRET", raising=False)
    settings = Settings(
        _env_file=None,
        app_env="test",
        t212_env="sandbox",
        dev_auth_bypass=False,
        encryption_key=Fernet.generate_key().decode("ascii"),
        database_url="sqlite+aiosqlite:///:memory:",
    )
    assert settings.app_secret  # default kept for dev/test convenience


# --- 3: SSRF validator --------------------------------------------------------


def _public_resolver(hostname: str, port: int) -> list[str]:
    return ["93.184.216.34"]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/admin",
        "http://127.0.0.1:8000/api/mcp",
        "http://10.0.0.5/feed.xml",
        "http://172.16.0.1/feed.xml",
        "http://192.168.1.1/feed.xml",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/feed.xml",
        "http://[::ffff:127.0.0.1]/feed.xml",
        "http://0.0.0.0/feed.xml",
        "http://100.64.0.1/feed.xml",
        "file:///etc/passwd",
        "ftp://example.com/feed.xml",
        "gopher://example.com/",
        "https://user:pass@example.com/feed.xml",
        "http://localhost/feed.xml",
        "http://backend:8000/health",
    ],
)
def test_ssrf_rejects_internal_and_non_http_urls(url):
    # "backend" resolves via the mock to a private address below; everything
    # else must be rejected without needing DNS at all.
    resolver = (
        (lambda host, port: ["172.18.0.3"]) if "backend" in url else _public_resolver
    )
    with pytest.raises(SSRFError):
        validate_public_url(url, resolver=resolver)


def test_ssrf_rejects_hostname_resolving_to_private_ip():
    with pytest.raises(SSRFError):
        validate_public_url(
            "https://feeds.example.com/rss",
            resolver=lambda host, port: ["93.184.216.34", "10.1.2.3"],
        )


def test_ssrf_allows_public_url_with_mock_dns():
    url = "https://feeds.example.com/rss.xml"
    assert validate_public_url(url, resolver=_public_resolver) == url
    assert validate_public_url("http://93.184.216.34/rss") == "http://93.184.216.34/rss"


def test_discord_webhook_validator():
    ok = "https://discord.com/api/webhooks/123456/abcdef-token"
    assert validate_discord_webhook_url(ok, resolver=_public_resolver) == ok
    for bad in (
        "https://evil.example.com/api/webhooks/123/abc",
        "http://discord.com/api/webhooks/123/abc",
        "https://discord.com/api/channels/123/messages",
        "https://discord.com.evil.example.com/api/webhooks/123/abc",
        "https://127.0.0.1/api/webhooks/123/abc",
    ):
        with pytest.raises(SSRFError):
            validate_discord_webhook_url(bad, resolver=_public_resolver)


def test_safe_get_revalidates_redirect_targets():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "feeds.example.com":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"})
        return httpx.Response(200, content=b"should never be fetched")

    with pytest.raises(SSRFError):
        safe_get_sync(
            "https://feeds.example.com/rss",
            resolver=_public_resolver,
            transport=httpx.MockTransport(handler),
        )


def test_safe_get_follows_public_redirect_and_caps_body():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return httpx.Response(301, headers={"Location": "/new"})
        return httpx.Response(200, content=b"<rss/>")

    body = safe_get_sync(
        "https://feeds.example.com/old",
        resolver=_public_resolver,
        transport=httpx.MockTransport(handler),
    )
    assert body == b"<rss/>"


# --- 20/22 + deployment files --------------------------------------------------


def test_compose_requires_secrets_and_has_no_known_password():
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "changeme" not in compose
    for var in ("POSTGRES_PASSWORD", "APP_SECRET", "ENCRYPTION_KEY"):
        assert "${" + var + ":?" in compose
    # Backend mounts backups read-only; first backup is immediate and a
    # failed dump must not rotate (temp file + mv, rotation only on success).
    assert "db_backups:/data/backups:ro" in compose
    assert ".dump.tmp" in compose
    backup_block = compose.split("db-backup:", 1)[1]
    assert backup_block.index("pg_dump") < backup_block.index("sleep 86400")


def test_dockerfile_installs_agy_and_nginx_has_security_headers():
    dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "https://antigravity.google/cli/install.sh" in dockerfile
    assert "/usr/local/bin/agy" in dockerfile
    assert "agy --version" in dockerfile
    assert "ca-certificates" in dockerfile

    nginx = (REPO_ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    for needle in (
        "Content-Security-Policy",
        "frame-ancestors 'none'",
        "X-Frame-Options",
        "X-Content-Type-Options",
        "Referrer-Policy",
        "resolver 127.0.0.11",
        "$backend_upstream",
        "gzip on;",
    ):
        assert needle in nginx
