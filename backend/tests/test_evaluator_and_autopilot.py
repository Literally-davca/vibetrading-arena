from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db.models import (
    ArenaSeason,
    GroundingStatus,
    OrderAuditLog,
    SeasonStatus,
    TradeThesis,
    utcnow,
)
from app.evaluator.nightly import (
    compute_brier_score,
    evaluate_thesis,
    evaluate_triple_barrier_on_bars,
    export_season_report_csv,
    export_season_report_markdown,
    purge_old_logs,
)
from app.scheduler.engine import check_season_lifecycle_and_autopilot


def test_triple_barrier_conservative_sl_tiebreaker_and_brier():
    # Both SL (95) and TP (110) fall within the same bar [94, 112] -> conservative SL wins
    outcome, ret, mae = evaluate_triple_barrier_on_bars(
        entry_price=Decimal("100"),
        stop_loss=Decimal("95"),
        take_profit=Decimal("110"),
        bars=[{"low": Decimal("94"), "high": Decimal("112"), "close": Decimal("108")}],
    )
    assert outcome == "SL"
    assert ret == Decimal("-5.0000")
    assert mae == Decimal("-6.0000")

    # Brier score: confidence 0.8 on failure (0) -> 0.64
    assert compute_brier_score(Decimal("0.8"), False) == Decimal("0.640000")


@pytest.mark.asyncio
async def test_evaluator_paper_thesis_export_retention_and_autopilot_rollover(db_session, seeded_season):
    user, season = seeded_season

    # Add a paper (non-executed) thesis and evaluate it
    th = TradeThesis(
        user_id=user.id,
        season_id=season.id,
        t212_ticker="AAPL_US_EQ",
        yf_ticker="AAPL",
        action="BUY",
        executed=False,
        entry_price=Decimal("200"),
        stop_loss=Decimal("190"),
        take_profit=Decimal("220"),
        horizon_days=5,
        confidence=Decimal("0.7"),
        provider="openrouter",
        model_used="meta-llama/llama-3.3-70b-instruct:free",
        prompt_version_tag="v1",
        grounding_status=GroundingStatus.PASSED.value,
    )
    db_session.add(th)
    await db_session.flush()

    ev = await evaluate_thesis(
        db_session,
        th,
        bars_override=[{"low": Decimal("198"), "high": Decimal("222"), "close": Decimal("221")}],
        benchmark_return_pct=Decimal("1.5"),
    )
    assert ev.triple_barrier_outcome == "TP"
    assert ev.realized_return_pct == Decimal("10.0000")
    assert ev.alpha_vs_benchmark_pct == Decimal("8.5000")
    assert ev.brier_score == Decimal("0.090000")

    # Test CSV & Markdown export
    db_session.add(
        OrderAuditLog(
            user_id=user.id,
            season_id=season.id,
            action="BUY",
            t212_ticker="AAPL_US_EQ",
            status_code="200",
            detail="Test order",
            created_at=utcnow() - timedelta(days=100),  # old log for retention test
        )
    )
    await db_session.commit()

    csv_out = await export_season_report_csv(db_session, season)
    assert "AAPL_US_EQ" in csv_out
    md_out = await export_season_report_markdown(db_session, season)
    assert "Season Report" in md_out
    assert "meta-llama/llama-3.3-70b-instruct:free" in md_out

    # Test 90-day retention purge (preserves trade_theses, purges 100d old audit log)
    purged = await purge_old_logs(db_session, retention_days=90)
    assert purged["order_audit_log"] == 1
    remaining_theses = list((await db_session.execute(select(TradeThesis))).scalars().all())
    assert len(remaining_theses) == 1

    # Test Autopilot auto-rollover inheriting configurable duration_days (14 days)
    season.ends_at = utcnow() - timedelta(minutes=1)
    await db_session.commit()

    new_ids = await check_season_lifecycle_and_autopilot(db_session)
    assert len(new_ids) == 1

    await db_session.refresh(season)
    assert season.status == SeasonStatus.COMPLETED.value

    next_season = (
        await db_session.execute(select(ArenaSeason).where(ArenaSeason.id == new_ids[0]))
    ).scalar_one()
    assert next_season.season_number == 2
    assert next_season.duration_days == 14
    assert next_season.autopilot_enabled is True
    assert len(next_season.post_mortem_lessons) > 0
