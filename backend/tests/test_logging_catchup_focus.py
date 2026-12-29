from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.agy_bridge.bridge import AgyUsageSnapshot
from app.db.crypto import encrypt_secret_dict
from app.db.models import (
    AgentRun,
    EncryptedCredential,
    QuotaUsageLog,
    ScheduledWakeup,
    utcnow,
)
from app.llm_router.router import AgentDecisionSchema, LLMRouter, RouterRunResult
from app.mcp_server.server import McpToolCallRequest, call_mcp_tool
from app.observability import format_event, log_event, make_event
from app.prompts.builder import build_hygienic_context
from app.scheduler import engine as scheduler_engine
from app.scheduler.engine import (
    ArenaScheduler,
    merge_wakeup_focus,
    recover_stale_running_wakeups,
    run_agent_cycle,
    wakeup_scheduling_metadata,
)


def test_observability_redacts_secrets_and_formats_one_line(caplog):
    event = make_event(
        "MODEL_CALL_FINISHED",
        "error",
        api_key="should-not-appear",
        detail="Bearer abc.def.ghi failed",
        nested={"authorization": "secret"},
    )
    rendered = format_event(event)
    assert "should-not-appear" not in rendered
    assert "abc.def.ghi" not in rendered
    assert "<redacted>" in rendered

    with caplog.at_level(logging.INFO, logger="app.test"):
        log_event(logging.getLogger("app.test"), "MODEL_CALL_STARTED", provider="openrouter")
    assert 'event="MODEL_CALL_STARTED"' in caplog.text
    assert 'provider="openrouter"' in caplog.text


def test_decision_wakeup_focus_and_aliases_are_typed():
    decision = AgentDecisionSchema.model_validate(
        {
            "action": "HOLD",
            "wakeups_to_schedule": [
                {
                    "run_at_utc": "2026-12-23T15:30:00Z",
                    "focus": "Zkontrolovat AAPL po otevření trhu",
                    "context_note": "US open",
                    "priority": "critical",
                },
                {
                    "scheduled_for": "2026-12-23T16:30:00Z",
                    "purpose": "Ověřit SL/TP",
                },
            ],
        }
    )
    assert decision.wakeups_to_schedule[0].focus.startswith("Zkontrolovat AAPL")
    assert decision.wakeups_to_schedule[0].priority == "critical"
    assert decision.wakeups_to_schedule[1].run_at_utc.endswith("16:30:00Z")
    assert decision.wakeups_to_schedule[1].focus == "Ověřit SL/TP"


@pytest.mark.asyncio
async def test_focus_and_catch_up_are_put_in_model_context(db_session, seeded_season):
    _user, season = seeded_season
    context = await build_hygienic_context(
        db_session,
        season,
        {"season_id": season.id, "positions": []},
        [],
        {},
        focus="Primárně zkontrolovat AAPL a SL",
        scheduling={
            "catch_up": True,
            "scheduled_for_utc": "2026-12-23T10:00:00+00:00",
            "overdue_seconds": 7200,
        },
    )
    assert "ZAMĚŘENÍ TÉTO KONTROLY" in context
    assert "Primárně zkontrolovat AAPL" in context
    assert "Není to však celý popis práce" in context
    assert "server byl v původním čase nedostupný" in context


@pytest.mark.asyncio
async def test_model_call_events_and_logs_cover_attempt_grounding_and_finish(
    db_session, seeded_season, caplog
):
    user, season = seeded_season
    db_session.add(
        EncryptedCredential(
            user_id=user.id,
            provider="openrouter",
            encrypted_payload=encrypt_secret_dict({"api_key": "test-key"}),
        )
    )
    await db_session.commit()

    async def agy_usage(_uid):
        return AgyUsageSnapshot(
            available=False,
            reason="not connected",
            remaining_5h_pct=Decimal("0"),
            remaining_weekly_pct=Decimal("0"),
        )

    async def openrouter(_key, _sys, _usr):
        return True, json.dumps({"action": "HOLD", "journal_summary": "wait"}), "model-x"

    events = []
    with caplog.at_level(logging.INFO, logger="app.llm_router.router"):
        result = await LLMRouter().execute_agent_decision(
            db=db_session,
            season=season,
            system_prompt="SYS",
            context_prompt="CTX",
            snapshots_by_yf={"AAPL": {"yf_ticker": "AAPL", "price": "200"}},
            mcp_token="token",
            agy_usage_fn=agy_usage,
            openrouter_fn=openrouter,
            event_sink=events,
            run_id="run-test",
            focus="AAPL focus",
            trigger_reason="catch_up_wakeup",
        )
    assert result.ok is True
    names = [event["event"] for event in events]
    assert names == [
        "MODEL_PIPELINE_STARTED",
        "PROVIDER_CHECK",  # agy
        "PROVIDER_CHECK",  # anthropic
        "PROVIDER_CHECK",  # openrouter
        "PROVIDER_SELECTED",
        "MODEL_CALL_STARTED",
        "MODEL_CALL_FINISHED",
        "MODEL_QUOTA_LOGGED",
        "GROUNDING_VALIDATED",
        "MODEL_DECISION",
        "MODEL_PIPELINE_FINISHED",
    ]
    assert all(event.get("focus") == "AAPL focus" for event in events)
    assert "MODEL_CALL_STARTED" in caplog.text
    assert "MODEL_CALL_FINISHED" in caplog.text
    assert "test-key" not in caplog.text


