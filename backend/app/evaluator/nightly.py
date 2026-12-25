from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pandas as pd
import yfinance as yf
from sqlalchemy import delete, desc, select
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
    VirtualPosition,
    utcnow,
)

logger = logging.getLogger(__name__)


def _bar_date(bar: dict[str, Any]) -> date | None:
    raw = bar.get("date") or bar.get("timestamp") or bar.get("ts")
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def filter_bars_to_window(
    bars: list[dict[str, Any]],
    entry_at: datetime | date | None,
    horizon_days: int | None,
) -> list[dict[str, Any]]:
    """Keep only bars inside [entry, entry + horizon_days].

    Dated bars are filtered by their date (bars before entry or after the
    horizon must never trigger SL/TP). Undated bars cannot be dated, so they
    are at least capped to horizon_days+1 daily bars (entry day + horizon).
    """
    if entry_at is None or horizon_days is None:
        return list(bars)
    entry_date = entry_at.date() if isinstance(entry_at, datetime) else entry_at
    end_date = entry_date + timedelta(days=horizon_days)
    dated = [b for b in bars if _bar_date(b) is not None]
    if dated:
        return [b for b in dated if entry_date <= _bar_date(b) <= end_date]  # type: ignore[operator]
    return list(bars)[: horizon_days + 1]


def evaluate_triple_barrier_on_bars(
    entry_price: Decimal,
    stop_loss: Decimal | None,
    take_profit: Decimal | None,
    bars: list[dict[str, Any]],
    horizon_expired: bool = False,
    action: str = "BUY",
    entry_at: datetime | date | None = None,
    horizon_days: int | None = None,
) -> tuple[str, Decimal, Decimal]:
    """
    Evaluate Triple Barrier over daily OHLC bars inside [entry, entry+horizon].
    Conservative tie-breaker: if BOTH stop_loss and take_profit fall inside the same bar's [low, high],
    SL wins (returns 'SL').
    SELL theses are short: SL sits above entry, TP below, and the return is
    inverted ((entry - exit) / entry). MAE stays <= 0 (worst adverse move).
    Returns: (outcome, realized_return_pct, mae_pct).
    """
    bars = filter_bars_to_window(bars, entry_at, horizon_days)
    if entry_price <= 0 or not bars:
        return "OPEN", Decimal("0"), Decimal("0")

    is_sell = str(action).upper() == "SELL"
    sign = Decimal("-1") if is_sell else Decimal("1")
    worst_adverse_pct = Decimal("0")
    last_close = entry_price

    for bar in bars:
        low = Decimal(str(bar["low"]))
        high = Decimal(str(bar["high"]))
        close = Decimal(str(bar["close"]))
        last_close = close

        # Adverse excursion: down-move for long, up-move for short (reported <= 0)
        adverse_raw = (high - entry_price) if is_sell else (low - entry_price)
        adverse = sign * (adverse_raw / entry_price) * Decimal("100")
        if adverse < worst_adverse_pct:
            worst_adverse_pct = adverse

        if is_sell:
            hit_sl = stop_loss is not None and high >= stop_loss
            hit_tp = take_profit is not None and low <= take_profit
        else:
            hit_sl = stop_loss is not None and low <= stop_loss
            hit_tp = take_profit is not None and high >= take_profit

        # Conservative tie-breaker: SL wins if both hit in the same daily bar
        if hit_sl:
            ret = sign * ((stop_loss - entry_price) / entry_price) * Decimal("100")  # type: ignore[operator]
            return "SL", ret.quantize(Decimal("0.0001")), worst_adverse_pct.quantize(Decimal("0.0001"))
        if hit_tp:
            ret = sign * ((take_profit - entry_price) / entry_price) * Decimal("100")  # type: ignore[operator]
            return "TP", ret.quantize(Decimal("0.0001")), worst_adverse_pct.quantize(Decimal("0.0001"))

    ret = sign * ((last_close - entry_price) / entry_price) * Decimal("100")
    outcome = "TIME_EXPIRED" if horizon_expired else "OPEN"
    return outcome, ret.quantize(Decimal("0.0001")), worst_adverse_pct.quantize(Decimal("0.0001"))


def compute_brier_score(confidence: Decimal, outcome_success: bool) -> Decimal:
    y = Decimal("1") if outcome_success else Decimal("0")
    return ((confidence - y) ** 2).quantize(Decimal("0.000001"))


