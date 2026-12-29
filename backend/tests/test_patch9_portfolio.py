"""Patch 9: portfolio management + deployment push.

Partial sell, dokup, target weights, thesis-change exit, profit
protection, tranches, 60 % position cap, freeing cash for a better
opportunity, position comparison, rebalance reason in the report.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db.models import (
    AgentRun,
    MarketCache,
    VirtualCashBalance,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.final_evaluation import collect_metrics, deterministic_report
from app.llm_router.router import AgentDecisionSchema, validate_grounding
from app.portfolio_policy import (
    deployable_cash_czk,
    max_position_czk,
    resolve_sell_quantity,
    target_weights,
    tranche_amount,
)
from app.scheduler.engine import build_season_hud
from app.strategy import trailing_stop_update
from app.t212_guard.guard import T212Guard


# --- pure policy ------------------------------------------------------

def test_position_cap_is_60pct_of_budget():
    # Season/profile cap 100 % cannot lift the 60 % budget ceiling.
    assert max_position_czk(initial_budget_czk=1000, equity_czk=1000,
                            cap_pct=100) == Decimal("600.00")
    # Shrunken equity: 60 % of equity is tighter.
    assert max_position_czk(initial_budget_czk=1000, equity_czk=800,
                            cap_pct=100) == Decimal("480.00")
    # Conservative profile cap still wins.
    assert max_position_czk(initial_budget_czk=1000, equity_czk=1000,
                            cap_pct=25) == Decimal("250.00")


def test_target_weights_confidence_risk_and_cap():
    rows = target_weights([
        {"yf_ticker": "STRONG", "confidence": 0.9, "risk_pct": 3},
        {"yf_ticker": "WEAK", "confidence": 0.4, "risk_pct": 8},
        {"yf_ticker": "WILD", "confidence": 0.9, "risk_pct": 20},
    ])
    by = {r["yf_ticker"]: Decimal(r["target_weight_pct"]) for r in rows}
    assert by["STRONG"] > by["WILD"] > by["WEAK"]
    assert all(v <= Decimal("60") for v in by.values())
    assert sum(by.values()) <= Decimal("95.01")
    # One candidate only: capped at 60, rest stays cash (not forced).
    solo = target_weights([{"yf_ticker": "A", "confidence": 0.95, "risk_pct": 2}])
    assert Decimal(solo[0]["target_weight_pct"]) == Decimal("60.00")


def test_resolve_sell_quantity_shapes():
    held = Decimal("10")
    assert resolve_sell_quantity(held_quantity=held, sell_all=True)[0] == held
    assert resolve_sell_quantity(held_quantity=held, sell_pct=40)[0] == Decimal("4")
    assert resolve_sell_quantity(held_quantity=held, sell_pct=Decimal("0.4"))[0] == Decimal("4")
    qty, _ = resolve_sell_quantity(
        held_quantity=held, sell_amount_czk=200, price=Decimal("10"),
        fx_rate=Decimal("20"))
    assert qty == Decimal("1")
    assert resolve_sell_quantity(held_quantity=held, sell_quantity=3)[0] == Decimal("3")
    assert resolve_sell_quantity(held_quantity=held)[0] is None
    assert resolve_sell_quantity(held_quantity=0, sell_all=True)[0] is None


def test_tranche_amount_and_deployable():
    assert tranche_amount(Decimal("600"), 3) == (
        Decimal("200.00"), 3, Decimal("400.00"))
    assert tranche_amount(Decimal("600"), 1)[0] == Decimal("600")
    assert tranche_amount(Decimal("600"), 99)[1] == 5
    assert deployable_cash_czk(Decimal("400"), Decimal("50")) == Decimal("350.00")
    assert deployable_cash_czk(Decimal("40"), Decimal("50")) == Decimal("0")


def test_profit_protection_breakeven_and_lock():
    kw = dict(entry_price=Decimal("100"), trailing_pct=Decimal("5"),
              activation_pct=Decimal("3"), current_stop=Decimal("95"))
    # +4 %: trailing alone would be 98.80 (below entry); breakeven+FX wins.
    assert trailing_stop_update(highest_price=Decimal("104"),
                                current_price=Decimal("104"), **kw) == Decimal("100.300000")
    # +7 %: locks +2 %.
    assert trailing_stop_update(highest_price=Decimal("107"),
                                current_price=Decimal("107"), **kw) == Decimal("102.000000")
    # Never down.
    assert trailing_stop_update(highest_price=Decimal("104"),
                                current_price=Decimal("104"),
                                **{**kw, "current_stop": Decimal("101")}) is None


# --- decision parser shapes ------------------------------------------

def _decision(**over):
    base = {"action": "HOLD", "journal_summary": "x"}
    base.update(over)
    return AgentDecisionSchema.model_validate(base)


@pytest.mark.parametrize("raw", [
    {"action": "BUY", "amount_czk": "600 Kč", "tranche_count": "3 tranše",
     "rebalance": {"from_ticker": "MSFT_US_EQ", "percent": "40 %",
                   "why": "slabší teze"}},
    {"action": "REBALANCE", "amount_czk": 500,
     "rebalancing": {"sell_ticker": "MSFT_US_EQ", "sell_amount_czk": 200},
     "rebalancing_reason": "lepší příležitost"},
    {"action": "ADD", "amount_czk": 300,
     "comparison": {"AAPL": {"weight_pct": 30, "target_weight_pct": 45}},
     "weights": {"AAPL": 45, "MSFT": 30}},
    {"action": "TRIM", "sell_percent": "50 %"},
    {"action": "SELL", "sell_entire_position": "ano", "thesis_broken": True},
    {"action": "HOLD", "raise_stop_loss": {"ticker": "AAPL_US_EQ",
                                           "new_stop_loss": "210,5"}},
])
def test_decision_parser_portfolio_shapes(raw):
    dec = AgentDecisionSchema.model_validate(raw)
    assert dec.action in ("BUY", "SELL", "HOLD")


def test_decision_parser_portfolio_values():
    dec = _decision(action="BUY", amount_czk=600, tranche_count=3,
                    rebalance={"sell_t212_ticker": "MSFT_US_EQ",
                               "sell_yf_ticker": "msft", "sell_pct": "40 %",
                               "reason": "slabší"},
                    target_weights=[{"yf_ticker": "aapl", "target": "45 %",
                                     "confidence": "80 %"}],
                    position_comparison="AAPL silnější než MSFT")
    assert dec.tranche_count == 3
    assert dec.rebalance["sell_pct"] == 40.0
    assert dec.rebalance["sell_yf_ticker"] == "MSFT"
    assert dec.target_weights[0]["target_weight_pct"] == 45.0
    assert dec.position_comparison[0]["note"]
    trim = _decision(action="TRIM", sell_percent="50 %")
    assert trim.action == "SELL" and trim.sell_pct == 50.0


def test_grounding_rebalance_leg():
    snaps = {
        "AAPL": {"price": "200", "t212_ticker": "AAPL_US_EQ"},
        "MSFT": {"price": "100", "t212_ticker": "MSFT_US_EQ"},
    }
    wl = {"AAPL": "AAPL_US_EQ", "MSFT": "MSFT_US_EQ"}
    payload = {
        "action": "BUY", "t212_ticker": "AAPL_US_EQ", "yf_ticker": "AAPL",
        "amount_czk": 400, "entry_price": 200, "confidence": 0.7,
        "rebalance": {"sell_t212_ticker": "MSFT_US_EQ",
                      "sell_yf_ticker": "MSFT", "sell_pct": 50,
                      "sell_price": 100, "reason": "slabší teze"},
        "rebalance_reason": "slabší teze",
    }
    ok, dec, _ = validate_grounding(json.dumps(payload), snaps,
                                    whitelist_by_yf=wl,
                                    held_t212={"MSFT_US_EQ"})
    assert ok and dec.rebalance["sell_pct"] == 50.0
    # Sell leg not held -> grounding failure, named.
    ok, _, notes = validate_grounding(json.dumps(payload), snaps,
                                      whitelist_by_yf=wl, held_t212=set())
    assert not ok and "not a held position" in notes
    # Invented sell price -> grounding failure.
    bad = json.loads(json.dumps(payload))
    bad["rebalance"]["sell_price"] = 130
    ok, _, notes = validate_grounding(json.dumps(bad), snaps,
                                      whitelist_by_yf=wl,
                                      held_t212={"MSFT_US_EQ"})
    assert not ok and "rebalance sell" in notes


# --- guard: dokup, cap, partial sell ---------------------------------

@pytest.mark.asyncio
async def test_dokup_weighted_avg_and_sl_floor(db_session, seeded_season):
    _, season = seeded_season
    season.max_position_pct = Decimal("100")  # 60 % budget cap still rules
    season.max_sector_pct = Decimal("100")
    season.max_currency_pct = Decimal("100")
    season.max_trades_per_day = 10
    await db_session.commit()
    guard = T212Guard()
    first = await guard.buy_czk(db_session, season.id, "AAPL_US_EQ",
                                Decimal("400"), "p9-buy-1",
                                stop_loss=Decimal("190"))
    assert first.ok
    # Dokup from free cash; lower proposed SL must not move stop down.
    second = await guard.buy_czk(db_session, season.id, "AAPL_US_EQ",
                                 Decimal("100"), "p9-buy-2",
                                 stop_loss=Decimal("180"))
    assert second.ok, second.detail
    pos = (await db_session.execute(
        select(VirtualPosition).where(VirtualPosition.season_id == season.id)
    )).scalar_one()
    assert pos.quantity == first.filled_quantity + second.filled_quantity
    assert pos.stop_loss == Decimal("190")
    # Position value ~490 CZK; another 200 would pass 600 cap -> resized
    # to headroom, and once at cap the next dokup is rejected by name.
    third = await guard.buy_czk(db_session, season.id, "AAPL_US_EQ",
                                Decimal("200"), "p9-buy-3",
                                stop_loss=Decimal("190"))
    assert third.ok, third.detail
    fourth = await guard.buy_czk(db_session, season.id, "AAPL_US_EQ",
                                 Decimal("200"), "p9-buy-4",
                                 stop_loss=Decimal("190"))
    assert not fourth.ok
    assert fourth.status_code in ("POSITION_LIMIT_60", "CASH_RESERVE")


@pytest.mark.asyncio
async def test_partial_sell_frees_cash(db_session, seeded_season):
    _, season = seeded_season
    guard = T212Guard()
    buy = await guard.buy_czk(db_session, season.id, "AAPL_US_EQ",
                              Decimal("400"), "p9-ps-buy",
                              stop_loss=Decimal("185"))
    assert buy.ok
    sell_qty, how = resolve_sell_quantity(
        held_quantity=buy.filled_quantity, sell_pct=50)
    res = await guard.sell_shares(db_session, season.id, "AAPL_US_EQ",
                                  sell_qty, "p9-ps-sell", reason=how)
    assert res.ok, res.detail
    pos = (await db_session.execute(
        select(VirtualPosition).where(VirtualPosition.season_id == season.id)
    )).scalar_one()
    assert Decimal("0") < pos.quantity < buy.filled_quantity


# --- HUD + final report ----------------------------------------------

@pytest.mark.asyncio
async def test_hud_portfolio_weights_and_deployable(db_session, seeded_season):
    _, season = seeded_season
    guard = T212Guard()
    assert (await guard.buy_czk(db_session, season.id, "AAPL_US_EQ",
                                Decimal("400"), "p9-hud-buy",
                                stop_loss=Decimal("185"))).ok
    hud = await build_season_hud(db_session, season)
    portfolio = hud["portfolio"]
    assert Decimal(portfolio["invested_czk"]) > 0
    assert Decimal(portfolio["deployable_cash_czk"]) > 0
    # Season cap 50 % of equity binds below the 60 % budget ceiling.
    assert Decimal("400") < Decimal(portfolio["max_position_czk"]) < Decimal("600")
    pos = hud["positions"][0]
    assert Decimal(pos["weight_pct"]) > 0
    assert pos["suggested_target_weight_pct"] is not None
    assert portfolio["position_comparison"][0]["yf_ticker"] == "AAPL"


@pytest.mark.asyncio
async def test_final_report_carries_rebalance_reason(db_session, seeded_season):
    user, season = seeded_season
    db_session.add(AgentRun(
        user_id=user.id, season_id=season.id, trigger_reason="scheduled",
        ok=True, status="ok", provider="test", model_used="m",
        decision={
            "action": "BUY", "yf_ticker": "AAPL",
            "rebalance": {"sell_yf_ticker": "MSFT", "sell_pct": 50,
                          "reason": "MSFT teze zeslábla"},
            "rebalance_reason": "MSFT teze zeslábla, AAPL silnější",
            "target_weights": [{"yf_ticker": "AAPL", "target_weight_pct": 45}],
        },
        execution={
            "ok": True, "rebalance_reason": "MSFT teze zeslábla, AAPL silnější",
            "legs": [{"leg": "rebalance_sell", "ok": True,
                      "t212_ticker": "MSFT_US_EQ", "how": "částečný prodej 50 % pozice"}],
        },
    ))
    await db_session.commit()
    metrics = await collect_metrics(db_session, season)
    assert metrics["rebalancing"]["total"] == 1
    assert metrics["rebalancing"]["with_reason"] == 1
    report = deterministic_report(metrics, "early")
    assert any("Rebalancování" in x and "zeslábla" in x
               for x in report["what_worked"])
