from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from sqlalchemy import delete

from app.db.models import AgentRun, MarketCache, QuotaUsageLog, WhitelistInstrument
from app.llm_router.router import LLMRouter, validate_grounding
from app.scheduler import engine as scheduler_engine
from app.scheduler.engine import run_agent_cycle

# Exact shape from David's 2026-12-23 log (attempt 2): nested decision,
# bull/bear as plain strings, extra echo keys.
LOG_ATTEMPT_2 = json.dumps({
    "analysis_timestamp_utc": "2025-01-01T00:00:00Z",
    "season_context": {"day_current": 1, "equity_czk": "1000.00"},
    "bull_case": "Kapitál 1000 CZK je plně v hotovosti.",
    "bear_case": "Bez dat nelze rozlišit příležitost od pasti.",
    "decision": {
        "action": "HOLD",
        "rationale": "Žádná tržní data k dispozici.",
        "confidence": 0.95,
        "trades": [],
    },
    "next_steps": ["Počkat na snapshoty."],
})


def test_validate_grounding_accepts_nested_decision_and_string_cases():
    ok, decision, notes = validate_grounding(LOG_ATTEMPT_2, {})
    assert ok, notes
    assert decision is not None
    assert decision.action == "HOLD"
    assert decision.bull_case == ["Kapitál 1000 CZK je plně v hotovosti."]
    assert decision.bear_case == ["Bez dat nelze rozlišit příležitost od pasti."]
    assert "Žádná tržní data" in decision.journal_summary


def test_validate_grounding_truncated_json_reports_hint():
    truncated = '{"action": "HOLD", "journal_summary": "useknutý text bez konce'
    ok, decision, notes = validate_grounding(truncated, {})
    assert not ok and decision is None
    assert "useknutý" in notes


def test_validate_grounding_extracts_json_from_prose():
    ok, decision, notes = validate_grounding(
        'Tady je rozhodnutí:\n{"action": "hold", "bull_case": "x", "bear_case": []}\nHotovo.',
        {},
    )
    assert ok, notes
    assert decision is not None and decision.action == "HOLD"


@pytest.mark.asyncio
async def test_empty_snapshots_hold_without_calling_provider(db_session, seeded_season):
    _user, season = seeded_season
    calls = 0

    async def mock_openrouter(_key, _sys, _usr):
        nonlocal calls
        calls += 1
        return True, "{}", "model-x"

    res = await LLMRouter().execute_agent_decision(
        db=db_session,
        season=season,
        system_prompt="SYS",
        context_prompt="CTX",
        snapshots_by_yf={},
        mcp_token="tok",
        dry_run=True,
        openrouter_fn=mock_openrouter,
    )
    assert res.ok is True
    assert res.decision is not None and res.decision.action == "HOLD"
    assert res.grounding_status == "passed"
    assert calls == 0  # no quota burned on empty data
    logs = list((await db_session.execute(select(QuotaUsageLog))).scalars().all())
    assert logs == []


@pytest.mark.asyncio
async def test_agent_run_trace_persisted_for_dry_run(db_session, seeded_season, monkeypatch):
    _user, season = seeded_season
    # No tracked/cache rows -> MARKET SNAPSHOTS was []; patch 3 lets the
    # model run anyway so it can propose tickers_to_track.
    await db_session.execute(delete(WhitelistInstrument))
    await db_session.execute(delete(MarketCache))
    await db_session.commit()

    class FakeRouter:
        async def execute_agent_decision(self, **kwargs):
            from app.llm_router.router import AgentDecisionSchema, RouterRunResult

            return RouterRunResult(
                ok=True, provider="fake", model_used="fake",
                decision=AgentDecisionSchema(action="HOLD", journal_summary="hold"),
                grounding_status="passed", grounding_notes="", raw_outputs=[],
                events=kwargs.get("event_sink") or [],
            )

    monkeypatch.setattr(scheduler_engine, "LLMRouter", FakeRouter)
    out = await run_agent_cycle(db_session, season, dry_run=True, trigger_reason="dry_run")
    assert out["ok"] is True
    runs = list((await db_session.execute(select(AgentRun))).scalars().all())
    assert len(runs) == 1
    run = runs[0]
    assert run.dry_run is True
    assert run.decision["action"] == "HOLD"
    assert "hud" in run.input_snapshot
    assert "market_snapshots" in run.input_snapshot
    assert run.prompt_preview  # context the agent would reason over
    assert out["agent_run_id"] == run.id
