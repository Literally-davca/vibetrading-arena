"""Decision history, benchmark comparison and the hybrid agent diary.

History points come from persisted HUD snapshots (journal + agent runs), so
the chart shows what the arena actually recorded, not a reconstruction.
Benchmark series is buy-and-hold of the season's chosen ETF/index from the
season start, normalised to the initial budget.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AgentRun,
    ArenaSeason,
    MarketCache,
    OrderAuditLog,
    ScheduledWakeup,
    SurvivalJournal,
    VirtualPosition,
    utcnow,
)
from app.agent_economics import daily_summary_sentence, detect_anomalies
from app.db.models import QuotaUsageLog
from app.evaluator.nightly import _download_raw_bars_sync

logger = logging.getLogger(__name__)

# Benchmark choices offered in Settings (yf tickers). A custom ticker that
# passes the shape check is also accepted by the API.
BENCHMARK_CHOICES: list[dict[str, str]] = [
    {"yf_ticker": "VWCE.DE", "label": "VWCE — FTSE All-World (UCITS ETF)"},
    {"yf_ticker": "SXR8.DE", "label": "SXR8 — S&P 500 (UCITS ETF)"},
    {"yf_ticker": "EUNL.DE", "label": "EUNL — MSCI World (UCITS ETF)"},
    {"yf_ticker": "^GSPC", "label": "^GSPC — S&P 500 index"},
    {"yf_ticker": "^STOXX50E", "label": "^STOXX50E — Euro Stoxx 50 index"},
    {"yf_ticker": "SPY", "label": "SPY — SPDR S&P 500 ETF (US)"},
    {"yf_ticker": "QQQ", "label": "QQQ — Nasdaq-100 ETF (US)"},
]

RANGE_DAYS: dict[str, int | None] = {
    "all": None,
    "day": 1,
    "week": 7,
    "month": 30,
    "quarter": 91,
}
_RANGE_ALIASES = {
    "all": "all", "cele": "all", "celé": "all", "obdobi": "all", "období": "all",
    "day": "day", "den": "day", "1d": "day",
    "week": "week", "tyden": "week", "týden": "week", "1w": "week",
    "month": "month", "mesic": "month", "měsíc": "month", "1m": "month",
    "quarter": "quarter", "kvartal": "quarter", "kvartál": "quarter", "3m": "quarter",
}


def normalize_range(value: str | None) -> str:
    return _RANGE_ALIASES.get(str(value or "all").strip().lower(), "all")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _equity_from_hud(hud: Any) -> Decimal | None:
    if not isinstance(hud, dict):
        return None
    raw = hud.get("equity_czk")
    if raw is None:
        return None
    try:
        return Decimal(str(raw))
    except Exception:
        return None


async def build_history(
    db: AsyncSession,
    season: ArenaSeason,
    range_key: str = "all",
    current_equity_czk: Decimal | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Equity points + decision markers for the requested range."""
    now = now or utcnow()
    range_key = normalize_range(range_key)
    days = RANGE_DAYS[range_key]
    start = now - timedelta(days=days) if days else None

    points_by_ts: dict[datetime, Decimal] = {}
    started = _aware(season.started_at)
    points_by_ts[started] = Decimal(season.initial_budget_czk)

    journal = (
        await db.execute(
            select(SurvivalJournal)
            .where(SurvivalJournal.season_id == season.id)
            .order_by(SurvivalJournal.created_at.asc())
        )
    ).scalars().all()
    for entry in journal:
        equity = _equity_from_hud(entry.hud_snapshot)
        if equity is not None:
            points_by_ts[_aware(entry.created_at)] = equity

    runs = (
        await db.execute(
            select(AgentRun)
            .where(AgentRun.season_id == season.id)
            .order_by(AgentRun.created_at.asc())
        )
    ).scalars().all()
    markers: list[dict[str, Any]] = []
    for run in runs:
        ts = _aware(run.finished_at or run.created_at)
        snap = run.input_snapshot or {}
        equity = _equity_from_hud(snap.get("hud") if isinstance(snap, dict) else None)
        if equity is not None:
            points_by_ts.setdefault(ts, equity)
        decision = run.decision if isinstance(run.decision, dict) else None
        if decision and decision.get("action"):
            markers.append(
                {
                    "at": ts.isoformat(),
                    "action": str(decision.get("action")),
                    "yf_ticker": decision.get("yf_ticker") or "",
                    "t212_ticker": decision.get("t212_ticker") or "",
                    "reason": str(decision.get("journal_summary") or run.summary or ""),
                    "executed": bool((run.execution or {}).get("ok"))
                    if isinstance(run.execution, dict)
                    else False,
                    "provider": run.provider,
                    "model_used": run.model_used,
                    "dry_run": run.dry_run,
                    "agent_run_id": run.id,
                }
            )
    if current_equity_czk is not None:
        points_by_ts[now] = Decimal(current_equity_czk)

    ordered = sorted(points_by_ts.items())
    if start is not None:
        before = [(ts, v) for ts, v in ordered if ts < start]
        inside = [(ts, v) for ts, v in ordered if ts >= start]
        # Anchor the line at the last value before the window so a quiet
        # day still draws a line instead of a single dot.
        ordered = ([(start, before[-1][1])] if before else []) + inside
        markers = [m for m in markers if datetime.fromisoformat(m["at"]) >= start]

    points = [
        {"at": ts.isoformat(), "equity_czk": str(value)} for ts, value in ordered
    ]
    benchmark = await benchmark_series(db, season, start=start, now=now)
    return {
        "season_id": season.id,
        "range": range_key,
        "initial_budget_czk": str(season.initial_budget_czk),
        "points": points,
        "markers": markers,
        "benchmark": benchmark,
    }


