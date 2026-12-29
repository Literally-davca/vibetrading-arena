"""Model-run economics, prompt performance and anomaly detection (patch 6).

Rules David set, encoded here as deterministic code (never model opinion):

* The price of a run is real, per provider. Free models cost 0 but are
  quota-limited; paid models are paid. Where the provider returns usage /
  cost we use exactly that; where the user entered the provider's price
  per 1M tokens we compute from the returned token counts; everywhere
  else the price is *unknown* (NULL + a named note), never an invented 0.
* Model cost is a separate report item and a season goal — earn more than
  the runs cost, inside the season budget. It is never deducted from the
  arena cash and never touches position sizing / risk limits.
* When the agent long-term does not cover its run cost, runs get rarer
  (minimum interval between routine checks) and the BUY confidence
  threshold rises. Position risk does not change.
* Prompt versions are judged from data (returns, alpha, calibration,
  reliability, cost), not from what the agent says about itself.
* Unusual behaviour is named by deterministic rules; the daily summary is
  one deterministic sentence.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AgentRun,
    ArenaSeason,
    MarketCache,
    OrderAuditLog,
    PromptProposal,
    PromptVersion,
    QuotaUsageLog,
    ThesisEvaluation,
    TradeThesis,
    utcnow,
)

LOCAL_PROVIDERS = ("ollama", "lmstudio")

COST_SOURCE_LABELS_CS = {
    "provider_reported": "cenu vrátil provider",
    "user_pricing": "spočteno z tvého ceníku providera a vrácených tokenů",
    "free_model": "free model (0 Kč, omezená kvóta)",
    "free_local": "lokální model (0 Kč)",
    "quota_included": "v rámci předplatného/kvóty, cena za běh neznámá",
    "unknown": "cena neznámá",
}


def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError, AttributeError):
        return None
    return out if out.is_finite() else None


def _int(value: Any) -> int | None:
    dec = _dec(value)
    if dec is None or dec < 0:
        return None
    return int(dec)


def is_free_model(provider: str, model: str) -> bool:
    m = (model or "").strip().lower()
    if not m:
        return False
    return (
        m == "openrouter/free"
        or m.endswith(":free")
        or m.endswith("/free")
        or ":free" in m
    )


def parse_provider_usage(
    provider: str,
    model: str,
    data: Any,
    pricing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize one provider response's usage into tokens + real cost.

    ``data`` is the whole response dict (or its usage dict). Shapes:
    OpenAI-compatible ``usage{prompt_tokens,completion_tokens,total_tokens,
    cost?}``, Anthropic ``usage{input_tokens,output_tokens}``, agy envelope
    ``usage{total_tokens,...}``. Cost precedence: provider-reported cost,
    then free model/local = 0, then user-entered price per 1M tokens times
    returned tokens, then unknown (None) with a named note.
    """
    provider = (provider or "").strip().lower()
    root = data if isinstance(data, dict) else {}
    # Usage containers seen in the wild (patch 8): OpenAI/Anthropic
    # "usage", Gemini "usageMetadata", agy envelope variants
    # "token_usage"/"stats", or the usage dict itself.
    usage: dict[str, Any] = {}
    for key in ("usage", "usageMetadata", "usage_metadata", "token_usage", "stats"):
        if isinstance(root.get(key), dict):
            usage = root[key]
            break
    if not usage:
        usage = root

    def _tok(*keys: str) -> int | None:
        for key in keys:
            value = _int(usage.get(key))
            if value is not None:
                return value
        return None

    prompt_tokens = _tok(
        "prompt_tokens", "input_tokens", "promptTokens", "inputTokens",
        "prompt_token_count", "input_token_count", "promptTokenCount",
    )
    completion_tokens = _tok(
        "completion_tokens", "output_tokens", "completionTokens",
        "outputTokens", "candidates_token_count", "output_token_count", "candidatesTokenCount",
    )
    total_tokens = _tok(
        "total_tokens", "totalTokens", "total_token_count", "totalTokenCount", "tokens",
    )
    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        total_tokens = prompt_tokens + completion_tokens

    reported = None
    for key in ("cost", "cost_usd", "total_cost", "total_cost_usd"):
        reported = _dec(usage.get(key))
        if reported is not None:
            break
    if reported is None:
        for key in ("cost", "cost_usd", "total_cost"):
            reported = _dec(root.get(key))
            if reported is not None:
                break
    if reported is not None and reported < 0:
        reported = None

    pricing = pricing or {}
    price_in = _dec(pricing.get("price_input_per_1m_usd"))
    price_out = _dec(pricing.get("price_output_per_1m_usd"))

    cost_usd: Decimal | None = None
    source = "unknown"
    note = ""
    if reported is not None:
        cost_usd, source = reported, "provider_reported"
    elif provider in LOCAL_PROVIDERS:
        cost_usd, source = Decimal("0"), "free_local"
        note = "Lokální model běží na tvém hardware; cena volání je 0, omezením je výkon/kvóta serveru."
    elif is_free_model(provider, model):
        cost_usd, source = Decimal("0"), "free_model"
        note = "Free model: cena 0, ale omezená kvóta providera."
    elif provider == "agy":
        source = "quota_included"
        note = (
            "agy běží v rámci předplatného a jeho kvót (5h/týden); "
            "cenu jednoho běhu provider nevrací, proto je neznámá, ne nula."
        )
    elif (
        price_in is not None
        and price_out is not None
        and prompt_tokens is not None
        and completion_tokens is not None
    ):
        cost_usd = (
            Decimal(prompt_tokens) * price_in + Decimal(completion_tokens) * price_out
        ) / Decimal("1000000")
        source = "user_pricing"
        if price_in == 0 and price_out == 0:
            note = "Ceník providera máš nastavený na 0 USD/1M tokenů (free tarif)."
    elif price_in is not None or price_out is not None:
        note = (
            "Ceník providera je nastavený, ale provider nevrátil počty tokenů, "
            "takže cenu běhu nelze spočítat — je neznámá."
        )
    else:
        note = (
            "Provider cenu ani ceník nevrátil a v Nastavení → Model není "
            "zadaná cena za 1M tokenů — cena běhu je neznámá, ne nula."
        )

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost_usd": cost_usd,
        "cost_source": source,
        "cost_note": note,
        "is_free": source in ("free_model", "free_local")
        or (source == "user_pricing" and cost_usd == 0),
    }