@pytest.mark.asyncio
async def test_provider_exception_is_logged_counted_and_returned(db_session, seeded_season):
    user, season = seeded_season
    db_session.add(
        EncryptedCredential(
            user_id=user.id,
            provider="openrouter",
            encrypted_payload=encrypt_secret_dict({"api_key": "test-key"}),
        )
    )
    await db_session.commit()

    async def agy_usage(_uid):
        return AgyUsageSnapshot(available=False, reason="not connected")

    async def broken_openrouter(_key, _sys, _usr):
        raise TimeoutError("provider timed out")

    result = await LLMRouter().execute_agent_decision(
        db=db_session,
        season=season,
        system_prompt="SYS",
        context_prompt="CTX",
        snapshots_by_yf={"AAPL": {"yf_ticker": "AAPL", "price": "200"}},
        mcp_token="token",
        agy_usage_fn=agy_usage,
        openrouter_fn=broken_openrouter,
    )
    assert result.ok is False
    assert "TimeoutError" in result.error
    assert any(event["event"] == "MODEL_CALL_EXCEPTION" for event in result.events)
    logs = list((await db_session.execute(select(QuotaUsageLog))).scalars().all())
    assert len(logs) == 1


@pytest.mark.asyncio
async def test_agent_cycle_persists_focus_events_and_proposed_wakeup(
    db_session, seeded_season, monkeypatch
):
    _user, season = seeded_season
    captured = {}

    async def fake_execute(self, **kwargs):
        captured.update(kwargs)
        kwargs["event_sink"].append(
            {"at": utcnow().isoformat(), "event": "MODEL_CALL_FINISHED", "status": "ok"}
        )
        return RouterRunResult(
            ok=True,
            provider="openrouter",
            model_used="model-x",
            decision=AgentDecisionSchema(
                action="HOLD",
                journal_summary="Čekám na US open",
                wakeups_to_schedule=[
                    {
                        "run_at_utc": (utcnow() + timedelta(hours=2)).isoformat(),
                        "focus": "Po US open zkontrolovat AAPL momentum a riziko",
                        "context_note": "US open",
                    }
                ],
            ),
            events=kwargs["event_sink"],
        )

    monkeypatch.setattr(LLMRouter, "execute_agent_decision", fake_execute)
    out = await run_agent_cycle(
        db_session,
        season,
        trigger_reason="catch_up_wakeup",
        focus="Zkontrolovat AAPL",
        scheduling={"catch_up": True, "overdue_seconds": 3600},
        run_id="wakeup-test",
    )
    assert captured["focus"] == "Zkontrolovat AAPL"
    assert "ZAMĚŘENÍ TÉTO KONTROLY" in captured["context_prompt"]
    assert out["focus"] == "Zkontrolovat AAPL"
    assert out["events"][0]["event"] == "AGENT_CYCLE_STARTED"
    assert out["events"][-1]["event"] == "AGENT_CYCLE_FINISHED"

    run = (await db_session.execute(select(AgentRun))).scalar_one()
    assert run.focus == "Zkontrolovat AAPL"
    assert run.events
    assert run.duration_ms is not None
    wakeup = (await db_session.execute(select(ScheduledWakeup))).scalar_one()
    assert wakeup.focus == "Po US open zkontrolovat AAPL momentum a riziko"
    assert wakeup.status == "pending"


def test_wakeup_metadata_and_focus_merge():
    now = utcnow()
    wakeups = [
        ScheduledWakeup(
            user_id="u",
            season_id="s",
            run_at_utc=now - timedelta(hours=3),
            focus="AAPL",
            context_note="US open",
        ),
        ScheduledWakeup(
            user_id="u",
            season_id="s",
            run_at_utc=now - timedelta(hours=1),
            focus="SL/TP",
            context_note="US open",
        ),
    ]
    metadata = wakeup_scheduling_metadata(wakeups, now)
    assert metadata["catch_up"] is True
    assert metadata["overdue_seconds"] >= 3 * 3600 - 5
    assert metadata["coalesced_count"] == 1
    merged = merge_wakeup_focus(wakeups)
    assert "AAPL" in merged and "SL/TP" in merged
    assert merged.count("US open") == 1


