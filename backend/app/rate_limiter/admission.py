from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import Monitor, PollTier, ScheduledWakeup, User, utcnow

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

# Budgets are expressed in ticker slots AND in poll weight. The weight cap is
# derived from the ticker cap at the NORMAL tier, so a FAST monitor (60 req/h)
# costs 5x a NORMAL one (12 req/h) and is rejected long before the plain
# ticker count would be. Both caps must pass.
_BASE_TIER_WEIGHT = POLL_TIER_WEIGHT[PollTier.NORMAL.value]

# Serializes check+reserve inside this process. Cross-process (multiple API
# replicas) the same critical section is additionally guarded in the DB:
# a transaction-scoped advisory lock for the global bucket and
# SELECT ... FOR UPDATE on the user row for the per-user bucket (Postgres).
# Those locks are held until the caller's transaction commits, which is what
# closes the check-then-insert TOCTOU window for callers that insert in the
# same session/transaction after a successful check. Prefer the reserve_*
# methods, which perform check+insert atomically under the lock.
_ADMISSION_LOCK = asyncio.Lock()
_GLOBAL_ADVISORY_LOCK_KEY = 847291043


@dataclass
class AdmissionResult:
    allowed: bool
    error_code: str | None = None
    detail: str = ""
    current_slots: dict[str, Any] | None = None


def _weight_by_ticker(pairs: list[tuple[str, str]]) -> dict[str, int]:
    """Coalesced weight per ticker: polling is shared, so the fastest tier wins."""
    weights: dict[str, int] = {}
    for ticker, tier in pairs:
        w = POLL_TIER_WEIGHT.get(tier, _BASE_TIER_WEIGHT)
        if w > weights.get(ticker, 0):
            weights[ticker] = w
    return weights


