"""Loss budget + automatic risk appetite.

David's decisions: (1) a settable loss budget for the whole season — while
it remains, bounded risk is allowed, exhausted budget blocks BUYs in code;
(3) risk appetite is AUTOMATIC, derived from the loss budget (goal is
always maximum profit; appetite splits money into position sizes and sets
the Devil's Advocate level), manual choice only as override; (2) no
mandatory exposure, (4) no allocation deadline — HOLD in a bad period
stays legitimate when justified.
"""
from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.agy_bridge.bridge import AgyUsageSnapshot
from app.api.routes import CreateSeasonRequest, RiskSettingsRequest
from app.db.models import MarketCache, VirtualCashBalance, VirtualPosition, utcnow
from app.llm_router.router import LLMRouter
from app.prompts.builder import build_hygienic_context
from app.risk_policy import (
    derive_risk_profile,
    effective_loss_budget_czk,
    effective_max_position_pct,
    effective_max_risk_per_trade_pct,
    is_known_risk_appetite,
    loss_budget_state,
    max_amount_for_risk,
    normalize_risk_appetite,
    risk_context_cs,
    trade_risk_czk,
)
from app.scheduler.engine import build_season_hud
from app.t212_guard.guard import T212Guard

SNAPSHOTS = {"AAPL": {"yf_ticker": "AAPL", "price": "200.00"}}


