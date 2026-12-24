"""Cancel / edit a scheduled check (wakeup) from the UI.

Only a waiting check (pending, or deferred by quota) may be changed;
running/executed/superseded/cancelled checks are history. Another user's
or another season's wakeup answers 404, and every change lands in the
audit log.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.api.routes import WakeupUpdateRequest, cancel_wakeup, update_wakeup
from app.db.models import ArenaSeason, OrderAuditLog, ScheduledWakeup, User, utcnow


async def make_wakeup(db, user, season, **kw):
    fields = dict(
        user_id=user.id,
        season_id=season.id,
        run_at_utc=utcnow() + timedelta(hours=2),
        priority="routine",
        focus="Zkontrolovat AAPL nad SMA20",
        context_note="po otevření US trhu",
        status="pending",
    )
    fields.update(kw)
    wakeup = ScheduledWakeup(**fields)
    db.add(wakeup)
    await db.commit()
    await db.refresh(wakeup)
    return wakeup


async def audit_rows(db, season):
    res = await db.execute(
        select(OrderAuditLog).where(OrderAuditLog.season_id == season.id)
    )
    return res.scalars().all()


@pytest.mark.asyncio
async def test_edit_focus_only_keeps_rest(db_session, seeded_season):
    user, season = seeded_season
    wakeup = await make_wakeup(db_session, user, season)
    out = await update_wakeup(
        season.id, wakeup.id, WakeupUpdateRequest(focus="  Nové zaměření  "), user, db_session
    )
    assert out["status"] == "updated"
    assert out["wakeup"]["focus"] == "Nové zaměření"
    assert out["wakeup"]["context_note"] == "po otevření US trhu"
    assert out["wakeup"]["priority"] == "routine"
    rows = await audit_rows(db_session, season)
    assert [r.status_code for r in rows] == ["WAKEUP_UPDATED"]
    assert "Nové zaměření" in rows[0].detail


@pytest.mark.asyncio
async def test_clear_focus_and_edit_time_priority_note(db_session, seeded_season):
    user, season = seeded_season
    wakeup = await make_wakeup(db_session, user, season)
    new_time = utcnow() + timedelta(days=1)
    out = await update_wakeup(
        season.id,
        wakeup.id,
        WakeupUpdateRequest(
            focus="", context_note="", priority="kritická", run_at_utc=new_time
        ),
        user,
        db_session,
    )
    assert out["wakeup"]["focus"] == ""
    assert out["wakeup"]["context_note"] == ""
    assert out["wakeup"]["priority"] == "critical"
    assert out["wakeup"]["run_at_utc"].startswith(new_time.strftime("%Y-%m-%dT%H:%M"))


@pytest.mark.asyncio
async def test_noop_edit_is_unchanged_without_audit(db_session, seeded_season):
    user, season = seeded_season
    wakeup = await make_wakeup(db_session, user, season)
    out = await update_wakeup(
        season.id,
        wakeup.id,
        WakeupUpdateRequest(focus="Zkontrolovat AAPL nad SMA20", priority="routine"),
        user,
        db_session,
    )
    assert out["status"] == "unchanged"
    assert await audit_rows(db_session, season) == []


@pytest.mark.asyncio
async def test_deferred_wakeup_is_editable_and_cancellable(db_session, seeded_season):
    user, season = seeded_season
    wakeup = await make_wakeup(db_session, user, season, status="deferred")
    out = await update_wakeup(
        season.id, wakeup.id, WakeupUpdateRequest(focus="po kvótě"), user, db_session
    )
    assert out["wakeup"]["editable"] is True
    out = await cancel_wakeup(season.id, wakeup.id, user, db_session)
    assert out["wakeup"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_pending_then_idempotent(db_session, seeded_season):
    user, season = seeded_season
    wakeup = await make_wakeup(db_session, user, season)
    out = await cancel_wakeup(season.id, wakeup.id, user, db_session)
    assert out["status"] == "cancelled"
    assert out["wakeup"]["editable"] is False
    again = await cancel_wakeup(season.id, wakeup.id, user, db_session)
    assert again["status"] == "cancelled"
    rows = await audit_rows(db_session, season)
    assert [r.status_code for r in rows] == ["WAKEUP_CANCELLED"]


@pytest.mark.parametrize("status", ["running", "executed", "superseded", "cancelled"])
@pytest.mark.asyncio
async def test_edit_rejected_for_non_pending(db_session, seeded_season, status):
    user, season = seeded_season
    wakeup = await make_wakeup(db_session, user, season, status=status)
    with pytest.raises(HTTPException) as exc:
        await update_wakeup(
            season.id, wakeup.id, WakeupUpdateRequest(focus="x"), user, db_session
        )
    assert exc.value.status_code == 409
    assert status in exc.value.detail


@pytest.mark.parametrize("status", ["running", "executed", "superseded"])
@pytest.mark.asyncio
async def test_cancel_rejected_for_non_pending(db_session, seeded_season, status):
    user, season = seeded_season
    wakeup = await make_wakeup(db_session, user, season, status=status)
    with pytest.raises(HTTPException) as exc:
        await cancel_wakeup(season.id, wakeup.id, user, db_session)
    assert exc.value.status_code == 409
    await db_session.refresh(wakeup)
    assert wakeup.status == status


@pytest.mark.asyncio
async def test_other_users_wakeup_is_404(db_session, seeded_season):
    user, season = seeded_season
    wakeup = await make_wakeup(db_session, user, season)
    other = User(oidc_sub="sub-2", email="other@example.com", display_name="Other")
    db_session.add(other)
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await cancel_wakeup(season.id, wakeup.id, other, db_session)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_wakeup_in_other_season_is_404(db_session, seeded_season):
    user, season = seeded_season
    wakeup = await make_wakeup(db_session, user, season)
    other_season = ArenaSeason(
        user_id=user.id,
        name="Other",
        season_number=2,
        mode=season.mode,
        duration_days=14,
        started_at=utcnow(),
        ends_at=utcnow() + timedelta(days=14),
        initial_budget_czk=season.initial_budget_czk,
    )
    db_session.add(other_season)
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await update_wakeup(
            other_season.id, wakeup.id, WakeupUpdateRequest(focus="x"), user, db_session
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_missing_wakeup_is_404(db_session, seeded_season):
    user, season = seeded_season
    with pytest.raises(HTTPException) as exc:
        await cancel_wakeup(season.id, "does-not-exist", user, db_session)
    assert exc.value.status_code == 404


def test_request_validation_shapes():
    with pytest.raises(ValidationError):
        WakeupUpdateRequest()
    with pytest.raises(ValidationError):
        WakeupUpdateRequest(focus="x" * 1001)
    with pytest.raises(ValidationError):
        WakeupUpdateRequest(priority="high")
    with pytest.raises(ValidationError):
        WakeupUpdateRequest(run_at_utc=utcnow() - timedelta(minutes=1))
    with pytest.raises(ValidationError):
        WakeupUpdateRequest(run_at_utc=None)
    # Naive timestamp is read as UTC; Czech priority spelling is accepted.
    req = WakeupUpdateRequest(
        run_at_utc=(utcnow() + timedelta(hours=3)).replace(tzinfo=None),
        priority="běžná",
    )
    assert req.run_at_utc.tzinfo is not None
    assert req.priority == "routine"
