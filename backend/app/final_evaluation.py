"""End-of-season evaluation: early finish and period end share one path.

The report is built from concrete records first (agent runs, theses,
evaluations, order audit, positions, cash) and only then enriched by one
model call routed through the existing ``post_mortem`` action. When the
model is unavailable the deterministic report still stands and the reason
is named. Recommendations are split into prompt changes and system
changes so the owner can act on each separately.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AgentRun,
    MarketCache,
    ArenaSeason,
    Monitor,
    OrderAuditLog,
    ScheduledWakeup,
    SeasonFinalEvaluation,
    SeasonStatus,
    SurvivalJournal,
    ThesisEvaluation,
    TradeThesis,
    VirtualCashBalance,
    VirtualPosition,
    utcnow,
)
from app.agent_economics import (
    assess_economy,
    advisor_summary,
    best_prompt,
    detect_anomalies,
    prompt_performance,
    summarize_cost_rows,
)
from app.db.models import PromptProposal, QuotaUsageLog
from app.evaluator.nightly import generate_post_mortem_lessons
from app.observability import log_event

import logging

logger = logging.getLogger(__name__)

REPORT_SECTIONS = (
    "summary",
    "what_worked",
    "mistakes",
    "missed_opportunities",
    "system_problems",
    "prompt_recommendations",
    "system_recommendations",
)


def _f(value: Any) -> float:
    try:
        return float(Decimal(str(value)))
    except Exception:
        return 0.0


def _counter_dict(counter: Counter) -> dict[str, int]:
    return {str(k): int(v) for k, v in counter.most_common()}


TRADE_ACTIONS = ("BUY", "SELL", "AUTO_SL", "AUTO_TP")


async def evaluate_open_theses_at_season_end(
    db: AsyncSession, season: ArenaSeason
) -> int:
    """Close every still-open thesis at the season-end price (patch 8).

    Season 1 ended with 27 OPEN theses and avg_brier null because only
    TP/SL/TIME_EXPIRED counted. At finish, each thesis with a ticker and
    entry price is judged against the latest cached price: BUY wins if
    price rose, SELL if it fell, HOLD if the price did not run away
    (> +1 % would have been a missed move). Outcome SEASON_END with a
    Brier score; theses without price data stay OPEN and are named in
    metrics, never invented.
    """
    rows = list(
        (
            await db.execute(
                select(TradeThesis, ThesisEvaluation)
                .outerjoin(
                    ThesisEvaluation, ThesisEvaluation.thesis_id == TradeThesis.id
                )
                .where(TradeThesis.season_id == season.id)
            )
        ).all()
    )
    tickers = {th.yf_ticker for th, _ in rows if th.yf_ticker}
    prices: dict[str, Decimal] = {}
    if tickers:
        for row in (
            await db.execute(
                select(MarketCache).where(MarketCache.yf_ticker.in_(tickers))
            )
        ).scalars().all():
            if row.price is not None and Decimal(row.price) > 0:
                prices[row.yf_ticker] = Decimal(row.price)
    evaluated = 0
    for thesis, ev in rows:
        if (thesis.grounding_status or "") == "hard_fail":
            continue
        if ev is not None and ev.triple_barrier_outcome in (
            "TP", "SL", "TIME_EXPIRED", "SEASON_END",
        ):
            continue
        entry = Decimal(thesis.entry_price or 0)
        price = prices.get(thesis.yf_ticker or "")
        if entry <= 0 or price is None:
            continue
        move_pct = ((price - entry) / entry * Decimal("100")).quantize(
            Decimal("0.0001")
        )
        action = (thesis.action or "HOLD").upper()
        if action == "BUY":
            realized, success = move_pct, move_pct > 0
        elif action == "SELL":
            realized, success = -move_pct, move_pct < 0
        else:  # HOLD: waiting was right unless the price ran away up
            realized, success = move_pct, move_pct <= Decimal("1")
        confidence = Decimal(thesis.confidence or Decimal("0.5"))
        brier = ((confidence - (Decimal("1") if success else Decimal("0"))) ** 2).quantize(
            Decimal("0.000001")
        )
        if ev is None:
            ev = ThesisEvaluation(
                thesis_id=thesis.id, triple_barrier_outcome="SEASON_END"
            )
            db.add(ev)
        ev.triple_barrier_outcome = "SEASON_END"
        ev.realized_return_pct = realized
        ev.brier_score = brier
        ev.evaluated_at = utcnow()
        evaluated += 1
    if evaluated:
        await db.flush()
    return evaluated


async def collect_metrics(db: AsyncSession, season: ArenaSeason) -> dict[str, Any]:
    runs = list(
        (
            await db.execute(
                select(AgentRun)
                .where(AgentRun.season_id == season.id)
                .order_by(AgentRun.created_at.asc())
            )
        ).scalars().all()
    )
    theses_rows = list(
        (
            await db.execute(
                select(TradeThesis, ThesisEvaluation)
                .outerjoin(ThesisEvaluation, ThesisEvaluation.thesis_id == TradeThesis.id)
                .where(TradeThesis.season_id == season.id)
                .order_by(TradeThesis.created_at.asc())
            )
        ).all()
    )
    audit_rows = list(
        (
            await db.execute(
                select(OrderAuditLog)
                .where(OrderAuditLog.season_id == season.id)
                .order_by(OrderAuditLog.created_at.asc())
            )
        ).scalars().all()
    )
    # Patch 8: scheduled wakeups (and blacklist/track proposals) are
    # audit events, not trade orders. Season 1 counted a cancelled
    # wakeup in orders.total/rejected next to 2 real BUYs.
    orders = [o for o in audit_rows if (o.action or "") in TRADE_ACTIONS]
    wakeup_rows = [o for o in audit_rows if (o.action or "") == "WAKEUP"]
    other_audit = [
        o for o in audit_rows
        if (o.action or "") not in TRADE_ACTIONS and (o.action or "") != "WAKEUP"
    ]
    # Legacy hard-fail HOLD theses (pre-patch-8) are failed runs, not
    # theses; exclude them so runs/theses actions agree.
    hard_fail_theses = sum(
        1 for th, _ in theses_rows if (th.grounding_status or "") == "hard_fail"
    )
    theses_rows = [
        (th, ev) for th, ev in theses_rows
        if (th.grounding_status or "") != "hard_fail"
    ]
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
    cash = list(
        (
            await db.execute(
                select(VirtualCashBalance).where(
                    VirtualCashBalance.season_id == season.id
                )
            )
        ).scalars().all()
    )

    live_runs = [r for r in runs if not r.dry_run]
    hard_fails = [r for r in live_runs if (r.grounding_status or "") == "hard_fail"]
    # Aggregate hard-fail reasons so repeated identical failures read as
    # one named cause with a count, not N generic failures.
    reason_counter: Counter = Counter()
    for r in hard_fails:
        note = (r.grounding_notes or r.error or "bez uvedeného důvodu").strip()
        reason_counter[note[:200]] += 1

    # Patch 9: every rebalance (sell leg -> buy / cash freeing) with
    # its recorded reason, from the decision/execution JSON of runs.
    rebalancing = []
    for r in live_runs:
        dec = r.decision or {}
        execution = r.execution or {}
        reason = (
            execution.get("rebalance_reason")
            or dec.get("rebalance_reason")
            or (dec.get("rebalance") or {}).get("reason")
            or ""
        )
        legs = execution.get("legs") or []
        sell_leg = next(
            (leg for leg in legs if leg.get("leg") == "rebalance_sell"), None
        )
        if dec.get("rebalance") or sell_leg:
            rebalancing.append({
                "date": r.created_at.isoformat() if r.created_at else "",
                "sell_ticker": (sell_leg or {}).get("t212_ticker")
                or (dec.get("rebalance") or {}).get("sell_yf_ticker")
                or (dec.get("rebalance") or {}).get("sell_t212_ticker") or "",
                "buy_ticker": dec.get("yf_ticker") or dec.get("t212_ticker") or "",
                "action": dec.get("action") or "",
                "reason": str(reason)[:500],
                "sell_ok": (sell_leg or {}).get("ok"),
                "how": (sell_leg or {}).get("how") or "",
                "target_weights": dec.get("target_weights") or [],
            })
    durations = [r.duration_ms for r in live_runs if r.duration_ms]
    actions = Counter(
        str((r.decision or {}).get("action") or "NONE").upper() for r in live_runs
    )

    outcomes = Counter(
        ev.triple_barrier_outcome if ev else "OPEN" for _, ev in theses_rows
    )
    evaluated = [(th, ev) for th, ev in theses_rows if ev is not None]
    returns = [_f(ev.realized_return_pct) for _, ev in evaluated]
    alphas = [_f(ev.alpha_vs_benchmark_pct) for _, ev in evaluated]
    briers = [_f(ev.brier_score) for _, ev in evaluated if ev.brier_score is not None]
    maes = [_f(ev.mae_pct) for _, ev in evaluated]
    high_conf_losses = [
        {
            "ticker": th.yf_ticker or th.t212_ticker,
            "confidence": _f(th.confidence),
            "return_pct": _f(ev.realized_return_pct),
            "date": th.created_at.isoformat() if th.created_at else "",
        }
        for th, ev in evaluated
        if ev.triple_barrier_outcome == "SL" and _f(th.confidence) >= 0.75
    ]
    best = max(evaluated, key=lambda p: _f(p[1].realized_return_pct), default=None)
    worst = min(evaluated, key=lambda p: _f(p[1].realized_return_pct), default=None)

    def _trade_ref(pair) -> dict[str, Any] | None:
        if pair is None:
            return None
        th, ev = pair
        return {
            "ticker": th.yf_ticker or th.t212_ticker,
            "action": th.action,
            "confidence": _f(th.confidence),
            "outcome": ev.triple_barrier_outcome,
            "return_pct": _f(ev.realized_return_pct),
            "alpha_pct": _f(ev.alpha_vs_benchmark_pct),
            "date": th.created_at.isoformat() if th.created_at else "",
            "provider": th.provider,
            "model": th.model_used,
            "strategy": th.strategy,
        }

    order_status = Counter(o.status_code for o in orders)
    rejected = [
        {
            "action": o.action,
            "ticker": o.t212_ticker or "",
            "status_code": o.status_code,
            "detail": (o.detail or "")[:200],
            "date": o.created_at.isoformat() if o.created_at else "",
        }
        for o in orders
        if str(o.status_code) not in ("200", "OK", "ok")
    ]

    # Legacy telemetry (pre-patch-6) has season_id NULL; attribute this
    # user's unassigned calls inside the season window so agy telemetry
    # does not read 0 calls/tokens for real runs (patch 8).
    _window_start = season.started_at
    if _window_start is not None and _window_start.tzinfo is None:
        _window_start = _window_start.replace(tzinfo=timezone.utc)
    _window_end = season.ends_at or utcnow()
    if _window_end.tzinfo is None:
        _window_end = _window_end.replace(tzinfo=timezone.utc)
    _legacy = or_(
        QuotaUsageLog.season_id == season.id,
        (
            QuotaUsageLog.season_id.is_(None)
            & (QuotaUsageLog.user_id == season.user_id)
            & (QuotaUsageLog.created_at >= _window_start)
            & (QuotaUsageLog.created_at <= _window_end)
        ) if _window_start is not None else QuotaUsageLog.season_id == season.id,
    )
    cost_rows = list(
        (
            await db.execute(
                select(QuotaUsageLog)
                .where(_legacy)
                .order_by(QuotaUsageLog.created_at.asc())
            )
        ).scalars().all()
    )
    cost_summary = summarize_cost_rows(cost_rows)
    performance = prompt_performance(runs, theses_rows, cost_rows)
    anomalies = detect_anomalies(
        runs=runs, orders=orders, cost_rows=cost_rows, season_active=False
    )
    # Last recorded equity (HUD snapshot of the latest run); unknown stays
    # unknown instead of a reconstructed guess.
    equity_czk = None
    for run in reversed(runs):
        snap = run.input_snapshot or {}
        hud = snap.get("hud") if isinstance(snap, dict) else None
        if isinstance(hud, dict) and hud.get("equity_czk") is not None:
            try:
                equity_czk = Decimal(str(hud["equity_czk"]))
            except Exception:
                equity_czk = None
            break
    pnl_czk = (
        equity_czk - Decimal(season.initial_budget_czk)
        if equity_czk is not None
        else None
    )

    started = season.started_at
    if started is not None and started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    now = utcnow()
    days_run = max(0, (now - started).days) if started else 0

    return {
        "season": {
            "name": season.name,
            "number": season.season_number,
            "mode": season.mode,
            "strategy": season.strategy,
            "duration_days": season.duration_days,
            "days_run": days_run,
            "started_at": started.isoformat() if started else "",
            "planned_ends_at": season.ends_at.isoformat() if season.ends_at else "",
            "initial_budget_czk": _f(season.initial_budget_czk),
            "loss_budget_czk": _f(season.loss_budget_czk)
            if season.loss_budget_czk is not None
            else None,
            "target_benchmark": season.target_benchmark,
        },
        "runs": {
            "total": len(runs),
            "live": len(live_runs),
            "dry": len(runs) - len(live_runs),
            "ok": sum(1 for r in live_runs if r.ok),
            "deferred": sum(1 for r in live_runs if r.deferred),
            "hard_fail": len(hard_fails),
            "hard_fail_reasons": [
                {"reason": reason, "count": count}
                for reason, count in reason_counter.most_common(10)
            ],
            "actions": _counter_dict(actions),
            "providers": _counter_dict(Counter(r.provider or "?" for r in live_runs)),
            "models": _counter_dict(Counter(r.model_used or "?" for r in live_runs)),
            "prompt_versions": _counter_dict(
                Counter(r.prompt_version_tag or "?" for r in live_runs)
            ),
            "avg_duration_ms": int(sum(durations) / len(durations)) if durations else None,
            "errors": _counter_dict(
                Counter((r.error or "")[:160] for r in live_runs if r.error)
            ),
        },
        "theses": {
            "total": len(theses_rows),
            "executed": sum(1 for th, _ in theses_rows if th.executed),
            "by_action": _counter_dict(Counter(th.action for th, _ in theses_rows)),
            "outcomes": _counter_dict(outcomes),
            "avg_return_pct": round(sum(returns) / len(returns), 4) if returns else None,
            "avg_alpha_pct": round(sum(alphas) / len(alphas), 4) if alphas else None,
            "avg_brier": round(sum(briers) / len(briers), 4) if briers else None,
            "avg_mae_pct": round(sum(maes) / len(maes), 4) if maes else None,
            "high_confidence_losses": high_conf_losses,
            "best": _trade_ref(best),
            "worst": _trade_ref(worst),
            "strategies": _counter_dict(Counter(th.strategy for th, _ in theses_rows)),
            "hard_fail_theses_excluded": hard_fail_theses,
            "brier_count": len(briers),
            "open_without_price": outcomes.get("OPEN", 0),
        },
        "orders": {
            "total": len(orders),
            "by_status": _counter_dict(order_status),
            "by_action": _counter_dict(Counter(o.action for o in orders)),
            "fx_fees_czk": round(sum(_f(o.fx_fee_czk) for o in orders), 2),
            "rejected": rejected[:20],
        },
        "wakeups": {
            "total": len(wakeup_rows),
            "by_status": _counter_dict(Counter(o.status_code for o in wakeup_rows)),
            "cancelled": sum(
                1 for o in wakeup_rows if o.status_code == "WAKEUP_CANCELLED"
            ),
        },
        "other_audit": {
            "total": len(other_audit),
            "by_action": _counter_dict(Counter(o.action for o in other_audit)),
        },
        "open_positions": [
            {
                "ticker": p.yf_ticker or p.t212_ticker,
                "quantity": _f(p.quantity),
                "avg_entry_price": _f(p.avg_entry_price),
                "currency": p.currency,
                "stop_loss": _f(p.stop_loss) if p.stop_loss is not None else None,
                "take_profit": _f(p.take_profit) if p.take_profit is not None else None,
                "strategy": p.strategy,
            }
            for p in positions
        ],
        "cash": [
            {"currency": c.currency, "amount": _f(c.amount), "reserved": _f(c.reserved_amount)}
            for c in cash
        ],
        "lessons": [str(x) for x in (season.post_mortem_lessons or [])],
        # Patch 6: model-run cost as its own report item + goal, prompt
        # versions judged from data, anomalies named.
        "model_costs": cost_summary,
        "economy": assess_economy(
            pnl_czk=pnl_czk,
            cost_czk=Decimal(cost_summary["known_cost_czk"]),
            unknown_cost_calls=cost_summary["unknown_cost_calls"],
            live_runs=len(live_runs),
            days_elapsed=days_run,
            duration_days=int(season.duration_days or 0),
        ),
        "equity_czk": _f(equity_czk) if equity_czk is not None else None,
        "pnl_czk": _f(pnl_czk) if pnl_czk is not None else None,
        "prompt_performance": performance,
        "best_prompt": best_prompt(performance),
        "anomalies": anomalies,
        "advisor": advisor_summary(runs, theses_rows, cost_rows),
        "rebalancing": {
            "total": len(rebalancing),
            "with_reason": sum(1 for x in rebalancing if x["reason"]),
            "records": rebalancing,
        },
    }


def deterministic_report(metrics: dict[str, Any], trigger: str) -> dict[str, Any]:
    """Sectioned findings derived only from the numbers, no model needed."""
    runs = metrics["runs"]
    theses = metrics["theses"]
    orders = metrics["orders"]
    season = metrics["season"]

    what_worked: list[str] = []
    mistakes: list[str] = []
    missed: list[str] = []
    system_problems: list[str] = []
    prompt_recs: list[str] = []
    system_recs: list[str] = []

    tp = theses["outcomes"].get("TP", 0)
    sl = theses["outcomes"].get("SL", 0)
    if tp:
        what_worked.append(f"{tp} tezí dosáhlo take-profitu (TP) proti {sl} stop-lossům (SL).")
    if theses["best"]:
        b = theses["best"]
        what_worked.append(
            f"Nejlepší obchod: {b['ticker']} {b['return_pct']:+.2f} % "
            f"(alpha {b['alpha_pct']:+.2f} %, jistota {b['confidence']:.2f})."
        )
    if runs["live"] and runs["hard_fail"] == 0:
        what_worked.append(
            f"Všech {runs['live']} živých běhů prošlo Grounding Gate bez hard failu."
        )

    for loss in theses["high_confidence_losses"]:
        mistakes.append(
            f"Ztráta s vysokou jistotou: {loss['ticker']} jistota "
            f"{loss['confidence']:.2f}, výnos {loss['return_pct']:+.2f} %."
        )
    if theses["worst"] and theses["worst"]["return_pct"] < 0:
        w = theses["worst"]
        mistakes.append(
            f"Nejhorší obchod: {w['ticker']} {w['return_pct']:+.2f} % "
            f"(výsledek {w['outcome']}, jistota {w['confidence']:.2f})."
        )
    if theses["avg_brier"] is not None and theses["avg_brier"] > 0.25:
        mistakes.append(
            f"Kalibrace jistoty je slabá: průměrné Brier skóre {theses['avg_brier']:.3f} "
            "(0 je dokonalé, 0,25 odpovídá hádání)."
        )
        prompt_recs.append(
            "Do promptu přidat kalibrační pokyn: jistotu nad 0,75 používat jen "
            "s konkrétním katalyzátorem a pojmenovaným rizikem v bear case."
        )

    holds = runs["actions"].get("HOLD", 0)
    buys = runs["actions"].get("BUY", 0)
    if runs["live"] >= 10 and buys == 0:
        missed.append(
            f"Agent za {runs['live']} živých běhů ani jednou nekoupil "
            f"({holds}× HOLD) — kapitál ležel ladem."
        )
        prompt_recs.append(
            "V promptu zdůraznit měkký tlak: hotovost nevydělává, HOLD musí mít "
            "konkrétní důvod vázaný na data, ne obecnou opatrnost."
        )
    elif runs["live"] and holds / max(runs["live"], 1) > 0.9:
        missed.append(
            f"HOLD tvořil {holds} z {runs['live']} rozhodnutí — zkontrolovat, "
            "jestli práh pro nákup není příliš přísný."
        )

    for item in runs["hard_fail_reasons"]:
        system_problems.append(
            f"Grounding Gate hard fail {item['count']}×: {item['reason']}"
        )
    if runs["hard_fail"]:
        system_recs.append(
            "Opravit příčiny hard failů výše v parseru/gate a přidat regresní "
            "testy přesně těchto tvarů odpovědí z produkce."
        )
        prompt_recs.append(
            "V promptu zopakovat přesný tvar rozhodnutí a pravidlo, že ticker "
            "a cena musí sedět se snapshotem, jinak HOLD."
        )
    if runs["deferred"]:
        system_problems.append(
            f"{runs['deferred']} běhů bylo odloženo (kvóty/dostupnost providera)."
        )
        system_recs.append(
            "Zkontrolovat kvóty a fallback řetěz modelů, aby odložení "
            "neblokovala kontroly v tržních hodinách."
        )
    for err, count in list(runs["errors"].items())[:5]:
        if err:
            system_problems.append(f"Chyba běhu {count}×: {err}")
    for rej in orders["rejected"][:10]:
        system_problems.append(
            f"Odmítnutá objednávka {rej['action']} {rej['ticker']}: "
            f"{rej['status_code']} {rej['detail']}".strip()
        )
    if orders["fx_fees_czk"] > 0:
        system_problems.append(
            f"FX poplatky celkem {orders['fx_fees_czk']:.2f} Kč."
        )

    if metrics["open_positions"]:
        tickers = ", ".join(p["ticker"] for p in metrics["open_positions"])
        system_problems.append(
            f"Po ukončení zůstávají otevřené pozice ({tickers}); agent už je "
            "neřídí, SL/TP hlídače sezóny neběží — rozhodnout ručně."
        )

    costs = metrics.get("model_costs") or {}
    economy = metrics.get("economy") or {}
    if costs.get("calls"):
        system_problems.append(
            f"Cena běhů modelů (samostatná položka, neodečítá se z hotovosti): "
            f"{costs.get('known_cost_czk')} Kč za {costs.get('calls')} volání"
            + (f", z toho {costs.get('free_calls')} free" if costs.get("free_calls") else "")
            + (f", {costs.get('unknown_cost_calls')} s neznámou cenou" if costs.get("unknown_cost_calls") else "")
            + f". {economy.get('reason_cs', '')}"
        )
        if not economy.get("covering_cost"):
            system_recs.append(
                "Agent cenu běhů nepokrývá: rutinní kontroly se škrtí a práh "
                "jistoty roste (rizikovost pozic se nemění); zvážit levnější/free "
                "model pro rutinní akce nebo zadat ceník providera."
            )
    advisor = metrics.get("advisor") or {}
    if advisor.get("invoked"):
        what_worked.append(
            f"Nestranný rádce vyvolán {advisor['invoked']}× "
            f"(rad {advisor['advised']}, přeskočeno {advisor['skipped']}), "
            f"agent radu následoval {advisor['followed']}× a ignoroval "
            f"{advisor['ignored']}×"
            + (f", z toho {advisor['ignored_without_reason']}× bez důvodu"
               if advisor.get("ignored_without_reason") else "")
            + f". Cena rádce zvlášť: {advisor['cost_czk']} Kč"
            + (f" ({advisor['unknown_cost_calls']} volání s neznámou cenou)"
               if advisor.get("unknown_cost_calls") else "")
            + f". {advisor['verdict_cs']}"
        )
    rebalancing = metrics.get("rebalancing") or {}
    if rebalancing.get("total"):
        what_worked.append(
            f"Rebalancování provedeno/navrženo {rebalancing['total']}×, "
            f"s zaznamenaným důvodem {rebalancing.get('with_reason', 0)}×."
        )
        for rec in rebalancing.get("records", [])[:10]:
            what_worked.append(
                f"Rebalancování {rec.get('sell_ticker')} -> "
                f"{rec.get('buy_ticker') or 'hotovost'}"
                + (f" ({rec['how']})" if rec.get("how") else "")
                + f": {rec.get('reason') or 'důvod nezaznamenán'}"
            )
        if rebalancing.get("with_reason", 0) < rebalancing["total"]:
            prompt_recs.append(
                "Každé rebalancování musí mít rebalance_reason (proč slabší "
                "pozice ustupuje silnější); bez důvodu se nedá vyhodnotit."
            )
    best = metrics.get("best_prompt")
    if best:
        what_worked.append(
            f"Nejlepší prompt podle dat: {best['version_tag']} "
            f"(skóre {best['score']}, {best['live_runs']} živých běhů). "
            f"{best.get('caveat_cs', '')}".strip()
        )
    for anomaly in metrics.get("anomalies") or []:
        system_problems.append(
            f"Neobvyklé chování: {anomaly['title_cs']} — {anomaly['detail_cs']}"
        )

    summary = (
        f"Sezóna {season['name']} (#{season['number']}) "
        + ("ukončena předčasně" if trigger == "early" else "dokončena na konci období")
        + f" po {season['days_run']} dnech z plánovaných {season['duration_days']}. "
        f"Živých běhů {runs['live']}, tezí {theses['total']} "
        f"(TP {tp}, SL {sl}), objednávek {orders['total']}, "
        f"hard failů {runs['hard_fail']}."
    )
    if theses["avg_return_pct"] is not None:
        summary += (
            f" Průměrný výnos vyhodnocených tezí {theses['avg_return_pct']:+.2f} %, "
            f"alpha vůči benchmarku {theses['avg_alpha_pct']:+.2f} %."
        )

    return {
        "summary": summary,
        "what_worked": what_worked,
        "mistakes": mistakes,
        "missed_opportunities": missed,
        "system_problems": system_problems,
        "prompt_recommendations": prompt_recs,
        "system_recommendations": system_recs,
        "source": "deterministic",
    }


def parse_model_report(text: str) -> dict[str, Any] | None:
    """Tolerant parse of the model's JSON report; shape only, not substance."""
    if not text or not text.strip():
        return None
    cleaned = re.sub(r"```(?:json)?", "", text).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    # Unwrap a nested report object the model sometimes adds.
    for key in ("report", "evaluation", "final_evaluation"):
        if isinstance(data.get(key), dict):
            data = data[key]
            break
    out: dict[str, Any] = {}
    for section in REPORT_SECTIONS:
        value = data.get(section)
        if section == "summary":
            out[section] = str(value).strip() if value else ""
        elif isinstance(value, list):
            out[section] = [str(v).strip() for v in value if str(v).strip()][:12]
        elif isinstance(value, str) and value.strip():
            out[section] = [value.strip()]
        else:
            out[section] = []
    if not out["summary"] and not any(out[s] for s in REPORT_SECTIONS[1:]):
        return None
    out["source"] = "model"
    return out


