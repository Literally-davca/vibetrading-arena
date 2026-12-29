from __future__ import annotations

import asyncio
import logging
from dataclasses import replace as _dc_replace
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import desc, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    AccountMode,
    AgentRun,
    ArenaSeason,
    BlacklistInstrument,
    MarketCache,
    Monitor,
    Notification,
    OrderAuditLog,
    PollTier,
    PromptProposal,
    PromptVersion,
    QuotaUsageLog,
    ScheduledWakeup,
    SeasonStatus,
    SurvivalJournal,
    TradeThesis,
    VirtualCashBalance,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.db.session import get_engine, get_session_factory
from app.evaluator.nightly import (
    generate_post_mortem_lessons,
    record_closed_trade_post_mortem,
    run_nightly_evaluation_and_retention,
)
from app.agent_economics import (
    daily_summary_sentence,
    detect_anomalies,
    season_economy,
)
from app.final_evaluation import finish_season
from app.llm_router.router import LLMRouter, RouterRunResult
from app.market_data.worker import (
    collect_active_global_tickers,
    fetch_and_cache_batch,
    fetch_rss_headlines,
    get_fx_rate_to_czk,
)
from app.portfolio_policy import (
    compare_positions,
    deployable_cash_czk,
    max_position_czk,
    position_weight_pct,
    resolve_sell_quantity,
    target_weights as suggested_target_weights,
    tranche_amount,
)
from app.mcp_server.server import issue_scoped_mcp_token
from app.notifications.dispatcher import notify_event, send_notification
from app.observability import log_event, record_event, text_fingerprint
from app.prompts.builder import build_hygienic_context, ensure_default_prompt_version
from app.rate_limiter.admission import AdmissionController
from app.risk_policy import (
    CASH_RESERVE_FRACTION,
    derive_risk_profile,
    profile_for,
    effective_max_position_pct,
    effective_max_risk_per_trade_pct,
)
from app.strategy import (
    liquidity_warning,
    normalize_strategy,
    recommended_position_czk,
    sharp_move_pct,
    strategy_attribution,
    strategy_label_cs,
    trailing_stop_update,
    volatility_pct,
)
from app.t212_guard.guard import T212Guard, detect_overnight_split_gap
from app.ticker_policy import (
    MAX_BLACKLIST_PROPOSALS_PER_CYCLE,
    MAX_TRACK_PROPOSALS_PER_CYCLE,
    add_blacklist_entry,
    add_tracked_ticker,
    blacklist_keys,
    season_blacklist,
)
from app.t212_guard.reconciler import reconcile_pending_orders

logger = logging.getLogger(__name__)

SCHEDULER_ADVISORY_LOCK_KEY = 847291042  # Constant 32-bit key for pg_advisory_lock

_scheduler_state: dict[str, Any] = {
    "running": False,
    "last_heartbeat_at": None,
    "advisory_lock_acquired": False,
    "started_at": None,
    "last_catch_up_at": None,
    "last_catch_up_wakeups": 0,
}


def get_scheduler_health() -> dict[str, Any]:
    def iso(value: Any) -> Any:
        return value.isoformat() if isinstance(value, datetime) else value

    return {
        "running": _scheduler_state["running"],
        "last_heartbeat_at": iso(_scheduler_state["last_heartbeat_at"]),
        "advisory_lock_acquired": _scheduler_state["advisory_lock_acquired"],
        "started_at": iso(_scheduler_state["started_at"]),
        "last_catch_up_at": iso(_scheduler_state["last_catch_up_at"]),
        "last_catch_up_wakeups": _scheduler_state["last_catch_up_wakeups"],
    }


# --- Retry / backoff policy (bootstrap, wakeups, auto SL/TP) -----------------
MAX_RUN_ATTEMPTS = 8
AUTO_SELL_NOTIFY_AFTER_FAILURES = 3
# A wakeup is a catch-up when it starts materially after its planned time
# (normal scheduler tick jitter is one minute).
CATCH_UP_THRESHOLD_SECONDS = 120
# A claimed wakeup whose worker vanished (deploy/crash) becomes runnable
# again after this long. Model calls are capped well below this in normal
# operation; deterministic trade ids make a recovered run idempotent.
STALE_RUNNING_WAKEUP_MINUTES = 20
_ATTEMPT_RE = re.compile(r"\[attempt=(\d+)\]")
_AUTO_SELL_FAILURES_RE = re.compile(r"\[auto_sell_failures=(\d+)\]")


def backoff_minutes(attempt: int) -> int:
    """Exponential backoff: 5, 10, 20, ... capped at 6 hours."""
    return min(360, 5 * (2 ** max(0, attempt - 1)))


def _attempt_from_note(note: str | None) -> int:
    m = _ATTEMPT_RE.search(note or "")
    return int(m.group(1)) if m else 0


def _note_with_attempt(note: str | None, attempt: int) -> str:
    base = _ATTEMPT_RE.sub("", note or "").strip()
    return f"{base} [attempt={attempt}]".strip()


def _aware_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def wakeup_scheduling_metadata(
    wakeups: list[ScheduledWakeup],
    now: datetime,
    primary_id: str | None = None,
) -> dict[str, Any]:
    """Describe planned vs actual start for logs, UI and the model prompt."""

    if not wakeups:
        return {"catch_up": False, "overdue_seconds": 0, "coalesced_wakeup_ids": []}
    planned = [_aware_utc(w.run_at_utc) for w in wakeups]
    primary_id = primary_id or wakeups[-1].id
    earliest = min(planned)
    latest = max(planned)
    overdue = max(0, int((now - earliest).total_seconds()))
    return {
        "wakeup_ids": [w.id for w in wakeups],
        "scheduled_for_utc": earliest.isoformat(),
        "latest_scheduled_for_utc": latest.isoformat(),
        "started_at_utc": now.isoformat(),
        "overdue_seconds": overdue,
        "catch_up": overdue > CATCH_UP_THRESHOLD_SECONDS,
        "primary_wakeup_id": primary_id,
        "coalesced_wakeup_ids": [w.id for w in wakeups if w.id != primary_id],
        "coalesced_count": max(0, len(wakeups) - 1),
    }


def merge_wakeup_focus(wakeups: list[ScheduledWakeup]) -> str:
    """Combine the focus of coalesced wakeups without losing any check."""
    items: list[str] = []
    seen: set[str] = set()
    seen_notes: set[str] = set()
    for wakeup in wakeups:
        focus = str(getattr(wakeup, "focus", "") or "").strip()
        note = str(getattr(wakeup, "context_note", "") or "").strip()
        # Internal retry markers are operational metadata, not a check focus.
        note = re.sub(r"\s*\[attempt=\d+\]\s*$", "", note).strip()
        if focus and note and note.lower() not in focus.lower() and note not in seen_notes:
            seen_notes.add(note)
            item = f"{focus} (kontext: {note})"
        else:
            item = focus or note
        if item and item not in seen:
            seen.add(item)
            items.append(item)
    if len(items) <= 1:
        return items[0] if items else ""
    return "\n".join(f"- {item}" for item in items)


async def recover_stale_running_wakeups(
    db: AsyncSession, now: datetime | None = None
) -> int:
    """Return wakeups claimed by a vanished worker to the runnable queue."""

    now = now or utcnow()
    cutoff = now - timedelta(minutes=STALE_RUNNING_WAKEUP_MINUTES)
    rows = list(
        (
            await db.execute(
                select(ScheduledWakeup).where(ScheduledWakeup.status == "running")
            )
        )
        .scalars()
        .all()
    )
    recovered = 0
    for wakeup in rows:
        claimed_at = wakeup.last_attempt_at
        if claimed_at is not None and _aware_utc(claimed_at) > cutoff:
            continue
        attempt = _attempt_from_note(wakeup.context_note) + 1
        wakeup.context_note = _note_with_attempt(wakeup.context_note, attempt)
        wakeup.status = "deferred"
        wakeup.run_at_utc = now
        recovered += 1
        log_event(
            logger,
            "WAKEUP_RECOVERED",
            "warning",
            wakeup_id=wakeup.id,
            season_id=wakeup.season_id,
            user_id=wakeup.user_id,
            claimed_at_utc=_aware_utc(claimed_at).isoformat() if claimed_at else None,
            attempt=attempt,
            focus=wakeup.focus or None,
            reason="claimed wakeup had no finishing worker; scheduled for catch-up",
        )
    if recovered:
        await db.commit()
    return recovered


STALE_RUNNING_AGENT_RUN_MINUTES = 30


async def recover_stale_running_agent_runs(
    db: AsyncSession, now: datetime | None = None
) -> int:
    """Close live-run rows whose worker vanished (deploy/crash mid-run).

    A run row is created with status="running" so the UI can watch it live;
    if the process dies before the final update, the row would otherwise
    claim "běží" forever. After the stale window it is closed as
    interrupted with a named reason.
    """

    now = now or utcnow()
    cutoff = now - timedelta(minutes=STALE_RUNNING_AGENT_RUN_MINUTES)
    rows = list(
        (
            await db.execute(
                select(AgentRun).where(AgentRun.status == "running")
            )
        )
        .scalars()
        .all()
    )
    recovered = 0
    for run in rows:
        started = run.started_at or run.created_at
        if started is not None and _aware_utc(started) > cutoff:
            continue
        run.status = "interrupted"
        run.ok = False
        run.error = run.error or "Běh byl přerušen (restart nebo pád serveru během kontroly)."
        run.summary = run.summary or run.error
        run.finished_at = now
        recovered += 1
        log_event(
            logger,
            "AGENT_RUN_INTERRUPTED",
            "warning",
            agent_run_id=run.id,
            season_id=run.season_id,
            user_id=run.user_id,
            reason="running agent run had no finishing worker",
        )
    if recovered:
        await db.commit()
    return recovered


async def notify_once(
    db: AsyncSession,
    user_id: str,
    title: str,
    message: str,
    level: str = "warning",
    window_hours: int = 24,
) -> bool:
    """Send a notification unless an identical title was sent recently."""
    recent = await db.execute(
        select(Notification.id).where(
            Notification.user_id == user_id,
            Notification.title == title,
            Notification.created_at >= utcnow() - timedelta(hours=window_hours),
        )
    )
    if recent.scalar_one_or_none() is not None:
        return False
    await send_notification(db, user_id=user_id, level=level, title=title, message=message)  # type: ignore[arg-type]
    return True


async def defer_wakeup_with_backoff(
    db: AsyncSession, wakeup: ScheduledWakeup, now: datetime, reason: str
) -> bool:
    """Reschedule a failed wakeup with exponential backoff.

    Returns False when the attempt budget is exhausted (wakeup cancelled and
    the user notified once) so a permanently failing run cannot loop forever.
    """
    attempt = _attempt_from_note(wakeup.context_note) + 1
    wakeup.context_note = _note_with_attempt(wakeup.context_note, attempt)
    if attempt > MAX_RUN_ATTEMPTS:
        wakeup.status = "cancelled"
        log_event(
            logger,
            "WAKEUP_CANCELLED",
            "error",
            wakeup_id=wakeup.id,
            season_id=wakeup.season_id,
            user_id=wakeup.user_id,
            attempt=attempt,
            focus=wakeup.focus or None,
            detail=reason,
            reason="attempt budget exhausted",
        )
        await notify_once(
            db,
            wakeup.user_id,
            "AI běh opakovaně selhává — automatické pokusy zastaveny",
            f"Wakeup pro sezónu {wakeup.season_id} selhal {attempt - 1}x ({reason}). "
            "Další automatické pokusy byly zastaveny; ochranné SL/TP běží dál za 0 tokenů.",
            level="critical",
        )
        return False
    wakeup.status = "deferred"
    wakeup.run_at_utc = now + timedelta(minutes=backoff_minutes(attempt))
    log_event(
        logger,
        "WAKEUP_DEFERRED",
        "deferred",
        wakeup_id=wakeup.id,
        season_id=wakeup.season_id,
        user_id=wakeup.user_id,
        attempt=attempt,
        retry_in_minutes=backoff_minutes(attempt),
        retry_at_utc=wakeup.run_at_utc.isoformat(),
        focus=wakeup.focus or None,
        detail=reason,
    )
    return True


def _auto_sell_failures(mon: Monitor) -> int:
    m = _AUTO_SELL_FAILURES_RE.search(mon.reason or "")
    return int(m.group(1)) if m else 0


def _set_auto_sell_failures(mon: Monitor, failures: int) -> None:
    base = _AUTO_SELL_FAILURES_RE.sub("", mon.reason or "").strip()
    mon.reason = f"{base} [auto_sell_failures={failures}]".strip() if failures else base


