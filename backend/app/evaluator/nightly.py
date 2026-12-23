from __future__ import annotations

import asyncio
import csv
import io
import logging
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
import yfinance as yf
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    ArenaSeason,
    MarketCache,
    Notification,
    OrderAuditLog,
    QuotaUsageLog,
    SurvivalJournal,
    ThesisEvaluation,
    TradeThesis,
    utcnow,
)

logger = logging.getLogger(__name__)


def evaluate_triple_barrier_on_bars(
    entry_price: Decimal,
    stop_loss: Decimal | None,
    take_profit: Decimal | None,
    bars: list[dict[str, Decimal]],
    horizon_expired: bool = False,
) -> tuple[str, Decimal, Decimal]:
    """
    Evaluate Triple Barrier over daily OHLC bars.
    Conservative tie-breaker: if BOTH stop_loss and take_profit fall inside the same bar's [low, high],
    SL wins (returns 'SL').
    Returns: (outcome, realized_return_pct, mae_pct).
    """
    if entry_price <= 0 or not bars:
        return "OPEN", Decimal("0"), Decimal("0")

    worst_adverse_pct = Decimal("0")
    last_close = entry_price

    for bar in bars:
        low = bar["low"]
        high = bar["high"]
        close = bar["close"]
        last_close = close

        adverse = ((low - entry_price) / entry_price) * Decimal("100")
        if adverse < worst_adverse_pct:
            worst_adverse_pct = adverse

        hit_sl = stop_loss is not None and low <= stop_loss
        hit_tp = take_profit is not None and high >= take_profit

        # Conservative tie-breaker: SL wins if both hit in the same daily bar
        if hit_sl:
            ret = ((stop_loss - entry_price) / entry_price) * Decimal("100")  # type: ignore[operator]
            return "SL", ret.quantize(Decimal("0.0001")), worst_adverse_pct.quantize(Decimal("0.0001"))
        if hit_tp:
            ret = ((take_profit - entry_price) / entry_price) * Decimal("100")  # type: ignore[operator]
            return "TP", ret.quantize(Decimal("0.0001")), worst_adverse_pct.quantize(Decimal("0.0001"))

    if horizon_expired:
        ret = ((last_close - entry_price) / entry_price) * Decimal("100")
        return "TIME_EXPIRED", ret.quantize(Decimal("0.0001")), worst_adverse_pct.quantize(Decimal("0.0001"))

    ret = ((last_close - entry_price) / entry_price) * Decimal("100")
    return "OPEN", ret.quantize(Decimal("0.0001")), worst_adverse_pct.quantize(Decimal("0.0001"))


def compute_brier_score(confidence: Decimal, outcome_success: bool) -> Decimal:
    y = Decimal("1") if outcome_success else Decimal("0")
    return ((confidence - y) ** 2).quantize(Decimal("0.000001"))


def _download_raw_bars_sync(symbol: str, start_date: str) -> list[dict[str, Decimal]]:
    """Fetch unadjusted daily OHLCV (auto_adjust=False, actions=True) so dividends never distort SL/TP."""
    df = yf.download(
        tickers=symbol,
        start=start_date,
        interval="1d",
        auto_adjust=False,
        actions=True,
        progress=False,
        threads=False,
    )
    if df is None or df.empty:
        return []
    bars: list[dict[str, Decimal]] = []
    if isinstance(df.columns, pd.MultiIndex):
        df = df.droplevel(1, axis=1)
    for _, row in df.iterrows():
        if pd.isna(row.get("Low")) or pd.isna(row.get("High")) or pd.isna(row.get("Close")):
            continue
        bars.append(
            {
                "low": Decimal(str(round(float(row["Low"]), 6))),
                "high": Decimal(str(round(float(row["High"]), 6))),
                "close": Decimal(str(round(float(row["Close"]), 6))),
            }
        )
    return bars