class AdmissionController:
    """Central hard gatekeeper enforcing 80% max utilization across global & per-user buckets."""

    async def _lock_buckets(self, db: AsyncSession, user_id: str) -> None:
        """Take DB-level locks (Postgres) held until commit; no-op elsewhere."""
        bind = db.get_bind()
        if bind is None or bind.dialect.name != "postgresql":
            return
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _GLOBAL_ADVISORY_LOCK_KEY}
        )
        await db.execute(select(User.id).where(User.id == user_id).with_for_update())

    async def get_budget_overview(self, db: AsyncSession, user_id: str) -> dict[str, Any]:
        settings = get_settings()
        max_util = settings.admission_max_utilization_pct / 100.0

        # Global coalesced tickers (ticker, tier) pairs -> max weight per ticker
        global_res = await db.execute(
            select(Monitor.yf_ticker, Monitor.poll_tier).where(Monitor.is_active.is_(True))
        )
        global_weights = _weight_by_ticker([(r[0], r[1]) for r in global_res.all()])
        global_tickers = sorted(global_weights)

        # User's active monitors
        user_mon_res = await db.execute(
            select(Monitor).where(Monitor.user_id == user_id, Monitor.is_active.is_(True))
        )
        user_monitors = list(user_mon_res.scalars().all())
        user_weights = _weight_by_ticker([(m.yf_ticker, m.poll_tier) for m in user_monitors])
        user_tickers = sorted(user_weights)

        # User's pending wakeups in next 24h
        now = utcnow()
        wake_res = await db.execute(
            select(func.count(ScheduledWakeup.id)).where(
                ScheduledWakeup.user_id == user_id,
                ScheduledWakeup.status.in_(["pending", "deferred"]),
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
            "global_poll_weight_used": sum(global_weights.values()),
            "global_poll_weight_cap": global_cap * _BASE_TIER_WEIGHT,
            "user_yfinance_tickers_used": len(user_tickers),
            "user_yfinance_tickers_cap": user_cap,
            "user_poll_weight_used": sum(user_weights.values()),
            "user_poll_weight_cap": user_cap * _BASE_TIER_WEIGHT,
            "poll_tier_weights": dict(POLL_TIER_WEIGHT),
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
        async with _ADMISSION_LOCK:
            await self._lock_buckets(db, user_id)
            return await self._check_monitor_admission_locked(db, user_id, yf_ticker, poll_tier)

    async def _check_monitor_admission_locked(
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
        new_weight = POLL_TIER_WEIGHT[poll_tier]

        global_res = await db.execute(
            select(Monitor.yf_ticker, Monitor.poll_tier).where(Monitor.is_active.is_(True))
        )
        global_weights = _weight_by_ticker([(r[0], r[1]) for r in global_res.all()])
        user_res = await db.execute(
            select(Monitor.yf_ticker, Monitor.poll_tier).where(
                Monitor.user_id == user_id, Monitor.is_active.is_(True)
            )
        )
        user_weights = _weight_by_ticker([(r[0], r[1]) for r in user_res.all()])

        # Coalescing: an already-tracked ticker adds no slot, and only the
        # weight *upgrade* (e.g. NORMAL -> FAST) is charged.
        projected_global = len(set(global_weights) | {yf_ticker})
        projected_user = len(set(user_weights) | {yf_ticker})
        projected_global_weight = (
            sum(global_weights.values()) + max(0, new_weight - global_weights.get(yf_ticker, 0))
        )
        projected_user_weight = (
            sum(user_weights.values()) + max(0, new_weight - user_weights.get(yf_ticker, 0))
        )
        overview = {
            **overview,
            "projected_global_poll_weight": projected_global_weight,
            "projected_user_poll_weight": projected_user_weight,
        }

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
        if projected_global_weight > overview["global_poll_weight_cap"]:
            return AdmissionResult(
                allowed=False,
                error_code="RATE_LIMIT_BUDGET_EXCEEDED",
                detail=(
                    f"Global poll-weight cap exceeded ({projected_global_weight} > {overview['global_poll_weight_cap']} "
                    f"req/h at {overview['utilization_limit_pct']}% limit; {poll_tier} costs {new_weight} req/h). "
                    "Use a slower poll tier or delete an unused monitor."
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
        if projected_user_weight > overview["user_poll_weight_cap"]:
            return AdmissionResult(
                allowed=False,
                error_code="RATE_LIMIT_BUDGET_EXCEEDED",
                detail=(
                    f"Per-user poll-weight cap exceeded ({projected_user_weight} > {overview['user_poll_weight_cap']} "
                    f"req/h; {poll_tier} costs {new_weight} req/h). Use a slower poll tier or delete an older monitor."
                ),
                current_slots=overview,
            )

        return AdmissionResult(allowed=True, current_slots=overview)

    async def reserve_monitor(self, db: AsyncSession, monitor: Monitor) -> AdmissionResult:
        """Atomically check admission and insert the monitor (no TOCTOU gap).

        The row is flushed but not committed; the caller owns the transaction.
        On Postgres the bucket locks taken here are held until that commit.
        """
        async with _ADMISSION_LOCK:
            await self._lock_buckets(db, monitor.user_id)
            result = await self._check_monitor_admission_locked(
                db, monitor.user_id, monitor.yf_ticker, monitor.poll_tier
            )
            if result.allowed:
                db.add(monitor)
                await db.flush()
            return result

    async def check_wakeup_admission(
        self,
        db: AsyncSession,
        user_id: str,
    ) -> AdmissionResult:
        async with _ADMISSION_LOCK:
            await self._lock_buckets(db, user_id)
            return await self._check_wakeup_admission_locked(db, user_id)

    async def _check_wakeup_admission_locked(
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

    async def reserve_wakeup(self, db: AsyncSession, wakeup: ScheduledWakeup) -> AdmissionResult:
        """Atomically check admission and insert the wakeup (no TOCTOU gap)."""
        async with _ADMISSION_LOCK:
            await self._lock_buckets(db, wakeup.user_id)
            result = await self._check_wakeup_admission_locked(db, wakeup.user_id)
            if result.allowed:
                db.add(wakeup)
                await db.flush()
            return result