def _download_raw_bars_sync(
    symbol: str, start_date: str, end_date: str | None = None
) -> list[dict[str, Any]]:
    """Fetch unadjusted daily OHLCV (auto_adjust=False, actions=True) so dividends never distort SL/TP.

    ``end_date`` is exclusive (yfinance semantics); callers pass
    entry+horizon+1day so no post-horizon bar is ever downloaded.
    """
    df = yf.download(
        tickers=symbol,
        start=start_date,
        end=end_date,
        interval="1d",
        auto_adjust=False,
        actions=True,
        progress=False,
        threads=False,
    )
    if df is None or df.empty:
        return []
    bars: list[dict[str, Any]] = []
    if isinstance(df.columns, pd.MultiIndex):
        df = df.droplevel(1, axis=1)
    for idx, row in df.iterrows():
        if pd.isna(row.get("Low")) or pd.isna(row.get("High")) or pd.isna(row.get("Close")):
            continue
        bars.append(
            {
                "date": idx.date().isoformat() if hasattr(idx, "date") else str(idx)[:10],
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
        created = created.replace(tzinfo=timezone.utc)
    horizon_expired = now >= (created + timedelta(days=thesis.horizon_days))

    bars = bars_override
    if bars is None and thesis.yf_ticker:
        start_str = created.strftime("%Y-%m-%d")
        # yfinance end is exclusive: entry + horizon + 1 day bounds the window
        end_str = (created + timedelta(days=thesis.horizon_days + 1)).strftime("%Y-%m-%d")
        bars = await asyncio.to_thread(_download_raw_bars_sync, thesis.yf_ticker, start_str, end_str)

    outcome, realized_ret, mae_pct = evaluate_triple_barrier_on_bars(
        entry_price=Decimal(thesis.entry_price),
        stop_loss=Decimal(thesis.stop_loss) if thesis.stop_loss is not None else None,
        take_profit=Decimal(thesis.take_profit) if thesis.take_profit is not None else None,
        bars=bars or [],
        horizon_expired=horizon_expired,
        action=thesis.action,
        entry_at=created,
        horizon_days=thesis.horizon_days,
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


async def _compute_benchmark_return_pct(
    symbol: str, start_date: str, horizon_days: int | None = None
) -> Decimal:
    try:
        end_str = None
        if horizon_days is not None:
            end_str = (date.fromisoformat(start_date) + timedelta(days=horizon_days + 1)).isoformat()
        bars = await asyncio.to_thread(_download_raw_bars_sync, symbol, start_date, end_str)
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
    benchmark_cache: dict[tuple[str, str, int], Decimal] = {}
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
            cache_key = (bench_sym, start_str, thesis.horizon_days)
            if cache_key not in benchmark_cache:
                benchmark_cache[cache_key] = await _compute_benchmark_return_pct(
                    bench_sym, start_str, thesis.horizon_days
                )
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
        existing = [str(x) for x in (season.post_mortem_lessons or []) if str(x).strip()]
        if existing:
            return existing[-12:]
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

    # Keep per-closed-trade lessons recorded during the season; the season
    # summary complements them instead of wiping what the agent learned.
    existing = [str(x) for x in (season.post_mortem_lessons or []) if str(x).strip()]
    merged: list[str] = []
    for lesson in lessons + existing:
        if lesson not in merged:
            merged.append(lesson)
    db.add(
        SurvivalJournal(
            season_id=season.id,
            entry_type="post_mortem",
            summary=" | ".join(lessons),
            hud_snapshot={},
        )
    )
    await db.flush()
    return merged[:12]


_PURE_NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?$")


def csv_safe_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection (OWASP): prefix cells whose
    first non-space character is one of = + - @ (or tab/CR) with a single
    quote. Pure numbers (e.g. a negative quantity "-5") stay numeric."""
    text = "" if value is None else str(value)
    stripped = text.lstrip(" \t\r\n")
    if stripped[:1] in ("=", "+", "-", "@") and not _PURE_NUMBER_RE.match(stripped):
        return "'" + text
    if text[:1] in ("\t", "\r"):
        return "'" + text
    return text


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
                csv_safe_cell(row.created_at.isoformat()),
                csv_safe_cell(row.client_cycle_id or ""),
                csv_safe_cell(row.action),
                csv_safe_cell(row.t212_ticker or ""),
                csv_safe_cell(str(row.quantity) if row.quantity is not None else ""),
                csv_safe_cell(str(row.fill_price) if row.fill_price is not None else ""),
                csv_safe_cell(row.currency or ""),
                csv_safe_cell(str(row.fx_rate) if row.fx_rate is not None else ""),
                csv_safe_cell(str(row.fx_fee_czk) if row.fx_fee_czk is not None else ""),
                csv_safe_cell(row.status_code),
                csv_safe_cell(row.detail),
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


async def record_closed_trade_post_mortem(
    db: AsyncSession,
    season: ArenaSeason,
    *,
    t212_ticker: str,
    yf_ticker: str = "",
    sell_price: Decimal | None = None,
    reason: str = "",
) -> str | None:
    """Evaluate a just-closed position against its BUY thesis and store the
    lesson in the season post-mortem, where the next runs read it (prompt
    builder takes the latest lessons). Returns the lesson or None when
    there is no entry price to judge against."""
    thesis = (
        await db.execute(
            select(TradeThesis)
            .where(
                TradeThesis.season_id == season.id,
                TradeThesis.t212_ticker == t212_ticker,
                TradeThesis.action == "BUY",
                TradeThesis.executed.is_(True),
            )
            .order_by(desc(TradeThesis.created_at))
        )
    ).scalars().first()
    position = (
        await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.t212_ticker == t212_ticker,
            )
        )
    ).scalar_one_or_none()

    entry = None
    if position is not None and Decimal(position.avg_entry_price or 0) > 0:
        entry = Decimal(position.avg_entry_price)
    elif thesis is not None and Decimal(thesis.entry_price or 0) > 0:
        entry = Decimal(thesis.entry_price)
    if entry is None or sell_price is None or Decimal(sell_price) <= 0:
        return None
    exit_price = Decimal(sell_price)
    ret_pct = ((exit_price / entry - 1) * 100).quantize(Decimal("0.01"))
    ticker = yf_ticker or (thesis.yf_ticker if thesis else t212_ticker)
    worked = ret_pct > 0
    confidence = Decimal(thesis.confidence) if thesis else None
    held_days = None
    if thesis is not None and thesis.created_at is not None:
        created = thesis.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        held_days = max(0, (utcnow() - created).days)

    strategy = (
        getattr(position, "strategy", None)
        or getattr(thesis, "strategy", None)
        or getattr(season, "strategy", None)
        or "balanced"
    )
    verdict = "teze vyšla" if worked else "teze nevyšla"
    parts = [
        f"Post-mortem [{strategy}] {ticker}: {verdict}, výnos {ret_pct} % "
        f"(vstup {entry}, výstup {exit_price}"
        + (f", drženo {held_days} dní" if held_days is not None else "")
        + ")."
    ]
    if reason:
        parts.append(f"Důvod uzavření: {reason[:160]}")
    if thesis is not None and thesis.bull_case:
        parts.append(f"Původní bull case: {str(thesis.bull_case[0])[:160]}")
    if not worked and confidence is not None and confidence >= Decimal("0.75"):
        parts.append(
            f"Confidence byla {confidence} — příště u podobného setupu sniž jistotu "
            "nebo zpřísni vstupní podmínky."
        )
    elif worked and thesis is not None and thesis.horizon_days and held_days is not None             and held_days > thesis.horizon_days:
        parts.append("Zisk přišel až po horizontu teze — hlídej časový stop.")
    elif not worked:
        parts.append("Před dalším nákupem téhož titulu vyžaduj čerstvý katalyzátor, ne jen pokles ceny.")
    lesson = " ".join(parts)

    lessons = [str(x) for x in (season.post_mortem_lessons or []) if str(x).strip()]
    if lesson not in lessons:
        lessons.append(lesson)
    season.post_mortem_lessons = lessons[-12:]
    db.add(
        SurvivalJournal(
            season_id=season.id,
            entry_type="post_mortem",
            summary=lesson,
            hud_snapshot={"t212_ticker": t212_ticker, "return_pct": str(ret_pct),
                          "strategy": strategy},
        )
    )
    await db.flush()
    return lesson
