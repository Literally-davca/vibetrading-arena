from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any

_SENSITIVE_KEY_RE = re.compile(
    r"(secret|password|passwd|authorization|api[_-]?key|credential|cookie|access_token|refresh_token|auth_token|mcp_token|bearer)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_MAX_FIELD_CHARS = 1000
_configured_level: str | None = None


def configure_logging(level: str = "INFO") -> None:
    """Configure application logs once, in a Coolify/container-friendly form.

    Uvicorn owns its own access/error loggers. Application modules all live
    under ``app.*``; giving that parent one stdout handler makes model and
    scheduler events visible without duplicating every line through root.
    """

    global _configured_level
    normalized = (level or "INFO").upper()
    numeric = getattr(logging, normalized, logging.INFO)
    app_logger = logging.getLogger("app")
    app_logger.setLevel(numeric)
    if _configured_level == normalized and any(
        getattr(handler, "_vta_handler", False) for handler in app_logger.handlers
    ):
        return
    for handler in list(app_logger.handlers):
        if getattr(handler, "_vta_handler", False):
            app_logger.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler._vta_handler = True  # type: ignore[attr-defined]
    handler.setLevel(numeric)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    app_logger.addHandler(handler)
    app_logger.propagate = False
    _configured_level = normalized


def _sanitize(value: Any, *, key: str = "") -> Any:
    if _SENSITIVE_KEY_RE.search(key):
        return "<redacted>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        return {str(k): _sanitize(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_sanitize(v, key=key) for v in value]
    text = _BEARER_RE.sub("Bearer <redacted>", str(value))
    if len(text) > _MAX_FIELD_CHARS:
        text = text[:_MAX_FIELD_CHARS] + f"…<truncated {len(text) - _MAX_FIELD_CHARS} chars>"
    return text


def make_event(event: str, status: str = "ok", **fields: Any) -> dict[str, Any]:
    """Build a JSON-safe operational event (also suitable for AgentRun.events)."""

    clean = {str(k): _sanitize(v, key=str(k)) for k, v in fields.items() if v is not None}
    return {
        "at": datetime.now(timezone.utc).isoformat(),
        "event": event,
        "status": status,
        **clean,
    }


def format_event(event: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, value in event.items():
        if key == "at":
            continue
        rendered = json.dumps(value, ensure_ascii=False, default=str)
        parts.append(f"{key}={rendered}")
    return " ".join(parts)


def log_event(
    logger: logging.Logger,
    event: str,
    status: str = "ok",
    *,
    level: int | None = None,
    **fields: Any,
) -> dict[str, Any]:
    record = make_event(event, status, **fields)
    if level is None:
        level = (
            logging.ERROR
            if status in {"error", "failed", "hard_fail"}
            else logging.WARNING
            if status in {"warning", "deferred", "rejected", "overdue", "retry"}
            else logging.INFO
        )
    logger.log(level, "%s", format_event(record))
    return record


def record_event(
    events: list[dict[str, Any]] | None,
    logger: logging.Logger,
    event: str,
    status: str = "ok",
    *,
    level: int | None = None,
    **fields: Any,
) -> dict[str, Any]:
    record = log_event(logger, event, status, level=level, **fields)
    if events is not None:
        events.append(record)
    return record


def text_fingerprint(text: str | None) -> dict[str, Any]:
    """Length + short hash for prompts/outputs; never log their contents."""

    value = text or ""
    return {
        "chars": len(value),
        "sha256": hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:16],
    }