async def benchmark_series(
    db: AsyncSession,
    season: ArenaSeason,
    start: datetime | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Buy-and-hold of the chosen benchmark from season start.

    Value = initial_budget * close / first_close. Unavailable data is named
    (fetch_failed / no_bars), never silently zero.
    """
    now = now or utcnow()
    ticker = (season.target_benchmark or "^GSPC").strip()
    initial = Decimal(season.initial_budget_czk)
    base: dict[str, Any] = {
        "yf_ticker": ticker,
        "available": False,
        "reason": None,
        "points": [],
        "return_pct": None,
        "value_czk": None,
        "choices": BENCHMARK_CHOICES,
    }
    start_date = _aware(season.started_at).date().isoformat()
    try:
        bars = await asyncio.to_thread(_download_raw_bars_sync, ticker, start_date, None)
    except Exception as exc:
        logger.warning("Benchmark fetch failed for %s (%s)", ticker, type(exc).__name__)
        base["reason"] = "fetch_failed"
        return base
    bars = [b for b in (bars or []) if Decimal(str(b.get("close") or 0)) > 0]
    if not bars:
        # A single cached price cannot anchor a since-start comparison.
        cached = (
            await db.execute(select(MarketCache).where(MarketCache.yf_ticker == ticker))
        ).scalar_one_or_none()
        base["reason"] = "no_bars" if cached is None else "no_history_bars"
        return base

    first_close = Decimal(str(bars[0]["close"]))
    points: list[dict[str, Any]] = []
    for bar in bars:
        close = Decimal(str(bar["close"]))
        value = (initial * close / first_close).quantize(Decimal("0.01"))
        bar_date = str(bar.get("date") or "")[:10]
        try:
            ts = datetime.combine(date.fromisoformat(bar_date), time(12, 0), tzinfo=timezone.utc)
        except ValueError:
            continue
        if start is not None and ts < start and points:
            points = [{"at": start.isoformat(), "equity_czk": str(value)}]
            continue
        points.append({"at": ts.isoformat(), "equity_czk": str(value)})
    last_close = Decimal(str(bars[-1]["close"]))
    return_pct = ((last_close / first_close - 1) * 100).quantize(Decimal("0.01"))
    base.update(
        available=True,
        points=points,
        return_pct=str(return_pct),
        value_czk=str((initial * last_close / first_close).quantize(Decimal("0.01"))),
        first_close=str(first_close),
        last_close=str(last_close),
    )
    return base


# --- Hybrid agent diary -------------------------------------------------------


async def build_diary(
    db: AsyncSession, season: ArenaSeason, day: date | None = None
) -> dict[str, Any]:
    """Deterministic diary for one day + stored model narrative if present.

    The deterministic part always exists (no model, no quota). The narrative
    is generated on demand (POST) and stored in the journal; without it the
    UI shows the deterministic version and says so.
    """
    day = day or utcnow().date()
    day_start = datetime.combine(day, time.min, tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)

    runs = (
        await db.execute(
            select(AgentRun)
            .where(
                AgentRun.season_id == season.id,
                AgentRun.created_at >= day_start,
                AgentRun.created_at < day_end,
            )
            .order_by(AgentRun.created_at.asc())
        )
    ).scalars().all()
    audits = (
        await db.execute(
            select(OrderAuditLog)
            .where(
                OrderAuditLog.season_id == season.id,
                OrderAuditLog.created_at >= day_start,
                OrderAuditLog.created_at < day_end,
            )
            .order_by(OrderAuditLog.created_at.asc())
        )
    ).scalars().all()
    positions = (
        await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id, VirtualPosition.quantity > 0
            )
        )
    ).scalars().all()
    next_wakeup = (
        await db.execute(
            select(ScheduledWakeup)
            .where(
                ScheduledWakeup.season_id == season.id,
                ScheduledWakeup.status.in_(["pending", "deferred"]),
            )
            .order_by(ScheduledWakeup.run_at_utc.asc())
        )
    ).scalars().first()
    stored = (
        await db.execute(
            select(SurvivalJournal)
            .where(
                SurvivalJournal.season_id == season.id,
                SurvivalJournal.entry_type == "diary",
                SurvivalJournal.created_at >= day_start,
                SurvivalJournal.created_at < day_end,
            )
            .order_by(desc(SurvivalJournal.created_at))
        )
    ).scalars().first()

    actions = [
        str((r.decision or {}).get("action"))
        for r in runs
        if isinstance(r.decision, dict) and (r.decision or {}).get("action")
    ]
    trades = [a for a in audits if a.action in ("BUY", "SELL", "AUTO_SL", "AUTO_TP")]
    failed = [r for r in runs if not r.ok]
    lines = [
        f"Den {day.isoformat()} — sezóna „{season.name}“.",
        f"Běhů agenta: {len(runs)}"
        + (f" (rozhodnutí: {', '.join(actions)})" if actions else "")
        + (f", z toho neúspěšných: {len(failed)}" if failed else "")
        + ".",
    ]
    if trades:
        lines.append(
            "Obchody: "
            + "; ".join(
                f"{a.action} {a.t212_ticker or ''} [{a.status_code}]" for a in trades
            )
            + "."
        )
    else:
        lines.append("Žádný obchod se dnes neuskutečnil.")
    if positions:
        lines.append(
            "Otevřené pozice: "
            + ", ".join(f"{p.yf_ticker} ({Decimal(p.quantity).normalize()})" for p in positions)
            + "."
        )
    else:
        lines.append("Bez otevřených pozic — kapitál je v hotovosti.")
    last_summary = next((r.summary for r in reversed(runs) if r.summary), "")
    if last_summary:
        lines.append(f"Poslední rozhodnutí: {last_summary}")
    if next_wakeup is not None:
        focus = f" Zaměření: {next_wakeup.focus}" if next_wakeup.focus else ""
        lines.append(
            f"Další naplánovaná kontrola: {_aware(next_wakeup.run_at_utc).strftime('%d.%m.%Y %H:%M')} UTC.{focus}"
        )
    else:
        lines.append("Žádná další kontrola není naplánovaná.")
    if season.post_mortem_lessons:
        lines.append(f"Poslední post-mortem poučení: {season.post_mortem_lessons[-1]}")

    narrative = None
    narrative_meta: dict[str, Any] = {}
    if stored is not None and isinstance(stored.hud_snapshot, dict):
        narrative = stored.hud_snapshot.get("narrative") or None
        narrative_meta = {
            "provider": stored.hud_snapshot.get("narrative_provider"),
            "model_used": stored.hud_snapshot.get("narrative_model"),
            "generated_at": stored.created_at.isoformat(),
        }
    cost_rows = list(
        (
            await db.execute(
                select(QuotaUsageLog).where(
                    QuotaUsageLog.season_id == season.id,
                    QuotaUsageLog.created_at >= day_start,
                    QuotaUsageLog.created_at < day_end,
                )
            )
        ).scalars().all()
    )
    anomalies = detect_anomalies(
        runs=list(runs), orders=list(audits), cost_rows=cost_rows,
        season_active=False,
    )
    return {
        "season_id": season.id,
        "date": day.isoformat(),
        "daily_summary_sentence": daily_summary_sentence(
            season_name=season.name,
            day_runs=list(runs),
            day_orders=list(audits),
            day_cost_czk=sum(
                (Decimal(r.cost_czk) for r in cost_rows if r.cost_czk is not None),
                Decimal("0"),
            ),
            unknown_cost_calls=sum(1 for r in cost_rows if r.cost_usd is None),
            pnl_czk=None,
            anomalies=anomalies,
        ),
        "anomalies": anomalies,
        "deterministic": "\n".join(lines),
        "narrative": narrative,
        "narrative_meta": narrative_meta,
        "hybrid": narrative is not None,
        "runs": len(runs),
        "trades": len(trades),
        "failed_runs": len(failed),
        "open_positions": [p.yf_ticker for p in positions],
        "next_wakeup_at": _aware(next_wakeup.run_at_utc).isoformat() if next_wakeup else None,
        "next_wakeup_focus": next_wakeup.focus if next_wakeup else "",
    }