async def build_season_hud(db: AsyncSession, season: ArenaSeason) -> dict[str, Any]:
    guard = T212Guard()
    now = utcnow()
    ends = season.ends_at if season.ends_at.tzinfo else season.ends_at.replace(tzinfo=timezone.utc)
    started = season.started_at if season.started_at.tzinfo else season.started_at.replace(tzinfo=timezone.utc)
    days_elapsed = max(0, (now - started).days)
    days_remaining = max(0, (ends - now).days)

    equity_czk = await guard.compute_total_equity_czk(db, season)
    budget_state = await guard.compute_loss_budget_state(db, season, equity_czk)
    risk_profile, risk_derivation = derive_risk_profile(
        season, budget_state, days_remaining=days_remaining, duration_days=season.duration_days
    )
    initial = Decimal(season.initial_budget_czk)
    pnl_czk = equity_czk - initial
    pnl_pct = ((pnl_czk / initial) * Decimal("100")).quantize(Decimal("0.01")) if initial > 0 else Decimal("0")

    cash_res = await db.execute(
        select(VirtualCashBalance).where(VirtualCashBalance.season_id == season.id)
    )
    cash_pockets = [
        {
            "currency": c.currency,
            "amount": str(c.amount),
            "reserved_amount": str(c.reserved_amount),
            "free": str(Decimal(c.amount) - Decimal(c.reserved_amount)),
        }
        for c in cash_res.scalars().all()
    ]

    pos_res = await db.execute(
        select(VirtualPosition).where(
            VirtualPosition.season_id == season.id,
            VirtualPosition.quantity > 0,
        )
    )
    # Patch 9 portfolio view: value/weight/headroom per position,
    # latest thesis confidence, suggested target weight (confidence +
    # stop-distance risk, cap 60 %), and invested vs idle cash. The
    # agent compares positions from exactly these numbers pre-BUY and
    # the UI shows the same table — state must not lie.
    held_positions = list(pos_res.scalars().all())
    confidence_by_t212: dict[str, float] = {}
    if held_positions:
        thesis_rows = (
            await db.execute(
                select(TradeThesis)
                .where(TradeThesis.season_id == season.id)
                .order_by(desc(TradeThesis.created_at))
                .limit(200)
            )
        ).scalars().all()
        for th in thesis_rows:
            if th.t212_ticker and th.t212_ticker not in confidence_by_t212:
                confidence_by_t212[th.t212_ticker] = float(th.confidence or 0.5)
    cap_czk = max_position_czk(
        initial_budget_czk=initial,
        equity_czk=equity_czk,
        cap_pct=effective_max_position_pct(season, risk_profile),
    )
    raw_positions = []
    for p in held_positions:
        mc_res = await db.execute(select(MarketCache).where(MarketCache.yf_ticker == p.yf_ticker))
        mc = mc_res.scalar_one_or_none()
        cur_price = Decimal(mc.price) if mc else Decimal(p.avg_entry_price)
        fx = await get_fx_rate_to_czk(db, p.currency)
        value_czk = (Decimal(p.quantity) * cur_price * fx).quantize(Decimal("0.01"))
        entry = Decimal(p.avg_entry_price or 0)
        pnl_pct = (
            ((cur_price - entry) / entry * Decimal("100")).quantize(Decimal("0.01"))
            if entry > 0 else None
        )
        sl_distance_pct = (
            ((cur_price - Decimal(p.stop_loss)) / cur_price * Decimal("100")).quantize(Decimal("0.01"))
            if p.stop_loss is not None and cur_price > 0 else None
        )
        raw_positions.append(
            {
                "t212_ticker": p.t212_ticker,
                "yf_ticker": p.yf_ticker,
                "quantity": str(p.quantity),
                "avg_entry_price": str(p.avg_entry_price),
                "current_price": str(cur_price),
                "currency": p.currency,
                "strategy": normalize_strategy(getattr(p, "strategy", None)),
                "highest_price": str(p.highest_price) if getattr(p, "highest_price", None) is not None else None,
                "stop_loss": str(p.stop_loss) if p.stop_loss is not None else None,
                "take_profit": str(p.take_profit) if p.take_profit is not None else None,
                "value_czk": str(value_czk),
                "weight_pct": str(position_weight_pct(value_czk, equity_czk)),
                "weight_pct_of_budget": str(position_weight_pct(value_czk, initial)),
                "unrealized_pnl_pct": str(pnl_pct) if pnl_pct is not None else None,
                "unrealized_pnl_czk": str(
                    (Decimal(p.quantity) * (cur_price - entry) * fx).quantize(Decimal("0.01"))
                ),
                "confidence": confidence_by_t212.get(p.t212_ticker),
                "sl_distance_pct": str(sl_distance_pct) if sl_distance_pct is not None else None,
                "max_position_czk": str(cap_czk),
                "headroom_czk": str(max(Decimal("0"), cap_czk - value_czk).quantize(Decimal("0.01"))),
            }
        )
    suggested = {
        row["t212_ticker"]: row["target_weight_pct"]
        for row in suggested_target_weights(
            [
                {
                    "t212_ticker": r["t212_ticker"],
                    "yf_ticker": r["yf_ticker"],
                    "confidence": r["confidence"] if r["confidence"] is not None else 0.5,
                    "risk_pct": r["sl_distance_pct"] or "5",
                }
                for r in raw_positions
            ]
        )
    }
    positions = [
        {**r, "suggested_target_weight_pct": suggested.get(r["t212_ticker"])}
        for r in raw_positions
    ]
    invested_czk = sum((Decimal(r["value_czk"]) for r in positions), Decimal("0"))
    free_cash_czk = Decimal("0")
    for pocket in cash_pockets:
        free_cash_czk += Decimal(pocket["free"]) * await get_fx_rate_to_czk(
            db, pocket["currency"]
        )
    free_cash_czk = free_cash_czk.quantize(Decimal("0.01"))
    reserve_czk = (initial * CASH_RESERVE_FRACTION).quantize(Decimal("0.01"))
    portfolio = {
        "invested_czk": str(invested_czk.quantize(Decimal("0.01"))),
        "invested_pct": str(position_weight_pct(invested_czk, equity_czk)),
        "free_cash_czk": str(free_cash_czk),
        "free_cash_pct": str(position_weight_pct(free_cash_czk, equity_czk)),
        "cash_reserve_czk": str(reserve_czk),
        "deployable_cash_czk": str(deployable_cash_czk(free_cash_czk, reserve_czk)),
        "max_position_czk": str(cap_czk),
        "max_position_pct_of_budget": "60",
        "position_comparison": compare_positions(positions),
        "suggested_target_weights": [
            {
                "t212_ticker": r["t212_ticker"],
                "yf_ticker": r["yf_ticker"],
                "target_weight_pct": r["suggested_target_weight_pct"],
                "confidence": r["confidence"],
            }
            for r in positions
        ],
    }

    pm_res = await db.execute(
        select(SurvivalJournal).where(
            SurvivalJournal.season_id == season.id,
            SurvivalJournal.entry_type == "post_mortem",
        )
    )
    attribution = strategy_attribution(
        [{"hud_snapshot": e.hud_snapshot or {}} for e in pm_res.scalars().all()]
    )
    economy = await season_economy(db, season, equity_czk=equity_czk)
    econ_assessment = economy["assessment"]

    return {
        "strategy": normalize_strategy(getattr(season, "strategy", None)),
        "strategy_label": strategy_label_cs(getattr(season, "strategy", None)),
        "scanner_enabled": bool(getattr(season, "scanner_enabled", True)),
        "scanner_threshold_pct": str(getattr(season, "scanner_threshold_pct", "2.0")),
        "scanner_cooldown_minutes": int(getattr(season, "scanner_cooldown_minutes", 60) or 60),
        "trailing_enabled": bool(getattr(season, "trailing_enabled", True)),
        "trailing_pct": str(getattr(season, "trailing_pct", "5.0")),
        "trailing_activation_pct": str(getattr(season, "trailing_activation_pct", "3.0")),
        "strategy_attribution": attribution,
        "season_id": season.id,
        "season_name": season.name,
        "season_number": season.season_number,
        "mode": season.mode,
        "status": season.status,
        "autopilot_enabled": season.autopilot_enabled,
        "duration_days": season.duration_days,
        "day_current": min(season.duration_days, days_elapsed + 1),
        "days_remaining": days_remaining,
        "initial_budget_czk": str(initial),
        "equity_czk": str(equity_czk),
        "pnl_czk": str(pnl_czk),
        "pnl_pct": str(pnl_pct),
        "target_benchmark": season.target_benchmark,
        "benchmark_ticker": season.target_benchmark,
        "preferred_provider": getattr(season, "preferred_provider", "auto") or "auto",
        "preferred_model": getattr(season, "preferred_model", "") or "",
        "post_mortem_lessons": list(season.post_mortem_lessons or []),
        "target_min_return_pct": str(season.target_min_return_pct),
        "max_drawdown_pct": str(season.max_drawdown_pct),
        "risk_appetite": risk_profile.appetite,
        "risk_appetite_setting": season.risk_appetite or "auto",
        "risk_appetite_label": risk_profile.label_cs,
        "risk_derivation": risk_derivation,
        "min_buy_confidence": risk_profile.min_buy_confidence,
        "effective_max_position_pct": str(effective_max_position_pct(season, risk_profile)),
        "effective_max_risk_per_trade_pct": str(effective_max_risk_per_trade_pct(season, risk_profile)),
        **budget_state.as_dict(),
        "cash_pockets": cash_pockets,
        "positions": positions,
        "portfolio": portfolio,
        # Model-run cost: separate report item / season goal (patch 6).
        "model_cost_known_czk": economy["costs"]["known_cost_czk"],
        "model_cost_known_usd": economy["costs"]["known_cost_usd"],
        "model_cost_unknown_calls": economy["costs"]["unknown_cost_calls"],
        "model_cost_free_calls": economy["costs"]["free_calls"],
        "model_cost_calls": economy["costs"]["calls"],
        "net_after_model_cost_czk": econ_assessment["net_after_model_cost_czk"],
        "cost_coverage_ratio": econ_assessment["coverage_ratio"],
        "economy_level": econ_assessment["level"],
        "economy_reason_cs": econ_assessment["reason_cs"],
        "economy_confidence_bonus": econ_assessment["confidence_bonus"],
        "economy_min_routine_run_interval_hours": econ_assessment[
            "min_routine_run_interval_hours"
        ],
    }



async def _resolve_sell_quantity(db, season, *, t212_ticker, sell_quantity=None,
                                 sell_pct=None, sell_amount_czk=None,
                                 sell_all=False):
    """Held quantity + price/FX -> (quantity, how, error) for a sell leg."""
    pos = (
        await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.t212_ticker == t212_ticker,
            )
        )
    ).scalar_one_or_none()
    if pos is None or Decimal(pos.quantity or 0) <= 0:
        return None, "", f"Pozice {t212_ticker} není držená, není co prodat."
    mc = (
        await db.execute(select(MarketCache).where(MarketCache.yf_ticker == pos.yf_ticker))
    ).scalar_one_or_none()
    price = Decimal(mc.price) if mc is not None else Decimal(pos.avg_entry_price or 0)
    fx = await get_fx_rate_to_czk(db, pos.currency)
    qty, how = resolve_sell_quantity(
        held_quantity=pos.quantity,
        sell_quantity=sell_quantity,
        sell_pct=sell_pct,
        sell_amount_czk=sell_amount_czk,
        sell_all=sell_all,
        price=price,
        fx_rate=fx,
    )
    if qty is None or qty <= 0:
        return None, "", how
    return qty, how, ""


async def _apply_stop_loss_update(db, season, dec, record) -> dict[str, Any] | None:
    """Agent-proposed stop raise (patch 9): only up, only below price."""
    update = getattr(dec, "stop_loss_update", None)
    if not isinstance(update, dict) or not update.get("stop_loss"):
        return None
    t212_ticker = str(update.get("t212_ticker") or dec.t212_ticker or "")
    pos = (
        await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.t212_ticker == t212_ticker,
                VirtualPosition.quantity > 0,
            )
        )
    ).scalar_one_or_none()
    if pos is None:
        result = {"ok": False, "status_code": "SL_UPDATE_REJECTED",
                  "detail": f"Stop-loss update: pozice {t212_ticker} není držená."}
        record("STOP_LOSS_UPDATE", "warning", **result)
        return result
    new_stop = Decimal(str(update["stop_loss"]))
    mc = (
        await db.execute(select(MarketCache).where(MarketCache.yf_ticker == pos.yf_ticker))
    ).scalar_one_or_none()
    price = Decimal(mc.price) if mc is not None else None
    old_stop = Decimal(pos.stop_loss) if pos.stop_loss is not None else None
    if old_stop is not None and new_stop <= old_stop:
        result = {"ok": False, "status_code": "SL_UPDATE_REJECTED",
                  "detail": (f"Stop-loss se nikdy nesnižuje: návrh {new_stop} "
                             f"<= současný {old_stop} ({t212_ticker}).")}
        record("STOP_LOSS_UPDATE", "warning", **result)
        return result
    if price is not None and new_stop >= price:
        result = {"ok": False, "status_code": "SL_UPDATE_REJECTED",
                  "detail": (f"Navržený stop-loss {new_stop} není pod aktuální "
                             f"cenou {price} ({t212_ticker}).")}
        record("STOP_LOSS_UPDATE", "warning", **result)
        return result
    pos.stop_loss = new_stop
    mon = (
        await db.execute(
            select(Monitor).where(
                Monitor.season_id == season.id,
                Monitor.t212_ticker == t212_ticker,
                Monitor.condition == "auto_sl",
                Monitor.is_active.is_(True),
            )
        )
    ).scalars().first()
    if mon is not None:
        mon.threshold = new_stop
    reason = str(update.get("reason") or "")
    detail = f"Ochrana zisku: stop-loss {old_stop} -> {new_stop} ({t212_ticker}). {reason}".strip()
    db.add(OrderAuditLog(
        user_id=season.user_id, season_id=season.id, action="SL_UPDATE",
        t212_ticker=t212_ticker, fill_price=price,
        status_code="STOP_LOSS_RAISED", detail=detail,
    ))
    await db.flush()
    result = {"ok": True, "status_code": "STOP_LOSS_RAISED", "detail": detail}
    record("STOP_LOSS_UPDATE", "ok", **result)
    return result


async def _after_execution_hooks(db, season, dec, execution_result, record) -> None:
    """Post-mortem on position close + trade/loss-budget notifications.

    Never breaks the cycle: failures are logged by type only.
    """
    try:
        if execution_result and execution_result.get("status_code") == "LOSS_BUDGET_EXHAUSTED":
            await notify_event(
                db, season.user_id, "loss_budget",
                f"Rozpočet na ztrátu vyčerpán — {season.name}",
                str(execution_result.get("detail") or "Nové nákupy jsou blokované."),
                level="warning",
            )
            record("LOSS_BUDGET_EXHAUSTED_NOTIFIED", "warning", detail=execution_result.get("detail"))
        if execution_result and execution_result.get("ok") and dec.action in ("BUY", "SELL"):
            lesson = None
            if dec.action == "SELL":
                pos = (
                    await db.execute(
                        select(VirtualPosition).where(
                            VirtualPosition.season_id == season.id,
                            VirtualPosition.t212_ticker == dec.t212_ticker,
                        )
                    )
                ).scalar_one_or_none()
                if pos is None or Decimal(pos.quantity or 0) <= 0:
                    audit = (
                        await db.execute(
                            select(OrderAuditLog)
                            .where(
                                OrderAuditLog.season_id == season.id,
                                OrderAuditLog.action == "SELL",
                                OrderAuditLog.t212_ticker == dec.t212_ticker,
                            )
                            .order_by(OrderAuditLog.created_at.desc())
                        )
                    ).scalars().first()
                    lesson = await record_closed_trade_post_mortem(
                        db, season,
                        t212_ticker=dec.t212_ticker,
                        yf_ticker=dec.yf_ticker,
                        sell_price=audit.fill_price if audit else None,
                        reason=dec.journal_summary or "agent SELL",
                    )
                    if lesson:
                        record("POST_MORTEM_RECORDED", detail=lesson)
            await notify_event(
                db, season.user_id, "trade",
                f"{dec.action} {dec.yf_ticker or dec.t212_ticker} — {season.name}",
                (dec.journal_summary or execution_result.get("detail") or "")
                + (f" {lesson}" if lesson else ""),
            )
        await db.commit()
    except Exception as exc:
        logger.warning("after-execution hooks failed (%s)", type(exc).__name__)
        await db.rollback()