def merge_reports(base: dict[str, Any], model: dict[str, Any] | None) -> dict[str, Any]:
    """Deterministic findings stay; model text enriches each section."""
    if not model:
        return base
    merged = dict(base)
    if model.get("summary"):
        merged["summary"] = model["summary"]
        merged["deterministic_summary"] = base["summary"]
    for section in REPORT_SECTIONS[1:]:
        seen = list(base.get(section) or [])
        for item in model.get(section) or []:
            if item not in seen:
                seen.append(item)
        merged[section] = seen
    merged["source"] = "deterministic+model"
    return merged


async def _model_reflection(
    db: AsyncSession, season: ArenaSeason, metrics: dict[str, Any], router: Any | None
) -> tuple[dict[str, Any] | None, str, str, str]:
    """One post_mortem-routed model call. Returns (report, provider, model, error)."""
    if router is None:
        from app.llm_router.router import LLMRouter

        router = LLMRouter()
    system_prompt = (
        "Jsi obchodní agent arény po skončení sezóny. Hodnotíš vlastní akce "
        "výhradně podle dodaných dat, nic si nevymýšlej. Odpověz pouze JSON "
        "objektem s klíči: summary (string), what_worked, mistakes, "
        "missed_opportunities, system_problems, prompt_recommendations, "
        "system_recommendations (vše seznamy krátkých českých vět). "
        "prompt_recommendations jsou konkrétní úpravy systémového promptu, "
        "system_recommendations konkrétní úpravy systému/kódu. Každé tvrzení "
        "opři o číslo z dat."
    )
    user_prompt = (
        "Data sezóny (JSON):\n"
        + json.dumps(metrics, ensure_ascii=False)[:24000]
        + "\n\nVyhodnoť: co se povedlo, co jsi udělal špatně, co jsi mohl "
        "zlepšit, jaké byly systémové problémy a co konkrétně změnit příště "
        "v promptech a co v systému."
    )
    try:
        ok, text, provider, model = await router.generate_text(
            db, season, system_prompt, user_prompt, call_kind="post_mortem"
        )
    except Exception as exc:  # provider failure must not block finishing
        return None, "", "", f"{type(exc).__name__}: {exc}"
    if not ok:
        return None, provider or "", model or "", model or "model call failed"
    parsed = parse_model_report(text)
    if parsed is None:
        return None, provider or "", model or "", "model returned unparseable report"
    return parsed, provider or "", model or "", ""