async def evaluate_thesis(
    db: AsyncSession,
    thesis: TradeThesis,
    bars_override: list[dict[str, Decimal]] | None = None,
    benchmark_return_pct: Decimal = Decimal("0"),
) -> ThesisEvaluation:
    """Evaluate a single thesis (executed OR paper/rejected) and upsert ThesisEvaluation."""
    now = utcnow()
    created = thesis.created_at
    if created.tzinfo is None:
        from datetime import timezone
        created = created.replace(tzinfo=timezone.utc)
    horizon_expired = now >= (created + timedelta(days=thesis.horizon_days))

    bars = bars_override
    if bars is None and thesis.yf_ticker:
        start_str = created.strftime("%Y-%m-%d")
        bars = await asyncio.to_thread(_download_raw_bars_sync, thesis.yf_ticker, start_str)

    outcome, realized_ret, mae_pct = evaluate_triple_barrier_on_bars(
        entry_price=Decimal(thesis.entry_price),
        stop_loss=Decimal(thesis.stop_loss) if thesis.stop_loss is not None else None,
        take_profit=Decimal(thesis.take_profit) if thesis.take_profit is not None else None,
        bars=bars or [],
        horizon_expired=horizon_expired,
    )

    alpha = (realized_ret - benchmark_return_pct).quantize(Decimal("0.0001"))
    brier: Decimal | None = None
    if outcome in ("TP", "SL", "TIME_EXPIRED"):
        success = outcome == "TP" or (outcome == "TIME_EXPIRED" and realized_ret > 0)
        brier = compute_brier_score(Decimal(thesis.confidence), success)

    ev_res = await db.execute(select(ThesisEvaluation).where(ThesisEvaluation.thesis_id == thesis.id))
    ev = ev_res.scalar_one_or_none()
    if ev is None:
        ev = ThesisEvaluation(thesis_id=thesis.id, triple_barrier_outcome=outcome)
        db.add(ev)

    ev.triple_barrier_outcome = outcome
    ev.realized_return_pct = realized_ret
    ev.benchmark_return_pct = benchmark_return_pct
    ev.alpha_vs_benchmark_pct = alpha
    ev.brier_score = brier
    ev.mae_pct = mae_pct
    ev.evaluated_at = now
    await db.flush()
    return ev


async def purge_old_logs(db: AsyncSession, retention_days: int | None = None) -> dict[str, int]:
    """Delete operational logs older than 90 days; trade_theses and thesis_evaluations are preserved forever."""
    days = retention_days if retention_days is not None else get_settings().log_retention_days
    cutoff = utcnow() - timedelta(days=days)

    r1 = await db.execute(delete(OrderAuditLog).where(OrderAuditLog.created_at < cutoff))
    r2 = await db.execute(delete(QuotaUsageLog).where(QuotaUsageLog.created_at < cutoff))
    r3 = await db.execute(delete(Notification).where(Notification.created_at < cutoff))
    r4 = await db.execute(delete(MarketCache).where(MarketCache.fetched_at < cutoff))
    await db.commit()
    return {
        "order_audit_log": r1.rowcount or 0,
        "quota_usage_log": r2.rowcount or 0,
        "notifications": r3.rowcount or 0,
        "market_cache": r4.rowcount or 0,
    }


async def _compute_benchmark_return_pct(symbol: str, start_date: str) -> Decimal:
    try:
        bars = await asyncio.to_thread(_download_raw_bars_sync, symbol, start_date)
        if len(bars) >= 2 and bars[0]["close"] > 0:
            ret = ((bars[-1]["close"] - bars[0]["close"]) / bars[0]["close"]) * Decimal("100")
            return ret.quantize(Decimal("0.0001"))
    except Exception:
        pass
    return Decimal("0")


async def run_nightly_evaluation_and_retention(db: AsyncSession) -> dict[str, Any]:
    """Nightly 0-token cron: evaluate all open theses (executed & paper) + purge >90d operational logs."""
    res = await db.execute(select(TradeThesis).where(TradeThesis.action.in_(["BUY", "SELL"])))
    theses = list(res.scalars().all())
    evaluated_count = 0
    benchmark_cache: dict[tuple[str, str], Decimal] = {}
    for thesis in theses:
        ev_res = await db.execute(select(ThesisEvaluation).where(ThesisEvaluation.thesis_id == thesis.id))
        existing = ev_res.scalar_one_or_none()
        if existing is not None and existing.triple_barrier_outcome in ("TP", "SL", "TIME_EXPIRED"):
            continue
        try:
            s_res = await db.execute(select(ArenaSeason).where(ArenaSeason.id == thesis.season_id))
            season = s_res.scalar_one_or_none()
            bench_sym = season.target_benchmark if season else "^GSPC"
            start_str = thesis.created_at.strftime("%Y-%m-%d")
            cache_key = (bench_sym, start_str)
            if cache_key not in benchmark_cache:
                benchmark_cache[cache_key] = await _compute_benchmark_return_pct(bench_sym, start_str)
            await evaluate_thesis(db, thesis, benchmark_return_pct=benchmark_cache[cache_key])
            evaluated_count += 1
        except Exception as exc:
            logger.warning("Failed evaluating thesis %s: %s", thesis.id, exc)
    await db.commit()
    purged = await purge_old_logs(db)
    return {"evaluated": evaluated_count, "purged": purged}