def summarize_cost_rows(rows: list[Any]) -> dict[str, Any]:
    """Aggregate QuotaUsageLog-like rows (objects or dicts)."""

    def get(row: Any, key: str) -> Any:
        return row.get(key) if isinstance(row, dict) else getattr(row, key, None)

    calls = len(rows)
    known_usd = Decimal("0")
    known_czk = Decimal("0")
    known = unknown = free = 0
    prompt_tokens = completion_tokens = total_tokens = 0
    by_provider: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_call_kind: dict[str, dict[str, Any]] = {}

    def bucket(store: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
        return store.setdefault(
            key or "?",
            {
                "calls": 0,
                "known_cost_usd": Decimal("0"),
                "known_cost_czk": Decimal("0"),
                "unknown_calls": 0,
                "free_calls": 0,
                "total_tokens": 0,
            },
        )

    for row in rows:
        source = str(get(row, "cost_source") or "unknown")
        cost_usd = _dec(get(row, "cost_usd"))
        cost_czk = _dec(get(row, "cost_czk"))
        is_free = source in ("free_model", "free_local") or (
            cost_usd == 0 and source == "user_pricing"
        )
        if cost_usd is None:
            unknown += 1
        else:
            known += 1
            known_usd += cost_usd
            if cost_czk is not None:
                known_czk += cost_czk
        if is_free:
            free += 1
        pt, ct, tt = (
            _int(get(row, "prompt_tokens")) or 0,
            _int(get(row, "completion_tokens")) or 0,
            _int(get(row, "total_tokens")) or 0,
        )
        prompt_tokens += pt
        completion_tokens += ct
        total_tokens += tt
        for store, key in (
            (by_provider, str(get(row, "provider") or "?")),
            (by_model, str(get(row, "model_used") or "?").split(" [")[0]),
            (by_call_kind, str(get(row, "call_kind") or "attempt")),
        ):
            b = bucket(store, key)
            b["calls"] += 1
            if cost_usd is None:
                b["unknown_calls"] += 1
            else:
                b["known_cost_usd"] += cost_usd
                if cost_czk is not None:
                    b["known_cost_czk"] += cost_czk
            if is_free:
                b["free_calls"] += 1
            b["total_tokens"] += tt

    def finish(store: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for key, b in sorted(store.items(), key=lambda kv: -kv[1]["calls"]):
            out.append(
                {
                    "key": key,
                    "calls": b["calls"],
                    "known_cost_usd": str(b["known_cost_usd"].quantize(Decimal("0.000001"))),
                    "known_cost_czk": str(b["known_cost_czk"].quantize(Decimal("0.01"))),
                    "unknown_calls": b["unknown_calls"],
                    "free_calls": b["free_calls"],
                    "total_tokens": b["total_tokens"],
                }
            )
        return out

    return {
        "calls": calls,
        "known_cost_calls": known,
        "unknown_cost_calls": unknown,
        "free_calls": free,
        "known_cost_usd": str(known_usd.quantize(Decimal("0.000001"))),
        "known_cost_czk": str(known_czk.quantize(Decimal("0.01"))),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "by_provider": finish(by_provider),
        "by_model": finish(by_model),
        "by_call_kind": finish(by_call_kind),
        "note_cs": (
            "Cena je samostatná položka reportu a cíl sezóny (vydělat víc, "
            "než běhy stojí); z hotovosti arény se neodečítá. Neznámá cena "
            "není nula — u těchto volání provider cenu nevrátil a není "
            "zadaný ceník."
        ),
    }


def assess_economy(
    *,
    pnl_czk: Decimal | None,
    cost_czk: Decimal,
    unknown_cost_calls: int,
    live_runs: int,
    days_elapsed: int,
    duration_days: int,
) -> dict[str, Any]:
    """Does the agent cover its run cost? Long-term failure throttles runs
    and raises the confidence bar — never position risk.

    Levels: ``ok`` (covering, or too early to judge), ``watch`` (not
    covering yet but the season is young), ``throttled`` (long-term not
    covering: routine checks at most every 12 h, confidence +0.05),
    ``throttled_hard`` (cost is a large share of the budget and still not
    covered: 24 h, confidence +0.10).
    """
    cost = max(Decimal("0"), Decimal(cost_czk))
    pnl = Decimal(pnl_czk) if pnl_czk is not None else None
    net = (pnl - cost) if pnl is not None else None
    coverage = None
    if pnl is not None and cost > 0:
        coverage = float((pnl / cost).quantize(Decimal("0.0001")))
    covering = bool(pnl is not None and cost >= 0 and pnl >= cost and cost > 0) or (
        cost == 0 and unknown_cost_calls == 0
    )
    # Long-term = enough evidence: at least a week or 20 live runs, and at
    # least a quarter of the season gone.
    enough_evidence = (days_elapsed >= 7 or live_runs >= 20) and (
        duration_days <= 0 or days_elapsed >= max(1, duration_days // 4)
    )
    level = "ok"
    confidence_bonus = 0.0
    min_interval_hours = 0
    reason = ""
    if cost == 0 and unknown_cost_calls == 0:
        reason = "Běhy zatím nic nestály (free/lokální modely), cíl je splněný automaticky."
    elif pnl is None:
        level = "watch"
        reason = "Hodnotu portfolia zatím nelze určit, pokrytí ceny běhů se nehodnotí."
    elif covering:
        reason = (
            f"Zisk {pnl:.2f} Kč pokrývá cenu běhů {cost:.2f} Kč "
            f"(čistý výsledek po ceně běhů {net:.2f} Kč)."
        )
    elif not enough_evidence:
        level = "watch"
        reason = (
            f"Zatím zisk {pnl:.2f} Kč nepokrývá cenu běhů {cost:.2f} Kč, "
            "ale sezóna je teprve na začátku — zatím se nic neškrtí."
        )
    elif cost >= Decimal("50") and pnl < cost / 2:
        level = "throttled_hard"
        confidence_bonus = 0.10
        min_interval_hours = 24
        reason = (
            f"Dlouhodobě zisk {pnl:.2f} Kč nepokrývá cenu běhů {cost:.2f} Kč. "
            "Rutinní kontroly běží nejvýš jednou za 24 h a práh jistoty pro "
            "nákup je o 0,10 vyšší; rizikovost pozic se nemění."
        )
    else:
        level = "throttled"
        confidence_bonus = 0.05
        min_interval_hours = 12
        reason = (
            f"Dlouhodobě zisk {pnl:.2f} Kč nepokrývá cenu běhů {cost:.2f} Kč. "
            "Rutinní kontroly běží nejvýš jednou za 12 h a práh jistoty pro "
            "nákup je o 0,05 vyšší; rizikovost pozic se nemění."
        )
    if unknown_cost_calls:
        reason += (
            f" Pozor: {unknown_cost_calls} volání má neznámou cenu, "
            "skutečná cena běhů může být vyšší."
        )
    return {
        "level": level,
        "covering_cost": covering,
        "pnl_czk": str(pnl.quantize(Decimal("0.01"))) if pnl is not None else None,
        "known_cost_czk": str(cost.quantize(Decimal("0.01"))),
        "unknown_cost_calls": unknown_cost_calls,
        "net_after_model_cost_czk": (
            str(net.quantize(Decimal("0.01"))) if net is not None else None
        ),
        "coverage_ratio": coverage,
        "confidence_bonus": confidence_bonus,
        "min_routine_run_interval_hours": min_interval_hours,
        "reason_cs": reason,
        "goal_cs": (
            "Cíl v rámci rozpočtu sezóny: vydělat víc, než stojí běhy "
            "modelů. Cena běhů je samostatná položka reportu, neodečítá "
            "se z hotovosti arény."
        ),
    }


async def season_cost_rows(
    db: AsyncSession, season_id: str
) -> list[QuotaUsageLog]:
    return list(
        (
            await db.execute(
                select(QuotaUsageLog)
                .where(QuotaUsageLog.season_id == season_id)
                .order_by(QuotaUsageLog.created_at.asc())
            )
        ).scalars().all()
    )


async def usd_czk_rate(db: AsyncSession) -> Decimal | None:
    """Real cached USD/CZK; None when unknown (never an invented rate)."""
    row = (
        await db.execute(
            select(MarketCache).where(MarketCache.yf_ticker == "USDCZK=X")
        )
    ).scalar_one_or_none()
    if row is not None and Decimal(row.price) > 0:
        return Decimal(row.price)
    return None


# --- Prompt performance from data -------------------------------------------


def prompt_performance(
    runs: list[Any],
    theses: list[tuple[Any, Any]],
    cost_rows: list[Any],
) -> list[dict[str, Any]]:
    """Per prompt-version results, scored on several data criteria.

    Score (higher = better, only comparable within one season): average
    alpha and return of evaluated theses, win rate, calibration (Brier),
    reliability (ok runs, hard fails) and cost drag, with a small-sample
    penalty so one lucky run does not beat a proven version. The agent's
    own opinion of its prompt plays no part.
    """
    by_tag: dict[str, dict[str, Any]] = {}

    def bucket(tag: str) -> dict[str, Any]:
        return by_tag.setdefault(
            tag or "?",
            {
                "version_tag": tag or "?",
                "live_runs": 0,
                "ok_runs": 0,
                "hard_fails": 0,
                "deferred": 0,
                "actions": Counter(),
                "theses": 0,
                "executed": 0,
                "evaluated": 0,
                "wins": 0,
                "returns": [],
                "alphas": [],
                "briers": [],
                "cost_czk": Decimal("0"),
                "unknown_cost_calls": 0,
                "first_at": None,
                "last_at": None,
            },
        )

    for run in runs:
        if getattr(run, "dry_run", False):
            continue
        b = bucket(str(getattr(run, "prompt_version_tag", "") or "?"))
        b["live_runs"] += 1
        b["ok_runs"] += 1 if getattr(run, "ok", False) else 0
        b["hard_fails"] += 1 if (getattr(run, "grounding_status", "") == "hard_fail") else 0
        b["deferred"] += 1 if getattr(run, "deferred", False) else 0
        decision = getattr(run, "decision", None) or {}
        if isinstance(decision, dict) and decision.get("action"):
            b["actions"][str(decision["action"]).upper()] += 1
        created = getattr(run, "created_at", None)
        if created is not None:
            b["first_at"] = created if b["first_at"] is None else min(b["first_at"], created)
            b["last_at"] = created if b["last_at"] is None else max(b["last_at"], created)

    for thesis, evaluation in theses:
        b = bucket(str(getattr(thesis, "prompt_version_tag", "") or "?"))
        b["theses"] += 1
        b["executed"] += 1 if getattr(thesis, "executed", False) else 0
        if evaluation is not None:
            b["evaluated"] += 1
            ret = _dec(getattr(evaluation, "realized_return_pct", None))
            alpha = _dec(getattr(evaluation, "alpha_vs_benchmark_pct", None))
            brier = _dec(getattr(evaluation, "brier_score", None))
            if ret is not None:
                b["returns"].append(float(ret))
                if ret > 0:
                    b["wins"] += 1
            if alpha is not None:
                b["alphas"].append(float(alpha))
            if brier is not None:
                b["briers"].append(float(brier))

    # Cost rows carry no prompt tag; attribute by the run windows is
    # overkill — season cost is reported whole, per-version cost only
    # where a single version ran. (Named in the UI note.)
    tags = [t for t in by_tag if by_tag[t]["live_runs"] > 0]
    total_cost = sum(
        ((_dec(getattr(r, "cost_czk", None)) or Decimal("0")) for r in cost_rows),
        Decimal("0"),
    )
    unknown_calls = sum(1 for r in cost_rows if getattr(r, "cost_usd", None) is None)
    if len(tags) == 1:
        by_tag[tags[0]]["cost_czk"] = total_cost
        by_tag[tags[0]]["unknown_cost_calls"] = unknown_calls

    out: list[dict[str, Any]] = []
    for b in by_tag.values():
        live = b["live_runs"]
        avg_return = statistics.fmean(b["returns"]) if b["returns"] else None
        avg_alpha = statistics.fmean(b["alphas"]) if b["alphas"] else None
        avg_brier = statistics.fmean(b["briers"]) if b["briers"] else None
        win_rate = (b["wins"] / b["evaluated"] * 100) if b["evaluated"] else None
        ok_rate = (b["ok_runs"] / live * 100) if live else None
        hard_fail_rate = (b["hard_fails"] / live * 100) if live else None
        # Multi-criteria score; each criterion named in criteria_cs.
        score = 0.0
        if avg_alpha is not None:
            score += max(-30.0, min(30.0, avg_alpha)) * 2.0
        if avg_return is not None:
            score += max(-30.0, min(30.0, avg_return))
        if win_rate is not None:
            score += (win_rate - 50.0) * 0.4
        if avg_brier is not None:
            score += (0.25 - avg_brier) * 40.0
        if ok_rate is not None:
            score += (ok_rate - 80.0) * 0.3
        if hard_fail_rate is not None:
            score -= hard_fail_rate * 0.5
        # Small-sample penalty: full trust from 10 live runs.
        score *= min(1.0, live / 10.0) if live else 0.0
        out.append(
            {
                "version_tag": b["version_tag"],
                "live_runs": live,
                "ok_runs": b["ok_runs"],
                "ok_rate_pct": round(ok_rate, 1) if ok_rate is not None else None,
                "hard_fails": b["hard_fails"],
                "hard_fail_rate_pct": (
                    round(hard_fail_rate, 1) if hard_fail_rate is not None else None
                ),
                "deferred": b["deferred"],
                "actions": dict(b["actions"]),
                "theses": b["theses"],
                "executed": b["executed"],
                "evaluated": b["evaluated"],
                "wins": b["wins"],
                "win_rate_pct": round(win_rate, 1) if win_rate is not None else None,
                "avg_return_pct": round(avg_return, 4) if avg_return is not None else None,
                "avg_alpha_pct": round(avg_alpha, 4) if avg_alpha is not None else None,
                "avg_brier": round(avg_brier, 4) if avg_brier is not None else None,
                "known_cost_czk": str(b["cost_czk"].quantize(Decimal("0.01"))),
                "unknown_cost_calls": b["unknown_cost_calls"],
                "first_run_at": b["first_at"].isoformat() if b["first_at"] else None,
                "last_run_at": b["last_at"].isoformat() if b["last_at"] else None,
                "score": round(score, 2),
            }
        )
    out.sort(key=lambda item: (-item["score"], -item["live_runs"]))
    for index, item in enumerate(out):
        item["rank"] = index + 1
    return out


def best_prompt(performance: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Best prompt by the data criteria, with the caveat named."""
    candidates = [p for p in performance if p["live_runs"] > 0]
    if not candidates:
        return None
    best = candidates[0]
    comparable = len(candidates) > 1
    enough = best["live_runs"] >= 5
    return {
        "version_tag": best["version_tag"],
        "score": best["score"],
        "live_runs": best["live_runs"],
        "criteria_cs": (
            "Pořadí počítá kód z dat: průměrná alpha a výnos vyhodnocených "
            "tezí, úspěšnost, kalibrace jistoty (Brier), spolehlivost běhů "
            "a podíl hard failů, s penalizací malého vzorku. Názor agenta "
            "na vlastní prompt v tom nehraje roli."
        ),
        "caveat_cs": (
            ""
            if comparable and enough
            else (
                "Běžela jen jedna verze promptu, takže není s čím srovnávat."
                if not comparable
                else "Nejlepší verze má zatím málo běhů, pořadí ber s rezervou."
            )
        ),
    }


# --- Anomalies + daily summary ----------------------------------------------


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def detect_anomalies(
    *,
    runs: list[Any],
    orders: list[Any],
    cost_rows: list[Any],
    now: datetime | None = None,
    season_active: bool = True,
) -> list[dict[str, Any]]:
    """Deterministic unusual-behaviour rules over recent records."""
    now = now or utcnow()
    live = [r for r in runs if not getattr(r, "dry_run", False)]
    live.sort(key=lambda r: _aware(getattr(r, "created_at", None)) or now)
    anomalies: list[dict[str, Any]] = []

    def add(code: str, severity: str, title: str, detail: str) -> None:
        anomalies.append(
            {"code": code, "severity": severity, "title_cs": title, "detail_cs": detail}
        )

    recent = live[-20:]
    if len(recent) >= 5:
        hard = [r for r in recent if getattr(r, "grounding_status", "") == "hard_fail"]
        if len(hard) >= 3:
            reasons = Counter(
                (getattr(r, "grounding_notes", "") or getattr(r, "error", "") or "?")[:120]
                for r in hard
            )
            top, count = reasons.most_common(1)[0]
            add(
                "hard_fail_streak", "warning",
                "Opakované hard faily Grounding Gate",
                f"{len(hard)} z posledních {len(recent)} běhů skončilo hard failem; "
                f"nejčastější důvod ({count}×): {top}",
            )
        failed = [r for r in recent if not getattr(r, "ok", False) and not getattr(r, "deferred", False)]
        if len(failed) >= max(3, len(recent) // 2):
            add(
                "failure_rate", "warning",
                "Vysoký podíl selhaných běhů",
                f"{len(failed)} z posledních {len(recent)} běhů selhalo "
                f"(poslední chyba: {(getattr(failed[-1], 'error', '') or '?')[:160]}).",
            )
        deferred = [r for r in recent if getattr(r, "deferred", False)]
        if len(deferred) >= 3:
            add(
                "deferred_streak", "info",
                "Běhy se opakovaně odkládají",
                f"{len(deferred)} z posledních {len(recent)} běhů bylo odloženo "
                "(kvóty/dostupnost providera) — zkontroluj kvóty a fallback modely.",
            )

    actions = [
        str((getattr(r, "decision", None) or {}).get("action") or "").upper()
        for r in live
        if isinstance(getattr(r, "decision", None), dict)
    ]
    if len(actions) >= 10 and actions[-10:] == ["HOLD"] * 10:
        add(
            "hold_streak", "info",
            "Agent dlouho jen drží hotovost",
            "Posledních 10 rozhodnutí je HOLD bez jediného nákupu; "
            "kapitál leží ladem (může být oprávněné ve špatném období).",
        )
    buys = [
        r for r in live
        if isinstance(getattr(r, "decision", None), dict)
        and str(r.decision.get("action") or "").upper() == "BUY"
    ]
    if len(buys) >= 3:
        tickers = Counter(
            str(r.decision.get("yf_ticker") or r.decision.get("t212_ticker") or "?")
            for r in buys[-10:]
        )
        top, count = tickers.most_common(1)[0]
        if count >= 4:
            add(
                "repeated_buy_same_ticker", "warning",
                "Opakované nákupy stejného titulu",
                f"Z posledních {min(len(buys), 10)} nákupních rozhodnutí je {count}× {top} "
                "— zkontroluj koncentraci pozice.",
            )
        confidences = [
            float(r.decision["confidence"])
            for r in buys[-10:]
            if isinstance(r.decision.get("confidence"), (int, float))
        ]
        if len(confidences) >= 5 and statistics.fmean(confidences) >= 0.9:
            add(
                "overconfidence", "warning",
                "Agent je u nákupů soustavně přehnaně jistý",
                f"Průměrná jistota posledních nákupů je {statistics.fmean(confidences):.2f}; "
                "kalibrace jistoty může být slabá.",
            )

    rejected = [
        o for o in orders
        if str(getattr(o, "status_code", "")) not in ("200", "OK", "ok")
        and str(getattr(o, "action", "")) in ("BUY", "SELL")
    ]
    if len(rejected) >= 3:
        codes = Counter(str(getattr(o, "status_code", "?")) for o in rejected)
        add(
            "order_rejections", "warning",
            "Objednávky opakovaně odmítá guard",
            f"{len(rejected)} odmítnutých objednávek ({dict(codes)}); "
            f"poslední: {(getattr(rejected[-1], 'detail', '') or '')[:160]}",
        )

    if cost_rows:
        unknown = [r for r in cost_rows if getattr(r, "cost_usd", None) is None]
        if len(cost_rows) >= 5 and len(unknown) / len(cost_rows) > 0.5:
            add(
                "unknown_cost_majority", "info",
                "Většina volání má neznámou cenu",
                f"{len(unknown)} z {len(cost_rows)} volání nemá známou cenu; "
                "zadej ceník providera v Nastavení → Model, ať cíl pokrytí "
                "ceny běhů dává smysl.",
            )
        by_day: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        for row in cost_rows:
            created = _aware(getattr(row, "created_at", None))
            cost = _dec(getattr(row, "cost_czk", None))
            if created is not None and cost is not None:
                by_day[created.date().isoformat()] += cost
        if len(by_day) >= 4:
            days = sorted(by_day.items())
            today_key, today_cost = days[-1]
            earlier = [float(v) for _, v in days[:-1] if v > 0]
            if earlier and today_cost > 0:
                median = statistics.median(earlier)
                if median > 0 and float(today_cost) > 3 * median and float(today_cost) >= 5:
                    add(
                        "cost_spike", "warning",
                        "Neobvykle drahý den běhů",
                        f"Dnes ({today_key}) běhy stály {today_cost:.2f} Kč, "
                        f"víc než trojnásobek mediánu předchozích dní ({median:.2f} Kč).",
                    )

    if season_active and live:
        last_at = _aware(getattr(live[-1], "finished_at", None) or getattr(live[-1], "created_at", None))
        if last_at is not None and now - last_at > timedelta(hours=48):
            add(
                "agent_silent", "warning",
                "Agent se dlouho neozval",
                f"Poslední běh byl {last_at.isoformat()}, před víc než 48 h; "
                "zkontroluj plánované kontroly a kvóty.",
            )
    return anomalies


def daily_summary_sentence(
    *,
    season_name: str,
    day_runs: list[Any],
    day_orders: list[Any],
    day_cost_czk: Decimal,
    unknown_cost_calls: int,
    pnl_czk: Decimal | None,
    anomalies: list[dict[str, Any]],
) -> str:
    """One deterministic sentence for the day."""
    live = [r for r in day_runs if not getattr(r, "dry_run", False)]
    actions = Counter(
        str((getattr(r, "decision", None) or {}).get("action") or "NONE").upper()
        for r in live
        if isinstance(getattr(r, "decision", None), dict)
    )
    trades = [
        o for o in day_orders
        if str(getattr(o, "action", "")) in ("BUY", "SELL", "AUTO_SL", "AUTO_TP")
        and str(getattr(o, "status_code", "")) == "200"
    ]
    failed = sum(1 for r in live if not getattr(r, "ok", False))
    parts = [f"{season_name}: {len(live)} běhů"]
    if actions:
        parts.append(
            "rozhodnutí " + ", ".join(f"{a} {n}×" for a, n in actions.most_common())
        )
    parts.append(f"{len(trades)} provedených obchodů")
    if failed:
        parts.append(f"{failed} selhaných běhů")
    cost_text = f"cena běhů {Decimal(day_cost_czk):.2f} Kč"
    if unknown_cost_calls:
        cost_text += f" (+{unknown_cost_calls} volání s neznámou cenou)"
    parts.append(cost_text)
    if pnl_czk is not None:
        parts.append(f"celkový zisk/ztráta sezóny {Decimal(pnl_czk):+.2f} Kč")
    if anomalies:
        parts.append("pozor: " + anomalies[0]["title_cs"].lower())
    return "; ".join(parts) + "."


# --- DB helpers --------------------------------------------------------------


async def season_economy(
    db: AsyncSession,
    season: ArenaSeason,
    *,
    equity_czk: Decimal | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or utcnow()
    rows = await season_cost_rows(db, season.id)
    summary = summarize_cost_rows(rows)
    live_runs = int(
        len(
            (
                await db.execute(
                    select(AgentRun.id).where(
                        AgentRun.season_id == season.id, AgentRun.dry_run.is_(False)
                    )
                )
            ).all()
        )
    )
    started = _aware(season.started_at) or now
    days_elapsed = max(0, (now - started).days)
    pnl = (
        Decimal(equity_czk) - Decimal(season.initial_budget_czk)
        if equity_czk is not None
        else None
    )
    assessment = assess_economy(
        pnl_czk=pnl,
        cost_czk=Decimal(summary["known_cost_czk"]),
        unknown_cost_calls=summary["unknown_cost_calls"],
        live_runs=live_runs,
        days_elapsed=days_elapsed,
        duration_days=int(season.duration_days or 0),
    )
    return {"costs": summary, "assessment": assessment, "live_runs": live_runs}


async def prompt_history(
    db: AsyncSession, season: ArenaSeason
) -> dict[str, Any]:
    runs = list(
        (
            await db.execute(
                select(AgentRun)
                .where(AgentRun.season_id == season.id)
                .order_by(AgentRun.created_at.asc())
            )
        ).scalars().all()
    )
    theses = list(
        (
            await db.execute(
                select(TradeThesis, ThesisEvaluation)
                .outerjoin(ThesisEvaluation, ThesisEvaluation.thesis_id == TradeThesis.id)
                .where(TradeThesis.season_id == season.id)
                .order_by(TradeThesis.created_at.asc())
            )
        ).all()
    )
    rows = await season_cost_rows(db, season.id)
    performance = prompt_performance(runs, theses, rows)
    versions = list(
        (
            await db.execute(
                select(PromptVersion)
                .where(
                    (PromptVersion.user_id == season.user_id)
                    | (PromptVersion.user_id.is_(None))
                )
                .order_by(PromptVersion.created_at.asc())
            )
        ).scalars().all()
    )
    current_tag = ""
    if season.prompt_version_id:
        current = await db.get(PromptVersion, season.prompt_version_id)
        current_tag = current.version_tag if current else ""
    proposals = list(
        (
            await db.execute(
                select(PromptProposal)
                .where(PromptProposal.season_id == season.id)
                .order_by(PromptProposal.created_at.desc())
            )
        ).scalars().all()
    )
    return {
        "season_id": season.id,
        "current_version_tag": current_tag,
        "versions": [
            {
                "id": v.id,
                "version_tag": v.version_tag,
                "source": getattr(v, "source", "user") or "user",
                "parent_version_tag": getattr(v, "parent_version_tag", "") or "",
                "is_system": v.user_id is None,
                "is_current": v.version_tag == current_tag,
                "created_at": v.created_at.isoformat() if v.created_at else None,
            }
            for v in versions
        ],
        "performance": performance,
        "best_prompt": best_prompt(performance),
        "proposals": [proposal_dict(p) for p in proposals],
        "note_cs": (
            "Agent úpravu promptu jen navrhuje; platí až po tvém schválení, "
            "které vytvoří novou verzi (stará se nepřepíše). Nejlepší prompt "
            "určuje kód z dat, ne agent."
        ),
    }


def proposal_dict(p: PromptProposal) -> dict[str, Any]:
    return {
        "id": p.id,
        "season_id": p.season_id,
        "parent_version_tag": p.parent_version_tag,
        "title": p.title,
        "reason": p.reason,
        "suggested_change": p.suggested_change,
        "proposed_system_prompt": p.proposed_system_prompt,
        "source": p.source,
        "status": p.status,
        "resulting_version_tag": p.resulting_version_tag,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "decided_at": p.decided_at.isoformat() if p.decided_at else None,
    }


def advisor_summary(runs, theses_rows, cost_rows) -> dict[str, Any]:
    """Impartial-advisor record for the report: how often invoked, the
    advice, whether the agent followed it (ignoring needs a reason),
    the advisor's own cost, and whether the advice helped.

    Helped = evaluated thesis outcomes matched to advised runs by
    ticker + same day (theses carry no run id, so the match is named
    approximate), comparing followed vs ignored average return.
    """
    records = [
        (r, r.advisor) for r in runs
        if isinstance(getattr(r, "advisor", None), dict)
    ]
    advised = [(r, a) for r, a in records if a.get("status") == "advised"]
    advisor_cost = summarize_cost_rows(
        [c for c in cost_rows if (c.call_kind or "") == "advisor"]
    )
    evaluated = {}
    for th, ev in theses_rows:
        if ev is None or th.created_at is None:
            continue
        key = (th.created_at.date(), (th.yf_ticker or "").upper())
        evaluated.setdefault(key, []).append(float(ev.realized_return_pct or 0))
    groups: dict[str, list[float]] = {"followed": [], "ignored": []}
    matched = 0
    for run, advice in advised:
        ticker = str(advice.get("agent_ticker_after") or "").upper()
        if not ticker or run.created_at is None:
            continue
        returns = evaluated.get((run.created_at.date(), ticker))
        if not returns:
            continue
        matched += 1
        groups["followed" if advice.get("followed") else "ignored"].append(
            returns[0]
        )

    def _avg(values):
        return round(sum(values) / len(values), 4) if values else None

    followed_avg, ignored_avg = _avg(groups["followed"]), _avg(groups["ignored"])
    if matched < 3 or followed_avg is None or ignored_avg is None:
        verdict = (
            "Zatím nelze říct, jestli rady pomáhaly: vyhodnocených "
            f"obchodů po radě je {matched} (potřeba aspoň 3 a obě "
            "skupiny následoval/ignoroval)."
        )
    elif followed_avg > ignored_avg:
        verdict = (
            f"Rady zatím pomáhaly: obchody po následované radě měly "
            f"průměrný výnos {followed_avg:+.2f} % vs {ignored_avg:+.2f} % "
            f"po ignorované radě ({matched} vyhodnocených, malý vzorek)."
        )
    elif followed_avg < ignored_avg:
        verdict = (
            f"Rady zatím nepomáhaly: obchody po následované radě měly "
            f"průměrný výnos {followed_avg:+.2f} % vs {ignored_avg:+.2f} % "
            f"po ignorované radě ({matched} vyhodnocených, malý vzorek)."
        )
    else:
        verdict = (
            "Rady zatím bez měřitelného rozdílu mezi následovanými a "
            f"ignorovanými ({matched} vyhodnocených)."
        )
    return {
        "invoked": len(records),
        "advised": len(advised),
        "skipped": len(records) - len(advised),
        "followed": sum(1 for _, a in advised if a.get("followed")),
        "ignored": sum(1 for _, a in advised if not a.get("followed")),
        "ignored_without_reason": sum(
            1 for _, a in advised if a.get("ignored_without_reason")
        ),
        "stances": {
            stance: sum(1 for _, a in advised if a.get("stance") == stance)
            for stance in ("agree", "disagree", "caution", "alternative")
        },
        "cost_czk": advisor_cost["known_cost_czk"],
        "cost_usd": advisor_cost["known_cost_usd"],
        "unknown_cost_calls": advisor_cost["unknown_cost_calls"],
        "free_calls": advisor_cost["free_calls"],
        "matched_evaluated": matched,
        "followed_avg_return_pct": followed_avg,
        "ignored_avg_return_pct": ignored_avg,
        "verdict_cs": verdict,
        "records": [
            {
                "run_id": run.id,
                "created_at": run.created_at.isoformat() if run.created_at else None,
                **advice,
            }
            for run, advice in records
        ],
    }