def _economy_adjusted_profile(hud: dict[str, Any]):
    """Risk profile with the economy confidence bonus applied.

    Only the BUY confidence threshold rises when the agent long-term does
    not cover its run cost; position sizing / risk ceilings are untouched
    (David's rule, patch 6).
    """
    profile = profile_for(hud.get("risk_appetite"))
    bonus = float(hud.get("economy_confidence_bonus") or 0)
    if bonus <= 0:
        return profile
    return _dc_replace(
        profile, min_buy_confidence=min(0.85, profile.min_buy_confidence + bonus)
    )


async def _persist_prompt_proposal(db, season, dec, prompt_tag: str, record) -> None:
    """Store an agent prompt proposal for owner approval (never applied)."""
    proposal = getattr(dec, "prompt_proposal", None)
    if not isinstance(proposal, dict):
        return
    reason = str(proposal.get("reason") or "").strip()[:2000]
    change = str(
        proposal.get("suggested_change") or proposal.get("change") or ""
    ).strip()[:8000]
    full = str(proposal.get("proposed_system_prompt") or "").strip()[:20000]
    if not reason or not (change or full):
        record("PROMPT_PROPOSAL_REJECTED", "warning",
               detail="Návrh promptu bez důvodu nebo konkrétní změny se neukládá.")
        return
    pending = (
        await db.execute(
            select(PromptProposal).where(
                PromptProposal.season_id == season.id,
                PromptProposal.status == "pending",
            )
        )
    ).scalars().first()
    if pending is not None:
        record("PROMPT_PROPOSAL_REJECTED", "warning",
               detail="Už čeká neschválený návrh promptu; další se neukládá, dokud o něm nerozhodneš.")
        return
    row = PromptProposal(
        user_id=season.user_id,
        season_id=season.id,
        parent_version_tag=prompt_tag,
        title=str(proposal.get("title") or "Návrh úpravy promptu od agenta")[:200],
        reason=reason,
        suggested_change=change,
        proposed_system_prompt=full,
        source="agent_run",
        status="pending",
    )
    db.add(row)
    await db.flush()
    record("PROMPT_PROPOSAL_CREATED", proposal_id=row.id, detail=reason)
    await notify_event(
        db, season.user_id, "prompt_proposal",
        f"Agent navrhuje úpravu promptu — {season.name}",
        f"{reason} Návrh čeká na tvé schválení v Přehledu (Cena běhů a prompty); "
        "sám se neuplatní.",
    )


async def _check_anomalies_and_notify(db, season, record=None) -> list[dict[str, Any]]:
    """Deterministic unusual-behaviour check; notify once per code/day."""
    runs = list(
        (
            await db.execute(
                select(AgentRun)
                .where(AgentRun.season_id == season.id)
                .order_by(AgentRun.created_at.desc())
                .limit(60)
            )
        ).scalars().all()
    )
    orders = list(
        (
            await db.execute(
                select(OrderAuditLog)
                .where(OrderAuditLog.season_id == season.id)
                .order_by(OrderAuditLog.created_at.desc())
                .limit(100)
            )
        ).scalars().all()
    )
    costs = list(
        (
            await db.execute(
                select(QuotaUsageLog).where(QuotaUsageLog.season_id == season.id)
            )
        ).scalars().all()
    )
    anomalies = detect_anomalies(
        runs=runs, orders=orders, cost_rows=costs,
        season_active=season.status == SeasonStatus.ACTIVE.value,
    )
    today = utcnow().date().isoformat()
    for anomaly in anomalies:
        title = f"Neobvyklé chování agenta — {season.name}: {anomaly['title_cs']} ({today})"
        recent = await db.execute(
            select(Notification.id).where(
                Notification.user_id == season.user_id,
                Notification.title == title,
                Notification.created_at >= utcnow() - timedelta(hours=24),
            )
        )
        sent = False
        if recent.scalar_one_or_none() is None:
            result = await notify_event(
                db, season.user_id, "anomaly", title, anomaly["detail_cs"],
                level="warning" if anomaly["severity"] == "warning" else "info",
            )
            sent = bool(result.get("sent"))
        if record is not None:
            record("AGENT_ANOMALY", "warning" if anomaly["severity"] == "warning" else "ok",
                   code=anomaly["code"], detail=anomaly["detail_cs"], notified=sent)
    return anomalies