@pytest.mark.asyncio
async def test_stale_running_wakeup_is_recovered_for_catch_up(db_session, seeded_season):
    user, season = seeded_season
    now = utcnow()
    wakeup = ScheduledWakeup(
        user_id=user.id,
        season_id=season.id,
        run_at_utc=now - timedelta(hours=2),
        focus="Recover me",
        status="running",
        last_attempt_at=now - timedelta(minutes=30),
    )
    db_session.add(wakeup)
    await db_session.commit()

    assert await recover_stale_running_wakeups(db_session, now) == 1
    await db_session.refresh(wakeup)
    assert wakeup.status == "deferred"
    assert wakeup.run_at_utc.replace(tzinfo=now.tzinfo) <= now
    assert "[attempt=1]" in wakeup.context_note


@pytest.mark.parametrize(
    "now,watchdog_arms",
    [
        # Wednesday: watchdog arms the next routine check after the catch-up.
        (datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc), True),
        # Saturday/Sunday: watchdog is weekday-only by design (see
        # test_watchdog_wakes_silent_season_on_weekday_only), so the tick
        # must not add a third row. Pinning the clock keeps this test
        # deterministic on any day CI runs — Checks #5 failed on a Sunday
        # because the test read the wall clock and expected the weekday row.
        (datetime(2026, 12, 26, 15, 0, tzinfo=timezone.utc), False),
        (datetime(2026, 12, 27, 15, 0, tzinfo=timezone.utc), False),
    ],
    ids=["weekday", "saturday", "sunday"],
)
@pytest.mark.asyncio
async def test_scheduler_coalesces_missed_wakeups_into_one_catch_up(
    db_session, seeded_season, monkeypatch, now, watchdog_arms
):
    user, season = seeded_season
    season.bootstrap_completed = True
    monkeypatch.setattr(scheduler_engine, "utcnow", lambda: now)
    wakeups = [
        ScheduledWakeup(
            user_id=user.id,
            season_id=season.id,
            run_at_utc=now - timedelta(hours=3),
            focus="Zkontrolovat AAPL",
            context_note="US open",
            status="pending",
        ),
        ScheduledWakeup(
            user_id=user.id,
            season_id=season.id,
            run_at_utc=now - timedelta(hours=1),
            focus="Ověřit SL/TP",
            context_note="Risk check",
            status="deferred",
        ),
    ]
    db_session.add_all(wakeups)
    await db_session.commit()

    calls = []

    async def fake_run_agent_cycle(db, season_arg, **kwargs):
        calls.append(kwargs)
        return {"ok": True, "deferred": False, "error": ""}

    @asynccontextmanager
    async def fake_factory():
        yield db_session

    monkeypatch.setattr(scheduler_engine, "run_agent_cycle", fake_run_agent_cycle)
    monkeypatch.setattr(scheduler_engine, "get_session_factory", lambda: fake_factory)

    await ArenaScheduler()._tick_wakeups_and_lifecycle()

    assert len(calls) == 1
    assert calls[0]["trigger_reason"] == "catch_up_wakeup"
    assert "Zkontrolovat AAPL" in calls[0]["focus"]
    assert "Ověřit SL/TP" in calls[0]["focus"]
    assert calls[0]["scheduling"]["catch_up"] is True
    assert calls[0]["scheduling"]["coalesced_count"] == 1
    rows = list(
        (
            await db_session.execute(
                select(ScheduledWakeup).order_by(ScheduledWakeup.run_at_utc)
            )
        )
        .scalars()
        .all()
    )
    assert [row.status for row in rows[:2]] == ["superseded", "executed"]
    if watchdog_arms:
        assert len(rows) == 3
        # Watchdog keeps the next routine check armed on a weekday.
        assert rows[2].status == "pending"
        assert "Watchdog" in rows[2].context_note
    else:
        assert len(rows) == 2  # weekend: watchdog stays silent


@pytest.mark.asyncio
async def test_mcp_schedule_wakeup_stores_focus(db_session, seeded_season):
    user, season = seeded_season
    result = await call_mcp_tool(
        McpToolCallRequest(
            tool="schedule_agent_wakeup",
            arguments={
                "run_at_utc": (utcnow() + timedelta(hours=1)).isoformat(),
                "focus": "Zkontrolovat earnings AAPL",
                "context_note": "Earnings",
            },
        ),
        scope={
            "user_id": user.id,
            "season_id": season.id,
            "run_id": "run-mcp",
            "dry_run": False,
        },
        db=db_session,
    )
    assert result["ok"] is True
    assert result["focus"] == "Zkontrolovat earnings AAPL"
    wakeup = (await db_session.execute(select(ScheduledWakeup))).scalar_one()
    assert wakeup.focus == "Zkontrolovat earnings AAPL"
