from __future__ import annotations

import logging
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.crypto import decrypt_secret_dict
from app.db.models import EncryptedCredential, Notification
from app.security.ssrf import SSRFError, safe_post_async

logger = logging.getLogger(__name__)


async def send_notification(
    db: AsyncSession,
    user_id: str,
    title: str,
    message: str,
    level: Literal["info", "warning", "critical"] = "info",
    deliver_external: bool = True,
) -> Notification:
    """Persist an in-app notification and optionally dispatch to Discord / Telegram."""
    notif = Notification(user_id=user_id, level=level, title=title, message=message)
    db.add(notif)
    await db.flush()

    if not deliver_external:
        return notif

    res = await db.execute(
        select(EncryptedCredential).where(
            EncryptedCredential.user_id == user_id,
            EncryptedCredential.provider.in_(["discord", "telegram"]),
        )
    )
    creds = res.scalars().all()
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
