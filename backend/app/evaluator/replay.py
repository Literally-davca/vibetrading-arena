from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from typing import Any, Callable, Awaitable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ArenaSeason, PromptVersion, WhitelistInstrument, utcnow
from app.evaluator.nightly import (
    _download_raw_bars_sync,
    compute_brier_score,
    evaluate_triple_barrier_on_bars,
)
from app.llm_router.router import LLMRouter, RouterRunResult
from app.mcp_server.server import issue_scoped_mcp_token
from app.prompts.builder import ensure_default_prompt_version


async def run_historical_replay(
    db: AsyncSession,
    season: ArenaSeason,
    yf_ticker: str,
    lookback_days: int = 30,
    max_llm_calls: int = 5,
    prompt_version_tag: str | None = None,
    bars_override: list[dict[str, Decimal]] | None = None,
    router_run_fn: Callable[..., Awaitable[RouterRunResult]] | None = None,
) -> dict[str, Any]:
    """
    Phase 4 — Historical Replay / Backtest promptů (0 Kč risk).
    Steps through historical unadjusted daily OHLC bars (auto_adjust=False) with a HARD cap on
    LLM calls (max_llm_calls <= 15) so it can never exhaust Antigravity or OpenRouter quotas.
    """
    safe_max_calls = max(1, min(max_llm_calls, 15))
    pv = await ensure_default_prompt_version(db)
    if prompt_version_tag:
        pv_res = await db.execute(
            select(PromptVersion).where(
                PromptVersion.version_tag == prompt_version_tag,
                (PromptVersion.user_id == season.user_id) | (PromptVersion.user_id.is_(None)),
            )
        )
        # Prefer the season owner's own prompt over the system one with same tag.
        candidates = list(pv_res.scalars().all())
        found = next((c for c in candidates if c.user_id == season.user_id), candidates[0] if candidates else None)
        if found is not None:
            pv = found

    bars = bars_override
    if bars is None:
        start_date = (utcnow() - timedelta(days=lookback_days + 5)).strftime("%Y-%m-%d")
        bars = await asyncio.to_thread(_download_raw_bars_sync, yf_ticker, start_date)

    if len(bars) < 3:
        return {
            "ok": False,
            "error": f"Nedostatek historických svíček pro {yf_ticker} (nalezeno {len(bars)}).",
            "steps": [],
        }

    # Sample evenly across the historical window respecting safe_max_calls
    usable_len = len(bars) - 2
    stride = max(1, usable_len // safe_max_calls)
    sample_indices = list(range(0, usable_len, stride))[:safe_max_calls]

    wl_res = await db.execute(
        select(WhitelistInstrument).where(
            WhitelistInstrument.season_id == season.id,
            WhitelistInstrument.yf_ticker == yf_ticker,
        )
    )
    wl = wl_res.scalar_one_or_none()
    t212_ticker = wl.t212_ticker if wl else yf_ticker

    router = LLMRouter()
    steps: list[dict[str, Any]] = []
    briers: list[Decimal] = []
    simulated_return_pct = Decimal("0")
    tp_count = 0
    sl_count = 0

    for idx in sample_indices:
        bar = bars[idx]
        future_bars = bars[idx + 1 : idx + 8]  # 7-day forward window for Triple Barrier
        entry_close = bar["close"]

        snapshots = {
            yf_ticker: {
                "yf_ticker": yf_ticker,
                "t212_ticker": t212_ticker,
                "price": str(entry_close),
                "low": str(bar["low"]),
                "high": str(bar["high"]),
            }
        }
        ctx = (
            f"=== HISTORICAL REPLAY STEP {idx + 1}/{len(bars)} ===\n"
            f"Ticker: {yf_ticker} ({t212_ticker}) | Close: {entry_close} | Low: {bar['low']} | High: {bar['high']}\n"
            "Ohodnoť tento bod bez znalosti budoucnosti a vrať validní JSON rozhodnutí."
        )
        mcp_token = issue_scoped_mcp_token(season.user_id, season.id, f"replay-{idx}", dry_run=True)

        if router_run_fn is not None:
            res = await router_run_fn(
                db=db,
                season=season,
                system_prompt=pv.system_prompt,
                context_prompt=ctx,
                snapshots_by_yf=snapshots,
                mcp_token=mcp_token,
                prompt_version_tag=pv.version_tag,
                dry_run=True,
            )
        else:
            res = await router.execute_agent_decision(
                db=db,
                season=season,
                system_prompt=pv.system_prompt,
                context_prompt=ctx,
                snapshots_by_yf=snapshots,
                mcp_token=mcp_token,
                prompt_version_tag=pv.version_tag,
                dry_run=True,
                devil_advocate_prompt=pv.devil_advocate_prompt,
            )

        step_info: dict[str, Any] = {
            "bar_index": idx,
            "entry_price": str(entry_close),
            "provider": res.provider,
            "model_used": res.model_used,
            "grounding_status": res.grounding_status,
            "action": res.decision.action if res.decision else "ERROR",
            "outcome": "NONE",
            "return_pct": "0",
        }

        if res.ok and res.decision and res.decision.action == "BUY":
            sl = Decimal(str(res.decision.stop_loss)) if res.decision.stop_loss else None
            tp = Decimal(str(res.decision.take_profit)) if res.decision.take_profit else None
            outcome, ret_pct, mae_pct = evaluate_triple_barrier_on_bars(
                entry_price=entry_close,
                stop_loss=sl,
                take_profit=tp,
                bars=future_bars,
                horizon_expired=True,
            )
            step_info["outcome"] = outcome
            step_info["return_pct"] = str(ret_pct)
            step_info["mae_pct"] = str(mae_pct)
            simulated_return_pct += ret_pct
            if outcome == "TP":
                tp_count += 1
            elif outcome == "SL":
                sl_count += 1
            success = outcome == "TP" or (outcome == "TIME_EXPIRED" and ret_pct > 0)
            b = compute_brier_score(Decimal(str(res.decision.confidence)), success)
            briers.append(b)
            step_info["brier_score"] = str(b)

        steps.append(step_info)

    avg_brier = (
        str((sum(briers) / Decimal(len(briers))).quantize(Decimal("0.0001"))) if briers else None
    )
    return {
        "ok": True,
        "yf_ticker": yf_ticker,
        "prompt_version": pv.version_tag,
        "llm_calls_used": len(steps),
        "max_llm_calls": safe_max_calls,
        "tp_count": tp_count,
        "sl_count": sl_count,
        "cumulative_return_pct": str(simulated_return_pct.quantize(Decimal("0.01"))),
        "avg_brier_score": avg_brier,
        "steps": steps,
    }
