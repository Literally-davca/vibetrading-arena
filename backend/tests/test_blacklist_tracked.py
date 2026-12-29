"""Patch 3: tracked tickers + per-arena blacklist instead of whitelist."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db.models import (
    BlacklistInstrument,
    MarketCache,
    Monitor,
    T212InstrumentCache,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.llm_router.router import AgentDecisionSchema, validate_grounding
from app.market_data.worker import collect_active_global_tickers
from app.mcp_server.server import McpToolCallRequest, _call_mcp_tool
from app.t212_guard.guard import T212Guard
from app.ticker_policy import add_blacklist_entry, add_tracked_ticker, normalize_ticker


def _decision(**over):
    base = {
        "action": "BUY",
        "t212_ticker": "AAPL_US_EQ",
        "yf_ticker": "AAPL",
        "amount_czk": 200,
        "entry_price": 200.0,
        "stop_loss": 190.0,
        "confidence": 0.8,
        "bull_case": ["x"],
        "bear_case": ["y"],
    }
    base.update(over)
    return json.dumps(base)


SNAP = {"AAPL": {"yf_ticker": "AAPL", "t212_ticker": "AAPL_US_EQ", "price": "200.00"}}


# --- decision parser shapes -------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        (["NVDA"], [{"ticker": "NVDA", "reason": ""}]),
        ("nvda", [{"ticker": "nvda", "reason": ""}]),
        ({"ticker": "msft", "reason": "cloud"}, [{"ticker": "msft", "reason": "cloud"}]),
        ([{"symbol": "VWCE.DE", "why": "ETF"}], [{"ticker": "VWCE.DE", "reason": "ETF"}]),
        ([{"t212_ticker": "SAPd_EQ", "note": "EU"}], [{"ticker": "SAPd_EQ", "reason": "EU"}]),
        (["VWCEd_EQ"], [{"ticker": "VWCEd_EQ", "reason": ""}]),
        ([{"ticker": " SXR8d_EQ ", "reason": "EU ETF"}], [{"ticker": "SXR8d_EQ", "reason": "EU ETF"}]),
        ([{"yf_ticker": "AZNl_EQ", "duvod": "UK"}], [{"ticker": "AZNl_EQ", "reason": "UK"}]),
        (None, []),
        ([None, "", {"reason": "no ticker"}], []),
    ],
)
def test_ticker_proposal_shapes(raw, expected):
    dec = AgentDecisionSchema.model_validate(
        {"action": "HOLD", "tickers_to_track": raw, "blacklist_to_add": raw}
    )
    assert dec.tickers_to_track == expected
    assert dec.blacklist_to_add == expected


def test_normalize_ticker_shapes():
    assert normalize_ticker(" nvda ") == "NVDA"
    assert normalize_ticker("VWCE.DE") == "VWCE.DE"
    assert normalize_ticker("BRK-B") == "BRK-B"
    assert normalize_ticker("two words") == ""
    assert normalize_ticker("") == ""
    assert normalize_ticker(None) == ""
    assert normalize_ticker("NVDA;DROP") == ""


# --- grounding gate ----------------------------------------------------------

def test_grounding_buy_blacklisted_rejected():
    ok, _, notes = validate_grounding(
        _decision(), SNAP,
        whitelist_by_yf={"AAPL": "AAPL_US_EQ"},
        blacklist_t212={"AAPL_US_EQ"}, blacklist_yf={"AAPL"},
    )
    assert not ok and "blacklist" in notes


def test_grounding_buy_untracked_rejected_with_track_hint():
    ok, _, notes = validate_grounding(
        _decision(), SNAP, whitelist_by_yf={},
    )
    assert not ok and "tickers_to_track" in notes


def test_grounding_sell_held_blacklisted_allowed():
    ok, dec, _ = validate_grounding(
        _decision(action="SELL", sell_quantity=1, amount_czk=None), SNAP,
        whitelist_by_yf={},
        blacklist_t212={"AAPL_US_EQ"}, blacklist_yf={"AAPL"},
        held_t212={"AAPL_US_EQ"},
    )
    assert ok and dec is not None and dec.action == "SELL"


def test_grounding_sell_not_held_untracked_rejected():
    ok, _, notes = validate_grounding(
        _decision(action="SELL", sell_quantity=1, amount_czk=None), SNAP,
        whitelist_by_yf={}, held_t212=set(),
    )
    assert not ok


# --- add_tracked_ticker ------------------------------------------------------

@pytest.mark.asyncio
async def test_add_tracked_resolves_catalog_and_price(db_session, seeded_season):
    _user, season = seeded_season
    db_session.add(MarketCache(yf_ticker="NVDA", price=Decimal("150"), currency="USD",
                               fetched_at=utcnow()))
    await db_session.commit()
    res = await add_tracked_ticker(db_session, season, "nvda", added_by="agent",
                                   reason="AI čipy")
    assert res.ok and res.t212_ticker == "NVDA_US_EQ" and res.yf_ticker == "NVDA"
    row = (await db_session.execute(
        select(WhitelistInstrument).where(WhitelistInstrument.t212_ticker == "NVDA_US_EQ")
    )).scalar_one()
    assert row.added_by == "agent" and row.add_reason == "AI čipy"


@pytest.mark.asyncio
async def test_add_tracked_unknown_ticker_rejected(db_session, seeded_season):
    _user, season = seeded_season
    res = await add_tracked_ticker(db_session, season, "ZZZZQQ", added_by="agent")
    assert not res.ok and "katalogu Trading 212" in res.detail


@pytest.mark.asyncio
async def test_add_tracked_missing_price_rejected(db_session, seeded_season, monkeypatch):
    _user, season = seeded_season

    async def no_price(db, tickers, refresh_daily=False, probe=False):
        return {}

    monkeypatch.setattr("app.market_data.worker.fetch_and_cache_batch", no_price)
    res = await add_tracked_ticker(db_session, season, "MSFT", added_by="agent")
    assert not res.ok and "Chybí cenová data" in res.detail


@pytest.mark.asyncio
async def test_add_tracked_blacklisted_rejected(db_session, seeded_season):
    _user, season = seeded_season
    bl = await add_blacklist_entry(db_session, season, "NVDA", reason="pochybné",
                                   added_by="user")
    assert bl.ok
    res = await add_tracked_ticker(db_session, season, "NVDA", added_by="agent")
    assert not res.ok and "blacklistu" in res.detail


@pytest.mark.asyncio
async def test_add_tracked_ambiguous_rejected_with_candidates(db_session, seeded_season):
    _user, season = seeded_season
    # Same short name on two exchanges in the real catalog.
    db_session.add(T212InstrumentCache(
        t212_ticker="SHEL_US_EQ", short_name="SHEL", name="Shell US",
        currency="USD", instrument_type="STOCK", suggested_yf_ticker="SHEL",
        source="t212",
    ))
    await db_session.commit()
    res = await add_tracked_ticker(db_session, season, "SHEL", added_by="agent")
    assert not res.ok and "nejednoznačný" in res.detail
    assert set(res.candidates) >= {"SHEL_US_EQ", "SHELl_EQ"}


@pytest.mark.asyncio
async def test_add_tracked_rate_limit_named(db_session, seeded_season, monkeypatch):
    _user, season = seeded_season
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "per_user_max_tickers", 1)
    res = await add_tracked_ticker(db_session, season, "NVDA", added_by="agent")
    assert not res.ok and "Rate limit" in res.detail


# --- blacklist ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_blacklist_requires_reason(db_session, seeded_season):
    _user, season = seeded_season
    res = await add_blacklist_entry(db_session, season, "NVDA", reason="  ",
                                    added_by="agent")
    assert not res.ok and "důvod" in res.detail


@pytest.mark.asyncio
async def test_blacklist_removes_tracked_and_price_monitors(db_session, seeded_season):
    _user, season = seeded_season
    from datetime import timedelta

    db_session.add(Monitor(
        user_id=season.user_id, season_id=season.id, t212_ticker="AAPL_US_EQ",
        yf_ticker="AAPL", condition="price_below", threshold=Decimal("180"),
        expires_at=utcnow() + timedelta(days=2), reason="dip",
    ))
    db_session.add(Monitor(
        user_id=season.user_id, season_id=season.id, t212_ticker="AAPL_US_EQ",
        yf_ticker="AAPL", condition="auto_sl", threshold=Decimal("190"),
        expires_at=utcnow() + timedelta(days=2), reason="guard",
    ))
    await db_session.commit()
    res = await add_blacklist_entry(db_session, season, "AAPL", reason="neověřené",
                                    added_by="agent")
    assert res.ok
    tracked = (await db_session.execute(select(WhitelistInstrument))).scalars().all()
    assert tracked == []
    monitors = (await db_session.execute(select(Monitor))).scalars().all()
    by_cond = {m.condition: m.is_active for m in monitors}
    assert by_cond["price_below"] is False
    assert by_cond["auto_sl"] is True  # protection stays


@pytest.mark.asyncio
async def test_blacklist_held_position_keeps_metadata_and_sellable(db_session, seeded_season):
    _user, season = seeded_season
    db_session.add(VirtualPosition(
        season_id=season.id, t212_ticker="AAPL_US_EQ", yf_ticker="AAPL",
        quantity=Decimal("1"), avg_entry_price=Decimal("190"), currency="USD",
        stop_loss=Decimal("180"), take_profit=Decimal("220"),
    ))
    await db_session.commit()
    res = await add_blacklist_entry(db_session, season, "AAPL", reason="pochybné",
                                    added_by="agent")
    assert res.ok and "SL/TP" in res.detail
    tracked = (await db_session.execute(select(WhitelistInstrument))).scalars().all()
    assert len(tracked) == 1  # metadata kept for the held position
    guard = T212Guard()
    buy = await guard.buy_czk(
        db=db_session, season_id=season.id, t212_ticker="AAPL_US_EQ",
        amount_czk=Decimal("200"), client_cycle_id="bl-buy-1",
    )
    assert not buy.ok and "blacklistu" in buy.detail
    sell = await guard.sell_shares(
        db=db_session, season_id=season.id, t212_ticker="AAPL_US_EQ",
        quantity=Decimal("0.5"), client_cycle_id="bl-sell-1", reason="exit",
    )
    assert sell.ok, sell.detail


@pytest.mark.asyncio
async def test_blacklist_unknown_symbol_still_recorded(db_session, seeded_season):
    _user, season = seeded_season
    res = await add_blacklist_entry(db_session, season, "ZZZZQQ", reason="halucinace",
                                    added_by="agent")
    assert res.ok
    entries = (await db_session.execute(select(BlacklistInstrument))).scalars().all()
    assert entries[0].t212_ticker == "ZZZZQQ" and entries[0].added_by == "agent"


# --- market data collection priority ----------------------------------------

@pytest.mark.asyncio
async def test_collect_prioritizes_positions_and_skips_blacklist(db_session, seeded_season):
    _user, season = seeded_season
    db_session.add(VirtualPosition(
        season_id=season.id, t212_ticker="ZZZ_US_EQ", yf_ticker="ZZZ",
        quantity=Decimal("1"), avg_entry_price=Decimal("10"), currency="USD",
    ))
    await db_session.commit()
    await add_blacklist_entry(db_session, season, "AAPL", reason="ne", added_by="user")
    tickers = await collect_active_global_tickers(db_session)
    assert tickers[0] == "ZZZ"  # position first
    assert "AAPL" not in tickers  # blacklisted, not held


# --- MCP tools ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_mcp_track_and_blacklist_tools(db_session, seeded_season):
    user, season = seeded_season
    db_session.add(MarketCache(yf_ticker="NVDA", price=Decimal("150"), currency="USD",
                               fetched_at=utcnow()))
    await db_session.commit()
    scope = {"user_id": user.id, "season_id": season.id, "run_id": "r1", "dry_run": False}
    out = await _call_mcp_tool(
        McpToolCallRequest(tool="track_ticker",
                           arguments={"ticker": "NVDA", "reason": "AI"}),
        scope, db_session,
    )
    assert out["ok"] and out["t212_ticker"] == "NVDA_US_EQ"
    out = await _call_mcp_tool(
        McpToolCallRequest(tool="add_blacklist",
                           arguments={"ticker": "MSFT", "reason": ""}),
        scope, db_session,
    )
    assert not out["ok"]  # reason mandatory
    out = await _call_mcp_tool(
        McpToolCallRequest(tool="add_blacklist",
                           arguments={"ticker": "MSFT", "reason": "pochybné"}),
        scope, db_session,
    )
    assert out["ok"]
    out = await _call_mcp_tool(
        McpToolCallRequest(tool="list_tracked_and_blacklist", arguments={}),
        scope, db_session,
    )
    assert out["ok"]
    assert any(t["t212_ticker"] == "NVDA_US_EQ" for t in out["data"]["tracked"])
    assert any(b["t212_ticker"] == "MSFT_US_EQ" for b in out["data"]["blacklist"])
    # No agent removal path exists.
    with pytest.raises(Exception):
        await _call_mcp_tool(
            McpToolCallRequest(tool="remove_blacklist",
                               arguments={"ticker": "MSFT"}),
            scope, db_session,
        )
