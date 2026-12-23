from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db.models import (
    AccountMode,
    Monitor,
    PendingOrder,
    PendingOrderStatus,
    SeasonStatus,
    VirtualCashBalance,
    VirtualPosition,
    utcnow,
)
from app.mcp_server.server import McpToolCallRequest, call_mcp_tool
from app.t212_guard.guard import T212Guard
from app.t212_guard.reconciler import reconcile_pending_orders


class _FakeClient:
    def __init__(self, order_resp: dict, positions: list[dict] | None = None):
        self.order_resp = order_resp
        self.positions = positions or []
        self.placed: list[tuple[str, Decimal]] = []

    async def place_market_order(self, ticker: str, quantity: Decimal) -> dict:
        self.placed.append((ticker, quantity))
        return self.order_resp

    async def get_positions(self) -> list[dict]:
        return self.positions

    async def get_order(self, order_id: str) -> dict:
        return self.order_resp


def _patch_client(monkeypatch, guard: T212Guard, fake: _FakeClient) -> None:
    async def _fake(_db, _uid):
        return fake

    monkeypatch.setattr(guard, "_get_t212_client", _fake)


async def _cash(db, season_id: str, currency: str):
    return (
        await db.execute(
            select(VirtualCashBalance).where(
                VirtualCashBalance.season_id == season_id,
                VirtualCashBalance.currency == currency,
            )
        )
    ).scalar_one_or_none()


async def _pos(db, season_id: str):
    return (
        await db.execute(
            select(VirtualPosition).where(VirtualPosition.season_id == season_id)
        )
    ).scalar_one_or_none()


@pytest.mark.asyncio
async def test_rejected_buy_books_no_fill_and_releases_reservation(db_session, seeded_season, monkeypatch):
    _, season = seeded_season
    season.mode = AccountMode.VIRTUAL_BUDGET_ON_LIVE.value
    await db_session.commit()

    guard = T212Guard()
    fake = _FakeClient({"id": "t212-rej-1", "status": "REJECTED"})
    _patch_client(monkeypatch, guard, fake)

    # Pending order + reservation must be committed BEFORE the T212 call.
    commits_at_send: list[int] = []
    orig_commit = db_session.commit
    commit_count = {"n": 0}

    async def counting_commit():
        commit_count["n"] += 1
        await orig_commit()

    orig_place = fake.place_market_order

    async def spying_place(ticker, quantity):
        commits_at_send.append(commit_count["n"])
        return await orig_place(ticker, quantity)

    monkeypatch.setattr(db_session, "commit", counting_commit)
    fake.place_market_order = spying_place  # type: ignore[method-assign]

    res = await guard.buy_czk(
        db_session, season.id, "AAPL_US_EQ", Decimal("400"), "cyc-segc-rej-buy",
        stop_loss=Decimal("185"), take_profit=Decimal("230"),
    )
    assert not res.ok
    assert res.status_code == "T212_REJECTED"
    assert commits_at_send and commits_at_send[0] >= 1  # committed before send

    czk = await _cash(db_session, season.id, "CZK")
    assert czk.amount == Decimal("1000.00")
    assert czk.reserved_amount == Decimal("0")
    pos = await _pos(db_session, season.id)
    assert pos is None or Decimal(pos.quantity) == 0
    po = (
        await db_session.execute(
            select(PendingOrder).where(PendingOrder.client_cycle_id == "cyc-segc-rej-buy")
        )
    ).scalar_one()
    assert po.status == PendingOrderStatus.CANCELLED.value


@pytest.mark.asyncio
async def test_rejected_sell_books_no_fill(db_session, seeded_season, monkeypatch):
    _, season = seeded_season
    guard = T212Guard()
    res_buy = await guard.buy_czk(db_session, season.id, "AAPL_US_EQ", Decimal("400"), "cyc-segc-rs-buy")
    assert res_buy.ok
    czk_before = Decimal((await _cash(db_session, season.id, "CZK")).amount)

    season.mode = AccountMode.VIRTUAL_BUDGET_ON_LIVE.value
    await db_session.commit()
    fake = _FakeClient(
        {"id": "t212-rej-2", "status": "CANCELLED"},
        positions=[{"ticker": "AAPL_US_EQ", "quantity": "1"}],
    )
    _patch_client(monkeypatch, guard, fake)

    res = await guard.sell_shares(
        db_session, season.id, "AAPL_US_EQ", Decimal("0.098"), "cyc-segc-rej-sell"
    )
    assert not res.ok
    assert res.status_code == "T212_CANCELLED"
    pos = await _pos(db_session, season.id)
    assert Decimal(pos.quantity) == Decimal("0.098000")
    assert Decimal((await _cash(db_session, season.id, "CZK")).amount) == czk_before
    assert await _cash(db_session, season.id, "USD") is None


