"""Patch 10: comparison/history covers ALL agents, with run counts.

The agents page filters active vs inactive and compares PnL, runs, hard
fails, model costs, model, strategy and period — so /agents/comparison
must include finished/kill-switched agents too, not only active/paused.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.api.routes import agents_comparison
from app.db.models import AgentRun, ArenaSeason, SeasonStatus, VirtualCashBalance, utcnow


async def _finished_agent(db_session, user, name="Stará sezóna"):
    now = utcnow()
    season = ArenaSeason(
        user_id=user.id,
        name=name,
        season_number=1,
        status=SeasonStatus.COMPLETED.value,
        autopilot_enabled=False,
        duration_days=14,
        started_at=now - timedelta(days=20),
        ends_at=now - timedelta(days=6),
        initial_budget_czk=Decimal("1000.00"),
        preferred_provider="openrouter",
        preferred_model="some/model",
        strategy="dip_buy",
    )
    db_session.add(season)
    await db_session.flush()
    db_session.add(
        VirtualCashBalance(
            season_id=season.id, currency="CZK",
            amount=Decimal("1050.00"), reserved_amount=Decimal("0"),
        )
    )
    await db_session.commit()
    return season


@pytest.mark.asyncio
async def test_comparison_includes_finished_agents_with_runs_and_hard_fails(
    db_session, seeded_season
):
    user, season = seeded_season
    finished = await _finished_agent(db_session, user)
    db_session.add_all(
        [
            AgentRun(user_id=user.id, season_id=finished.id, ok=True,
                     grounding_status="ok"),
            AgentRun(user_id=user.id, season_id=finished.id, ok=False,
                     grounding_status="hard_fail"),
            AgentRun(user_id=user.id, season_id=finished.id, ok=False,
                     grounding_status="hard_fail"),
            AgentRun(user_id=user.id, season_id=finished.id, ok=True,
                     dry_run=True, grounding_status="ok"),
            AgentRun(user_id=user.id, season_id=season.id, ok=True,
                     grounding_status="ok"),
        ]
    )
    await db_session.commit()

    comp = await agents_comparison(user=user, db=db_session)
    by_id = {a["season_id"]: a for a in comp["agents"]}
    assert set(by_id) == {season.id, finished.id}

    old = by_id[finished.id]
    assert old["is_active"] is False
    assert old["status"] == SeasonStatus.COMPLETED.value
    assert old["runs_total"] == 4
    assert old["runs_live"] == 3
    assert old["hard_fails"] == 2
    assert old["started_at"] and old["ends_at"]
    assert old["preferred_provider"] == "openrouter"
    assert old["strategy"] == "dip_buy"
    # Costs ride along in the HUD part of each row.
    assert "model_cost_known_czk" in old
    assert Decimal(old["pnl_czk"]) == Decimal("50.00")

    current = by_id[season.id]
    assert current["is_active"] is True
    assert current["runs_total"] == 1
    assert current["hard_fails"] == 0


@pytest.mark.asyncio
async def test_comparison_empty_history_counts_are_zero(db_session, seeded_season):
    user, season = seeded_season
    comp = await agents_comparison(user=user, db=db_session)
    assert len(comp["agents"]) == 1
    row = comp["agents"][0]
    assert row["runs_total"] == 0 and row["runs_live"] == 0 and row["hard_fails"] == 0
    assert row["is_active"] is True
