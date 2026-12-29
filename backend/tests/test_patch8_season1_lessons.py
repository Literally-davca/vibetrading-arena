"""Patch 8: season-1 final-evaluation lessons, all eight points.

1 agy telemetry, 2 wakeups != orders, 3 hard fail != HOLD thesis,
4 ticker char-by-char + retry from the error message, 5 mandatory
advisor triggers, 6 FX fees + cash reserve, 7 TP/SL by season length,
8 season-end thesis evaluation for Brier.
"""
from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.agent_economics import parse_provider_usage
from app.db.models import (
    MarketCache,
    OrderAuditLog,
    VirtualPosition,
    QuotaUsageLog,
    TradeThesis,
    VirtualCashBalance,
    utcnow,
)
from app.final_evaluation import collect_metrics, finish_season
from app.llm_router.router import (
    DECISION_JSON_CONTRACT,
    AgentDecisionSchema,
    LLMRouter,
    adjust_tp_sl_to_band,
    mandatory_advisor_reasons,
    validate_grounding,
)
from app.risk_policy import profile_for, tp_sl_band
from app.t212_guard.guard import T212Guard


# 1 --- agy telemetry -------------------------------------------------------

@pytest.mark.parametrize(
    "data,total",
    [
        ({"usage": {"total_tokens": 23085}}, 23085),
        ({"usage": {"inputTokens": 100, "outputTokens": 50}}, 150),
        ({"usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5,
                             "totalTokenCount": 15}}, 15),
        ({"token_usage": {"prompt_tokens": "1 000", "completion_tokens": 200}}, None),
        ({"stats": {"totalTokens": 42}}, 42),
    ],
)
def test_agy_usage_token_shapes(data, total):
    usage = parse_provider_usage("agy", "agy-default", data)
    if total is not None:
        assert usage["total_tokens"] == total
    assert usage["cost_source"] == "quota_included"
    assert usage["cost_usd"] is None  # unknown, never invented zero


@pytest.mark.asyncio
async def test_legacy_agy_telemetry_attributed_to_season(db_session, seeded_season):
    _, season = seeded_season
    db_session.add(QuotaUsageLog(
        user_id=season.user_id, season_id=None, provider="agy",
        model_used="agy-default", total_tokens=23085,
        cost_source="quota_included", created_at=utcnow(),
    ))
    await db_session.commit()
    metrics = await collect_metrics(db_session, season)
    assert metrics["model_costs"]["calls"] == 1
    assert metrics["model_costs"]["total_tokens"] == 23085
    by_provider = {b["key"]: b for b in metrics["model_costs"]["by_provider"]}
    assert by_provider["agy"]["calls"] == 1


# 2 + 3 + 8 --- wakeups, hard-fail theses, season-end Brier ----------------

@pytest.mark.asyncio
async def test_wakeups_not_orders_and_hard_fail_thesis_excluded(
    db_session, seeded_season
):
    _, season = seeded_season
    db_session.add_all([
        OrderAuditLog(user_id=season.user_id, season_id=season.id, action="BUY",
                      t212_ticker="AMZN_US_EQ", status_code="200",
                      fx_fee_czk=Decimal("0.75")),
        OrderAuditLog(user_id=season.user_id, season_id=season.id, action="BUY",
                      t212_ticker="VWCEd_EQ", status_code="200",
                      fx_fee_czk=Decimal("0.75")),
        OrderAuditLog(user_id=season.user_id, season_id=season.id, action="WAKEUP",
                      status_code="WAKEUP_CANCELLED",
                      detail="User cancelled scheduled check"),
        TradeThesis(user_id=season.user_id, season_id=season.id, t212_ticker="",
                    yf_ticker="", action="HOLD", entry_price=Decimal("0"),
                    provider="agy", model_used="agy-default",
                    grounding_status="hard_fail"),
    ])
    await db_session.commit()
    metrics = await collect_metrics(db_session, season)
    assert metrics["orders"]["total"] == 2
    assert metrics["orders"]["rejected"] == []
    assert metrics["wakeups"] == {
        "total": 1, "by_status": {"WAKEUP_CANCELLED": 1}, "cancelled": 1,
    }
    assert metrics["theses"]["total"] == 0
    assert metrics["theses"]["hard_fail_theses_excluded"] == 1


