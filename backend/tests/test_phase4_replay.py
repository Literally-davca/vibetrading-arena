from __future__ import annotations

from decimal import Decimal

import pytest

from app.db.models import GroundingStatus
from app.evaluator.replay import run_historical_replay
from app.llm_router.router import AgentDecisionSchema, RouterRunResult


@pytest.mark.asyncio
async def test_historical_replay_enforces_hard_llm_cap_and_scores_bars(db_session, seeded_season):
    _, season = seeded_season

    # 20 synthetic daily bars moving upward from 100 -> 119
    bars = [
        {"low": Decimal(str(99 + i)), "high": Decimal(str(102 + i)), "close": Decimal(str(100 + i))}
        for i in range(20)
    ]

    call_count = 0

    async def fake_router_run(**kwargs) -> RouterRunResult:
        nonlocal call_count
        call_count += 1
        snap = kwargs["snapshots_by_yf"]["AAPL"]
        entry = float(snap["price"])
        return RouterRunResult(
            ok=True,
            provider="openrouter",
            model_used="meta-llama/llama-3.3-70b-instruct:free",
            grounding_status=GroundingStatus.PASSED.value,
            decision=AgentDecisionSchema(
                action="BUY",
                t212_ticker="AAPL_US_EQ",
                yf_ticker="AAPL",
                entry_price=entry,
                stop_loss=entry - 5.0,
                take_profit=entry + 4.0,
                confidence=0.8,
                bull_case=["Uptrend"],
                bear_case=["Overbought"],
            ),
        )

    res = await run_historical_replay(
        db=db_session,
        season=season,
        yf_ticker="AAPL",
        lookback_days=30,
        max_llm_calls=3,
        bars_override=bars,
        router_run_fn=fake_router_run,
    )

    assert res["ok"] is True
    assert res["llm_calls_used"] == 3
    assert call_count == 3
    assert res["tp_count"] == 3
    assert res["sl_count"] == 0
    assert Decimal(res["cumulative_return_pct"]) > 0
    assert res["avg_brier_score"] == "0.0400"