async def get_final_evaluation(
    db: AsyncSession, season_id: str
) -> SeasonFinalEvaluation | None:
    return (
        await db.execute(
            select(SeasonFinalEvaluation).where(
                SeasonFinalEvaluation.season_id == season_id
            )
        )
    ).scalars().first()


async def finish_season(
    db: AsyncSession,
    season: ArenaSeason,
    *,
    trigger: str,
    reason: str = "",
    router: Any | None = None,
    use_model: bool = True,
) -> SeasonFinalEvaluation:
    """Finish a season now and store its structured evaluation. Idempotent.

    Positions and cash are left untouched; pending wakeups are cancelled
    and the season stops trading. Rollover stays the caller's decision.
    """
    existing = await get_final_evaluation(db, season.id)
    if existing is not None:
        return existing

    season.status = SeasonStatus.COMPLETED.value
    wakeups = list(
        (
            await db.execute(
                select(ScheduledWakeup).where(
                    ScheduledWakeup.season_id == season.id,
                    ScheduledWakeup.status.in_(["pending", "deferred", "running"]),
                )
            )
        ).scalars().all()
    )
    for wakeup in wakeups:
        wakeup.status = "cancelled"

    await evaluate_open_theses_at_season_end(db, season)
    lessons = await generate_post_mortem_lessons(db, season)
    season.post_mortem_lessons = lessons

    metrics = await collect_metrics(db, season)
    report = deterministic_report(metrics, trigger)
    provider = model_used = model_error = ""
    if use_model:
        model_report, provider, model_used, model_error = await _model_reflection(
            db, season, metrics, router
        )
        report = merge_reports(report, model_report)
    else:
        model_error = "model reflection disabled for this finish"

    # Prompt recommendations are a proposal only (patch 6): stored pending
    # for the owner's approval, never applied by the agent/system itself.
    prompt_recs = [str(x) for x in (report.get("prompt_recommendations") or []) if str(x).strip()]
    if prompt_recs:
        existing_proposal = (
            await db.execute(
                select(PromptProposal).where(
                    PromptProposal.season_id == season.id,
                    PromptProposal.source == "final_evaluation",
                )
            )
        ).scalars().first()
        if existing_proposal is None:
            current_tag = ""
            if season.prompt_version_id:
                from app.db.models import PromptVersion as _PV

                _pv = await db.get(_PV, season.prompt_version_id)
                current_tag = _pv.version_tag if _pv else ""
            db.add(
                PromptProposal(
                    user_id=season.user_id,
                    season_id=season.id,
                    parent_version_tag=current_tag,
                    title="Návrh úprav promptu ze závěrečného vyhodnocení",
                    reason=report.get("summary", "")[:2000],
                    suggested_change="\n".join(f"- {item}" for item in prompt_recs)[:8000],
                    source="final_evaluation",
                    status="pending",
                )
            )

    evaluation = SeasonFinalEvaluation(
        season_id=season.id,
        user_id=season.user_id,
        trigger=trigger,
        status="completed" if not model_error else "completed_without_model",
        reason=reason,
        metrics=metrics,
        report=report,
        provider=provider,
        model_used=model_used,
        model_error=model_error,
    )
    db.add(evaluation)
    db.add(
        SurvivalJournal(
            season_id=season.id,
            entry_type="final_evaluation",
            summary=report["summary"],
            hud_snapshot={"trigger": trigger},
        )
    )
    await db.flush()
    log_event(
        logger,
        "SEASON_FINISHED",
        "ok",
        season_id=season.id,
        user_id=season.user_id,
        trigger=trigger,
        evaluation_id=evaluation.id,
        evaluation_status=evaluation.status,
        provider=provider,
        model=model_used,
        model_error=model_error,
        cancelled_wakeups=len(wakeups),
    )
    return evaluation