@pytest.mark.asyncio
async def test_finish_evaluates_open_theses_for_brier(db_session, seeded_season):
    _, season = seeded_season
    db_session.add(MarketCache(yf_ticker="AMZN", price=Decimal("110"),
                               currency="USD"))
    db_session.add(MarketCache(yf_ticker="VWCE.DE", price=Decimal("90"),
                               currency="EUR"))
    db_session.add_all([
        TradeThesis(user_id=season.user_id, season_id=season.id,
                    t212_ticker="AMZN_US_EQ", yf_ticker="AMZN", action="BUY",
                    executed=True, entry_price=Decimal("100"),
                    confidence=Decimal("0.68"), provider="agy",
                    model_used="agy-default"),
        TradeThesis(user_id=season.user_id, season_id=season.id,
                    t212_ticker="VWCEd_EQ", yf_ticker="VWCE.DE", action="HOLD",
                    entry_price=Decimal("100"), confidence=Decimal("0.6"),
                    provider="agy", model_used="agy-default"),
        TradeThesis(user_id=season.user_id, season_id=season.id,
                    t212_ticker="XXXX", yf_ticker="XXXX", action="BUY",
                    entry_price=Decimal("10"), confidence=Decimal("0.5"),
                    provider="agy", model_used="agy-default"),
    ])
    await db_session.commit()
    evaluation = await finish_season(
        db_session, season, trigger="early", use_model=False
    )
    await db_session.commit()
    theses = evaluation.metrics["theses"]
    assert theses["outcomes"].get("SEASON_END") == 2
    assert theses["outcomes"].get("OPEN") == 1  # no price: named, not invented
    assert theses["brier_count"] == 2
    # BUY win conf .68 -> .1024; HOLD price fell conf .6 -> .16; avg .1312
    assert theses["avg_brier"] == pytest.approx(0.1312, abs=0.0001)


# 4 --- ticker char-by-char --------------------------------------------------

def test_contract_and_canonical_ticker():
    assert "ZNAK PO ZNAKU" in DECISION_JSON_CONTRACT
    assert "VWCEd_EQ" in DECISION_JSON_CONTRACT
    snapshots = {"VWCE.DE": {"price": "171.34", "t212_ticker": "VWCEd_EQ",
                             "currency": "EUR"}}
    raw = json.dumps({
        "action": "BUY", "t212_ticker": "VWCED_EQ", "yf_ticker": "VWCE.DE",
        "amount_czk": 200, "entry_price": 171.34, "stop_loss": 166.8,
        "take_profit": 179.5, "confidence": 0.7,
        "bull_case": ["x"], "bear_case": ["y"], "journal_summary": "z",
    })
    valid, decision, notes = validate_grounding(
        raw, snapshots, whitelist_by_yf={"VWCE.DE": "VWCEd_EQ"}
    )
    assert valid, notes
    assert decision.t212_ticker == "VWCEd_EQ"


# 5 --- mandatory advisor ----------------------------------------------------

def _buy(**kw):
    base = dict(action="BUY", t212_ticker="AMZN_US_EQ", yf_ticker="AMZN",
                amount_czk=100, entry_price=100, confidence=0.7,
                bull_case=["x"], bear_case=["y"], journal_summary="z")
    base.update(kw)
    return AgentDecisionSchema(**base)


def test_mandatory_advisor_reasons(seeded_season):
    _, season = seeded_season
    profile = profile_for("balanced")
    # Small, held, CZK, mid-confidence: voluntary.
    assert mandatory_advisor_reasons(
        _buy(), season, {"currency": "CZK"}, profile,
        held_tickers={"AMZN_US_EQ"},
    ) == []
    reasons = mandatory_advisor_reasons(
        _buy(amount_czk=300, confidence=0.85), season,
        {"currency": "USD"}, profile, held_tickers=set(),
    )
    assert len(reasons) == 4
    assert mandatory_advisor_reasons(
        _buy(action="HOLD", amount_czk=None), season, {}, profile
    ) == []


# 6 --- FX + cash reserve ----------------------------------------------------