async def run_agent_cycle(
    db: AsyncSession,
    season: ArenaSeason,
    is_bootstrap: bool = False,
    priority: str = "routine",
    dry_run: bool = False,
    trigger_reason: str = "scheduled",
    focus: str = "",
    scheduling: dict[str, Any] | None = None,
    run_id: str | None = None,
    manual: bool = False,
    quota_override: bool = False,
) -> dict[str, Any]:
    """Run one cycle while persisting a live "running" AgentRun row.

    The row is created before the cycle starts and its event timeline is
    flushed about once a second from a side session, so the UI can show
    Myšlení agenta in realtime (provider selection, model call started,
    grounding, execution) instead of only after the run finishes. The
    final update reuses the same row; a crash leaves it "running" for
    recover_stale_running_agent_runs to close as interrupted.
    """
    events: list[dict[str, Any]] = []
    live_run = AgentRun(
        user_id=season.user_id,
        season_id=season.id,
        trigger_reason=trigger_reason[:64],
        focus=focus,
        dry_run=dry_run,
        ok=False,
        deferred=False,
        status="running",
        summary="Běží…",
        events=[],
        started_at=utcnow(),
    )
    db.add(live_run)
    await db.commit()
    await db.refresh(live_run)
    live_run_id = live_run.id
    bind = db.bind

    async def _flush_live_events() -> None:
        flushed = 0
        factory = async_sessionmaker(
            bind=bind, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        while True:
            await asyncio.sleep(1.0)
            if len(events) == flushed:
                continue
            snapshot = list(events)
            flushed = len(snapshot)
            provider = next(
                (str(e["provider"]) for e in reversed(snapshot) if e.get("provider")), ""
            )
            model = next(
                (str(e["model"]) for e in reversed(snapshot) if e.get("model")), ""
            )
            try:
                async with factory() as side:
                    row = await side.get(AgentRun, live_run_id)
                    if row is None or row.status != "running":
                        return
                    row.events = snapshot
                    if provider:
                        row.provider = provider[:32]
                    if model:
                        row.model_used = model[:128]
                    await side.commit()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # live view is best-effort, never break the run
                logger.debug("live agent-run flush failed (%s)", type(exc).__name__)

    flusher = asyncio.create_task(_flush_live_events())
    try:
        return await _run_agent_cycle_inner(
            db,
            season,
            is_bootstrap=is_bootstrap,
            priority=priority,
            dry_run=dry_run,
            trigger_reason=trigger_reason,
            focus=focus,
            scheduling=scheduling,
            run_id=run_id,
            manual=manual,
            quota_override=quota_override,
            _events=events,
            _live_run=live_run,
        )
    except Exception as exc:
        try:
            await db.rollback()
            row = await db.get(AgentRun, live_run_id)
            if row is not None and row.status == "running":
                row.status = "error"
                row.ok = False
                row.error = f"{type(exc).__name__}: {exc}"
                row.summary = row.error
                row.events = list(events)
                row.finished_at = utcnow()
                await db.commit()
        except Exception:
            logger.debug("closing live agent-run after error failed", exc_info=True)
        raise
    finally:
        flusher.cancel()
        await asyncio.gather(flusher, return_exceptions=True)


async def _run_agent_cycle_inner(
    db: AsyncSession,
    season: ArenaSeason,
    is_bootstrap: bool = False,
    priority: str = "routine",
    dry_run: bool = False,
    trigger_reason: str = "scheduled",
    focus: str = "",
    scheduling: dict[str, Any] | None = None,
    run_id: str | None = None,
    manual: bool = False,
    quota_override: bool = False,
    _events: list[dict[str, Any]] | None = None,
    _live_run: AgentRun | None = None,
) -> dict[str, Any]:
    """Execute one complete AI cycle (HUD -> Context -> LLMRouter -> optional execution -> journal)."""
    cycle_started_at = (_live_run.started_at if _live_run is not None else None) or utcnow()
    cycle_started = time.monotonic()
    run_id = run_id or uuid.uuid4().hex[:12]
    events: list[dict[str, Any]] = _events if _events is not None else []
    base_fields: dict[str, Any] = {
        "run_id": run_id,
        "user_id": season.user_id,
        "season_id": season.id,
        "season_name": season.name,
        "trigger": trigger_reason,
        "focus": focus or None,
        "dry_run": dry_run,
        "priority": priority,
        "bootstrap": is_bootstrap,
    }

    def record(event: str, status: str = "ok", **fields: Any) -> dict[str, Any]:
        return record_event(events, logger, event, status, **{**base_fields, **fields})

    record(
        "AGENT_CYCLE_STARTED",
        "overdue" if scheduling and scheduling.get("catch_up") else "ok",
        scheduling=scheduling,
        manual=manual,
        quota_override=quota_override,
    )
    if manual:
        record(
            "MANUAL_RUN_STARTED",
            "warning" if quota_override else "ok",
            detail="Manual check started by the user"
            + ("; internal quota limits bypassed by explicit user choice." if quota_override else "."),
            focus=focus or None,
        )
    pv = await ensure_default_prompt_version(db)
    if season.prompt_version_id:
        pv_res = await db.execute(select(PromptVersion).where(PromptVersion.id == season.prompt_version_id))
        custom_pv = pv_res.scalar_one_or_none()
        if custom_pv is not None:
            pv = custom_pv

    hud = await build_season_hud(db, season)
    admission = AdmissionController()
    budgets = await admission.get_budget_overview(db, season.user_id)

    wl_res = await db.execute(
        select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
    )
    wl_items_all = list(wl_res.scalars().all())
    blacklist_entries = await season_blacklist(db, season.id)
    bl_t212, bl_yf = blacklist_keys(blacklist_entries)
    held_positions = list(
        (
            await db.execute(
                select(VirtualPosition).where(
                    VirtualPosition.season_id == season.id,
                    VirtualPosition.quantity > 0,
                )
            )
        ).scalars().all()
    )
    held_t212 = {pos.t212_ticker for pos in held_positions}
    # Blacklist blocks watching/buying; a held position stays visible for
    # protection and selling, flagged in its snapshot.
    wl_items = [
        w for w in wl_items_all
        if w.t212_ticker not in bl_t212 and w.yf_ticker.upper() not in bl_yf
    ]
    yf_tickers = [w.yf_ticker for w in wl_items]
    for pos in held_positions:
        if pos.yf_ticker and pos.yf_ticker not in yf_tickers:
            yf_tickers.append(pos.yf_ticker)

    wl_t212_by_yf = {w.yf_ticker: w.t212_ticker for w in wl_items}
    for pos in held_positions:
        wl_t212_by_yf.setdefault(pos.yf_ticker, pos.t212_ticker)
    snapshots: list[dict[str, Any]] = []
    snapshots_by_yf: dict[str, dict[str, Any]] = {}
    market_data_issue: dict[str, Any] | None = None
    if not yf_tickers:
        # The usual cause of empty_market_snapshots: the season has no
        # tracked tickers, so there is nothing to fetch prices for. Say so
        # explicitly instead of a generic "no market data".
        market_data_issue = {"reason": "empty_tracked", "tickers": []}
        record(
            "MARKET_DATA_UNAVAILABLE",
            "warning",
            reason="empty_tracked",
            detail="Arena tracks no tickers; the agent may add some via tickers_to_track.",
        )
    else:
        cached = {
            mc.yf_ticker
            for mc in (
                await db.execute(select(MarketCache).where(MarketCache.yf_ticker.in_(yf_tickers)))
            ).scalars().all()
        }
        missing = [t for t in yf_tickers if t not in cached]
        if missing:
            # Don't depend on the scheduler's minute tick having run (fresh
            # season, just-added instrument, restart): fetch on demand so
            # this cycle can actually reason over prices.
            record(
                "MARKET_DATA_REFRESH",
                "warning",
                reason="cache_miss",
                tickers=missing,
                detail="Tracked tickers missing from market cache; fetching now.",
            )
            try:
                await fetch_and_cache_batch(db, missing, refresh_daily=True)
            except Exception as exc:  # fetch_and_cache_batch normally swallows
                record(
                    "MARKET_DATA_REFRESH",
                    "error",
                    reason="fetch_failed",
                    tickers=missing,
                    error_type=type(exc).__name__,
                    detail=str(exc),
                )
        mc_res = await db.execute(select(MarketCache).where(MarketCache.yf_ticker.in_(yf_tickers)))
        for mc in mc_res.scalars().all():
            vol_pct = volatility_pct(Decimal(mc.price), Decimal(mc.atr_14) if mc.atr_14 is not None else None)
            rec_czk = recommended_position_czk(
                equity_czk=Decimal(str(hud.get("equity_czk") or season.initial_budget_czk)),
                max_position_pct=Decimal(str(hud.get("effective_max_position_pct") or season.max_position_pct)),
                vol_pct=vol_pct,
            )
            snap = {
                "yf_ticker": mc.yf_ticker,
                "t212_ticker": wl_t212_by_yf.get(mc.yf_ticker, ""),
                "price": str(mc.price),
                "prev_close": str(mc.prev_close) if mc.prev_close is not None else None,
                "currency": mc.currency,
                "rsi_14": str(mc.rsi_14) if mc.rsi_14 is not None else None,
                "atr_14": str(mc.atr_14) if mc.atr_14 is not None else None,
                "sma_20": str(mc.sma_20) if mc.sma_20 is not None else None,
                "sma_50": str(mc.sma_50) if mc.sma_50 is not None else None,
                "volume": str(mc.volume) if getattr(mc, "volume", None) is not None else None,
                "avg_volume": str(mc.avg_volume) if getattr(mc, "avg_volume", None) is not None else None,
                "volatility_pct": str(vol_pct) if vol_pct is not None else None,
                # Recommendations only, never guards (David's choice).
                "recommended_position_czk": str(rec_czk) if rec_czk is not None else None,
                "liquidity_warning": liquidity_warning(
                    Decimal(mc.volume) if getattr(mc, "volume", None) is not None else None,
                    Decimal(mc.avg_volume) if getattr(mc, "avg_volume", None) is not None else None,
                ),
                "move_15m_pct": (
                    str(sharp_move_pct(list(mc.price_history_json or []), Decimal(mc.price), utcnow()))
                    if sharp_move_pct(list(mc.price_history_json or []), Decimal(mc.price), utcnow()) is not None
                    else None
                ),
                "news": mc.sanitized_news_json or [],
                "held_position": wl_t212_by_yf.get(mc.yf_ticker, "") in held_t212,
                "blacklisted": wl_t212_by_yf.get(mc.yf_ticker, "") in bl_t212
                or mc.yf_ticker.upper() in bl_yf,
            }
            snapshots.append(snap)
            snapshots_by_yf[mc.yf_ticker] = snap
        still_missing = [t for t in yf_tickers if t not in snapshots_by_yf]
        if still_missing:
            market_data_issue = {"reason": "fetch_failed", "tickers": still_missing}
            record(
                "MARKET_DATA_UNAVAILABLE",
                "warning" if snapshots_by_yf else "error",
                reason="fetch_failed",
                tickers=still_missing,
                detail="yfinance returned no price for these tracked tickers (chybí cenová data).",
            )

    if season.rss_feeds:
        rss_items = await fetch_rss_headlines(season.rss_feeds)
        if rss_items:
            snapshots.append({"yf_ticker": "MACRO_RSS", "price": "0", "news": rss_items})

    context_prompt = await build_hygienic_context(
        db,
        season,
        hud,
        snapshots,
        budgets,
        focus=focus,
        scheduling=scheduling,
    )
    sys_prompt = pv.bootstrap_prompt if is_bootstrap else pv.system_prompt
    record(
        "AGENT_CONTEXT_BUILT",
        prompt_version=pv.version_tag,
        tracked_tickers=yf_tickers,
        blacklist_tickers=sorted(bl_t212),
        snapshot_tickers=sorted(snapshots_by_yf),
        snapshot_count=len(snapshots_by_yf),
        rss_snapshot=any(s.get("yf_ticker") == "MACRO_RSS" for s in snapshots),
        positions=len(hud.get("positions") or []),
        equity_czk=hud.get("equity_czk"),
        system_prompt=text_fingerprint(sys_prompt),
        context_prompt=text_fingerprint(context_prompt),
    )
    if hud.get("economy_level") in ("throttled", "throttled_hard"):
        record(
            "ECONOMY_THROTTLE", "warning",
            level=hud.get("economy_level"),
            confidence_bonus=hud.get("economy_confidence_bonus"),
            min_routine_run_interval_hours=hud.get("economy_min_routine_run_interval_hours"),
            detail=hud.get("economy_reason_cs"),
        )
    mcp_token = issue_scoped_mcp_token(season.user_id, season.id, run_id, dry_run=dry_run)

    if _live_run is not None:
        # Make inputs/prompts visible in the live view before the model
        # call, not only in the finished trace.
        _live_run.input_snapshot = {
            "hud": hud,
            "budgets": budgets,
            "market_snapshots": snapshots,
            "focus": focus,
            "scheduling": scheduling,
        }
        _live_run.system_prompt = sys_prompt
        _live_run.prompt_preview = context_prompt
        _live_run.prompt_version_tag = pv.version_tag
        _live_run.events = list(events)
        await db.commit()

    router = LLMRouter()
    result: RouterRunResult = await router.execute_agent_decision(
        db=db,
        season=season,
        system_prompt=sys_prompt,
        context_prompt=context_prompt,
        snapshots_by_yf=snapshots_by_yf,
        mcp_token=mcp_token,
        priority=priority,
        prompt_version_tag=pv.version_tag,
        dry_run=dry_run,
        devil_advocate_prompt=pv.devil_advocate_prompt,
        event_sink=events,
        run_id=run_id,
        focus=focus,
        trigger_reason=trigger_reason,
        market_data_issue=market_data_issue,
        risk_profile=_economy_adjusted_profile(hud),
        quota_override=quota_override,
    )

    execution_result: dict[str, Any] | None = None
    if result.ok and result.decision is not None and not dry_run:
        dec = result.decision
        approved = True
        da_verdict = None
        if dec.action == "BUY" and result.devil_advocate is not None:
            approved = result.devil_advocate.approve_trade
            da_verdict = result.devil_advocate.verdict_summary

        thesis = TradeThesis(
            user_id=season.user_id,
            season_id=season.id,
            t212_ticker=dec.t212_ticker,
            yf_ticker=dec.yf_ticker,
            action=dec.action,
            executed=False,
            entry_price=Decimal(str(dec.entry_price or 0)),
            stop_loss=Decimal(str(dec.stop_loss)) if dec.stop_loss is not None else None,
            take_profit=Decimal(str(dec.take_profit)) if dec.take_profit is not None else None,
            horizon_days=dec.horizon_days,
            confidence=Decimal(str(dec.confidence)),
            bull_case=dec.bull_case,
            bear_case=dec.bear_case,
            devil_advocate_verdict=da_verdict,
            invalidation_reason=dec.invalidation_reason,
            provider=result.provider,
            model_used=result.model_used,
            prompt_version_tag=pv.version_tag,
            grounding_status=result.grounding_status,
            grounding_notes=result.grounding_notes,
            strategy=normalize_strategy(getattr(season, "strategy", None)),
        )
        db.add(thesis)
        await db.flush()
        record(
            "AGENT_DECISION_PERSISTED",
            thesis_id=thesis.id,
            action=dec.action,
            yf_ticker=dec.yf_ticker or None,
            t212_ticker=dec.t212_ticker or None,
            devil_approved=approved if dec.action == "BUY" else None,
        )

        # Patch 3 proposals, applied BEFORE any trade in this decision:
        # blacklist first (a BUY of a just-blacklisted ticker is blocked),
        # then tracked additions (buyable from the next run, when they
        # appear in snapshots). Rejections are named in events/UI.
        ticker_proposal_results: list[dict[str, Any]] = []
        for proposal in (dec.blacklist_to_add or [])[:MAX_BLACKLIST_PROPOSALS_PER_CYCLE]:
            res_bl = await add_blacklist_entry(
                db, season, str(proposal.get("ticker") or ""),
                reason=str(proposal.get("reason") or ""), added_by="agent",
            )
            ticker_proposal_results.append({"kind": "blacklist", **res_bl.as_dict()})
            record(
                "BLACKLIST_PROPOSAL",
                "ok" if res_bl.ok else "rejected",
                ticker=proposal.get("ticker"), t212_ticker=res_bl.t212_ticker or None,
                yf_ticker=res_bl.yf_ticker or None, detail=res_bl.detail,
                reason=str(proposal.get("reason") or "") or None,
            )
            if not res_bl.ok:
                db.add(OrderAuditLog(
                    user_id=season.user_id, season_id=season.id, action="BLACKLIST",
                    t212_ticker=str(proposal.get("ticker") or "")[:64],
                    status_code="BLACKLIST_REJECTED", detail=res_bl.detail,
                ))
        if len(dec.blacklist_to_add or []) > MAX_BLACKLIST_PROPOSALS_PER_CYCLE:
            record("BLACKLIST_PROPOSAL_REJECTED", "warning",
                   detail=f"Limit {MAX_BLACKLIST_PROPOSALS_PER_CYCLE} blacklist návrhů na běh.")
        for proposal in (dec.tickers_to_track or [])[:MAX_TRACK_PROPOSALS_PER_CYCLE]:
            res_tr = await add_tracked_ticker(
                db, season, str(proposal.get("ticker") or ""),
                added_by="agent", reason=str(proposal.get("reason") or ""),
            )
            ticker_proposal_results.append({"kind": "track", **res_tr.as_dict()})
            record(
                "TRACK_TICKER_PROPOSAL",
                "ok" if res_tr.ok else "rejected",
                ticker=proposal.get("ticker"), t212_ticker=res_tr.t212_ticker or None,
                yf_ticker=res_tr.yf_ticker or None, detail=res_tr.detail,
                candidates=res_tr.candidates or None,
            )
            if not res_tr.ok:
                db.add(OrderAuditLog(
                    user_id=season.user_id, season_id=season.id, action="TRACK_TICKER",
                    t212_ticker=str(proposal.get("ticker") or "")[:64],
                    status_code="TRACK_REJECTED", detail=res_tr.detail,
                ))
        if len(dec.tickers_to_track or []) > MAX_TRACK_PROPOSALS_PER_CYCLE:
            record("TRACK_TICKER_PROPOSAL_REJECTED", "warning",
                   detail=f"Limit {MAX_TRACK_PROPOSALS_PER_CYCLE} nových sledovaných tickerů na běh (rate limit dat).")
        await db.flush()
        # Refresh tracked map for monitor proposals below.
        wl_items = list(
            (await db.execute(
                select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
            )).scalars().all()
        )

        guard = T212Guard()
        # Patch 9 execution legs: rebalance sell first, then BUY
        # (dokup/tranche) or partial/whole SELL. Every leg and the
        # rebalance reason/comparison/target weights land in the
        # execution record (UI + final evaluation), never silently.
        legs: list[dict[str, Any]] = []
        rebalance = getattr(dec, "rebalance", None) or None
        rebalance_reason = (
            getattr(dec, "rebalance_reason", "")
            or (rebalance or {}).get("reason", "")
        )
        if dec.action == "BUY" and hud.get("positions") and not dec.position_comparison:
            record(
                "POSITION_COMPARISON_MISSING", "warning",
                detail=("BUY bez zapsaného porovnání pozic mezi sebou; "
                        "deterministické porovnání je v HUD/portfolio."),
            )
        buy_blocked_by_rebalance = ""
        if rebalance and dec.action in ("BUY", "HOLD"):
            if dec.action == "BUY" and not approved:
                record(
                    "REBALANCE_SKIPPED", "warning",
                    detail="Rebalancování se neprovedlo: Ďáblův advokát BUY zamítl.",
                )
            else:
                sell_t212 = str(rebalance.get("sell_t212_ticker") or "")
                qty, how, err = await _resolve_sell_quantity(
                    db, season, t212_ticker=sell_t212,
                    sell_quantity=rebalance.get("sell_quantity"),
                    sell_pct=rebalance.get("sell_pct"),
                    sell_amount_czk=rebalance.get("sell_amount_czk"),
                    sell_all=bool(rebalance.get("sell_all")),
                )
                if qty is None:
                    legs.append({"leg": "rebalance_sell", "ok": False,
                                 "status_code": "NOT_EXECUTED", "detail": err,
                                 "t212_ticker": sell_t212})
                    buy_blocked_by_rebalance = err
                    record("REBALANCE_SELL_FAILED", "error", detail=err,
                           t212_ticker=sell_t212)
                else:
                    record("TRADE_EXECUTION_STARTED", action="SELL",
                           leg="rebalance_sell", t212_ticker=sell_t212,
                           sell_quantity=str(qty), how=how,
                           rebalance_reason=rebalance_reason or None,
                           client_cycle_id=f"{run_id}-rebalance-sell-{sell_t212}")
                    gres = await guard.sell_shares(
                        db=db, season_id=season.id, t212_ticker=sell_t212,
                        quantity=qty,
                        client_cycle_id=f"{run_id}-rebalance-sell-{sell_t212}",
                        reason=(f"Rebalancování ({how}): {rebalance_reason}"
                                if rebalance_reason else f"Rebalancování ({how})"),
                    )
                    legs.append({"leg": "rebalance_sell", "ok": gres.ok,
                                 "status_code": gres.status_code,
                                 "detail": gres.detail, "t212_ticker": sell_t212,
                                 "quantity": str(qty), "how": how})
                    record("TRADE_EXECUTION_FINISHED",
                           "ok" if gres.ok else "error", action="SELL",
                           leg="rebalance_sell", t212_ticker=sell_t212,
                           status_code=gres.status_code, detail=gres.detail,
                           rebalance_reason=rebalance_reason or None)
                    if not gres.ok:
                        buy_blocked_by_rebalance = (
                            f"Prodejní noha rebalancování selhala ({gres.detail}); "
                            "nákup se neprovedl."
                        )
        if dec.action == "BUY" and approved and dec.amount_czk and dec.t212_ticker \
                and not buy_blocked_by_rebalance:
            buy_amount, tranche_count, tranche_remaining = tranche_amount(
                dec.amount_czk, getattr(dec, "tranche_count", 1)
            )
            record(
                "TRADE_EXECUTION_STARTED",
                action="BUY",
                t212_ticker=dec.t212_ticker,
                amount_czk=float(buy_amount),
                total_amount_czk=dec.amount_czk,
                tranche_count=tranche_count,
                tranche_remaining_czk=str(tranche_remaining),
                client_cycle_id=f"{run_id}-buy-{dec.t212_ticker}",
            )
            gres = await guard.buy_czk(
                db=db,
                season_id=season.id,
                t212_ticker=dec.t212_ticker,
                amount_czk=buy_amount,
                client_cycle_id=f"{run_id}-buy-{dec.t212_ticker}",
                stop_loss=Decimal(str(dec.stop_loss)) if dec.stop_loss is not None else None,
                take_profit=Decimal(str(dec.take_profit)) if dec.take_profit is not None else None,
                thesis_id=thesis.id,
            )
            legs.append({"leg": "buy", "ok": gres.ok,
                         "status_code": gres.status_code, "detail": gres.detail,
                         "t212_ticker": dec.t212_ticker,
                         "amount_czk": str(buy_amount),
                         "tranche_count": tranche_count,
                         "tranche_remaining_czk": str(tranche_remaining)})
            record(
                "TRADE_EXECUTION_FINISHED",
                "ok" if gres.ok else "error",
                action="BUY",
                t212_ticker=dec.t212_ticker,
                status_code=gres.status_code,
                detail=gres.detail,
            )
        elif dec.action == "SELL" and dec.t212_ticker:
            qty, how, err = await _resolve_sell_quantity(
                db, season, t212_ticker=dec.t212_ticker,
                sell_quantity=dec.sell_quantity,
                sell_pct=getattr(dec, "sell_pct", None),
                sell_amount_czk=getattr(dec, "sell_amount_czk", None),
                sell_all=bool(getattr(dec, "sell_all", False)
                              or getattr(dec, "thesis_changed", False)),
            )
            if qty is None:
                legs.append({"leg": "sell", "ok": False,
                             "status_code": "NOT_EXECUTED", "detail": err,
                             "t212_ticker": dec.t212_ticker})
                record("TRADE_EXECUTION_SKIPPED", "warning", action="SELL",
                       t212_ticker=dec.t212_ticker, detail=err)
            else:
                record(
                    "TRADE_EXECUTION_STARTED",
                    action="SELL",
                    t212_ticker=dec.t212_ticker,
                    sell_quantity=str(qty),
                    how=how,
                    thesis_changed=bool(getattr(dec, "thesis_changed", False)),
                    client_cycle_id=f"{run_id}-sell-{dec.t212_ticker}",
                )
                gres = await guard.sell_shares(
                    db=db,
                    season_id=season.id,
                    t212_ticker=dec.t212_ticker,
                    quantity=qty,
                    client_cycle_id=f"{run_id}-sell-{dec.t212_ticker}",
                    reason=dec.journal_summary or trigger_reason,
                )
                legs.append({"leg": "sell", "ok": gres.ok,
                             "status_code": gres.status_code,
                             "detail": gres.detail,
                             "t212_ticker": dec.t212_ticker,
                             "quantity": str(qty), "how": how})
                record(
                    "TRADE_EXECUTION_FINISHED",
                    "ok" if gres.ok else "error",
                    action="SELL",
                    t212_ticker=dec.t212_ticker,
                    status_code=gres.status_code,
                    detail=gres.detail,
                )
        sl_update_result = await _apply_stop_loss_update(db, season, dec, record)
        if sl_update_result is not None:
            legs.append({"leg": "stop_loss_update", **sl_update_result})
        if legs:
            primary = next(
                (leg for leg in reversed(legs)
                 if leg["leg"] in ("buy", "sell", "rebalance_sell")),
                legs[-1],
            )
            execution_result = {
                "ok": bool(primary.get("ok")),
                "status_code": primary.get("status_code"),
                "detail": primary.get("detail"),
                "legs": legs,
                "rebalance_reason": rebalance_reason or None,
                "position_comparison": dec.position_comparison or None,
                "target_weights": dec.target_weights or None,
            }
            if buy_blocked_by_rebalance and dec.action == "BUY":
                execution_result["ok"] = False
                execution_result["detail"] = buy_blocked_by_rebalance
            thesis.executed = any(leg.get("ok") for leg in legs)

        if execution_result is None and dec.action in ("BUY", "SELL"):
            execution_result = {
                "ok": False,
                "status_code": "NOT_EXECUTED",
                "detail": (
                    "Devil's Advocate rejected the BUY"
                    if dec.action == "BUY" and not approved
                    else "Decision lacked the fields required for execution"
                ),
                "legs": legs,
                "rebalance_reason": rebalance_reason or None,
            }
            record(
                "TRADE_EXECUTION_SKIPPED",
                "warning",
                action=dec.action,
                t212_ticker=dec.t212_ticker or None,
                detail=execution_result["detail"],
            )

        if is_bootstrap:
            season.bootstrap_completed = True

        # Persist agent-proposed monitors & wakeups strictly through AdmissionController
        wl_by_yf = {w.yf_ticker: w.t212_ticker for w in wl_items}
        _bl_now = await season_blacklist(db, season.id)
        _bl_t212_now, _bl_yf_now = blacklist_keys(_bl_now)
        for mon_req in dec.monitors_to_upsert or []:
            yf_tk = str(mon_req.get("ticker") or mon_req.get("yf_ticker") or "").strip().upper()
            if not yf_tk:
                record("MONITOR_PROPOSAL_REJECTED", "warning", detail="missing ticker")
                continue
            condition_req = str(mon_req.get("condition", "price_below")).strip().lower()
            if condition_req not in ("price_above", "price_below"):
                record("MONITOR_PROPOSAL_REJECTED", "warning", yf_ticker=yf_tk,
                       detail=f"Agent smí navrhovat jen cenové hlídače, ne '{condition_req}'.")
                continue
            if yf_tk in _bl_yf_now or wl_by_yf.get(yf_tk, "") in _bl_t212_now:
                record("MONITOR_PROPOSAL_REJECTED", "warning", yf_ticker=yf_tk,
                       detail="Ticker je na blacklistu arény; sledování je zakázané.")
                continue
            if yf_tk not in wl_by_yf:
                record("MONITOR_PROPOSAL_REJECTED", "warning", yf_ticker=yf_tk,
                       detail="Ticker aréna nesleduje; nejdřív ho přidej přes tickers_to_track.")
                continue
            tier = str(mon_req.get("poll_tier", PollTier.NORMAL.value))
            try:
                monitor = Monitor(
                    user_id=season.user_id,
                    season_id=season.id,
                    t212_ticker=wl_by_yf.get(yf_tk, yf_tk),
                    yf_ticker=yf_tk,
                    condition=condition_req,
                    threshold=Decimal(str(mon_req.get("threshold", "0"))),
                    poll_tier=tier,
                    cooldown_minutes=max(5, int(mon_req.get("cooldown_minutes", 60))),
                    expires_at=utcnow() + timedelta(hours=max(1, min(int(mon_req.get("expires_in_hours", 48)), 720))),
                    reason=str(mon_req.get("reason", "Agent decision")),
                )
            except Exception as exc:
                record(
                    "MONITOR_PROPOSAL_REJECTED",
                    "warning",
                    yf_ticker=yf_tk,
                    error_type=type(exc).__name__,
                    detail=str(exc),
                )
                continue
            adm = await admission.reserve_monitor(db, monitor)
            record(
                "MONITOR_PROPOSAL",
                "ok" if adm.allowed else "rejected",
                monitor_id=monitor.id if adm.allowed else None,
                yf_ticker=yf_tk,
                condition=monitor.condition,
                threshold=str(monitor.threshold),
                poll_tier=tier,
                detail=adm.detail or None,
                error_code=adm.error_code,
            )
            if not adm.allowed:
                db.add(
                    OrderAuditLog(
                        user_id=season.user_id,
                        season_id=season.id,
                        action="MONITOR",
                        t212_ticker=yf_tk,
                        status_code=adm.error_code or "RATE_LIMIT_BUDGET_EXCEEDED",
                        detail=adm.detail,
                    )
                )

        for wu_req in dec.wakeups_to_schedule or []:
            if not wu_req.run_at_utc:
                record(
                    "WAKEUP_PROPOSAL_REJECTED",
                    "warning",
                    focus=wu_req.focus or None,
                    detail="missing run_at_utc",
                )
                continue
            try:
                run_at = datetime.fromisoformat(wu_req.run_at_utc.replace("Z", "+00:00"))
                if run_at.tzinfo is None:
                    run_at = run_at.replace(tzinfo=timezone.utc)
                run_at = run_at.astimezone(timezone.utc)
            except Exception as exc:
                record(
                    "WAKEUP_PROPOSAL_REJECTED",
                    "warning",
                    focus=wu_req.focus or None,
                    requested_run_at_utc=wu_req.run_at_utc,
                    error_type=type(exc).__name__,
                    detail=str(exc),
                )
                continue
            requested_run_at = run_at
            now_for_schedule = utcnow()
            clamped = False
            if run_at <= now_for_schedule:
                # A model-proposed time in the past should not create an
                # immediate quota-burning loop. Keep the focus and run the
                # check soon; server-down catch-up handles genuinely missed
                # persisted wakeups separately.
                run_at = now_for_schedule + timedelta(minutes=15)
                clamped = True
            duplicate = (
                await db.execute(
                    select(ScheduledWakeup).where(
                        ScheduledWakeup.season_id == season.id,
                        ScheduledWakeup.status.in_(["pending", "deferred", "running"]),
                        ScheduledWakeup.run_at_utc >= run_at - timedelta(seconds=60),
                        ScheduledWakeup.run_at_utc <= run_at + timedelta(seconds=60),
                        ScheduledWakeup.focus == wu_req.focus,
                        ScheduledWakeup.context_note == wu_req.context_note,
                    )
                )
            ).scalars().first()
            if duplicate is not None:
                record(
                    "WAKEUP_PROPOSAL_DEDUPLICATED",
                    "warning",
                    wakeup_id=duplicate.id,
                    run_at_utc=duplicate.run_at_utc.isoformat(),
                    focus=wu_req.focus or None,
                )
                continue
            wakeup = ScheduledWakeup(
                user_id=season.user_id,
                season_id=season.id,
                run_at_utc=run_at,
                recurrence=wu_req.recurrence,
                priority=wu_req.priority,
                focus=wu_req.focus,
                context_note=wu_req.context_note,
            )
            adm_w = await admission.reserve_wakeup(db, wakeup)
            record(
                "WAKEUP_PROPOSAL",
                "ok" if adm_w.allowed else "rejected",
                wakeup_id=wakeup.id if adm_w.allowed else None,
                requested_run_at_utc=requested_run_at.isoformat(),
                run_at_utc=run_at.isoformat(),
                clamped_from_past=clamped,
                priority=wu_req.priority,
                focus=wu_req.focus or None,
                context_note=wu_req.context_note or None,
                detail=adm_w.detail or None,
                error_code=adm_w.error_code,
            )
            if not adm_w.allowed:
                db.add(
                    OrderAuditLog(
                        user_id=season.user_id,
                        season_id=season.id,
                        action="WAKEUP",
                        status_code=adm_w.error_code or "RATE_LIMIT_BUDGET_EXCEEDED",
                        detail=adm_w.detail,
                    )
                )

        db.add(
            SurvivalJournal(
                season_id=season.id,
                entry_type="bootstrap" if is_bootstrap else "run",
                summary=(
                    (dec.journal_summary or f"{trigger_reason}: {dec.action} ({result.provider}/{result.model_used})")
                    + (f" Rebalancování: {rebalance_reason}"
                       if rebalance_reason and rebalance_reason not in (dec.journal_summary or "")
                       else "")
                ),
                hud_snapshot=hud,
            )
        )
        await db.commit()
        await _after_execution_hooks(db, season, dec, execution_result, record)
        try:
            await _persist_prompt_proposal(db, season, dec, pv.version_tag, record)
            await db.commit()
        except Exception as exc:
            logger.warning("prompt proposal persist failed (%s)", type(exc).__name__)
            await db.rollback()

    finished_at = utcnow()
    duration_ms = round((time.monotonic() - cycle_started) * 1000)
    record(
        "AGENT_CYCLE_FINISHED",
        "deferred" if result.deferred else "hard_fail" if result.grounding_status == "hard_fail" else "ok" if result.ok else "error",
        provider=result.provider or None,
        model=result.model_used or None,
        action=result.decision.action if result.decision else None,
        grounding_status=result.grounding_status,
        execution=execution_result,
        detail=result.error or None,
        duration_ms=duration_ms,
    )

    if not dry_run:
        try:
            await _check_anomalies_and_notify(db, season, record)
            await db.commit()
        except Exception as exc:
            logger.warning("anomaly check failed (%s)", type(exc).__name__)
            await db.rollback()

    if not dry_run and (not result.ok or result.grounding_status == "hard_fail"):
        try:
            await notify_event(
                db, season.user_id, "run_failed",
                f"Běh agenta selhal — {season.name}",
                result.error or f"Grounding: {result.grounding_status}",
                level="warning",
            )
            await db.commit()
        except Exception as exc:
            logger.warning("run_failed notification failed (%s)", type(exc).__name__)
            await db.rollback()

    # Persist the full reasoning trace (inputs, prompt, raw attempts,
    # verdict) for the read-only "Myšlení agenta" view — also for dry-runs
    # and hard-fails, which otherwise left no trace. No secrets/tokens here.
    agent_run = _live_run if _live_run is not None else AgentRun()
    for _field, _value in dict(
        user_id=season.user_id,
        season_id=season.id,
        trigger_reason=trigger_reason[:64],
        focus=focus,
        dry_run=dry_run,
        ok=result.ok,
        deferred=result.deferred,
        status=("deferred" if result.deferred else "hard_fail" if result.grounding_status == "hard_fail" else "ok" if result.ok else "error"),
        error=result.error or "",
        provider=result.provider,
        model_used=result.model_used,
        prompt_version_tag=pv.version_tag,
        summary=(result.decision.journal_summary if result.decision else "") or result.error or trigger_reason,
        input_snapshot={
            "hud": hud,
            "budgets": budgets,
            "market_snapshots": snapshots,
            "focus": focus,
            "scheduling": scheduling,
        },
        system_prompt=sys_prompt,
        prompt_preview=context_prompt,
        raw_outputs=result.raw_outputs,
        grounding_status=result.grounding_status,
        grounding_notes=result.grounding_notes or "",
        decision=result.decision.model_dump() if result.decision else None,
        devil_advocate=result.devil_advocate.model_dump() if result.devil_advocate else None,
        advisor=result.advisor,
        execution=execution_result,
        events=events,
        started_at=cycle_started_at,
        finished_at=finished_at,
        duration_ms=duration_ms,
    ).items():
        setattr(agent_run, _field, _value)
    db.add(agent_run)
    await db.commit()
    await db.refresh(agent_run)

    return {
        "agent_run_id": agent_run.id,
        "run_id": run_id,
        "focus": focus,
        "scheduling": scheduling,
        "events": events,
        "started_at": cycle_started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "duration_ms": duration_ms,
        "ok": result.ok,
        "dry_run": dry_run,
        "deferred": result.deferred,
        "provider": result.provider,
        "model_used": result.model_used,
        "grounding_status": result.grounding_status,
        "grounding_notes": result.grounding_notes,
        "decision": result.decision.model_dump() if result.decision else None,
        "devil_advocate": result.devil_advocate.model_dump() if result.devil_advocate else None,
        "advisor": result.advisor,
        "execution": execution_result,
        "error": result.error,
        "prompt_preview": context_prompt if dry_run else None,
        "raw_outputs": result.raw_outputs if dry_run else None,
    }


async def evaluate_zero_token_monitors(db: AsyncSession) -> list[dict[str, Any]]:
    """Evaluate all active 0-token monitors; auto_sl/auto_tp ONLY execute on regularMarketPrice in regular hours."""
    now = utcnow()
    guard = T212Guard()
    events: list[dict[str, Any]] = []

    mon_res = await db.execute(select(Monitor).where(Monitor.is_active.is_(True)))
    monitors = list(mon_res.scalars().all())

    for mon in monitors:
        exp = mon.expires_at if mon.expires_at.tzinfo else mon.expires_at.replace(tzinfo=timezone.utc)
        if now >= exp:
            mon.is_active = False
            continue

        if mon.last_triggered_at is not None:
            last = mon.last_triggered_at if mon.last_triggered_at.tzinfo else mon.last_triggered_at.replace(tzinfo=timezone.utc)
            if (now - last) < timedelta(minutes=mon.cooldown_minutes):
                continue

        mc_res = await db.execute(select(MarketCache).where(MarketCache.yf_ticker == mon.yf_ticker))
        mc = mc_res.scalar_one_or_none()
        if mc is None:
            continue

        s_res = await db.execute(select(ArenaSeason).where(ArenaSeason.id == mon.season_id))
        season = s_res.scalar_one_or_none()
        if season is None or season.status in (SeasonStatus.PAUSED.value, SeasonStatus.COMPLETED.value):
            continue

        price = Decimal(mc.price)
        threshold = Decimal(mon.threshold)

        # Deterministic 0-token SL / TP: strictly during regular market hours only
        if mon.condition in ("auto_sl", "auto_tp"):
            if not mc.is_regular_market_hours:
                continue

            # Split Circuit Breaker (>25% overnight gap pauses auto_sl)
            if mon.condition == "auto_sl" and detect_overnight_split_gap(price, mc.prev_close):
                wl_res = await db.execute(
                    select(WhitelistInstrument).where(
                        WhitelistInstrument.season_id == season.id,
                        WhitelistInstrument.t212_ticker == mon.t212_ticker,
                    )
                )
                inst = wl_res.scalar_one_or_none()
                if inst is not None and mc.prev_close is not None:
                    await guard.trigger_split_breaker(db, season, inst, price, Decimal(mc.prev_close))
                    events.append({"event": "split_breaker", "ticker": mon.t212_ticker})
                continue

            triggered = (mon.condition == "auto_sl" and price <= threshold) or (
                mon.condition == "auto_tp" and price >= threshold
            )
            if triggered:
                pos_res = await db.execute(
                    select(VirtualPosition).where(
                        VirtualPosition.season_id == season.id,
                        VirtualPosition.t212_ticker == mon.t212_ticker,
                        VirtualPosition.quantity > 0,
                    )
                )
                pos = pos_res.scalar_one_or_none()
                if pos is None:
                    # Already flat: nothing left to protect.
                    mon.last_triggered_at = now
                    mon.is_active = False
                    _set_auto_sell_failures(mon, 0)
                    events.append({"event": mon.condition, "ticker": mon.t212_ticker, "ok": True, "flat": True})
                else:
                    try:
                        res = await guard.sell_shares(
                            db=db,
                            season_id=season.id,
                            t212_ticker=mon.t212_ticker,
                            quantity=Decimal(pos.quantity),
                            client_cycle_id=f"{mon.condition}-{mon.id}-{int(now.timestamp())}",
                            reason=f"0-token {mon.condition} triggered @ {price} (threshold {threshold})",
                            action_label=mon.condition.upper(),
                        )
                        sell_ok, sell_detail = res.ok, res.detail
                    except Exception as exc:  # sell blew up: same handling as a failed sell
                        sell_ok, sell_detail = False, str(exc)
                    mon.last_triggered_at = now
                    if sell_ok:
                        # Deactivate only after a successful sell.
                        mon.is_active = False
                        _set_auto_sell_failures(mon, 0)
                        events.append({"event": mon.condition, "ticker": mon.t212_ticker, "ok": True})
                        try:
                            lesson = await record_closed_trade_post_mortem(
                                db, season,
                                t212_ticker=mon.t212_ticker,
                                yf_ticker=mon.yf_ticker,
                                sell_price=res.fill_price or price,
                                reason=f"auto {mon.condition} @ {price}",
                            )
                            await notify_event(
                                db, season.user_id, "trade",
                                f"{mon.condition.upper()} prodej — {season.name}",
                                f"Prodáno {mon.yf_ticker} ({mon.condition} @ {price})."
                                + (f" {lesson}" if lesson else ""),
                            )
                        except Exception as exc:
                            logger.warning("auto-sell post-mortem/notify failed (%s)", type(exc).__name__)
                    else:
                        # Keep the monitor armed and retry with exponential
                        # cooldown (last_triggered_at + cooldown gate above).
                        failures = _auto_sell_failures(mon) + 1
                        _set_auto_sell_failures(mon, failures)
                        mon.is_active = True
                        mon.cooldown_minutes = backoff_minutes(failures)
                        events.append({
                            "event": mon.condition,
                            "ticker": mon.t212_ticker,
                            "ok": False,
                            "failures": failures,
                            "retry_cooldown_minutes": mon.cooldown_minutes,
                            "detail": sell_detail,
                        })
                        if failures >= AUTO_SELL_NOTIFY_AFTER_FAILURES:
                            await notify_once(
                                db,
                                mon.user_id,
                                f"Auto {mon.condition.upper()} prodej selhává — {mon.t212_ticker}",
                                f"Prodej {mon.t212_ticker} ({mon.condition} @ {price}, práh {threshold}) "
                                f"selhal {failures}x: {sell_detail}. Monitor zůstává aktivní, "
                                f"další pokus za {mon.cooldown_minutes} min.",
                                level="critical",
                                window_hours=6,
                            )
            continue

        # Standard agent wakeup price monitors
        triggered = (mon.condition == "price_above" and price >= threshold) or (
            mon.condition == "price_below" and price <= threshold
        )
        if triggered and season.status == SeasonStatus.ACTIVE.value:
            mon.last_triggered_at = now
            db.add(
                ScheduledWakeup(
                    user_id=mon.user_id,
                    season_id=mon.season_id,
                    run_at_utc=now,
                    priority="routine",
                    focus=(
                        f"Zkontrolovat {mon.yf_ticker}: monitor {mon.condition} {threshold} "
                        f"se spustil při ceně {price}; ověřit dopad na pozici a riziko."
                    ),
                    context_note=f"Monitor triggered: {mon.yf_ticker} {mon.condition} {threshold} (current {price})",
                    status="pending",
                )
            )
            events.append({"event": "monitor_wakeup", "ticker": mon.yf_ticker})

    # --- Sharp-move scanner + trailing take-profit (0-token) ---
    seasons = list(
        (
            await db.execute(
                select(ArenaSeason).where(ArenaSeason.status == SeasonStatus.ACTIVE.value)
            )
        ).scalars().all()
    )
    for season in seasons:
        wl = list(
            (
                await db.execute(
                    select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
                )
            ).scalars().all()
        )
        _bl_entries = await season_blacklist(db, season.id)
        _bl_t212, _bl_yf = blacklist_keys(_bl_entries)
        _pos_yf = [
            t for t in (
                await db.execute(
                    select(VirtualPosition.yf_ticker).where(
                        VirtualPosition.season_id == season.id,
                        VirtualPosition.quantity > 0,
                    )
                )
            ).scalars().all() if t
        ]
        cache = {
            mc.yf_ticker: mc
            for mc in (
                await db.execute(
                    select(MarketCache).where(
                        MarketCache.yf_ticker.in_(
                            [w.yf_ticker for w in wl] + _pos_yf or [""]
                        )
                    )
                )
            ).scalars().all()
        }
        if getattr(season, "scanner_enabled", True):
            threshold_pct = Decimal(str(getattr(season, "scanner_threshold_pct", "2.0") or "2.0"))
            cooldown = int(getattr(season, "scanner_cooldown_minutes", 60) or 60)
            for w in wl:
                if w.t212_ticker in _bl_t212 or w.yf_ticker.upper() in _bl_yf:
                    continue  # blacklist platí i pro skener: vůbec neukazovat
                mc = cache.get(w.yf_ticker)
                if mc is None or not mc.is_regular_market_hours:
                    continue
                move = sharp_move_pct(
                    list(mc.price_history_json or []), Decimal(mc.price), now
                )
                if move is None or abs(move) < threshold_pct:
                    continue
                recent = (
                    await db.execute(
                        select(ScheduledWakeup.id).where(
                            ScheduledWakeup.season_id == season.id,
                            ScheduledWakeup.context_note.like(f"Scanner:%{w.yf_ticker}%"),
                            ScheduledWakeup.created_at >= now - timedelta(minutes=cooldown),
                        )
                    )
                ).scalars().first()
                if recent is not None:
                    continue
                direction = "spadl" if move < 0 else "vyskočil"
                db.add(
                    ScheduledWakeup(
                        user_id=season.user_id,
                        season_id=season.id,
                        run_at_utc=now,
                        priority="routine",
                        focus=(
                            f"Zkontrolovat {w.yf_ticker}: skener prudkých pohybů — cena za "
                            f"15 minut {direction} o {abs(move)} % na {mc.price}. Ověřit, zda "
                            "jde o příležitost dle strategie agenta, nebo o riziko pro pozici."
                        ),
                        context_note=f"Scanner: {w.yf_ticker} move_15m_pct={move}",
                        status="pending",
                    )
                )
                events.append({
                    "event": "scanner_wakeup", "ticker": w.yf_ticker,
                    "move_15m_pct": str(move), "season_id": season.id,
                })
                log_event(logger, "SCANNER_TRIGGERED", "warning",
                          season_id=season.id, yf_ticker=w.yf_ticker,
                          move_15m_pct=str(move), threshold_pct=str(threshold_pct))
        if getattr(season, "trailing_enabled", True):
            positions = list(
                (
                    await db.execute(
                        select(VirtualPosition).where(
                            VirtualPosition.season_id == season.id,
                            VirtualPosition.quantity > 0,
                        )
                    )
                ).scalars().all()
            )
            for pos in positions:
                mc = cache.get(pos.yf_ticker)
                if mc is None or not mc.is_regular_market_hours:
                    continue
                price = Decimal(mc.price)
                if pos.highest_price is None or price > Decimal(pos.highest_price):
                    pos.highest_price = price
                new_stop = trailing_stop_update(
                    entry_price=Decimal(pos.avg_entry_price or 0),
                    highest_price=Decimal(pos.highest_price) if pos.highest_price else None,
                    current_price=price,
                    current_stop=Decimal(pos.stop_loss) if pos.stop_loss is not None else None,
                    trailing_pct=Decimal(str(getattr(season, "trailing_pct", "5.0") or "5.0")),
                    activation_pct=Decimal(str(getattr(season, "trailing_activation_pct", "3.0") or "3.0")),
                )
                if new_stop is None:
                    continue
                old_stop = pos.stop_loss
                pos.stop_loss = new_stop
                mon = (
                    await db.execute(
                        select(Monitor).where(
                            Monitor.season_id == season.id,
                            Monitor.t212_ticker == pos.t212_ticker,
                            Monitor.condition == "auto_sl",
                            Monitor.is_active.is_(True),
                        )
                    )
                ).scalars().first()
                if mon is not None:
                    mon.threshold = new_stop
                db.add(
                    OrderAuditLog(
                        user_id=season.user_id, season_id=season.id,
                        action="TRAILING_SL", t212_ticker=pos.t212_ticker,
                        fill_price=price, status_code="TRAILING_STOP_RAISED",
                        detail=(
                            f"Posuvný take-profit: stop-loss {old_stop} -> {new_stop} "
                            f"(nejvyšší cena {pos.highest_price}, aktuální {price})."
                        ),
                    )
                )
                events.append({
                    "event": "trailing_stop_raised", "ticker": pos.t212_ticker,
                    "old_stop": str(old_stop) if old_stop is not None else None,
                    "new_stop": str(new_stop), "season_id": season.id,
                })
                log_event(logger, "TRAILING_STOP_RAISED",
                          season_id=season.id, t212_ticker=pos.t212_ticker,
                          old_stop=str(old_stop) if old_stop is not None else None,
                          new_stop=str(new_stop), price=str(price))

    await db.commit()
    return events


async def check_season_lifecycle_and_autopilot(db: AsyncSession) -> list[str]:
    """Close expired seasons (based on configurable duration_days) and auto-rollover if autopilot_enabled=True."""
    now = utcnow()
    rolled_over: list[str] = []

    res = await db.execute(
        select(ArenaSeason).where(
            ArenaSeason.status.in_([SeasonStatus.ACTIVE.value, SeasonStatus.KILL_SWITCHED.value])
        )
    )
    for season in res.scalars().all():
        ends = season.ends_at if season.ends_at.tzinfo else season.ends_at.replace(tzinfo=timezone.utc)
        if now < ends:
            continue

        # Same finish path as the early-finish button: structured final
        # evaluation from concrete data plus model reflection, wakeups
        # cancelled so they cannot resurrect after a restart or rollover.
        evaluation = await finish_season(db, season, trigger="period_end")
        lessons = list(season.post_mortem_lessons or [])
        await send_notification(
            db,
            user_id=season.user_id,
            level="info",
            title=f"Sezóna #{season.season_number} dokončena ({season.name})",
            message=(
                f"Sezóna ({season.duration_days} dní) byla uzavřena a závěrečné "
                "vyhodnocení agenta uloženo (Historie → Vyhodnocení)."
                + (" Autopilot automaticky spouští další sezónu." if season.autopilot_enabled else "")
            ),
        )

        if season.autopilot_enabled:
            next_season = await rollover_to_next_season(db, season, lessons)
            rolled_over.append(next_season.id)

    await db.commit()
    return rolled_over


async def rollover_to_next_season(
    db: AsyncSession,
    prev_season: ArenaSeason,
    lessons: list[str],
    next_duration_days: int | None = None,
) -> ArenaSeason:
    """Create Season N+1 inheriting duration_days (unless overridden), tracked tickers, blacklist, cash/positions, and post-mortem lessons.

    Cash, positions and unlocked user shares are MOVED, never copied: the
    previous season must not keep spendable/sellable balances that also exist
    in the new season (double-counted equity, double-sellable user shares).
    Idempotent: if season N+1 already exists it is returned as-is.
    """
    now = utcnow()
    duration = next_duration_days or prev_season.duration_days

    existing_res = await db.execute(
        select(ArenaSeason).where(
            ArenaSeason.user_id == prev_season.user_id,
            ArenaSeason.name == prev_season.name,
            ArenaSeason.season_number == prev_season.season_number + 1,
        )
    )
    existing = existing_res.scalars().first()
    if existing is not None:
        return existing

    reset_cash = (
        prev_season.mode == AccountMode.VIRTUAL_OVERRIDE.value
        and prev_season.autopilot_reset_cash_on_paper
    )

    new_season = ArenaSeason(
        user_id=prev_season.user_id,
        name=prev_season.name,
        season_number=prev_season.season_number + 1,
        mode=prev_season.mode,
        autopilot_enabled=prev_season.autopilot_enabled,
        autopilot_reset_cash_on_paper=prev_season.autopilot_reset_cash_on_paper,
        duration_days=duration,
        started_at=now,
        ends_at=now + timedelta(days=duration),
        initial_budget_czk=prev_season.initial_budget_czk,
        target_benchmark=prev_season.target_benchmark,
        target_min_return_pct=prev_season.target_min_return_pct,
        max_drawdown_pct=prev_season.max_drawdown_pct,
        max_position_pct=prev_season.max_position_pct,
        max_sector_pct=prev_season.max_sector_pct,
        max_currency_pct=prev_season.max_currency_pct,
        max_risk_per_trade_pct=prev_season.max_risk_per_trade_pct,
        min_trade_czk=prev_season.min_trade_czk,
        max_trades_per_day=prev_season.max_trades_per_day,
        loss_budget_czk=prev_season.loss_budget_czk,
        risk_appetite=prev_season.risk_appetite,
        preferred_provider=getattr(prev_season, 'preferred_provider', 'auto') or 'auto',
        preferred_model=getattr(prev_season, 'preferred_model', '') or '',
        keep_native_currency_on_sell=prev_season.keep_native_currency_on_sell,
        status=SeasonStatus.ACTIVE.value,
        prompt_version_id=prev_season.prompt_version_id,
        post_mortem_lessons=lessons[-12:],
        bootstrap_completed=False,
        rss_feeds=prev_season.rss_feeds,
    )
    db.add(new_season)
    await db.flush()

    # Previous season's monitors must not leak admission budget or fire into
    # a completed season; remember auto SL/TP thresholds as a fallback for
    # carried positions whose stop_loss/take_profit columns are empty.
    prev_mon_res = await db.execute(
        select(Monitor).where(Monitor.season_id == prev_season.id, Monitor.is_active.is_(True))
    )
    prev_auto_thresholds: dict[tuple[str, str], Decimal] = {}
    for mon in prev_mon_res.scalars().all():
        if mon.condition in ("auto_sl", "auto_tp"):
            prev_auto_thresholds[(mon.t212_ticker, mon.condition)] = Decimal(mon.threshold)
        mon.is_active = False

    # Copy tracked tickers + blacklist; unlocked user shares move with the positions (or are
    # dropped on a paper reset) so they can never be sold twice.
    wl_res = await db.execute(
        select(WhitelistInstrument).where(WhitelistInstrument.season_id == prev_season.id)
    )
    for w in wl_res.scalars().all():
        db.add(
            WhitelistInstrument(
                season_id=new_season.id,
                t212_ticker=w.t212_ticker,
                yf_ticker=w.yf_ticker,
                display_name=w.display_name,
                currency=w.currency,
                sector=w.sector,
                quantity_precision=w.quantity_precision,
                unlocked_user_shares=Decimal("0") if reset_cash else w.unlocked_user_shares,
                is_ticker_halted=w.is_ticker_halted,
                halt_reason=w.halt_reason,
                added_by=getattr(w, "added_by", "user") or "user",
                add_reason=getattr(w, "add_reason", "") or "",
            )
        )
        if not reset_cash:
            w.unlocked_user_shares = Decimal("0")
    for entry in await season_blacklist(db, prev_season.id):
        db.add(BlacklistInstrument(
            season_id=new_season.id,
            t212_ticker=entry.t212_ticker,
            yf_ticker=entry.yf_ticker,
            display_name=entry.display_name,
            reason=entry.reason,
            added_by=entry.added_by,
        ))

    if reset_cash:
        db.add(
            VirtualCashBalance(
                season_id=new_season.id,
                currency="CZK",
                amount=prev_season.initial_budget_czk,
                reserved_amount=Decimal("0"),
            )
        )
    else:
        # Move cash pockets (reserved_amount included: pending orders of the
        # old season still hold that money) and open positions.
        cash_res = await db.execute(
            select(VirtualCashBalance).where(VirtualCashBalance.season_id == prev_season.id)
        )
        for c in cash_res.scalars().all():
            c.season_id = new_season.id

        pos_res = await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == prev_season.id,
                VirtualPosition.quantity > 0,
            )
        )
        for pos in pos_res.scalars().all():
            pos.season_id = new_season.id
            if pos.stop_loss is None:
                pos.stop_loss = prev_auto_thresholds.get((pos.t212_ticker, "auto_sl"))
            if pos.take_profit is None:
                pos.take_profit = prev_auto_thresholds.get((pos.t212_ticker, "auto_tp"))
            # Carried positions get fresh deterministic SL/TP monitors in the
            # new season (the old ones were deactivated above).
            for condition, threshold, label in (
                ("auto_sl", pos.stop_loss, "Stop-Loss"),
                ("auto_tp", pos.take_profit, "Take-Profit"),
            ):
                if threshold is not None:
                    db.add(
                        Monitor(
                            user_id=new_season.user_id,
                            season_id=new_season.id,
                            t212_ticker=pos.t212_ticker,
                            yf_ticker=pos.yf_ticker,
                            condition=condition,
                            threshold=Decimal(threshold),
                            poll_tier=PollTier.FAST.value,
                            cooldown_minutes=5,
                            expires_at=new_season.ends_at,
                            reason=f"Deterministic 0-token {label} (rollover)",
                        )
                    )

    # Schedule immediate Day 0 Bootstrap wakeup for the new season
    db.add(
        ScheduledWakeup(
            user_id=new_season.user_id,
            season_id=new_season.id,
            run_at_utc=now,
            priority="routine",
            focus="Day 0 bootstrap nové sezóny: projít portfolio, sledované tickery a blacklist, rizika a navrhnout hlídače i další kontroly.",
            context_note="Auto-Bootstrap Day 0 (Autopilot rollover)",
            status="pending",
        )
    )
    await db.flush()
    return new_season


