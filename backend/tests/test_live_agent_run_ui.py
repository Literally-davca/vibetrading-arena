"""Realtime Myšlení agenta: live run row, stale recovery, notifications.

David wants to watch a running check live. The AgentRun row must exist
with status="running" and a growing event timeline *during* the model
call, not only after the cycle finishes.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.routes import _agent_run_live_dict, get_live_agent_run, mark_notifications_read
from app.db.models import AgentRun, Notification, utcnow
from app.llm_router.router import AgentDecisionSchema, LLMRouter, RouterRunResult
from app.scheduler import engine as scheduler_engine
from app.scheduler.engine import recover_stale_running_agent_runs, run_agent_cycle


@pytest.mark.asyncio
async def test_live_run_row_visible_during_model_call(db_session, seeded_season, monkeypatch):
    _user, season = seeded_season
    seen: dict = {}

    async def fake_execute(self, **kwargs):
        # Simulate the model call taking time; the flusher (1 s) must have
        # persisted the running row + timeline by the time we look, from a
        # separate session like the polling UI does.
        kwargs["event_sink"].append(
            {"at": utcnow().isoformat(), "event": "MODEL_CALL_STARTED", "status": "ok",
             "provider": "agy", "model": "agy-default"}
        )
        await asyncio.sleep(1.6)
        factory = async_sessionmaker(
            bind=db_session.bind, class_=AsyncSession, expire_on_commit=False
        )
        async with factory() as side:
            rows = list((await side.execute(select(AgentRun))).scalars().all())
        seen["rows"] = [
            (r.status, [e["event"] for e in (r.events or [])], r.provider, r.model_used)
            for r in rows
        ]
        return RouterRunResult(
            ok=True,
            provider="agy",
            model_used="agy-default",
            decision=AgentDecisionSchema(action="HOLD", journal_summary="Držím hotovost."),
            grounding_status="passed",
        )

    monkeypatch.setattr(LLMRouter, "execute_agent_decision", fake_execute)
    out = await run_agent_cycle(
        db_session, season, dry_run=True, trigger_reason="manual_run_now", manual=True
    )
    assert out["ok"] is True
    # During the call: exactly one row, running, timeline incl. model call.
    assert len(seen["rows"]) == 1
    status, event_names, provider, model = seen["rows"][0]
    assert status == "running"
    assert "AGENT_CYCLE_STARTED" in event_names
    assert "AGENT_CONTEXT_BUILT" in event_names
    assert "MODEL_CALL_STARTED" in event_names
    assert provider == "agy" and model == "agy-default"
    # After: same single row, finished, no duplicate trace row.
    runs = list((await db_session.execute(select(AgentRun))).scalars().all())
    assert len(runs) == 1
    assert runs[0].id == out["agent_run_id"]
    assert runs[0].status == "ok"
    assert runs[0].finished_at is not None
    assert runs[0].decision["action"] == "HOLD"


@pytest.mark.asyncio
async def test_live_run_closed_as_error_when_cycle_raises(db_session, seeded_season, monkeypatch):
    _user, season = seeded_season

    async def boom(self, **kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(LLMRouter, "execute_agent_decision", boom)
    with pytest.raises(RuntimeError):
        await run_agent_cycle(db_session, season, dry_run=True, trigger_reason="dry_run")
    runs = list((await db_session.execute(select(AgentRun))).scalars().all())
    assert len(runs) == 1
    assert runs[0].status == "error"
    assert "provider exploded" in runs[0].error
    assert runs[0].finished_at is not None


@pytest.mark.asyncio
async def test_stale_running_run_recovered_as_interrupted(db_session, seeded_season):
    user, season = seeded_season
    now = utcnow()
    stale = AgentRun(
        user_id=user.id, season_id=season.id, status="running",
        started_at=now - timedelta(hours=2), summary="Běží…",
    )
    fresh = AgentRun(
        user_id=user.id, season_id=season.id, status="running",
        started_at=now - timedelta(minutes=2), summary="Běží…",
    )
    done = AgentRun(
        user_id=user.id, season_id=season.id, status="ok", ok=True,
        started_at=now - timedelta(hours=3), finished_at=now - timedelta(hours=3),
    )
    db_session.add_all([stale, fresh, done])
    await db_session.commit()

    recovered = await recover_stale_running_agent_runs(db_session, now)
    assert recovered == 1
    await db_session.refresh(stale)
    await db_session.refresh(fresh)
    assert stale.status == "interrupted"
    assert stale.finished_at is not None
    assert "přerušen" in stale.error
    assert fresh.status == "running"  # genuinely running run untouched


@pytest.mark.asyncio
async def test_live_endpoint_returns_running_run_and_hides_foreign(db_session, seeded_season):
    user, season = seeded_season
    run = AgentRun(
        user_id=user.id, season_id=season.id, status="running", focus="AAPL po otevření",
        provider="agy", model_used="agy-default", started_at=utcnow(),
        events=[{"event": "MODEL_CALL_STARTED", "status": "ok", "at": utcnow().isoformat()}],
    )
    db_session.add(run)
    await db_session.commit()

    payload = await get_live_agent_run(season.id, user=user, db=db_session)
    assert payload["run"]["id"] == run.id
    assert payload["run"]["is_running"] is True
    assert payload["run"]["stale"] is False
    assert payload["run"]["events"][0]["event"] == "MODEL_CALL_STARTED"
    assert "prompt_preview" not in payload["run"]  # lightweight poll payload

    from fastapi import HTTPException

    from app.db.models import User

    other = User(oidc_sub="sub-2", email="other@example.com", display_name="Other")
    db_session.add(other)
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await get_live_agent_run(season.id, user=other, db=db_session)
    assert exc.value.status_code == 404


def test_live_dict_marks_old_running_as_stale_not_running():
    run = AgentRun(
        user_id="u", season_id="s", status="running",
        started_at=utcnow() - timedelta(hours=1), created_at=utcnow() - timedelta(hours=1),
        events=[],
    )
    payload = _agent_run_live_dict(run)
    assert payload["is_running"] is False
    assert payload["stale"] is True


@pytest.mark.asyncio
async def test_notifications_read_all_only_own(db_session, seeded_season):
    user, _season = seeded_season
    from app.db.models import User

    other = User(oidc_sub="sub-3", email="o3@example.com", display_name="O3")
    db_session.add(other)
    await db_session.flush()
    db_session.add_all(
        [
            Notification(user_id=user.id, title="A", message="a", is_read=False),
            Notification(user_id=user.id, title="B", message="b", is_read=True),
            Notification(user_id=other.id, title="C", message="c", is_read=False),
        ]
    )
    await db_session.commit()

    result = await mark_notifications_read(user=user, db=db_session)
    assert result["marked_read"] == 1
    rows = list(
        (await db_session.execute(select(Notification).order_by(Notification.title)))
        .scalars()
        .all()
    )
    assert [(r.title, r.is_read) for r in rows] == [("A", True), ("B", True), ("C", False)]
    # Idempotent.
    assert (await mark_notifications_read(user=user, db=db_session))["marked_read"] == 0