@pytest.mark.asyncio
async def test_live_buy_without_stop_loss_refused(db_session, seeded_season):
    _, season = seeded_season
    season.mode = AccountMode.VIRTUAL_BUDGET_ON_LIVE.value
    await db_session.commit()
    res = await T212Guard().buy_czk(db_session, season.id, "AAPL_US_EQ", Decimal("400"), "cyc-segc-nosl")
    assert not res.ok
    assert res.status_code == "403"
    assert "stop_loss" in res.detail


@pytest.mark.asyncio
async def test_sell_season_state_rules(db_session, seeded_season):
    _, season = seeded_season
    guard = T212Guard()
    assert (await guard.buy_czk(db_session, season.id, "AAPL_US_EQ", Decimal("400"), "cyc-segc-ss-buy")).ok

    season.status = SeasonStatus.PAUSED.value
    await db_session.commit()
    res = await guard.sell_shares(db_session, season.id, "AAPL_US_EQ", Decimal("0.05"), "cyc-segc-paused")
    assert not res.ok and res.status_code == "403"

    season.status = SeasonStatus.COMPLETED.value
    await db_session.commit()
    res = await guard.sell_shares(db_session, season.id, "AAPL_US_EQ", Decimal("0.05"), "cyc-segc-completed")
    assert not res.ok and res.status_code == "403"
    # Auto liquidation is also refused once COMPLETED.
    res = await guard.sell_shares(
        db_session, season.id, "AAPL_US_EQ", Decimal("0.05"), "cyc-segc-completed-auto",
        action_label="AUTO_SL",
    )
    assert not res.ok and res.status_code == "403"

    # ... but auto SL/TP liquidation is allowed while PAUSED.
    season.status = SeasonStatus.PAUSED.value
    await db_session.commit()
    res = await guard.sell_shares(
        db_session, season.id, "AAPL_US_EQ", Decimal("0.098"), "cyc-segc-paused-auto",
        action_label="AUTO_SL",
    )
    assert res.ok


@pytest.mark.asyncio
async def test_reconciled_sell_settles_and_reconciled_buy_creates_monitors(db_session, seeded_season):
    _, season = seeded_season
    season.mode = AccountMode.VIRTUAL_BUDGET_ON_LIVE.value
    czk = await _cash(db_session, season.id, "CZK")
    czk.reserved_amount = Decimal("400.00")
    # Flat placeholder position carrying SL/TP (as buy_czk persists it).
    db_session.add(
        VirtualPosition(
            season_id=season.id, t212_ticker="AAPL_US_EQ", yf_ticker="AAPL",
            quantity=Decimal("0"), avg_entry_price=Decimal("0"), currency="USD",
            stop_loss=Decimal("185"), take_profit=Decimal("230"),
        )
    )
    db_session.add(
        PendingOrder(
            season_id=season.id, client_cycle_id="cyc-segc-rec-buy", side="BUY",
            t212_ticker="AAPL_US_EQ", yf_ticker="AAPL",
            requested_quantity=Decimal("0.098"), reserved_currency="CZK",
            reserved_amount=Decimal("400.00"), t212_order_id="ord-buy",
            status=PendingOrderStatus.SUBMITTED.value,
        )
    )
    await db_session.commit()

    fake = _FakeClient({"status": "FILLED", "filledQuantity": "0.098", "filledValue": "19.60"})
    summary = await reconcile_pending_orders(db_session, season, client=fake)  # type: ignore[arg-type]
    assert summary == {"reconciled": 1, "cancelled": 0, "still_pending": 0}

    pos = await _pos(db_session, season.id)
    assert Decimal(pos.quantity) == Decimal("0.098000")
    monitors = list(
        (await db_session.execute(select(Monitor).where(Monitor.season_id == season.id))).scalars().all()
    )
    assert {m.condition for m in monitors} == {"auto_sl", "auto_tp"}
    assert all(m.is_active for m in monitors)

    # Idempotent: a second reconcile must not double-settle.
    czk_amount = Decimal((await _cash(db_session, season.id, "CZK")).amount)
    summary = await reconcile_pending_orders(db_session, season, client=fake)  # type: ignore[arg-type]
    assert summary["reconciled"] == 0
    assert Decimal((await _cash(db_session, season.id, "CZK")).amount) == czk_amount

    # Reconciled SELL is booked: position reduced, native cash credited.
    db_session.add(
        PendingOrder(
            season_id=season.id, client_cycle_id="cyc-segc-rec-sell", side="SELL",
            t212_ticker="AAPL_US_EQ", yf_ticker="AAPL",
            requested_quantity=Decimal("0.098"), reserved_currency="USD",
            reserved_amount=Decimal("0"), t212_order_id="ord-sell",
            status=PendingOrderStatus.SUBMITTED.value,
        )
    )
    await db_session.commit()
    fake_sell = _FakeClient({"status": "FILLED", "filledQuantity": "0.098", "filledValue": "19.60"})
    summary = await reconcile_pending_orders(db_session, season, client=fake_sell)  # type: ignore[arg-type]
    assert summary == {"reconciled": 1, "cancelled": 0, "still_pending": 0}
    pos = await _pos(db_session, season.id)
    assert Decimal(pos.quantity) == Decimal("0")
    usd = await _cash(db_session, season.id, "USD")
    assert usd is not None and Decimal(usd.amount) == Decimal("19.600000")
    monitors = list(
        (await db_session.execute(select(Monitor).where(Monitor.season_id == season.id))).scalars().all()
    )
    assert all(not m.is_active for m in monitors)  # flat -> auto monitors off