async def ensure_watchdog_wakeup(db: AsyncSession, season: ArenaSeason, now: datetime | None = None) -> bool:
    """Schedule a watchdog wakeup if an active season has been silent >24h on a weekday with no planned actions."""
    now = now or utcnow()
    if now.weekday() >= 5:  # Saturday / Sunday
        return False
    if season.status != SeasonStatus.ACTIVE.value or not season.bootstrap_completed:
        return False

    pending_cnt = int(
        (
            await db.execute(
                select(func.count(ScheduledWakeup.id)).where(
                    ScheduledWakeup.season_id == season.id,
                    ScheduledWakeup.status.in_(["pending", "deferred", "running"]),
                )
            )
        ).scalar()
        or 0
    )
    mon_cnt = int(
        (
            await db.execute(
                select(func.count(Monitor.id)).where(
                    Monitor.season_id == season.id,
                    Monitor.is_active.is_(True),
                    Monitor.condition.in_(["price_above", "price_below"]),
                )
            )
        ).scalar()
        or 0
    )
    if pending_cnt > 0 or mon_cnt > 0:
        return False

    last_j = (
        await db.execute(
            select(SurvivalJournal)
            .where(SurvivalJournal.season_id == season.id)
            .order_by(desc(SurvivalJournal.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if last_j is not None:
        last_ts = last_j.created_at if last_j.created_at.tzinfo else last_j.created_at.replace(tzinfo=timezone.utc)
        if (now - last_ts) < timedelta(hours=24):
            return False

    db.add(
        ScheduledWakeup(
            user_id=season.user_id,
            season_id=season.id,
            run_at_utc=now,
            priority="routine",
            focus="Watchdog kontrola po více než 24 h ticha: ověřit pozice, rizika, čerstvost dat a naplánovat další hlídače/kontroly.",
            context_note="Watchdog wakeup: >24h without active price monitors or scheduled wakeups",
            status="pending",
        )
    )
    await db.commit()
    return True


async def send_daily_summaries(db: AsyncSession, now: datetime | None = None) -> int:
    """One-sentence daily summary + anomaly check per active season.

    Runs from the nightly job; deduped by title per season per day, and
    delivered only through the user's enabled notification channels/events.
    """
    now = now or utcnow()
    # The owner's day is Europe/Prague; nightly runs 22:30 UTC, which is
    # already the next Prague day in summer.
    from zoneinfo import ZoneInfo

    prague_now = now.astimezone(ZoneInfo("Europe/Prague"))
    day_start = prague_now.replace(
        hour=0, minute=0, second=0, microsecond=0
    ).astimezone(timezone.utc)
    summary_date = prague_now.date().isoformat()
    seasons = list(
        (
            await db.execute(
                select(ArenaSeason).where(
                    ArenaSeason.status == SeasonStatus.ACTIVE.value
                )
            )
        ).scalars().all()
    )
    sent = 0
    for season in seasons:
        try:
            anomalies = await _check_anomalies_and_notify(db, season)
            title = f"Denní souhrn — {season.name} ({summary_date})"
            recent = await db.execute(
                select(Notification.id).where(
                    Notification.user_id == season.user_id,
                    Notification.title == title,
                )
            )
            if recent.scalar_one_or_none() is not None:
                continue
            runs = list(
                (
                    await db.execute(
                        select(AgentRun).where(
                            AgentRun.season_id == season.id,
                            AgentRun.created_at >= day_start,
                        )
                    )
                ).scalars().all()
            )
            orders = list(
                (
                    await db.execute(
                        select(OrderAuditLog).where(
                            OrderAuditLog.season_id == season.id,
                            OrderAuditLog.created_at >= day_start,
                        )
                    )
                ).scalars().all()
            )
            costs = list(
                (
                    await db.execute(
                        select(QuotaUsageLog).where(
                            QuotaUsageLog.season_id == season.id,
                            QuotaUsageLog.created_at >= day_start,
                        )
                    )
                ).scalars().all()
            )
            hud = await build_season_hud(db, season)
            sentence = daily_summary_sentence(
                season_name=season.name,
                day_runs=runs,
                day_orders=orders,
                day_cost_czk=sum(
                    (Decimal(r.cost_czk) for r in costs if r.cost_czk is not None),
                    Decimal("0"),
                ),
                unknown_cost_calls=sum(1 for r in costs if r.cost_usd is None),
                pnl_czk=Decimal(hud["pnl_czk"]),
                anomalies=anomalies,
            )
            result = await notify_event(
                db, season.user_id, "daily_summary", title, sentence
            )
            sent += 1 if result.get("sent") else 0
            log_event(logger, "DAILY_SUMMARY", season_id=season.id,
                      user_id=season.user_id, detail=sentence,
                      sent=bool(result.get("sent")))
        except Exception as exc:
            logger.warning("daily summary failed for %s (%s)", season.id, type(exc).__name__)
            await db.rollback()
    await db.commit()
    return sent


class ArenaScheduler:
    def __init__(self) -> None:
        self.scheduler = AsyncIOScheduler(timezone="UTC")
        self._lock_conn: Any = None

    async def start(self) -> None:
        # Hold a dedicated AUTOCOMMIT PostgreSQL connection for pg_advisory_lock (no idle-in-transaction!)
        try:
            engine = get_engine()
            if engine.dialect.name == "postgresql":
                self._lock_conn = await engine.connect()
                await self._lock_conn.execution_options(isolation_level="AUTOCOMMIT")
                res = await self._lock_conn.execute(
                    text("SELECT pg_try_advisory_lock(:key)"),
                    {"key": SCHEDULER_ADVISORY_LOCK_KEY},
                )
                acquired = bool(res.scalar())
                _scheduler_state["advisory_lock_acquired"] = acquired
                if not acquired:
                    await self._lock_conn.close()
                    self._lock_conn = None
                    logger.warning("Another scheduler instance holds pg_advisory_lock; skipping start.")
                    return
        except Exception as exc:
            logger.info("Advisory lock check skipped (non-Postgres or local dev): %s", exc)

        now = utcnow()
        # DB wakeups are the durable schedule. Running both ticks immediately
        # on startup is the server-down fallback: anything planned while the
        # process was off is caught up now instead of waiting for the next
        # minute boundary. coalesce/max_instances prevent a backlog of
        # duplicate interval executions after a long pause.
        self.scheduler.add_job(
            self._tick_market_and_monitors,
            "interval",
            seconds=60,
            id="market_monitors",
            replace_existing=True,
            next_run_time=now,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=300,
        )
        self.scheduler.add_job(
            self._tick_wakeups_and_lifecycle,
            "interval",
            seconds=60,
            id="wakeups_lifecycle",
            replace_existing=True,
            next_run_time=now + timedelta(seconds=2),
            coalesce=True,
            max_instances=1,
            misfire_grace_time=300,
        )
        self.scheduler.add_job(
            self._tick_nightly,
            "cron",
            hour=22,
            minute=30,
            id="nightly_eval",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=12 * 60 * 60,
        )
        self.scheduler.start()
        _scheduler_state["running"] = True
        _scheduler_state["started_at"] = now
        _scheduler_state["last_heartbeat_at"] = now
        log_event(
            logger,
            "SCHEDULER_STARTED",
            timezone="UTC",
            catch_up_tick_at_utc=(now + timedelta(seconds=2)).isoformat(),
            advisory_lock_acquired=_scheduler_state["advisory_lock_acquired"],
        )

    async def stop_async(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        if self._lock_conn is not None:
            try:
                await self._lock_conn.close()
            except Exception:
                pass
            self._lock_conn = None
        _scheduler_state["running"] = False
        _scheduler_state["advisory_lock_acquired"] = False
        log_event(logger, "SCHEDULER_STOPPED")

    def stop(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        _scheduler_state["running"] = False

    async def _tick_market_and_monitors(self) -> None:
        _scheduler_state["last_heartbeat_at"] = utcnow()
        started = time.monotonic()
        factory = get_session_factory()
        try:
            async with factory() as db:
                tickers = await collect_active_global_tickers(db)
                if tickers:
                    await fetch_and_cache_batch(db, tickers, refresh_daily=False)
                events = await evaluate_zero_token_monitors(db)
            if tickers or events:
                log_event(
                    logger,
                    "MARKET_MONITOR_TICK",
                    tickers=tickers,
                    ticker_count=len(tickers),
                    monitor_events=events,
                    duration_ms=round((time.monotonic() - started) * 1000),
                )
        except Exception as exc:
            log_event(
                logger,
                "MARKET_MONITOR_TICK",
                "error",
                error_type=type(exc).__name__,
                detail=str(exc),
                duration_ms=round((time.monotonic() - started) * 1000),
            )
            logger.exception("Error in _tick_market_and_monitors")

    async def _tick_wakeups_and_lifecycle(self) -> None:
        _scheduler_state["last_heartbeat_at"] = utcnow()
        now = utcnow()
        tick_started = time.monotonic()
        factory = get_session_factory()
        try:
            async with factory() as db:
                recovered = await recover_stale_running_wakeups(db, now)
                await recover_stale_running_agent_runs(db, now)
                if recovered:
                    log_event(
                        logger,
                        "SCHEDULER_CATCH_UP_RECOVERY",
                        "warning",
                        recovered_wakeups=recovered,
                    )
                await check_season_lifecycle_and_autopilot(db)

                active_res = await db.execute(
                    select(ArenaSeason).where(ArenaSeason.status == SeasonStatus.ACTIVE.value)
                )
                seasons = list(active_res.scalars().all())
                due_total = 0
                catch_up_total = 0
                for season in seasons:
                    try:
                        if season.mode != AccountMode.VIRTUAL_OVERRIDE.value:
                            reconcile_summary = await reconcile_pending_orders(db, season)
                            if reconcile_summary:
                                log_event(
                                    logger,
                                    "ORDER_RECONCILIATION",
                                    season_id=season.id,
                                    user_id=season.user_id,
                                    summary=reconcile_summary,
                                )

                        if not season.bootstrap_completed and season.autopilot_enabled:
                            await self._run_bootstrap_with_backoff(db, season, now)
                            continue

                        wu_res = await db.execute(
                            select(ScheduledWakeup).where(
                                ScheduledWakeup.season_id == season.id,
                                ScheduledWakeup.status.in_(["pending", "deferred"]),
                                ScheduledWakeup.run_at_utc <= now,
                            ).order_by(ScheduledWakeup.run_at_utc.asc())
                        )
                        due = list(wu_res.scalars().all())
                        if due:
                            due_total += len(due)
                            # Economy throttle (patch 6): when the agent
                            # long-term does not cover its run cost, routine
                            # checks run at most every 12/24 h. Critical,
                            # monitor and scanner wakeups still run; manual
                            # runs are never throttled. Position risk is
                            # untouched.
                            _urgent = any(
                                w.priority == "critical"
                                or (w.context_note or "").startswith(
                                    ("Monitor triggered:", "Scanner:")
                                )
                                for w in due
                            )
                            if not _urgent and season.bootstrap_completed:
                                _hud = await build_season_hud(db, season)
                                _interval_h = int(
                                    _hud.get("economy_min_routine_run_interval_hours") or 0
                                )
                                if _interval_h > 0:
                                    _last = (
                                        await db.execute(
                                            select(AgentRun)
                                            .where(
                                                AgentRun.season_id == season.id,
                                                AgentRun.dry_run.is_(False),
                                            )
                                            .order_by(AgentRun.created_at.desc())
                                            .limit(1)
                                        )
                                    ).scalars().first()
                                    _last_at = None
                                    if _last is not None:
                                        _last_at = _aware_utc(
                                            _last.finished_at or _last.created_at
                                        )
                                    if _last_at is not None and now - _last_at < timedelta(hours=_interval_h):
                                        _retry_at = _last_at + timedelta(hours=_interval_h)
                                        for _w in due:
                                            _w.status = "deferred"
                                            _w.run_at_utc = _retry_at
                                            if "economy throttle" not in (_w.context_note or ""):
                                                _w.context_note = (
                                                    (_w.context_note or "")
                                                    + f" [economy throttle: {_hud.get('economy_reason_cs')}]"
                                                ).strip()[:2000]
                                        await db.commit()
                                        log_event(
                                            logger, "ECONOMY_RUN_THROTTLED", "warning",
                                            season_id=season.id, user_id=season.user_id,
                                            level=_hud.get("economy_level"),
                                            retry_at_utc=_retry_at.isoformat(),
                                            detail=_hud.get("economy_reason_cs"),
                                        )
                                        continue
                            # Several checks missed while the server was off
                            # become ONE catch-up run. Running each stale
                            # check separately would burn quota and could
                            # trade repeatedly on the same fresh snapshot.
                            primary = max(
                                due,
                                key=lambda w: (
                                    1 if w.priority == "critical" else 0,
                                    _aware_utc(w.run_at_utc),
                                ),
                            )
                            scheduling = wakeup_scheduling_metadata(due, now, primary.id)
                            if scheduling["catch_up"]:
                                catch_up_total += len(due)
                                _scheduler_state["last_catch_up_at"] = now
                                _scheduler_state["last_catch_up_wakeups"] = len(due)
                            merged_focus = merge_wakeup_focus(due)
                            if merged_focus:
                                primary.focus = merged_focus
                            for wakeup in due:
                                if wakeup.id == primary.id:
                                    wakeup.status = "running"
                                    wakeup.last_attempt_at = now
                                else:
                                    wakeup.status = "superseded"
                                    wakeup.executed_at = now
                            await db.commit()
                            trigger = (
                                "catch_up_wakeup"
                                if scheduling["catch_up"]
                                else "monitor_wakeup"
                                if (primary.context_note or "").startswith("Monitor triggered:")
                                else "scheduled_wakeup"
                            )
                            log_event(
                                logger,
                                "WAKEUP_CATCH_UP_STARTED" if scheduling["catch_up"] else "WAKEUP_STARTED",
                                "overdue" if scheduling["catch_up"] else "ok",
                                wakeup_id=primary.id,
                                season_id=season.id,
                                user_id=season.user_id,
                                priority=primary.priority,
                                focus=merged_focus or None,
                                scheduling=scheduling,
                            )
                            try:
                                result = await run_agent_cycle(
                                    db,
                                    season,
                                    is_bootstrap=not season.bootstrap_completed,
                                    priority=primary.priority,
                                    trigger_reason=trigger,
                                    focus=merged_focus,
                                    scheduling=scheduling,
                                    run_id=f"wakeup-{primary.id}",
                                )
                                run_ok = bool(result.get("ok"))
                                run_deferred = bool(result.get("deferred"))
                                run_error = str(result.get("error") or "agent cycle failed")
                            except Exception as exc:
                                run_ok, run_deferred, run_error = False, False, str(exc)
                                log_event(
                                    logger,
                                    "WAKEUP_FAILED",
                                    "error",
                                    wakeup_id=primary.id,
                                    season_id=season.id,
                                    user_id=season.user_id,
                                    error_type=type(exc).__name__,
                                    detail=str(exc),
                                    scheduling=scheduling,
                                )
                                logger.exception("Wakeup %s failed", primary.id)
                            if run_ok or run_deferred:
                                # Deferred: router already scheduled the retry
                                # wakeup (preserving focus); this one is done.
                                primary.status = "executed"
                                primary.executed_at = utcnow()
                                log_event(
                                    logger,
                                    "WAKEUP_FINISHED",
                                    "deferred" if run_deferred else "ok",
                                    wakeup_id=primary.id,
                                    season_id=season.id,
                                    user_id=season.user_id,
                                    scheduling=scheduling,
                                )
                            else:
                                await defer_wakeup_with_backoff(db, primary, now, run_error)
                            await db.commit()

                        await ensure_watchdog_wakeup(db, season, now)
                    except Exception as exc:
                        log_event(
                            logger,
                            "SCHEDULER_SEASON_TICK",
                            "error",
                            season_id=season.id,
                            user_id=season.user_id,
                            error_type=type(exc).__name__,
                            detail=str(exc),
                        )
                        logger.exception("Error processing season %s in scheduler tick", season.id)
                if due_total or recovered:
                    log_event(
                        logger,
                        "SCHEDULER_WAKEUP_TICK",
                        "overdue" if catch_up_total else "ok",
                        active_seasons=len(seasons),
                        due_wakeups=due_total,
                        catch_up_wakeups=catch_up_total,
                        recovered_wakeups=recovered,
                        duration_ms=round((time.monotonic() - tick_started) * 1000),
                    )
        except Exception as exc:
            log_event(
                logger,
                "SCHEDULER_WAKEUP_TICK",
                "error",
                error_type=type(exc).__name__,
                detail=str(exc),
                duration_ms=round((time.monotonic() - tick_started) * 1000),
            )
            logger.exception("Error in _tick_wakeups_and_lifecycle")

    async def _run_bootstrap_with_backoff(
        self, db: AsyncSession, season: ArenaSeason, now: datetime
    ) -> None:
        """Bootstrap exactly once successfully; failures retry with backoff.

        A pending/deferred/running wakeup in the future (quota defer or a
        scheduled bootstrap retry) suppresses the per-minute bootstrap
        attempt. Due wakeups missed while the server was off are coalesced
        into one catch-up bootstrap, preserving every focus.
        """
        future_res = await db.execute(
            select(ScheduledWakeup).where(
                ScheduledWakeup.season_id == season.id,
                ScheduledWakeup.status.in_(["pending", "deferred", "running"]),
                ScheduledWakeup.run_at_utc > now,
            )
        )
        if future_res.scalars().first() is not None:
            return  # retry already scheduled; do not spam every minute

        due_res = await db.execute(
            select(ScheduledWakeup).where(
                ScheduledWakeup.season_id == season.id,
                ScheduledWakeup.status.in_(["pending", "deferred"]),
                ScheduledWakeup.run_at_utc <= now,
            ).order_by(ScheduledWakeup.run_at_utc.asc())
        )
        due = list(due_res.scalars().all())
        wakeup = due[-1] if due else None
        if wakeup is not None and _attempt_from_note(wakeup.context_note) > MAX_RUN_ATTEMPTS:
            wakeup.status = "cancelled"
            for other in due:
                if other.id != wakeup.id:
                    other.status = "superseded"
                    other.executed_at = now
            await db.commit()
            return

        scheduling = (
            wakeup_scheduling_metadata(due, now, wakeup.id if wakeup else None)
            if due
            else {
                "catch_up": False,
                "overdue_seconds": 0,
                "started_at_utc": now.isoformat(),
            }
        )
        focus = merge_wakeup_focus(due) or (
            "Day 0 bootstrap: projít portfolio, sledované tickery a blacklist, rizika a navrhnout hlídače i další kontroly."
        )
        if wakeup is not None:
            wakeup.focus = focus
            wakeup.status = "running"
            wakeup.last_attempt_at = now
            for other in due:
                if other.id != wakeup.id:
                    other.status = "superseded"
                    other.executed_at = now
            await db.commit()
            if scheduling["catch_up"]:
                _scheduler_state["last_catch_up_at"] = now
                _scheduler_state["last_catch_up_wakeups"] = len(due)
                log_event(
                    logger,
                    "BOOTSTRAP_CATCH_UP_STARTED",
                    "overdue",
                    wakeup_id=wakeup.id,
                    season_id=season.id,
                    user_id=season.user_id,
                    focus=focus,
                    scheduling=scheduling,
                )

        try:
            result = await run_agent_cycle(
                db,
                season,
                is_bootstrap=True,
                trigger_reason="catch_up_bootstrap" if scheduling["catch_up"] else "autopilot_bootstrap",
                focus=focus,
                scheduling=scheduling,
                run_id=f"wakeup-{wakeup.id}" if wakeup is not None else None,
            )
            run_ok = bool(result.get("ok"))
            run_deferred = bool(result.get("deferred"))
            run_error = str(result.get("error") or "bootstrap failed")
        except Exception as exc:
            run_ok, run_deferred, run_error = False, False, str(exc)
            log_event(
                logger,
                "BOOTSTRAP_FAILED",
                "error",
                season_id=season.id,
                user_id=season.user_id,
                wakeup_id=wakeup.id if wakeup else None,
                error_type=type(exc).__name__,
                detail=str(exc),
                scheduling=scheduling,
            )
            logger.exception("Bootstrap failed for season %s", season.id)

        if run_ok or run_deferred:
            if wakeup is not None:
                wakeup.status = "executed"
                wakeup.executed_at = utcnow()
                await db.commit()
            return

        if wakeup is None:
            wakeup = ScheduledWakeup(
                user_id=season.user_id,
                season_id=season.id,
                run_at_utc=now,
                priority="routine",
                focus=focus,
                context_note="autopilot_bootstrap_retry",
                status="deferred",
            )
            db.add(wakeup)
            await db.flush()
        await defer_wakeup_with_backoff(db, wakeup, now, run_error)
        await db.commit()

    async def _tick_nightly(self) -> None:
        started = time.monotonic()
        log_event(logger, "NIGHTLY_JOB_STARTED")
        factory = get_session_factory()
        try:
            async with factory() as db:
                tickers = await collect_active_global_tickers(db)
                if tickers:
                    await fetch_and_cache_batch(db, tickers, refresh_daily=True)
                summary = await run_nightly_evaluation_and_retention(db)
                summary = {**summary, "daily_summaries_sent": await send_daily_summaries(db)}
            log_event(
                logger,
                "NIGHTLY_JOB_FINISHED",
                tickers=tickers,
                summary=summary,
                duration_ms=round((time.monotonic() - started) * 1000),
            )
        except Exception as exc:
            log_event(
                logger,
                "NIGHTLY_JOB_FINISHED",
                "error",
                error_type=type(exc).__name__,
                detail=str(exc),
                duration_ms=round((time.monotonic() - started) * 1000),
            )
            logger.exception("Error in _tick_nightly")


arena_scheduler = ArenaScheduler()
