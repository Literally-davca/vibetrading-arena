from __future__ import annotations

import logging
from typing import Literal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.crypto import decrypt_secret_dict
from app.db.models import EncryptedCredential, Notification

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

    async with httpx.AsyncClient(timeout=8.0) as client:
        for cred in creds:
            try:
                payload = decrypt_secret_dict(cred.encrypted_payload)
                if cred.provider == "discord" and payload.get("webhook_url"):
                    await client.post(payload["webhook_url"], json={"content": text})
                elif cred.provider == "telegram" and payload.get("bot_token") and payload.get("chat_id"):
                    url = f"https://api.telegram.org/bot{payload['bot_token']}/sendMessage"
                    await client.post(
                        url,
                        json={
                            "chat_id": payload["chat_id"],
                            "text": text,
                            "parse_mode": "Markdown",
                        },
                    )
            except Exception as exc:
                logger.warning("Failed to dispatch %s notification for user %s: %s", cred.provider, user_id, exc)

    return notif