async def generate_post_mortem_lessons(db: AsyncSession, season: ArenaSeason) -> list[str]:
    """Deterministic post-mortem summary over closed losing/calibrated theses for next season's context."""
    res = await db.execute(
        select(TradeThesis, ThesisEvaluation)
        .join(ThesisEvaluation, ThesisEvaluation.thesis_id == TradeThesis.id)
        .where(TradeThesis.season_id == season.id)
    )
    rows = list(res.all())
    if not rows:
        return ["Z minulé sezóny nejsou uzavřené teze — drž se konzervativního řízení rizika a šetři FX poplatky."]

    sl_hits = [r for r in rows if r[1].triple_barrier_outcome == "SL"]
    tp_hits = [r for r in rows if r[1].triple_barrier_outcome == "TP"]
    high_conf_losses = [r for r in sl_hits if Decimal(r[0].confidence) >= Decimal("0.75")]
    avg_mae = sum(Decimal(r[1].mae_pct) for r in rows) / Decimal(len(rows))

    lessons = [
        f"Sezóna #{season.season_number}: {len(tp_hits)} TP vs. {len(sl_hits)} SL z celkem {len(rows)} vyhodnocených tezí.",
        f"Průměrné MAE bylo {avg_mae:.2f} % — nastavuj Stop-Loss s respektem k ATR, ne příliš těsně.",
    ]
    if high_conf_losses:
        tickers = sorted({r[0].yf_ticker for r in high_conf_losses})
        lessons.append(
            f"Pozor na nadměrnou sebedůvěru: {len(high_conf_losses)} ztrátových tezí mělo confidence >= 0.75 ({', '.join(tickers)})."
        )

    db.add(
        SurvivalJournal(
            season_id=season.id,
            entry_type="post_mortem",
            summary=" | ".join(lessons),
            hud_snapshot={},
        )
    )
    await db.flush()
    return lessons[:8]


async def export_season_report_csv(db: AsyncSession, season: ArenaSeason) -> str:
    """Export all season orders, fills, FX rates, and fees as CSV."""
    res = await db.execute(
        select(OrderAuditLog)
        .where(OrderAuditLog.season_id == season.id)
        .order_by(OrderAuditLog.created_at.asc())
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "timestamp_utc",
            "client_cycle_id",
            "action",
            "t212_ticker",
            "quantity",
            "fill_price",
            "currency",
            "fx_rate",
            "fx_fee_czk",
            "status_code",
            "detail",
        ]
    )
    for row in res.scalars().all():
        writer.writerow(
            [
                row.created_at.isoformat(),
                row.client_cycle_id or "",
                row.action,
                row.t212_ticker or "",
                str(row.quantity) if row.quantity is not None else "",
                str(row.fill_price) if row.fill_price is not None else "",
                row.currency or "",
                str(row.fx_rate) if row.fx_rate is not None else "",
                str(row.fx_fee_czk) if row.fx_fee_czk is not None else "",
                row.status_code,
                row.detail,
            ]
        )
    return buf.getvalue()


async def export_season_report_markdown(db: AsyncSession, season: ArenaSeason) -> str:
    """Export human-readable Markdown Season Report with metrics and post-mortem lessons."""
    res = await db.execute(
        select(TradeThesis, ThesisEvaluation)
        .outerjoin(ThesisEvaluation, ThesisEvaluation.thesis_id == TradeThesis.id)
        .where(TradeThesis.season_id == season.id)
        .order_by(TradeThesis.created_at.asc())
    )
    rows = list(res.all())

    tp = sum(1 for _, ev in rows if ev and ev.triple_barrier_outcome == "TP")
    sl = sum(1 for _, ev in rows if ev and ev.triple_barrier_outcome == "SL")
    briers = [Decimal(ev.brier_score) for _, ev in rows if ev and ev.brier_score is not None]
    avg_brier = (sum(briers) / Decimal(len(briers))).quantize(Decimal("0.0001")) if briers else None

    lines = [
        f"# VibeTrading Arena — Season Report: {season.name} (#{season.season_number})",
        "",
        f"- **Režim:** `{season.mode}` | **Autopilot:** `{season.autopilot_enabled}` | **Stav:** `{season.status}`",
        f"- **Délka sezóny:** {season.duration_days} dní ({season.started_at.date()} → {season.ends_at.date()})",
        f"- **Počáteční rozpočet:** {season.initial_budget_czk} CZK | **Cíl:** vs `{season.target_benchmark}` nebo +{season.target_min_return_pct} %",
        "",
        "## Souhrn evaluátoru",
        f"- **Celkem tezí:** {len(rows)} (TP: {tp}, SL: {sl})",
        f"- **Průměrné Brier Score:** {avg_brier if avg_brier is not None else 'N/A'}",
        "",
        "## Post-mortem ponaučení",
    ]
    for lesson in season.post_mortem_lessons or ["(zatím nevygenerováno)"]:
        lines.append(f"- {lesson}")

    lines.extend(["", "## Přehled tezí", "| Datum (UTC) | Ticker | Akce | Exekuce | Provider / Model | Grounding | Výsledek | Výnos % |", "| --- | --- | --- | --- | --- | --- | --- | --- |"])
    for th, ev in rows:
        lines.append(
            f"| {th.created_at.strftime('%Y-%m-%d %H:%M')} | `{th.yf_ticker or th.t212_ticker}` | {th.action} | "
            f"{'ANO' if th.executed else 'PAPER'} | `{th.provider}/{th.model_used}` | `{th.grounding_status}` | "
            f"{ev.triple_barrier_outcome if ev else 'OPEN'} | {ev.realized_return_pct if ev else '-'} |"
        )
    return "\n".join(lines) + "\n"
