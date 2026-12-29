"""Strategy agents, sharp-move scanner, trailing stop, recommendations.

David's picks: 1 scanner, 2 strategy agents, 4 trailing, 5 volatility
sizing as recommendation only, 7 attribution, 8 liquidity as
recommendation only. 3 (time stop) and 6 (loss-streak pause) not selected.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.api.routes import CloneAgentRequest, CreateSeasonRequest, RiskSettingsRequest
from app.db.models import (
    MarketCache,
    Monitor,
    OrderAuditLog,
    ScheduledWakeup,
    SurvivalJournal,
    VirtualPosition,
    utcnow,
)
from app.prompts.builder import build_hygienic_context
from app.scheduler.engine import build_season_hud, evaluate_zero_token_monitors
from app.strategy import (
    append_price_history,
    liquidity_warning,
    normalize_strategy,
    recommended_position_czk,
    sharp_move_pct,
    strategy_attribution,
    strategy_prompt_cs,
    trailing_stop_update,
    volatility_pct,
)


def test_strategy_normalize_variants():
    assert normalize_strategy("dip_buy") == "dip_buy"
    assert normalize_strategy("průrazy") == "breakout"
    assert normalize_strategy("momentum") == "breakout"
    assert normalize_strategy("nonsense") == "balanced"
    assert normalize_strategy(None) == "balanced"
    assert "kupovat poklesy" in strategy_prompt_cs("dip_buy")
    assert "průrazy" in strategy_prompt_cs("breakout")


def test_sharp_move_variants():
    now = utcnow()
    hist = [[(now - timedelta(minutes=16)).isoformat(), "100"],
            [(now - timedelta(minutes=5)).isoformat(), "99"]]
    assert sharp_move_pct(hist, Decimal("97"), now) == Decimal("-3.00")
    assert sharp_move_pct(hist, Decimal("103"), now) == Decimal("3.00")
    # No baseline at/before the window -> silent, no invented move.
    assert sharp_move_pct(hist[1:], Decimal("97"), now) is None
    assert sharp_move_pct([], Decimal("97"), now) is None
    assert sharp_move_pct([["bad", "x"]], Decimal("97"), now) is None
    # Baseline too old (>2x window) is stale.
    old = [[(now - timedelta(minutes=40)).isoformat(), "100"]]
    assert sharp_move_pct(old, Decimal("97"), now) is None


def test_append_price_history_prunes_and_caps():
    now = utcnow()
    hist = append_price_history(
        [[(now - timedelta(hours=2)).isoformat(), "1"]], Decimal("2"), now)
    assert len(hist) == 1 and hist[0][1] == "2"


def test_trailing_stop_variants():
    kw = dict(entry_price=Decimal("100"), trailing_pct=Decimal("5"),
              activation_pct=Decimal("3"))
    # Not activated yet (+2 %).
    assert trailing_stop_update(highest_price=Decimal("102"),
                                current_price=Decimal("102"),
                                current_stop=Decimal("95"), **kw) is None
    # Activated: 110 high -> trailing 104.50, profit lock +5 % = 105 (patch 9).
    assert trailing_stop_update(highest_price=Decimal("110"),
                                current_price=Decimal("108"),
                                current_stop=Decimal("95"), **kw) == Decimal("105.000000")
    # Never moves down.
    assert trailing_stop_update(highest_price=Decimal("110"),
                                current_price=Decimal("108"),
                                current_stop=Decimal("106"), **kw) is None
    # No existing stop still ratchets.
    assert trailing_stop_update(highest_price=Decimal("110"),
                                current_price=Decimal("109"),
                                current_stop=None, **kw) == Decimal("105.000000")


def test_recommendations_are_soft():
    assert volatility_pct(Decimal("200"), Decimal("4")) == Decimal("2.00")
    calm = recommended_position_czk(equity_czk=Decimal("1000"),
                                    max_position_pct=Decimal("50"),
                                    vol_pct=Decimal("1"))
    wild = recommended_position_czk(equity_czk=Decimal("1000"),
                                    max_position_pct=Decimal("50"),
                                    vol_pct=Decimal("8"))
    assert calm == Decimal("500") and wild == Decimal("125")  # floor 25 %
    assert liquidity_warning(Decimal("1000"), Decimal("1000000")) is not None
    assert liquidity_warning(Decimal("100"), Decimal("10000")) is not None
    assert liquidity_warning(None, None) is None  # unknown != illiquid
    assert liquidity_warning(Decimal("900000"), Decimal("1000000")) is None


def test_strategy_attribution_aggregation():
    entries = [
        {"hud_snapshot": {"strategy": "dip_buy", "return_pct": "5.0"}},
        {"hud_snapshot": {"strategy": "dip_buy", "return_pct": "-2.0"}},
        {"hud_snapshot": {"strategy": "breakout", "return_pct": "3.5"}},
        {"hud_snapshot": {"strategy": "breakout"}},  # no return -> skipped
    ]
    out = {r["strategy"]: r for r in strategy_attribution(entries)}
    assert out["dip_buy"]["trades"] == 2
    assert out["dip_buy"]["wins"] == 1 and out["dip_buy"]["losses"] == 1
    assert out["dip_buy"]["realized_return_pct_sum"] == "3.00"
    assert out["breakout"]["trades"] == 1


def test_request_models_strategy_fields():
    assert CreateSeasonRequest(name="A B", strategy="dip_buy").strategy == "dip_buy"
    with pytest.raises(Exception):
        CreateSeasonRequest(name="A B", strategy="leveraged")
    req = RiskSettingsRequest(scanner_enabled=False, trailing_pct=Decimal("4"))
    assert req.scanner_enabled is False
    with pytest.raises(Exception):
        RiskSettingsRequest()
    assert CloneAgentRequest(strategy="breakout").strategy == "breakout"


@pytest.mark.asyncio
async def test_scanner_wakes_agent_with_focus_and_cooldown(db_session, seeded_season):
    user, season = seeded_season
    season.strategy = "dip_buy"
    season.scanner_threshold_pct = Decimal("2.0")
    now = utcnow()
    mc = (await db_session.execute(
        select(MarketCache).where(MarketCache.yf_ticker == "AAPL"))).scalar_one()
    mc.price = Decimal("194")
    mc.price_history_json = [[(now - timedelta(minutes=16)).isoformat(), "200"]]
    await db_session.commit()

    events = await evaluate_zero_token_monitors(db_session)
    assert any(e["event"] == "scanner_wakeup" for e in events)
    wakeups = (await db_session.execute(
        select(ScheduledWakeup).where(ScheduledWakeup.season_id == season.id)
    )).scalars().all()
    assert len(wakeups) == 1
    assert "AAPL" in wakeups[0].focus and "skener" in wakeups[0].focus
    # Cooldown: second tick does not wake again.
    events2 = await evaluate_zero_token_monitors(db_session)
    assert not any(e["event"] == "scanner_wakeup" for e in events2)


@pytest.mark.asyncio
async def test_scanner_disabled_and_below_threshold(db_session, seeded_season):
    user, season = seeded_season
    now = utcnow()
    mc = (await db_session.execute(
        select(MarketCache).where(MarketCache.yf_ticker == "AAPL"))).scalar_one()
    mc.price = Decimal("199")  # -0.5 % only
    mc.price_history_json = [[(now - timedelta(minutes=16)).isoformat(), "200"]]
    await db_session.commit()
    events = await evaluate_zero_token_monitors(db_session)
    assert not any(e["event"] == "scanner_wakeup" for e in events)

    season.scanner_enabled = False
    mc.price = Decimal("190")
    await db_session.commit()
    events = await evaluate_zero_token_monitors(db_session)
    assert not any(e["event"] == "scanner_wakeup" for e in events)


@pytest.mark.asyncio
async def test_trailing_raises_stop_and_monitor_never_down(db_session, seeded_season):
    user, season = seeded_season
    now = utcnow()
    pos = VirtualPosition(
        season_id=season.id, t212_ticker="AAPL_US_EQ", yf_ticker="AAPL",
        quantity=Decimal("1"), avg_entry_price=Decimal("180"), currency="USD",
        stop_loss=Decimal("170"), strategy="breakout",
        highest_price=Decimal("200"),
    )
    db_session.add(pos)
    db_session.add(Monitor(
        user_id=user.id, season_id=season.id, t212_ticker="AAPL_US_EQ",
        yf_ticker="AAPL", condition="auto_sl", threshold=Decimal("170"),
        expires_at=now + timedelta(days=30), is_active=True,
    ))
    mc = (await db_session.execute(
        select(MarketCache).where(MarketCache.yf_ticker == "AAPL"))).scalar_one()
    mc.price = Decimal("198")  # high 200, trailing 5 % -> 190
    await db_session.commit()

    events = await evaluate_zero_token_monitors(db_session)
    assert any(e["event"] == "trailing_stop_raised" for e in events)
    await db_session.refresh(pos)
    assert pos.stop_loss == Decimal("190.000000")
    mon = (await db_session.execute(select(Monitor))).scalar_one()
    assert mon.threshold == Decimal("190.000000")
    audit = (await db_session.execute(
        select(OrderAuditLog).where(OrderAuditLog.action == "TRAILING_SL")
    )).scalars().all()
    assert len(audit) == 1
    # Price falls: stop stays (never down).
    mc.price = Decimal("192")
    await db_session.commit()
    await evaluate_zero_token_monitors(db_session)
    await db_session.refresh(pos)
    assert pos.stop_loss == Decimal("190.000000")


@pytest.mark.asyncio
async def test_hud_strategy_and_attribution(db_session, seeded_season):
    user, season = seeded_season
    season.strategy = "breakout"
    db_session.add(SurvivalJournal(
        season_id=season.id, entry_type="post_mortem", summary="x",
        hud_snapshot={"strategy": "breakout", "return_pct": "4.0"},
    ))
    await db_session.commit()
    hud = await build_season_hud(db_session, season)
    assert hud["strategy"] == "breakout"
    assert hud["scanner_enabled"] is True
    assert hud["strategy_attribution"][0]["wins"] == 1


@pytest.mark.asyncio
async def test_prompt_carries_strategy_and_recommendation_note(db_session, seeded_season):
    user, season = seeded_season
    season.strategy = "dip_buy"
    hud = await build_season_hud(db_session, season)
    ctx = await build_hygienic_context(db_session, season, hud, [], {})
    assert "kupovat poklesy" in ctx
    assert "doporučení, ne pravidla" in ctx
