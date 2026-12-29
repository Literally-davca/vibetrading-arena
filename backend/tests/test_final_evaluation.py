from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.db.models import (
    AgentRun,
    OrderAuditLog,
    ScheduledWakeup,
    SeasonStatus,
    ThesisEvaluation,
    TradeThesis,
    utcnow,
)
from app.final_evaluation import (
    collect_metrics,
    deterministic_report,
    evaluation_markdown,
    finish_season,
    get_final_evaluation,
    parse_model_report,
)
from app.scheduler.engine import check_season_lifecycle_and_autopilot


class FakeRouter:
    def __init__(self, ok=True, text=""):
        self.ok = ok
        self.text = text
        self.calls = []

    async def generate_text(self, db, season, system, user, *, call_kind="diary_narrative"):
        self.calls.append(call_kind)
        if not self.ok:
            return False, "", "", "provider down: no key"
        return True, self.text, "fake", "fake-model"


MODEL_JSON = """```json
{"summary": "Shrnutí od modelu.",
 "what_worked": ["Vstup do AAPL vyšel."],
 "mistakes": "Příliš vysoká jistota u NVDA.",
 "missed_opportunities": [],
 "system_problems": ["Hard fail na EU tickeru."],
 "prompt_recommendations": ["Přidat kalibraci jistoty."],
 "system_recommendations": ["Opravit parser tickerů."]}
```"""


async def _seed_activity(db, season):
    now = utcnow()
    db.add_all(
        [
            AgentRun(
                user_id=season.user_id, season_id=season.id, ok=True,
                provider="agy", model_used="agy-default",
                grounding_status="passed", decision={"action": "BUY"},
                duration_ms=1000, created_at=now,
            ),
            AgentRun(
                user_id=season.user_id, season_id=season.id, ok=False,
                provider="agy", model_used="agy-default",
                grounding_status="hard_fail",
                grounding_notes="ticker VWCEd_EQ not in snapshots",
                decision={"action": "BUY"}, duration_ms=2000, created_at=now,
            ),
            AgentRun(
                user_id=season.user_id, season_id=season.id, ok=False,
                provider="agy", model_used="agy-default",
                grounding_status="hard_fail",
                grounding_notes="ticker VWCEd_EQ not in snapshots",
                decision={"action": "HOLD"}, duration_ms=2000, created_at=now,
            ),
        ]
    )
    thesis = TradeThesis(
        user_id=season.user_id, season_id=season.id,
        t212_ticker="NVDA_US_EQ", yf_ticker="NVDA", action="BUY",
        executed=True, entry_price=Decimal("140"), confidence=Decimal("0.9"),
        provider="agy", model_used="agy-default",
    )
    db.add(thesis)
    await db.flush()
    db.add(
        ThesisEvaluation(
            thesis_id=thesis.id, triple_barrier_outcome="SL",
            realized_return_pct=Decimal("-6.5"),
            benchmark_return_pct=Decimal("1.0"),
            alpha_vs_benchmark_pct=Decimal("-7.5"),
            brier_score=Decimal("0.81"), mae_pct=Decimal("7.0"),
        )
    )
    db.add(
        OrderAuditLog(
            user_id=season.user_id, season_id=season.id, action="BUY",
            t212_ticker="NVDA_US_EQ", status_code="403",
            detail="loss budget", fx_fee_czk=Decimal("12.50"),
        )
    )
    db.add(
        ScheduledWakeup(
            user_id=season.user_id, season_id=season.id,
            run_at_utc=now + timedelta(hours=1), status="pending",
        )
    )
    await db.commit()


@pytest.mark.asyncio
async def test_metrics_and_deterministic_report(db_session, seeded_season):
    _, season = seeded_season
    await _seed_activity(db_session, season)
    metrics = await collect_metrics(db_session, season)
    assert metrics["runs"]["live"] == 3
    assert metrics["runs"]["hard_fail"] == 2
    # Identical hard fails aggregate into one named cause with a count.
    assert metrics["runs"]["hard_fail_reasons"] == [
        {"reason": "ticker VWCEd_EQ not in snapshots", "count": 2}
    ]
    assert metrics["theses"]["high_confidence_losses"][0]["ticker"] == "NVDA"
    assert metrics["orders"]["fx_fees_czk"] == 12.5

    report = deterministic_report(metrics, "early")
    assert "předčasně" in report["summary"]
    assert any("NVDA" in m for m in report["mistakes"])
    assert any("hard fail 2×" in p for p in report["system_problems"])
    assert report["prompt_recommendations"]
    assert report["system_recommendations"]


@pytest.mark.asyncio
async def test_finish_early_with_model_and_idempotent(db_session, seeded_season):
    _, season = seeded_season
    await _seed_activity(db_session, season)
    router = FakeRouter(text=MODEL_JSON)
    evaluation = await finish_season(
        db_session, season, trigger="early", reason="test", router=router
    )
    await db_session.commit()
    assert season.status == SeasonStatus.COMPLETED.value
    assert router.calls == ["post_mortem"]
    assert evaluation.status == "completed"
    assert evaluation.report["summary"] == "Shrnutí od modelu."
    # Deterministic findings survive the merge; model adds its own.
    assert any("NVDA" in m for m in evaluation.report["mistakes"])
    assert "Příliš vysoká jistota u NVDA." in evaluation.report["mistakes"]
    assert "Přidat kalibraci jistoty." in evaluation.report["prompt_recommendations"]
    wakeup = (
        await db_session.execute(
            ScheduledWakeup.__table__.select().where(
                ScheduledWakeup.season_id == season.id
            )
        )
    ).first()
    assert wakeup.status == "cancelled"

    again = await finish_season(db_session, season, trigger="early", router=router)
    assert again.id == evaluation.id
    assert router.calls == ["post_mortem"]  # no second model call

    md = evaluation_markdown(season, evaluation)
    assert "Doporučení pro systémové prompty" in md
    assert "Doporučení pro systém" in md


@pytest.mark.asyncio
async def test_finish_without_model_names_reason(db_session, seeded_season):
    _, season = seeded_season
    evaluation = await finish_season(
        db_session, season, trigger="early", router=FakeRouter(ok=False)
    )
    await db_session.commit()
    assert evaluation.status == "completed_without_model"
    assert "provider down" in evaluation.model_error
    assert evaluation.report["summary"]


@pytest.mark.asyncio
async def test_period_end_creates_evaluation(db_session, seeded_season):
    _, season = seeded_season
    season.autopilot_enabled = False
    season.ends_at = utcnow() - timedelta(hours=1)
    await db_session.commit()
    # No provider keys in tests: model reflection fails by name, the
    # deterministic evaluation must still be stored.
    await check_season_lifecycle_and_autopilot(db_session)
    assert season.status == SeasonStatus.COMPLETED.value
    evaluation = await get_final_evaluation(db_session, season.id)
    assert evaluation is not None
    assert evaluation.trigger == "period_end"
    assert evaluation.report["summary"]


@pytest.mark.parametrize(
    "text",
    [
        MODEL_JSON,
        '{"report": {"summary": "S", "mistakes": ["m"]}}',
        'Text předem {"summary": "S", "system_problems": "p"} text potom',
    ],
)
def test_parse_model_report_shapes(text):
    parsed = parse_model_report(text)
    assert parsed is not None
    assert parsed["summary"]


@pytest.mark.parametrize("text", ["", "žádný json", '{"summary": ""}', '{"x": 1}'])
def test_parse_model_report_rejects_empty(text):
    assert parse_model_report(text) is None