def fake_season(**kw):
    base = dict(
        initial_budget_czk=Decimal("1000"),
        loss_budget_czk=None,
        risk_appetite="auto",
        max_position_pct=Decimal("50"),
        max_risk_per_trade_pct=Decimal("3"),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def state(budget="200", equity="1000", open_risk="0"):
    return loss_budget_state(
        budget_czk=Decimal(budget),
        initial_budget_czk=Decimal("1000"),
        equity_czk=Decimal(equity),
        open_risk_czk=Decimal(open_risk),
    )


# --- derivation: budget size -------------------------------------------

@pytest.mark.parametrize(
    "budget,expected",
    [
        (None, "aggressive"),        # default 20 % of 1000 = 200
        ("200", "aggressive"),       # exactly 20 %
        ("500", "aggressive"),
        ("199", "balanced"),
        ("100", "balanced"),         # exactly 10 %
        ("99", "conservative"),
        ("0", "conservative"),
    ],
)
def test_auto_tier_from_budget_size(budget, expected):
    season = fake_season(loss_budget_czk=Decimal(budget) if budget else None)
    profile, why = derive_risk_profile(season, state(budget=budget or "200"))
    assert profile.appetite == expected
    assert "automaticky" in why


def test_manual_override_wins_over_derivation():
    season = fake_season(risk_appetite="conservative", loss_budget_czk=Decimal("500"))
    profile, why = derive_risk_profile(season, state(budget="500"))
    assert profile.appetite == "conservative"
    assert "override" in why


@pytest.mark.parametrize(
    "value,expected",
    [
        ("auto", "auto"), ("automatická", "auto"), (None, "auto"),
        ("agresivní", "aggressive"), ("Konzervativní", "conservative"),
        ("vyvážená", "balanced"), ("nonsense", "auto"),
    ],
)
def test_normalize_appetite_spellings(value, expected):
    assert normalize_risk_appetite(value) == expected


def test_unknown_appetite_is_not_known_for_api():
    assert is_known_risk_appetite("auto") is True
    assert is_known_risk_appetite("yolo") is False


# --- derivation: budget consumption -------------------------------------

def test_tier_drops_as_budget_is_consumed():
    season = fake_season(loss_budget_czk=Decimal("200"))
    # 60 % remaining -> still aggressive
    assert derive_risk_profile(season, state(equity="920"))[0].appetite == "aggressive"
    # 40 % remaining -> capped at balanced
    assert derive_risk_profile(season, state(equity="880"))[0].appetite == "balanced"
    # 20 % remaining -> conservative
    assert derive_risk_profile(season, state(equity="840"))[0].appetite == "conservative"
    # exhausted -> conservative
    assert derive_risk_profile(season, state(equity="800"))[0].appetite == "conservative"


def test_open_risk_counts_toward_consumption():
    season = fake_season(loss_budget_czk=Decimal("200"))
    # No loss yet, but 160 CZK open downside to stop-losses: 20 % remains.
    profile, _ = derive_risk_profile(season, state(equity="1000", open_risk="160"))
    assert profile.appetite == "conservative"


def test_near_end_protects_capital_and_drops_tier():
    season = fake_season(loss_budget_czk=Decimal("200"))  # aggressive base
    profile, why = derive_risk_profile(
        season, state(), days_remaining=3, duration_days=30
    )
    assert profile.appetite == "balanced"
    assert "chrání se kapitál" in why
    # Early in the season no drop.
    profile2, _ = derive_risk_profile(
        season, state(), days_remaining=25, duration_days=30
    )
    assert profile2.appetite == "aggressive"
    # Already conservative near the end stays conservative.
    small = fake_season(loss_budget_czk=Decimal("50"))
    profile3, _ = derive_risk_profile(
        small, state(budget="50"), days_remaining=2, duration_days=30
    )
    assert profile3.appetite == "conservative"


def test_floor_and_ideal_end_state():
    st = state(budget="200")
    assert st.as_dict()["loss_floor_czk"] == "800"
    assert st.as_dict()["target_end_equity_czk"] == "1000"
    text = risk_context_cs(fake_season(), st)
    assert "stejně nebo více peněz než na začátku" in text
    assert "Tvrdý floor hodnoty: 800" in text


# --- loss budget arithmetic ---------------------------------------------

def test_default_budget_is_twenty_percent():
    assert effective_loss_budget_czk(fake_season()) == Decimal("200.00")
    assert effective_loss_budget_czk(
        fake_season(initial_budget_czk=Decimal("5000"))
    ) == Decimal("1000.00")
    assert effective_loss_budget_czk(
        fake_season(loss_budget_czk=Decimal("50"))
    ) == Decimal("50")


def test_profit_offsets_loss_and_exhaustion():
    assert state(equity="1200").current_loss_czk == Decimal("0")
    assert state(equity="1200").remaining_czk == Decimal("200.00")
    assert state(equity="850").remaining_czk == Decimal("50.00")
    assert state(equity="800").exhausted is True
    assert state(equity="700").exhausted is True
    assert state(budget="0").exhausted is True


def test_trade_risk_and_fitting_amount():
    # 400 CZK, SL 10 % below price -> 40 CZK risk
    assert trade_risk_czk(Decimal("400"), Decimal("200"), Decimal("180")) == Decimal("40")
    # No SL -> full amount at risk
    assert trade_risk_czk(Decimal("400"), Decimal("200"), None) == Decimal("400")
    # 30 CZK remaining fits a 300 CZK order at 10 % SL distance
    assert max_amount_for_risk(Decimal("30"), Decimal("200"), Decimal("180")) == Decimal("300")
    assert max_amount_for_risk(Decimal("0"), Decimal("200"), Decimal("180")) == Decimal("0")
    assert max_amount_for_risk(Decimal("30"), Decimal("200"), None) == Decimal("30")


def test_effective_caps_follow_profile():
    cons = fake_season(risk_appetite="conservative")
    assert effective_max_position_pct(cons) == Decimal("25")
    assert effective_max_risk_per_trade_pct(cons) == Decimal("1.5")
    agg = fake_season(risk_appetite="aggressive")
    assert effective_max_position_pct(agg) == Decimal("60")  # patch 9 cap
    assert effective_max_risk_per_trade_pct(agg) == Decimal("6")
    bal = fake_season(risk_appetite="balanced")
    assert effective_max_position_pct(bal) == Decimal("50")
    assert effective_max_risk_per_trade_pct(bal) == Decimal("3")


def test_prompt_context_soft_pressure_no_deadline():
    text = risk_context_cs(fake_season(), state())
    assert "co největší výdělek" in text
    assert "automaticky" in text
    assert "vyhozené oknem" in text and "není to nucený nákup bez dat" in text.lower()
    assert "HOLD legitimní" in text
    exhausted = risk_context_cs(fake_season(), state(equity="800"))
    assert "VYČERPANÝ" in exhausted


# --- API validation -------------------------------------------------------

def test_create_season_risk_validation():
    req = CreateSeasonRequest(name="Arena", loss_budget_czk=Decimal("200"))
    assert req.risk_appetite == "auto"
    assert CreateSeasonRequest(name="Arena", risk_appetite="agresivní").risk_appetite == "aggressive"
    with pytest.raises(ValidationError):
        CreateSeasonRequest(name="Arena", loss_budget_czk=Decimal("2000"))  # > budget
    with pytest.raises(ValidationError):
        CreateSeasonRequest(name="Arena", loss_budget_czk=Decimal("-1"))
    with pytest.raises(ValidationError):
        CreateSeasonRequest(name="Arena", risk_appetite="yolo")
    with pytest.raises(ValidationError):
        RiskSettingsRequest()
    assert RiskSettingsRequest(risk_appetite="auto").risk_appetite == "auto"


# --- guard enforcement ----------------------------------------------------

@pytest.mark.asyncio
async def test_buy_blocked_when_loss_budget_exhausted(db_session, seeded_season):
    _user, season = seeded_season
    season.loss_budget_czk = Decimal("100")
    czk = (
        await db_session.execute(
            select(VirtualCashBalance).where(VirtualCashBalance.season_id == season.id)
        )
    ).scalar_one()
    czk.amount = Decimal("900")  # already lost the whole 100 budget
    await db_session.commit()
    res = await T212Guard().buy_czk(
        db_session, season.id, "AAPL_US_EQ", Decimal("200"), "cyc-lb-exhausted",
        stop_loss=Decimal("190"),
    )
    assert not res.ok
    assert res.status_code == "LOSS_BUDGET_EXHAUSTED"
    assert "Loss budget exhausted" in res.detail


@pytest.mark.asyncio
async def test_buy_resized_to_fit_remaining_loss_budget(db_session, seeded_season):
    _user, season = seeded_season
    season.loss_budget_czk = Decimal("12")
    await db_session.commit()
    res = await T212Guard().buy_czk(
        db_session, season.id, "AAPL_US_EQ", Decimal("200"), "cyc-lb-fit",
        stop_loss=Decimal("186"),  # risk 14 > 12 remaining -> resize to 171.42
    )
    assert res.ok, res.detail
    # 171.42 CZK * 0.98 / 20 FX / 200 price = 0.041997 shares (rounded down)
    assert res.filled_quantity == Decimal("0.041997")


@pytest.mark.asyncio
async def test_buy_blocked_when_fitting_order_below_min_trade(db_session, seeded_season):
    _user, season = seeded_season
    season.loss_budget_czk = Decimal("5")  # fitting order 50 CZK < min 100
    await db_session.commit()
    res = await T212Guard().buy_czk(
        db_session, season.id, "AAPL_US_EQ", Decimal("150"), "cyc-lb-tiny",
        stop_loss=Decimal("180"),
    )
    assert not res.ok
    assert res.status_code == "LOSS_BUDGET_EXHAUSTED"


@pytest.mark.asyncio
async def test_buy_without_stop_loss_gets_default_sl_and_bounded_risk(db_session, seeded_season):
    _user, season = seeded_season
    res = await T212Guard().buy_czk(
        db_session, season.id, "AAPL_US_EQ", Decimal("400"), "cyc-lb-default-sl"
    )
    assert res.ok, res.detail
    pos = (
        await db_session.execute(
            select(VirtualPosition).where(VirtualPosition.season_id == season.id)
        )
    ).scalar_one()
    # Auto appetite (default 200 budget = aggressive) -> default SL 12 % below 200
    assert Decimal(pos.stop_loss) == Decimal("176.000000")


@pytest.mark.asyncio
async def test_open_position_risk_reduces_remaining_budget(db_session, seeded_season):
    _user, season = seeded_season
    season.loss_budget_czk = Decimal("200")
    db_session.add(VirtualPosition(
        season_id=season.id, t212_ticker="MSFT_US_EQ", yf_ticker="MSFT",
        quantity=Decimal("1"), avg_entry_price=Decimal("100"),
        currency="USD", stop_loss=Decimal("90"),
    ))
    db_session.add(MarketCache(
        yf_ticker="MSFT", price=Decimal("100"), currency="USD",
        is_regular_market_hours=True, fetched_at=utcnow(),
    ))
    await db_session.commit()
    guard = T212Guard()
    # equity = 1000 CZK cash + 1*100 USD*20 = 3000; profit offsets, open
    # risk = (100-90)*1*20 = 200 -> budget fully committed by open risk.
    st = await guard.compute_loss_budget_state(db_session, season)
    assert st.open_risk_czk == Decimal("200.00")
    assert st.exhausted is True


@pytest.mark.asyncio
async def test_kill_switch_respects_larger_loss_budget(db_session, seeded_season):
    _user, season = seeded_season
    season.loss_budget_czk = Decimal("300")  # 30 % > 15 % drawdown cap
    czk = (
        await db_session.execute(
            select(VirtualCashBalance).where(VirtualCashBalance.season_id == season.id)
        )
    ).scalar_one()
    czk.amount = Decimal("800")  # -20 %: past drawdown cap, inside loss budget
    await db_session.commit()
    assert await T212Guard().check_and_trigger_kill_switch(db_session, season) is False
    czk.amount = Decimal("700")  # -30 %: budget reached
    await db_session.flush()
    assert await T212Guard().check_and_trigger_kill_switch(db_session, season) is True


@pytest.mark.asyncio
async def test_hud_carries_risk_fields(db_session, seeded_season):
    _user, season = seeded_season
    hud = await build_season_hud(db_session, season)
    assert hud["risk_appetite_setting"] == "auto"
    assert hud["risk_appetite"] == "aggressive"  # default 200/1000 budget
    assert hud["loss_budget_czk"] == "200.00"
    assert hud["loss_budget_remaining_czk"] == "200.00"
    assert "automaticky" in hud["risk_derivation"]


@pytest.mark.asyncio
async def test_context_prompt_contains_risk_block(db_session, seeded_season):
    _user, season = seeded_season
    hud = await build_season_hud(db_session, season)
    ctx = await build_hygienic_context(db_session, season, hud, [], {})
    assert "ROZPOČET NA ZTRÁTU" in ctx
    assert "zbývá riskovat: 200.00 CZK" in ctx


# --- router: confidence gate + devil strictness ---------------------------

async def _run_router(db_session, season, decision, review=None):
    prompts: list[str] = []

    async def mock_usage(_uid):
        return AgyUsageSnapshot(
            available=True,
            remaining_5h_pct=Decimal("90"),
            remaining_weekly_pct=Decimal("90"),
            window_5h_reset_at=utcnow() + timedelta(hours=3),
            window_weekly_reset_at=utcnow() + timedelta(days=5),
        )

    async def mock_agy(*, user_id, prompt, mcp_token, json_schema=None):
        prompts.append(prompt)
        required = set((json_schema or {}).get("required") or [])
        if "approve_trade" in required:
            return True, json.dumps(review or {
                "approve_trade": True, "critical_flaws": [], "verdict_summary": "OK",
            }), "agy-default"
        return True, json.dumps(decision), "agy-default"

    res = await LLMRouter().execute_agent_decision(
        db=db_session, season=season, system_prompt="SYS", context_prompt="CTX",
        snapshots_by_yf=SNAPSHOTS, mcp_token="tok",
        agy_usage_fn=mock_usage, agy_run_fn=mock_agy,
    )
    return res, prompts


def buy_decision(confidence):
    return {
        "action": "BUY", "t212_ticker": "AAPL_US_EQ", "yf_ticker": "AAPL",
        "amount_czk": 300, "entry_price": 200.0, "stop_loss": 185.0,
        "take_profit": 230.0, "confidence": confidence,
        "bull_case": ["x"], "bear_case": ["y"],
        "invalidation_reason": "z", "journal_summary": "BUY AAPL",
    }


@pytest.mark.asyncio
async def test_low_confidence_buy_becomes_hold_under_conservative(db_session, seeded_season):
    _user, season = seeded_season
    season.risk_appetite = "conservative"  # override, min confidence 0.65
    await db_session.commit()
    res, prompts = await _run_router(db_session, season, buy_decision(0.5))
    assert res.ok and res.decision.action == "HOLD"
    assert res.devil_advocate is None  # no Devil call burned
    assert len(prompts) == 1
    assert any(e["event"] == "RISK_GATE_REJECTED" for e in res.events)


@pytest.mark.asyncio
async def test_same_confidence_buy_passes_under_aggressive(db_session, seeded_season):
    _user, season = seeded_season
    season.risk_appetite = "aggressive"
    await db_session.commit()
    res, prompts = await _run_router(db_session, season, buy_decision(0.5))
    assert res.ok and res.decision.action == "BUY"
    assert res.devil_advocate is not None and res.devil_advocate.approve_trade is True
    # Devil prompt carries the aggressive strictness level.
    assert "AGRESIVNÍ" in prompts[1]
    assert "kritickou vadu" in prompts[1]


@pytest.mark.asyncio
async def test_auto_appetite_devil_strictness_follows_budget(db_session, seeded_season):
    _user, season = seeded_season
    season.loss_budget_czk = Decimal("50")  # 5 % -> conservative automatically
    await db_session.commit()
    res, prompts = await _run_router(db_session, season, buy_decision(0.9))
    assert res.decision.action == "BUY"
    assert "KONZERVATIVNÍ" in prompts[1]
