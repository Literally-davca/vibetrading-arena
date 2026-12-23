from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.agy_bridge.bridge import AgyUsageSnapshot
from app.db.crypto import encrypt_secret_dict
from app.db.models import (
    EncryptedCredential,
    GroundingStatus,
    MarketCache,
    Monitor,
    OrderAuditLog,
    PollTier,
    QuotaUsageLog,
    VirtualCashBalance,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.evaluator.nightly import (
    csv_safe_cell,
    evaluate_triple_barrier_on_bars,
    export_season_report_csv,
)
from app.llm_router.router import LLMRouter, validate_grounding
from app.rate_limiter.admission import POLL_TIER_WEIGHT, AdmissionController
from app.scheduler.engine import evaluate_zero_token_monitors, rollover_to_next_season


def _decision_json(**overrides) -> str:
    payload = {
        "action": "BUY",
        "t212_ticker": "AAPL_US_EQ",
        "yf_ticker": "AAPL",
        "amount_czk": 300,
        "entry_price": 200.0,
        "stop_loss": 185.0,
        "take_profit": 230.0,
        "bull_case": ["x"],
        "bear_case": ["y"],
        "invalidation_reason": "z",
        "journal_summary": "test",
    }
    payload.update(overrides)
    return json.dumps(payload)


async def _openrouter_season(db_session, user):
    db_session.add(
        EncryptedCredential(
            user_id=user.id,
            provider="openrouter",
            encrypted_payload=encrypt_secret_dict({"api_key": "or-test-key"}),
        )
    )
    await db_session.commit()

    async def mock_agy_usage(_uid: str) -> AgyUsageSnapshot:
        return AgyUsageSnapshot(
            available=True,
            remaining_5h_pct=Decimal("35.0"),  # below floor -> OpenRouter fallback
            remaining_weekly_pct=Decimal("80.0"),
            window_5h_reset_at=utcnow() + timedelta(hours=3),
            window_weekly_reset_at=utcnow() + timedelta(days=5),
        )

    return mock_agy_usage


# --- 14: Grounding Gate t212_ticker -----------------------------------------

def test_grounding_rejects_t212_ticker_mismatch():
    snapshots = {"AAPL": {"yf_ticker": "AAPL", "t212_ticker": "AAPL_US_EQ", "price": "200.00"}}
    # Correct price for AAPL, but ordering a different instrument.
    ok, decision, notes = validate_grounding(
        _decision_json(t212_ticker="MSFT_US_EQ"),
        snapshots,
        whitelist_by_yf={"AAPL": "AAPL_US_EQ"},
    )
    assert ok is False and decision is None
    assert "t212_ticker mismatch" in notes

    # Snapshot-carried t212 is enforced even without an explicit whitelist.
    ok, _, notes = validate_grounding(_decision_json(t212_ticker=""), snapshots)
    assert ok is False and "t212_ticker mismatch" in notes

    # yf_ticker not on the whitelist at all.
    ok, _, notes = validate_grounding(
        _decision_json(), snapshots, whitelist_by_yf={"MSFT": "MSFT_US_EQ"}
    )
    assert ok is False and "not on the season whitelist" in notes

    ok, decision, _ = validate_grounding(
        _decision_json(), snapshots, whitelist_by_yf={"AAPL": "AAPL_US_EQ"}
    )
    assert ok is True and decision is not None


@pytest.mark.asyncio
async def test_grounding_ticker_mismatch_hard_fails_in_pipeline(db_session, seeded_season):
    user, season = seeded_season
    mock_agy_usage = await _openrouter_season(db_session, user)
    calls = 0

    async def mock_openrouter(_key, _sys, _usr):
        nonlocal calls
        calls += 1
        return True, _decision_json(t212_ticker="MSFT_US_EQ"), "model-x"

    res = await LLMRouter().execute_agent_decision(
        db=db_session,
        season=season,
        system_prompt="SYS",
        context_prompt="CTX",
        snapshots_by_yf={"AAPL": {"yf_ticker": "AAPL", "price": "200.00"}},
        mcp_token="tok",
        agy_usage_fn=mock_agy_usage,
        openrouter_fn=mock_openrouter,
    )
    assert res.ok is False
    assert res.grounding_status == GroundingStatus.HARD_FAIL.value
    assert calls == 2  # attempt + grounding retry, no Devil's Advocate


# --- 15: quota logged per real LLM call --------------------------------------

@pytest.mark.asyncio
async def test_quota_logged_per_call_including_retry_and_devil(db_session, seeded_season):
    user, season = seeded_season
    mock_agy_usage = await _openrouter_season(db_session, user)
    outputs = [
        _decision_json(entry_price=250.0),  # grounding fails -> retry
        _decision_json(),  # passes
        json.dumps({"approve_trade": True, "critical_flaws": [], "verdict_summary": "ok"}),
    ]

    async def mock_openrouter(_key, _sys, _usr):
        return True, outputs.pop(0), "model-x"

    res = await LLMRouter().execute_agent_decision(
        db=db_session,
        season=season,
        system_prompt="SYS",
        context_prompt="CTX",
        snapshots_by_yf={"AAPL": {"yf_ticker": "AAPL", "price": "200.00"}},
        mcp_token="tok",
        agy_usage_fn=mock_agy_usage,
        openrouter_fn=mock_openrouter,
    )
    assert res.ok is True
    logs = list(
        (await db_session.execute(select(QuotaUsageLog).order_by(QuotaUsageLog.created_at)))
        .scalars()
        .all()
    )
    assert len(logs) == 3  # attempt + grounding retry + devil's advocate
    assert logs[0].model_used == "model-x"
    assert "[grounding_retry]" in logs[1].model_used
    assert "[devil_advocate]" in logs[2].model_used


@pytest.mark.asyncio
async def test_quota_dry_run_call_is_logged_and_marked(db_session, seeded_season):
    user, season = seeded_season
    mock_agy_usage = await _openrouter_season(db_session, user)

    async def mock_openrouter(_key, _sys, _usr):
        return True, json.dumps({"action": "HOLD", "journal_summary": "wait"}), "model-x"

    res = await LLMRouter().execute_agent_decision(
        db=db_session,
        season=season,
        system_prompt="SYS",
        context_prompt="CTX",
        snapshots_by_yf={"AAPL": {"yf_ticker": "AAPL", "price": "200.00"}},
        mcp_token="tok",
        dry_run=True,
        agy_usage_fn=mock_agy_usage,
        openrouter_fn=mock_openrouter,
    )
    assert res.ok is True
    logs = list((await db_session.execute(select(QuotaUsageLog))).scalars().all())
    assert len(logs) == 1
    assert "[dry_run:attempt]" in logs[0].model_used


# --- 18: admission weights + atomic reserve ----------------------------------

@pytest.mark.asyncio
async def test_admission_poll_tier_weights(db_session, seeded_season):
    user, season = seeded_season
    ac = AdmissionController()
    # Two FAST monitors: 2*60 = 120 of the 144 req/h user weight cap
    # (12 tickers * NORMAL weight 12), while using only 2 ticker slots.
    for i in range(2):
        db_session.add(
            Monitor(
                user_id=user.id,
                season_id=season.id,
                t212_ticker=f"F{i}_US_EQ",
                yf_ticker=f"F{i}",
                condition="price_below",
                threshold=Decimal("100"),
                poll_tier=PollTier.FAST.value,
                expires_at=utcnow() + timedelta(days=2),
            )
        )
    await db_session.commit()

    overview = await ac.get_budget_overview(db_session, user.id)
    assert overview["user_poll_weight_used"] == 2 * POLL_TIER_WEIGHT["fast"]
    assert overview["user_yfinance_tickers_used"] == 2

    # Another FAST (120+60 > 144) is rejected on weight, not ticker count.
    res_fast = await ac.check_monitor_admission(db_session, user.id, "NEWFAST", PollTier.FAST.value)
    assert res_fast.allowed is False
    assert "poll-weight" in res_fast.detail

    # A SLOW monitor (120+4 <= 144) still fits.
    res_slow = await ac.check_monitor_admission(db_session, user.id, "NEWSLOW", PollTier.SLOW.value)
    assert res_slow.allowed is True

    # Coalescing: upgrading an existing NORMAL ticker only charges the delta.
    res_upgrade = await ac.check_monitor_admission(db_session, user.id, "F0", PollTier.FAST.value)
    assert res_upgrade.allowed is True


@pytest.mark.asyncio
async def test_admission_reserve_monitor_is_atomic(db_session, seeded_season):
    user, season = seeded_season
    ac = AdmissionController()
    mon = Monitor(
        user_id=user.id,
        season_id=season.id,
        t212_ticker="AAPL_US_EQ",
        yf_ticker="AAPL",
        condition="price_below",
        threshold=Decimal("100"),
        poll_tier=PollTier.NORMAL.value,
        expires_at=utcnow() + timedelta(days=2),
    )
    res = await ac.reserve_monitor(db_session, mon)
    assert res.allowed is True
    await db_session.commit()
    count = (await db_session.execute(select(func.count(Monitor.id)))).scalar()
    assert count == 1


# --- Evaluator: window + SELL -------------------------------------------------

def test_evaluator_ignores_bars_outside_window():
    entry = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    d = lambda days: (entry + timedelta(days=days)).date().isoformat()  # noqa: E731
    bars = [
        # Before entry: would hit SL, must be ignored.
        {"date": d(-3), "low": Decimal("80"), "high": Decimal("101"), "close": Decimal("90")},
        {"date": d(1), "low": Decimal("99"), "high": Decimal("105"), "close": Decimal("104")},
        # After horizon (7d): would hit TP, must be ignored.
        {"date": d(20), "low": Decimal("100"), "high": Decimal("130"), "close": Decimal("125")},
    ]
    outcome, ret, _mae = evaluate_triple_barrier_on_bars(
        entry_price=Decimal("100"),
        stop_loss=Decimal("95"),
        take_profit=Decimal("110"),
        bars=bars,
        horizon_expired=True,
        entry_at=entry,
        horizon_days=7,
    )
    assert outcome == "TIME_EXPIRED"
    assert ret == Decimal("4.0000")


def test_evaluator_sell_return_is_inverted():
    # Short from 100, TP below at 90: price falls to 89 -> TP, +10% return.
    outcome, ret, mae = evaluate_triple_barrier_on_bars(
        entry_price=Decimal("100"),
        stop_loss=Decimal("110"),
        take_profit=Decimal("90"),
        bars=[{"low": Decimal("89"), "high": Decimal("103"), "close": Decimal("91")}],
        action="SELL",
    )
    assert outcome == "TP"
    assert ret == Decimal("10.0000")
    assert mae == Decimal("-3.0000")  # adverse up-move, reported <= 0

    # Price rises through the short SL at 110 -> SL, -10% return.
    outcome, ret, _ = evaluate_triple_barrier_on_bars(
        entry_price=Decimal("100"),
        stop_loss=Decimal("110"),
        take_profit=Decimal("90"),
        bars=[{"low": Decimal("98"), "high": Decimal("111"), "close": Decimal("109")}],
        action="SELL",
    )
    assert outcome == "SL"
    assert ret == Decimal("-10.0000")


# --- 12: auto SL/TP stays armed on failed sell --------------------------------

@pytest.mark.asyncio
async def test_auto_sl_stays_active_and_backs_off_on_failed_sell(db_session, seeded_season):
    user, season = seeded_season
    wl = (
        await db_session.execute(
            select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
        )
    ).scalar_one()
    wl.is_ticker_halted = True  # guard sell will fail with 403
    wl.halt_reason = "test halt"
    mc = (
        await db_session.execute(select(MarketCache).where(MarketCache.yf_ticker == "AAPL"))
    ).scalar_one()
    mc.price = Decimal("180.00")
    mc.fetched_at = utcnow()
    db_session.add(
        VirtualPosition(
            season_id=season.id,
            t212_ticker="AAPL_US_EQ",
            yf_ticker="AAPL",
            quantity=Decimal("1"),
            avg_entry_price=Decimal("200"),
            currency="USD",
            stop_loss=Decimal("190"),
        )
    )
    mon = Monitor(
        user_id=user.id,
        season_id=season.id,
        t212_ticker="AAPL_US_EQ",
        yf_ticker="AAPL",
        condition="auto_sl",
        threshold=Decimal("190"),
        poll_tier=PollTier.FAST.value,
        cooldown_minutes=5,
        expires_at=utcnow() + timedelta(days=2),
        reason="Deterministic 0-token Stop-Loss",
    )
    db_session.add(mon)
    await db_session.commit()

    events = await evaluate_zero_token_monitors(db_session)
    assert events and events[0]["ok"] is False and events[0]["failures"] == 1
    await db_session.refresh(mon)
    assert mon.is_active is True  # NOT deactivated on failure
    assert mon.last_triggered_at is not None
    assert mon.cooldown_minutes == 5

    # Immediate re-evaluation is suppressed by the cooldown...
    assert await evaluate_zero_token_monitors(db_session) == []
    # ...and after the cooldown it retries with a longer backoff.
    mon.last_triggered_at = utcnow() - timedelta(minutes=10)
    await db_session.commit()
    events = await evaluate_zero_token_monitors(db_session)
    assert events[0]["failures"] == 2
    await db_session.refresh(mon)
    assert mon.is_active is True
    assert mon.cooldown_minutes == 10


# --- 11: rollover moves balances, recreates auto monitors ---------------------

@pytest.mark.asyncio
async def test_rollover_moves_cash_positions_and_unlocked_shares(db_session, seeded_season):
    user, season = seeded_season
    wl = (
        await db_session.execute(
            select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
        )
    ).scalar_one()
    wl.unlocked_user_shares = Decimal("2")
    db_session.add(
        VirtualPosition(
            season_id=season.id,
            t212_ticker="AAPL_US_EQ",
            yf_ticker="AAPL",
            quantity=Decimal("3"),
            avg_entry_price=Decimal("200"),
            currency="USD",
            stop_loss=Decimal("190"),
            take_profit=Decimal("220"),
        )
    )
    db_session.add(
        Monitor(
            user_id=user.id,
            season_id=season.id,
            t212_ticker="AAPL_US_EQ",
            yf_ticker="AAPL",
            condition="auto_sl",
            threshold=Decimal("190"),
            poll_tier=PollTier.FAST.value,
            expires_at=utcnow() + timedelta(days=2),
        )
    )
    await db_session.commit()

    new_season = await rollover_to_next_season(db_session, season, ["lesson"])
    await db_session.commit()

    # Cash moved, not duplicated.
    cash = list((await db_session.execute(select(VirtualCashBalance))).scalars().all())
    assert len(cash) == 1 and cash[0].season_id == new_season.id
    # Position moved, not duplicated.
    positions = list((await db_session.execute(select(VirtualPosition))).scalars().all())
    assert len(positions) == 1 and positions[0].season_id == new_season.id
    # Unlocked shares exist exactly once, in the new season.
    wls = list((await db_session.execute(select(WhitelistInstrument))).scalars().all())
    assert sum(Decimal(w.unlocked_user_shares) for w in wls) == Decimal("2")
    assert [w for w in wls if w.season_id == season.id][0].unlocked_user_shares == 0
    # Fresh auto SL/TP monitors in the new season; old ones deactivated.
    mons = list((await db_session.execute(select(Monitor))).scalars().all())
    new_active = {m.condition for m in mons if m.season_id == new_season.id and m.is_active}
    assert new_active == {"auto_sl", "auto_tp"}
    assert all(not m.is_active for m in mons if m.season_id == season.id)

    # Idempotent: a second rollover returns the same season, no duplicates.
    again = await rollover_to_next_season(db_session, season, ["lesson"])
    assert again.id == new_season.id
    assert len(list((await db_session.execute(select(VirtualCashBalance))).scalars().all())) == 1


# --- CSV formula injection ------------------------------------------------------

def test_csv_safe_cell():
    assert csv_safe_cell("=2+2") == "'=2+2"
    assert csv_safe_cell("+cmd") == "'+cmd"
    assert csv_safe_cell("-2+3") == "'-2+3"
    assert csv_safe_cell("@SUM(A1)") == "'@SUM(A1)"
    assert csv_safe_cell("  =2+2") == "'  =2+2"
    assert csv_safe_cell("-5") == "-5"  # pure number stays numeric
    assert csv_safe_cell("AAPL_US_EQ") == "AAPL_US_EQ"


@pytest.mark.asyncio
async def test_csv_export_escapes_formula_cells(db_session, seeded_season):
    user, season = seeded_season
    db_session.add(
        OrderAuditLog(
            user_id=user.id,
            season_id=season.id,
            action="BUY",
            t212_ticker="AAPL_US_EQ",
            status_code="200",
            detail='=HYPERLINK("http://evil.example","x")',
        )
    )
    await db_session.commit()
    csv_out = await export_season_report_csv(db_session, season)
    assert "'=HYPERLINK" in csv_out
    assert ",=HYPERLINK" not in csv_out


# --- main.py: health / ws auth / headers ---------------------------------------

def test_health_503_on_db_outage_and_security_headers(monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main_module

    def broken_factory():
        raise RuntimeError("db down")

    monkeypatch.setattr(main_module, "get_session_factory", broken_factory)
    client = TestClient(main_module.app, raise_server_exceptions=False)
    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["database"] is False
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"


def test_ws_hud_requires_auth_outside_dev_bypass(monkeypatch):
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    import app.main as main_module

    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(dev_auth_bypass=False, app_env="production", t212_env="live"),
    )
    client = TestClient(main_module.app, raise_server_exceptions=False)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/hud"):
            pass
