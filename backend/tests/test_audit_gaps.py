from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db.models import (
    AccountMode,
    PendingOrder,
    PendingOrderStatus,
    ScheduledWakeup,
    SurvivalJournal,
    VirtualCashBalance,
)
from app.scheduler.engine import ensure_watchdog_wakeup
from app.t212_guard.guard import T212Guard


@pytest.mark.asyncio
async def test_watchdog_wakes_silent_season_on_weekday_only(db_session, seeded_season):
    _, season = seeded_season
    season.bootstrap_completed = True
    # Last journal entry was 30 hours ago on a Wednesday
    wednesday = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
    saturday = datetime(2026, 12, 26, 15, 0, tzinfo=timezone.utc)

    db_session.add(
        SurvivalJournal(
            season_id=season.id,
            entry_type="run",
            summary="Old run",
            created_at=wednesday - timedelta(hours=30),
        )
    )
    await db_session.commit()

    # Weekend -> watchdog must NOT fire
    assert await ensure_watchdog_wakeup(db_session, season, now=saturday) is False

    # Weekday with >24h silence and 0 monitors/wakeups -> watchdog MUST schedule wakeup
    assert await ensure_watchdog_wakeup(db_session, season, now=wednesday) is True
    wakeups = list((await db_session.execute(select(ScheduledWakeup))).scalars().all())
    assert len(wakeups) == 1
    assert "Watchdog" in wakeups[0].context_note


@pytest.mark.asyncio
async def test_buy_202_submitted_keeps_cash_reserved_for_reconciler(db_session, seeded_season, monkeypatch):
    _, season = seeded_season
    season.mode = AccountMode.VIRTUAL_BUDGET_ON_LIVE.value
    await db_session.commit()

    class _PendingT212Client:
        async def place_market_order(self, ticker: str, quantity: Decimal) -> dict:
            return {"id": "t212-async-99", "status": "NEW"}

    guard = T212Guard()

    async def _fake_client(_db, _uid):
        return _PendingT212Client()

    monkeypatch.setattr(guard, "_get_t212_client", _fake_client)

    res = await guard.buy_czk(db_session, season.id, "AAPL_US_EQ", Decimal("400"), "cyc-202-1", stop_loss=Decimal("185"))
    assert res.ok is True
    assert res.status_code == "202_SUBMITTED"

    czk = (
        await db_session.execute(
            select(VirtualCashBalance).where(
                VirtualCashBalance.season_id == season.id, VirtualCashBalance.currency == "CZK"
            )
        )
    ).scalar_one()
    # Full 400 CZK + 0.60 CZK FX fee remains reserved until the
    # reconciler settles the actual fill (patch 8).
    assert czk.amount == Decimal("1000.00")
    assert czk.reserved_amount == Decimal("400.60")

    po = (
        await db_session.execute(select(PendingOrder).where(PendingOrder.client_cycle_id == "cyc-202-1"))
    ).scalar_one()
    assert po.status == PendingOrderStatus.SUBMITTED.value
    assert po.t212_order_id == "t212-async-99"
