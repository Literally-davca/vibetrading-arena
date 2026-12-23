from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import Monitor, PollTier, ScheduledWakeup, utcnow

POLL_TIER_INTERVAL_SECONDS: dict[str, int] = {
    PollTier.FAST.value: 60,
    PollTier.NORMAL.value: 300,
    PollTier.SLOW.value: 900,
}

# Weight of each poll tier against polling budget (req/hour equivalent per unique ticker)
POLL_TIER_WEIGHT: dict[str, int] = {
    PollTier.FAST.value: 60,
    PollTier.NORMAL.value: 12,
    PollTier.SLOW.value: 4,
}


@dataclass
class AdmissionResult:
    allowed: bool
    error_code: str | None = None
    detail: str = ""
    current_slots: dict[str, Any] | None = None


class AdmissionController:
    """Central hard gatekeeper enforcing 80% max utilization across global & per-user buckets."""

    async def get_budget_overview(self, db: AsyncSession, user_id: str) -> dict[str, Any]:
        settings = get_settings()
        max_util = settings.admission_max_utilization_pct / 100.0

        # Global coalesced tickers
        global_res = await db.execute(
            select(Monitor.yf_ticker).where(Monitor.is_active.is_(True)).distinct()
        )
        global_tickers = sorted(global_res.scalars().all())

        # User's active monitors
        user_mon_res = await db.execute(
            select(Monitor).where(Monitor.user_id == user_id, Monitor.is_active.is_(True))
        )
        user_monitors = list(user_mon_res.scalars().all())
        user_tickers = sorted({m.yf_ticker for m in user_monitors})

        # User's pending wakeups in next 24h
        now = utcnow()
        wake_res = await db.execute(
            select(func.count(ScheduledWakeup.id)).where(
                ScheduledWakeup.user_id == user_id,
                ScheduledWakeup.status == "pending",
                ScheduledWakeup.run_at_utc >= now,
                ScheduledWakeup.run_at_utc <= now + timedelta(hours=24),
            )
        )
        pending_wakeups_24h = int(wake_res.scalar() or 0)

        global_cap = int(settings.global_yfinance_max_tickers * max_util)
        user_cap = int(settings.per_user_max_tickers * max_util)
        wakeup_cap_24h = int(20 * max_util)  # max 16 scheduled wakeups / 24h at 80%

        return {
            "global_yfinance_tickers_used": len(global_tickers),
            "global_yfinance_tickers_cap": global_cap,
            "global_yfinance_tickers_hard_max": settings.global_yfinance_max_tickers,
            "user_yfinance_tickers_used": len(user_tickers),
            "user_yfinance_tickers_cap": user_cap,
            "user_active_monitors_count": len(user_monitors),
            "user_active_tickers": user_tickers,
            "user_wakeups_24h_used": pending_wakeups_24h,
            "user_wakeups_24h_cap": wakeup_cap_24h,
            "utilization_limit_pct": settings.admission_max_utilization_pct,
        }

    async def check_monitor_admission(
        self,
        db: AsyncSession,
        user_id: str,
        yf_ticker: str,
        poll_tier: str,
    ) -> AdmissionResult:
        if poll_tier not in POLL_TIER_INTERVAL_SECONDS:
            return AdmissionResult(
                allowed=False,
                error_code="INVALID_POLL_TIER",
                detail=f"poll_tier must be one of {list(POLL_TIER_INTERVAL_SECONDS)}",
            )

        overview = await self.get_budget_overview(db, user_id)

        # Coalescing check: if ticker is already tracked globally/by user, adding a monitor doesn't add a new ticker slot
        global_res = await db.execute(
            select(Monitor.yf_ticker).where(Monitor.is_active.is_(True)).distinct()
        )
        global_set = set(global_res.scalars().all())
        user_set = set(overview["user_active_tickers"])

        projected_global = len(global_set | {yf_ticker})
        projected_user = len(user_set | {yf_ticker})

        if projected_global > overview["global_yfinance_tickers_cap"]:
            return AdmissionResult(
                allowed=False,
                error_code="RATE_LIMIT_BUDGET_EXCEEDED",
                detail=(
                    f"Global yfinance slot cap exceeded ({projected_global} > {overview['global_yfinance_tickers_cap']} "
                    f"at {overview['utilization_limit_pct']}% limit). Delete an unused monitor or reuse an existing ticker."
                ),
                current_slots=overview,
            )

        if projected_user > overview["user_yfinance_tickers_cap"]:
            return AdmissionResult(
                allowed=False,
                error_code="RATE_LIMIT_BUDGET_EXCEEDED",
                detail=(
                    f"Per-user yfinance slot cap exceeded ({projected_user} > {overview['user_yfinance_tickers_cap']}). "
                    "Delete an older monitor first."
                ),
                current_slots=overview,
            )

        return AdmissionResult(allowed=True, current_slots=overview)

    async def check_wakeup_admission(
        self,
        db: AsyncSession,
        user_id: str,
    ) -> AdmissionResult:
        overview = await self.get_budget_overview(db, user_id)
        projected = overview["user_wakeups_24h_used"] + 1
        if projected > overview["user_wakeups_24h_cap"]:
            return AdmissionResult(
                allowed=False,
                error_code="RATE_LIMIT_BUDGET_EXCEEDED",
                detail=(
                    f"Daily LLM wakeup budget exceeded ({projected} > {overview['user_wakeups_24h_cap']}). "
                    "Cancel an unneeded scheduled wakeup or rely on 0-token price monitors."
                ),
                current_slots=overview,
            )
        return AdmissionResult(allowed=True, current_slots=overview)
