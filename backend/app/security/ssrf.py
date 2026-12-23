"""Shared SSRF guard for user-supplied outbound URLs (RSS feeds, webhooks).

Rules enforced for every URL (and re-enforced on every redirect hop):
- scheme must be http or https (https only where the caller requires it),
- no credentials embedded in the URL,
- host must resolve (all A/AAAA records) exclusively to globally routable
  addresses — private, loopback, link-local (incl. cloud metadata
  169.254.169.254), reserved, multicast and unspecified addresses are refused.

Error messages deliberately contain only the host name, never the full URL:
webhook URLs carry a secret token in their path and must not end up in logs.

Residual risk: DNS is validated immediately before the request, but the HTTP
client resolves again when connecting, so a hostile DNS server with a very
short TTL could still rebind between check and connect (TOCTOU). Fully
closing that requires connecting to the validated IP with SNI/Host pinning;
the check here blocks the realistic cases (literal internal addresses,
internal hostnames, redirect-to-internal).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable, Iterable
from urllib.parse import urljoin, urlsplit

import httpx

__all__ = [
    "SSRFError",
    "validate_public_url",
    "validate_public_url_async",
    "validate_discord_webhook_url",
    "validate_discord_webhook_url_async",
    "safe_get_sync",
    "safe_post_async",
]

# resolver(hostname, port) -> iterable of IP address strings; injectable for tests
Resolver = Callable[[str, int], Iterable[str]]

_MAX_REDIRECTS = 3
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}


class SSRFError(ValueError):
    """Raised when a user-supplied URL fails SSRF validation."""


def _default_resolver(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


def _is_public_ip(raw: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    # Unwrap IPv4-mapped / 6to4-style embeddings so ::ffff:127.0.0.1 cannot
    # smuggle a loopback address past the checks below.
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_multicast
        and not ip.is_unspecified
    )


def validate_public_url(
    url: str,
    *,
    require_https: bool = False,
    allowed_hosts: Iterable[str] | None = None,
    allowed_path_prefix: str | None = None,
    resolver: Resolver | None = None,
) -> str:
    """Validate *url* as safe to fetch server-side; return it unchanged.

    Raises SSRFError on any violation. Performs a DNS lookup for hostnames.
    """
    if not isinstance(url, str) or not url.strip():
        raise SSRFError("URL is empty")
    url = url.strip()
    parts = urlsplit(url)

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise SSRFError(f"URL scheme {scheme!r} is not allowed (http/https only)")
    if require_https and scheme != "https":
        raise SSRFError("URL must use https")
    if parts.username or parts.password:
        raise SSRFError("URLs with embedded credentials are not allowed")

    hostname = parts.hostname
    if not hostname:
        raise SSRFError("URL has no host")
    hostname = hostname.rstrip(".").lower()
    try:
        port = parts.port
    except ValueError as exc:
        raise SSRFError(f"URL for host {hostname} has an invalid port") from exc
    port = port or (443 if scheme == "https" else 80)

    if allowed_hosts is not None:
        allowed = {h.lower().rstrip(".") for h in allowed_hosts}
        if hostname not in allowed:
            raise SSRFError(f"Host {hostname} is not in the allowlist")
    if allowed_path_prefix is not None and not parts.path.startswith(allowed_path_prefix):
        raise SSRFError(f"URL path for host {hostname} is not allowed")
    if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")):
        raise SSRFError(f"Host {hostname} is not a public host")

    # IP literal: check directly, no DNS involved.
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not _is_public_ip(hostname):
            raise SSRFError(f"Host {hostname} is not a public address")
        return url

    resolve = resolver or _default_resolver
    try:
        addresses = list(resolve(hostname, port))
    except SSRFError:
        raise
    except Exception as exc:
        raise SSRFError(f"Host {hostname} could not be resolved") from exc
    if not addresses:
        raise SSRFError(f"Host {hostname} could not be resolved")
    for address in addresses:
        if not _is_public_ip(str(address)):
            raise SSRFError(f"Host {hostname} resolves to a non-public address")
    return url


async def validate_public_url_async(url: str, **kwargs) -> str:
    """Async wrapper: DNS resolution runs in a thread, not on the event loop."""
    return await asyncio.to_thread(validate_public_url, url, **kwargs)


def validate_discord_webhook_url(url: str, *, resolver: Resolver | None = None) -> str:
    """Discord webhooks only: https://discord.com/api/webhooks/..."""
    return validate_public_url(
        url,
        require_https=True,
        allowed_hosts={"discord.com"},
        allowed_path_prefix="/api/webhooks/",
        resolver=resolver,
    )


async def validate_discord_webhook_url_async(url: str) -> str:
    return await asyncio.to_thread(validate_discord_webhook_url, url)


def safe_get_sync(
    url: str,
    *,
    timeout: float = 10.0,
    max_bytes: int = 2_000_000,
    max_redirects: int = _MAX_REDIRECTS,
    resolver: Resolver | None = None,
    transport: httpx.BaseTransport | None = None,
) -> bytes:
    """GET a user-supplied URL, re-validating every redirect hop (max 3).

    Returns the response body, capped at ``max_bytes``. Raises SSRFError for
    blocked URLs/redirects and httpx.HTTPError for transport/HTTP failures.
    """
    current = validate_public_url(url, resolver=resolver)
    headers = {"User-Agent": "VibeTradingArena/1.0 (+rss)"}
    with httpx.Client(
        timeout=timeout, follow_redirects=False, transport=transport
    ) as client:
        for _ in range(max_redirects + 1):
            with client.stream("GET", current, headers=headers) as response:
                if response.status_code in _REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if not location:
                        raise SSRFError("Redirect response without a Location header")
                    # Re-validate the target from scratch before following it.
                    current = validate_public_url(
                        urljoin(current, location), resolver=resolver
                    )
                    continue
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        raise SSRFError("Response body exceeds the size limit")
                return bytes(body)
    raise SSRFError(f"Too many redirects (more than {max_redirects})")


async def safe_post_async(
    url: str,
    *,
    json: dict | None = None,
    timeout: float = 8.0,
    require_https: bool = False,
    allowed_hosts: Iterable[str] | None = None,
    allowed_path_prefix: str | None = None,
) -> httpx.Response:
    """POST to a user-supplied URL after SSRF validation; never follow redirects.

    Webhook endpoints have no legitimate reason to redirect a POST, and
    following one would re-open the SSRF hole, so 3xx is returned as-is.
    """
    validated = await validate_public_url_async(
        url,
        require_https=require_https,
        allowed_hosts=allowed_hosts,
        allowed_path_prefix=allowed_path_prefix,
    )
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        return await client.post(validated, json=json)