def evaluation_dict(evaluation: SeasonFinalEvaluation) -> dict[str, Any]:
    return {
        "id": evaluation.id,
        "season_id": evaluation.season_id,
        "trigger": evaluation.trigger,
        "status": evaluation.status,
        "reason": evaluation.reason,
        "metrics": evaluation.metrics or {},
        "report": evaluation.report or {},
        "provider": evaluation.provider,
        "model_used": evaluation.model_used,
        "model_error": evaluation.model_error,
        "created_at": evaluation.created_at.isoformat() if evaluation.created_at else None,
    }


def evaluation_markdown(season: ArenaSeason, evaluation: SeasonFinalEvaluation) -> str:
    m = evaluation.metrics or {}
    r = evaluation.report or {}
    runs, theses, orders = m.get("runs", {}), m.get("theses", {}), m.get("orders", {})
    lines = [
        f"# Závěrečné vyhodnocení agenta — {season.name} (#{season.season_number})",
        "",
        f"- **Ukončení:** {'předčasně' if evaluation.trigger == 'early' else 'konec období'}"
        f" · {evaluation.created_at.isoformat() if evaluation.created_at else ''}",
    ]
    if evaluation.reason:
        lines.append(f"- **Důvod:** {evaluation.reason}")
    lines += [
        f"- **Běhy:** {runs.get('live', 0)} živých, hard fail {runs.get('hard_fail', 0)}, "
        f"odloženo {runs.get('deferred', 0)}",
        f"- **Teze:** {theses.get('total', 0)} (výsledky {theses.get('outcomes', {})})",
        f"- **Objednávky:** {orders.get('total', 0)}, FX poplatky "
        f"{orders.get('fx_fees_czk', 0)} Kč",
        f"- **Plánované kontroly (wakeup):** "
        f"{(m.get('wakeups') or {}).get('total', 0)} "
        f"(zrušeno {(m.get('wakeups') or {}).get('cancelled', 0)}; "
        "nepočítají se mezi objednávky)",
        "",
        "## Souhrn",
        "",
        str(r.get("summary", "")),
    ]
    headings = {
        "what_worked": "Co se povedlo",
        "mistakes": "Co agent udělal špatně",
        "missed_opportunities": "Promarněné příležitosti / co zlepšit",
        "system_problems": "Systémové problémy",
        "prompt_recommendations": "Doporučení pro systémové prompty",
        "system_recommendations": "Doporučení pro systém",
    }
    for key, heading in headings.items():
        lines += ["", f"## {heading}", ""]
        items = r.get(key) or []
        lines += [f"- {item}" for item in items] or ["- (nic)"]
    advisor = m.get("advisor") or {}
    if advisor.get("invoked"):
        lines += [
            "",
            "## Nestranný rádce",
            f"- Vyvolán {advisor['invoked']}×, rad {advisor['advised']}, "
            f"přeskočeno {advisor['skipped']} (jiný model nedostupný), "
            f"následováno {advisor['followed']}×, ignorováno "
            f"{advisor['ignored']}×"
            + (f" (bez důvodu {advisor['ignored_without_reason']}×)"
               if advisor.get("ignored_without_reason") else ""),
            f"- Cena rádce zvlášť v ceně běhu: {advisor['cost_czk']} Kč"
            + (f", {advisor['unknown_cost_calls']} volání s neznámou cenou"
               if advisor.get("unknown_cost_calls") else ""),
            f"- Pomáhaly rady: {advisor['verdict_cs']}",
        ]
        for rec in advisor.get("records", []):
            if rec.get("status") == "advised":
                lines.append(
                    f"  - {rec.get('created_at', '')} {rec.get('provider')}/"
                    f"{rec.get('model')}: {rec.get('stance')} "
                    f"(jistota {rec.get('confidence')}) "
                    f"{rec.get('recommendation') or rec.get('reason')} — "
                    + ("agent následoval" if rec.get("followed")
                       else "agent ignoroval")
                    + (f": {rec['follow_reason']}" if rec.get("follow_reason") else "")
                )
    rebalancing = m.get("rebalancing") or {}
    if rebalancing.get("total"):
        lines += ["", "## Rebalancování", ""]
        for rec in rebalancing.get("records", []):
            lines.append(
                f"- {rec.get('date', '')} {rec.get('sell_ticker')} -> "
                f"{rec.get('buy_ticker') or 'hotovost'}"
                + (f" ({rec['how']})" if rec.get("how") else "")
                + f": {rec.get('reason') or 'důvod nezaznamenán'}"
            )
    costs = m.get("model_costs") or {}
    economy = m.get("economy") or {}
    if costs.get("calls"):
        lines += [
            "",
            "## Cena běhů modelů",
            "",
            f"- Známá cena: {costs.get('known_cost_czk')} Kč "
            f"({costs.get('known_cost_usd')} USD) za {costs.get('calls')} volání; "
            f"free {costs.get('free_calls')}, neznámá cena "
            f"{costs.get('unknown_cost_calls')} volání.",
            f"- Čistý výsledek po ceně běhů: "
            f"{economy.get('net_after_model_cost_czk')} Kč. "
            f"{economy.get('reason_cs', '')}",
            "- Cena běhů je samostatná položka reportu; z hotovosti se neodečítala.",
        ]
    best = m.get("best_prompt")
    if best:
        lines += [
            "",
            "## Nejlepší prompt podle dat",
            "",
            f"- {best.get('version_tag')} (skóre {best.get('score')}, "
            f"{best.get('live_runs')} živých běhů). {best.get('criteria_cs', '')} "
            f"{best.get('caveat_cs', '')}",
        ]
    if evaluation.model_error:
        lines += ["", f"_Reflexe modelu nedostupná: {evaluation.model_error}_"]
    elif evaluation.provider:
        lines += ["", f"_Reflexe modelu: {evaluation.provider}/{evaluation.model_used}_"]
    return "\n".join(lines) + "\n"