@pytest.mark.asyncio
async def test_mcp_delete_auto_monitor_forbidden_and_upsert_validation(db_session, seeded_season):
    user, season = seeded_season
    scope = {"user_id": user.id, "season_id": season.id, "run_id": "run-1", "dry_run": False}
    auto = Monitor(
        user_id=user.id, season_id=season.id, t212_ticker="AAPL_US_EQ", yf_ticker="AAPL",
        condition="auto_sl", threshold=Decimal("185"),
        expires_at=utcnow() + timedelta(days=5),
    )
    db_session.add(auto)
    await db_session.commit()

    res = await call_mcp_tool(
        McpToolCallRequest(tool="delete_monitor", arguments={"monitor_id": auto.id}),
        scope=scope, db=db_session,
    )
    assert res["ok"] is False and res["error_code"] == "403"
    await db_session.refresh(auto)
    assert auto.is_active is True

    for args in (
        {"ticker": "AAPL", "condition": "auto_sl", "threshold": "185"},
        {"ticker": "AAPL", "condition": "price_below", "threshold": "0"},
        {"ticker": "AAPL", "condition": "price_below", "threshold": "-5"},
        {"ticker": "TSLA", "condition": "price_below", "threshold": "100"},
    ):
        res = await call_mcp_tool(
            McpToolCallRequest(tool="upsert_price_monitor", arguments=args),
            scope=scope, db=db_session,
        )
        assert res["ok"] is False, args

    res = await call_mcp_tool(
        McpToolCallRequest(
            tool="upsert_price_monitor",
            arguments={"ticker": "AAPL", "condition": "price_below", "threshold": "180"},
        ),
        scope=scope, db=db_session,
    )
    assert res["ok"] is True


@pytest.mark.asyncio
async def test_mcp_sell_is_idempotent(db_session, seeded_season):
    user, season = seeded_season
    guard = T212Guard()
    assert (await guard.buy_czk(db_session, season.id, "AAPL_US_EQ", Decimal("400"), "cyc-segc-idem-buy")).ok
    scope = {"user_id": user.id, "season_id": season.id, "run_id": "run-1", "dry_run": False}
    args = {"ticker": "AAPL_US_EQ", "quantity": "0.05", "idempotency_key": "sell-1"}

    first = await call_mcp_tool(
        McpToolCallRequest(tool="sell_shares", arguments=dict(args)), scope=scope, db=db_session
    )
    assert first["ok"] is True
    second = await call_mcp_tool(
        McpToolCallRequest(tool="sell_shares", arguments=dict(args)), scope=scope, db=db_session
    )
    assert second["idempotent_replay"] is True
    assert second["order_id"] == first["order_id"]

    pos = await _pos(db_session, season.id)
    assert Decimal(pos.quantity) == Decimal("0.048000")  # sold once, not twice
    usd = await _cash(db_session, season.id, "USD")
    assert Decimal(usd.amount) == Decimal("10.000000")
