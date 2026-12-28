from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from app.db.models import AgentRun, MarketCache, WhitelistInstrument
from app.market_data import worker
from app.scheduler import engine as scheduler_engine
from app.scheduler.engine import run_agent_cycle
from app.t212_guard.catalog import starter_whitelist_entries


def test_starter_whitelist_entries_map_to_yfinance():
    entries = starter_whitelist_entries()
    by_t212 = {e["t212_ticker"]: e for e in entries}
    assert by_t212["AAPL_US_EQ"]["yf_ticker"] == "AAPL"
    assert by_t212["VWCEd_EQ"]["yf_ticker"] == "VWCE.DE"
    assert by_t212["AZNl_EQ"]["yf_ticker"] == "AZN.L"
    assert len(entries) == 9


def test_fetch_batch_survives_info_failure(monkeypatch):
    """Yahoo's info endpoint 401s from server IPs; fast_info must still price."""

    class FakeTicker:
        @property
        def info(self):
            raise RuntimeError("401 Unauthorized: crumb")

        fast_info = SimpleNamespace(last_price=123.45, previous_close=120.0, currency="USD")
        news = []

    monkeypatch.setattr(
        worker.yf, "Tickers", lambda _symbols: SimpleNamespace(tickers={"AAPL": FakeTicker()})
    )
    out = worker._fetch_batch_sync(["AAPL"])
    assert out["AAPL"]["price"] == Decimal("123.45")
    assert out["AAPL"]["prev_close"] == Decimal("120.0")


@pytest.mark.asyncio
async def test_empty_tracked_lets_agent_propose_tickers(db_session, seeded_season, monkeypatch):
    """Patch 3: with no tracked tickers the model still runs (HOLD + it may
    add tickers via tickers_to_track); the cause is named empty_tracked."""
    _user, season = seeded_season
    await db_session.execute(delete(WhitelistInstrument))
    await db_session.execute(delete(MarketCache))
    await db_session.commit()
    captured: dict = {}

    class FakeRouter:
        async def execute_agent_decision(self, **kwargs):
            captured.update(kwargs)
            from app.llm_router.router import AgentDecisionSchema, RouterRunResult

            return RouterRunResult(
                ok=True, provider="fake", model_used="fake",
                decision=AgentDecisionSchema(
                    action="HOLD", journal_summary="přidám tickery",
                    tickers_to_track=[{"ticker": "NVDA", "reason": "AI"}],
                ),
                grounding_status="passed", grounding_notes="", raw_outputs=[],
                events=kwargs.get("event_sink") or [],
            )

    monkeypatch.setattr(scheduler_engine, "LLMRouter", FakeRouter)
    out = await run_agent_cycle(db_session, season, dry_run=True, trigger_reason="dry_run")
    assert out["ok"] is True
    assert captured["market_data_issue"]["reason"] == "empty_tracked"
    assert captured["snapshots_by_yf"] == {}


@pytest.mark.asyncio
async def test_cache_miss_fetches_on_demand(db_session, seeded_season, monkeypatch):
    _user, season = seeded_season
    await db_session.execute(delete(MarketCache).where(MarketCache.yf_ticker == "AAPL"))
    await db_session.commit()

    fetched: list[list[str]] = []

    async def fake_fetch(db, tickers, refresh_daily=False, probe=False):
        fetched.append(list(tickers))
        row = MarketCache(yf_ticker="AAPL", price=Decimal("210.00"), currency="USD")
        db.add(row)
        await db.commit()
        return {"AAPL": row}

    captured: dict = {}

    class FakeRouter:
        async def execute_agent_decision(self, **kwargs):
            captured.update(kwargs)
            from app.llm_router.router import AgentDecisionSchema, RouterRunResult

            return RouterRunResult(
                ok=True,
                provider="fake",
                model_used="fake",
                decision=AgentDecisionSchema(action="HOLD", journal_summary="ok"),
                grounding_status="passed",
                grounding_notes="",
                raw_outputs=[],
                events=kwargs.get("event_sink") or [],
            )

    monkeypatch.setattr(scheduler_engine, "fetch_and_cache_batch", fake_fetch)
    monkeypatch.setattr(scheduler_engine, "LLMRouter", FakeRouter)
    out = await run_agent_cycle(db_session, season, dry_run=True, trigger_reason="dry_run")
    assert fetched == [["AAPL"]]
    assert Decimal(captured["snapshots_by_yf"]["AAPL"]["price"]) == Decimal("210.00")
    assert captured["market_data_issue"] is None
    assert out["ok"] is True
