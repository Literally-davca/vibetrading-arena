from __future__ import annotations

import asyncio
import logging
import smtplib
from email.message import EmailMessage
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.crypto import decrypt_secret_dict
from app.config import get_settings
from app.db.models import EncryptedCredential, Notification, NotificationPreference, User
from app.security.ssrf import SSRFError, safe_post_async

logger = logging.getLogger(__name__)


async def send_notification(
    db: AsyncSession,
    user_id: str,
    title: str,
    message: str,
    level: Literal["info", "warning", "critical"] = "info",
    deliver_external: bool = True,
    channels: set[str] | None = None,
) -> Notification:
    """Persist an in-app notification and optionally dispatch externally.

    ``channels=None`` keeps the legacy behaviour (in-app + every configured
    Discord/Telegram credential). An explicit set limits delivery to those
    channels; without ``in_app`` nothing is persisted.
    """
    notif = Notification(user_id=user_id, level=level, title=title, message=message)
    if channels is None or "in_app" in channels:
        db.add(notif)
        await db.flush()

    if not deliver_external:
        return notif
    if channels is not None and not (channels & {"discord", "telegram", "email"}):
        return notif

    providers = ["discord", "telegram"]
    if channels is not None:
        providers = [p for p in providers if p in channels]
    creds = []
    if providers:
        res = await db.execute(
            select(EncryptedCredential).where(
                EncryptedCredential.user_id == user_id,
                EncryptedCredential.provider.in_(providers),
            )
        )
        creds = res.scalars().all()
    if channels is not None and "email" in channels:
        await _send_email(db, user_id, title, message)
    if not creds:
        return notif

    prefix = {"info": "ℹ️", "warning": "⚠️", "critical": "🚨"}.get(level, "ℹ️")
    text = f"{prefix} **{title}**\n{message}"

    for cred in creds:
        try:
            payload = decrypt_secret_dict(cred.encrypted_payload)
            response = None
            if cred.provider == "discord" and payload.get("webhook_url"):
                # SSRF guard: only https://discord.com/api/webhooks/... with a
                # public DNS resolution, and redirects are never followed.
                response = await safe_post_async(
                    payload["webhook_url"],
                    json={"content": text},
                    timeout=8.0,
                    require_https=True,
                    allowed_hosts={"discord.com"},
                    allowed_path_prefix="/api/webhooks/",
                )
            elif cred.provider == "telegram" and payload.get("bot_token") and payload.get("chat_id"):
                url = f"https://api.telegram.org/bot{payload['bot_token']}/sendMessage"
                response = await safe_post_async(
                    url,
                    json={
                        "chat_id": payload["chat_id"],
                        "text": text,
                        "parse_mode": "Markdown",
                    },
                    timeout=8.0,
                    require_https=True,
                    allowed_hosts={"api.telegram.org"},
                )
            if response is not None and response.status_code >= 400:
                logger.warning(
                    "Dispatch of %s notification for user %s returned HTTP %s",
                    cred.provider,
                    user_id,
                    response.status_code,
                )
        except SSRFError as exc:
            # Message contains the host only, never the webhook URL/token.
            logger.warning(
                "Blocked %s notification URL for user %s: %s", cred.provider, user_id, exc
            )
        except Exception as exc:
            # Do not log the exception text: httpx errors can embed the
            # webhook URL (which carries a secret token). Type name only.
            logger.warning(
                "Failed to dispatch %s notification for user %s (%s)",
                cred.provider,
                user_id,
                type(exc).__name__,
            )

    return notif


# --- Notification preferences (channels + events) ---------------------------

DEFAULT_CHANNELS: dict[str, bool] = {
    "in_app": True,
    "discord": True,
    "telegram": False,
    "email": False,
}
DEFAULT_EVENTS: dict[str, bool] = {
    "trade": True,
    "loss_budget": True,
    "run_failed": True,
    # Patch 6: one-sentence daily summary, unusual-behaviour alerts and
    # agent prompt proposals waiting for approval.
    "daily_summary": True,
    "anomaly": True,
    "prompt_proposal": True,
}
_CHANNEL_ALIASES = {
    "in_app": "in_app", "inapp": "in_app", "app": "in_app", "aplikace": "in_app",
    "discord": "discord", "telegram": "telegram",
    "email": "email", "e-mail": "email", "mail": "email",
}
_EVENT_ALIASES = {
    "trade": "trade", "trades": "trade", "obchod": "trade", "obchody": "trade",
    "loss_budget": "loss_budget", "rozpocet": "loss_budget", "ztrata": "loss_budget",
    "run_failed": "run_failed", "failure": "run_failed", "selhani": "run_failed",
    "daily_summary": "daily_summary", "denni_souhrn": "daily_summary",
    "anomaly": "anomaly", "anomalie": "anomaly", "neobvykle": "anomaly",
    "prompt_proposal": "prompt_proposal", "navrh_promptu": "prompt_proposal",
}