@pytest.mark.asyncio
async def test_buy_respects_cash_reserve_and_fx(db_session, seeded_season):
    _, season = seeded_season
    season.max_position_pct = Decimal("100")
    season.max_sector_pct = Decimal("100")
    season.max_currency_pct = Decimal("100")
    season.max_risk_per_trade_pct = Decimal("100")
    season.loss_budget_czk = Decimal("1000")
    season.risk_appetite = "aggressive"
    czk0 = (
        await db_session.execute(
            select(VirtualCashBalance).where(
                VirtualCashBalance.season_id == season.id,
                VirtualCashBalance.currency == "CZK",
            )
        )
    ).scalar_one()
    czk0.amount = Decimal("620")
    await db_session.commit()
    guard = T212Guard()
    # Patch 9 cap is 60 % of budget (600); 620 CZK cash, reserve 50,
    # FX 0.15 %: reserve max ~569.15 binds before the position cap.
    res = await guard.buy_czk(
        db_session, season.id, "AAPL_US_EQ", Decimal("600"), "cyc-reserve",
        stop_loss=Decimal("185"), take_profit=Decimal("230"),
    )
    assert res.ok, res.detail
    czk = (
        await db_session.execute(
            select(VirtualCashBalance).where(
                VirtualCashBalance.season_id == season.id,
                VirtualCashBalance.currency == "CZK",
            )
        )
    ).scalar_one()
    assert Decimal(czk.amount) >= Decimal("49.99")


@pytest.mark.asyncio
async def test_buy_blocked_when_reserve_leaves_below_min_trade(
    db_session, seeded_season
):
    _, season = seeded_season
    czk = (
        await db_session.execute(
            select(VirtualCashBalance).where(
                VirtualCashBalance.season_id == season.id,
                VirtualCashBalance.currency == "CZK",
            )
        )
    ).scalar_one()
    czk.amount = Decimal("120")  # reserve 50 -> at most ~69.90 < min 100
    # Held position keeps equity ~1000 so the patch-9 60 % position cap
    # does not bind before the cash reserve this test isolates.
    db_session.add(MarketCache(
        yf_ticker="MSFT", price=Decimal("100"), prev_close=Decimal("100"),
        currency="USD", is_regular_market_hours=True, fetched_at=utcnow(),
    ))
    db_session.add(VirtualPosition(
        season_id=season.id, t212_ticker="MSFT_US_EQ", yf_ticker="MSFT",
        quantity=Decimal("0.44"), avg_entry_price=Decimal("100"),
        currency="USD", stop_loss=Decimal("95"),
    ))
    season.max_position_pct = Decimal("100")
    season.max_sector_pct = Decimal("100")
    season.max_currency_pct = Decimal("100")
    season.max_risk_per_trade_pct = Decimal("100")
    season.loss_budget_czk = Decimal("1000")
    season.risk_appetite = "aggressive"
    await db_session.commit()
    res = await T212Guard().buy_czk(
        db_session, season.id, "AAPL_US_EQ", Decimal("110"), "cyc-reserve-2",
        stop_loss=Decimal("185"), take_profit=Decimal("230"),
    )
    assert not res.ok
    assert res.status_code == "CASH_RESERVE"
    assert "reserve" in res.detail.lower()


# 7 --- TP/SL by season length ----------------------------------------------

def test_tp_sl_band_and_clamp(seeded_season):
    _, season = seeded_season
    assert tp_sl_band(6) == (Decimal("2"), Decimal("4"), Decimal("3"), Decimal("6"))
    season.ends_at = utcnow() + timedelta(days=6)
    decision = _buy(entry_price=100, stop_loss=90, take_profit=125,
                    horizon_days=7)
    adjusted, note = adjust_tp_sl_to_band(decision, season)
    assert adjusted.stop_loss == pytest.approx(96.0)
    assert adjusted.take_profit == pytest.approx(106.0)
    assert "pásma" in note
    # Inside the band: untouched.
    ok = _buy(entry_price=100, stop_loss=97, take_profit=105, horizon_days=7)
    same, note2 = adjust_tp_sl_to_band(ok, season)
    assert note2 == "" and same.stop_loss == 97