def normalize_preferences(
    channels: Any = None, events: Any = None
) -> tuple[dict[str, bool], dict[str, bool]]:
    """Merge user input over defaults; unknown keys are dropped, Czech
    aliases and list-of-enabled shapes are accepted."""
    def merge(raw: Any, defaults: dict[str, bool], aliases: dict[str, str]) -> dict[str, bool]:
        out = dict(defaults)
        if isinstance(raw, dict):
            for key, value in raw.items():
                canon = aliases.get(str(key).strip().lower())
                if canon:
                    out[canon] = bool(value)
        elif isinstance(raw, (list, tuple, set)):
            enabled = {
                aliases[str(k).strip().lower()]
                for k in raw
                if str(k).strip().lower() in aliases
            }
            out = {k: k in enabled for k in defaults}
        return out

    return merge(channels, DEFAULT_CHANNELS, _CHANNEL_ALIASES), merge(
        events, DEFAULT_EVENTS, _EVENT_ALIASES
    )


def email_channel_available() -> bool:
    return bool(get_settings().smtp_host.strip())


async def get_notification_preferences(
    db: AsyncSession, user_id: str
) -> NotificationPreference:
    res = await db.execute(
        select(NotificationPreference).where(NotificationPreference.user_id == user_id)
    )
    pref = res.scalar_one_or_none()
    if pref is None:
        pref = NotificationPreference(
            user_id=user_id,
            channels=dict(DEFAULT_CHANNELS),
            events=dict(DEFAULT_EVENTS),
        )
        db.add(pref)
        await db.flush()
    return pref


def preferences_dict(pref: NotificationPreference) -> dict[str, Any]:
    channels, events = normalize_preferences(pref.channels, pref.events)
    return {
        "channels": channels,
        "events": events,
        "email_available": email_channel_available(),
        "email_unavailable_reason": (
            None
            if email_channel_available()
            else "SMTP není nakonfigurované na serveru (SMTP_HOST); e-mailový kanál zatím neodesílá."
        ),
    }


async def notify_event(
    db: AsyncSession,
    user_id: str,
    event: str,
    title: str,
    message: str,
    level: Literal["info", "warning", "critical"] = "info",
) -> dict[str, Any]:
    """Send a notification only if the user enabled this event; deliver only
    through the enabled channels. Returns what happened, by name."""
    pref = await get_notification_preferences(db, user_id)
    channels, events = normalize_preferences(pref.channels, pref.events)
    canon = _EVENT_ALIASES.get(event, event)
    if not events.get(canon, False):
        return {"sent": False, "reason": f"event_disabled:{canon}", "channels": []}
    enabled = {k for k, v in channels.items() if v}
    if not enabled:
        return {"sent": False, "reason": "no_channel_enabled", "channels": []}
    await send_notification(db, user_id, title, message, level=level, channels=enabled)
    return {"sent": True, "reason": "ok", "channels": sorted(enabled)}


async def _send_email(db: AsyncSession, user_id: str, title: str, message: str) -> bool:
    settings = get_settings()
    if not settings.smtp_host.strip():
        logger.warning("E-mail notification skipped for user %s: SMTP not configured", user_id)
        return False
    user = (
        await db.execute(select(User).where(User.id == user_id))
    ).scalar_one_or_none()
    if user is None or not user.email:
        return False

    def _send_sync() -> None:
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = settings.smtp_from or settings.smtp_username or "arena@localhost"
        msg["To"] = user.email
        msg.set_content(message)
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
            if settings.smtp_use_tls:
                smtp.starttls()
            if settings.smtp_username:
                smtp.login(settings.smtp_username, settings.smtp_password)
            smtp.send_message(msg)

    try:
        await asyncio.to_thread(_send_sync)
        return True
    except Exception as exc:  # never log credentials / server banner details
        logger.warning(
            "Failed to send e-mail notification for user %s (%s)", user_id, type(exc).__name__
        )
        return False
