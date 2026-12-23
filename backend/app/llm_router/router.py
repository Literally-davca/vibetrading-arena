from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Awaitable

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agy_bridge.bridge import AgyUsageSnapshot, get_agy_usage, run_agy_headless
from app.db.crypto import decrypt_secret_dict
from app.db.models import (
    ArenaSeason,
    EncryptedCredential,
    GroundingStatus,
    Notification,
    QuotaPolicy,
    QuotaUsageLog,
    ScheduledWakeup,
    TradeThesis,
    WhitelistInstrument,
    utcnow,
)
from app.notifications.dispatcher import send_notification
from app.prompts.builder import DEFAULT_DEVIL_ADVOCATE_PROMPT_V1

logger = logging.getLogger(__name__)

# Per-(user_id, season_id) lock for mutating agent runs
_SEASON_RUN_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def get_season_run_lock(user_id: str, season_id: str) -> asyncio.Lock:
    key = (user_id, season_id)
    if key not in _SEASON_RUN_LOCKS:
        _SEASON_RUN_LOCKS[key] = asyncio.Lock()
    return _SEASON_RUN_LOCKS[key]


DECISION_JSON_CONTRACT = """VÝSTUPNÍ JSON — PŘESNÝ TVAR (žádné další klíče, žádné vnořené decision, žádný markdown):
{"action":"HOLD","t212_ticker":"","yf_ticker":"","amount_czk":null,"sell_quantity":null,"entry_price":null,"stop_loss":null,"take_profit":null,"horizon_days":7,"confidence":0.5,"bull_case":["..."],"bear_case":["..."],"invalidation_reason":"...","journal_summary":"...","monitors_to_upsert":[],"wakeups_to_schedule":[]}
action je vždy na nejvyšší úrovni. bull_case a bear_case jsou vždy pole stringů, nikdy jeden string. Buď stručný, ať JSON není useknutý. Když MARKET SNAPSHOTS chybí, vrať action HOLD."""


class AgentDecisionSchema(BaseModel):
    action: str = Field(pattern="^(BUY|SELL|HOLD)$")
    t212_ticker: str = ""
    yf_ticker: str = ""
    amount_czk: float | None = None
    sell_quantity: float | None = None
    entry_price: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    horizon_days: int = Field(default=7, ge=1, le=90)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    bull_case: list[str] = Field(default_factory=list)
    bear_case: list[str] = Field(default_factory=list)
    invalidation_reason: str = ""
    journal_summary: str = ""
    monitors_to_upsert: list[dict[str, Any]] = Field(default_factory=list)
    wakeups_to_schedule: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("action", mode="before")
    @classmethod
    def _upper_action(cls, v: Any) -> Any:
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("bull_case", "bear_case", mode="before")
    @classmethod
    def _coerce_case_list(cls, v: Any) -> Any:
        if isinstance(v, str):
            return [v] if v.strip() else []
        return v

    @field_validator("monitors_to_upsert", "wakeups_to_schedule", mode="before")
    @classmethod
    def _coerce_dict_list(cls, v: Any) -> Any:
        return [v] if isinstance(v, dict) else v

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_confidence(cls, v: Any) -> Any:
        if isinstance(v, (int, float)) and 1 < v <= 100:
            return v / 100
        return v


class DevilAdvocateSchema(BaseModel):
    approve_trade: bool
    critical_flaws: list[str] = Field(default_factory=list)
    verdict_summary: str = ""


@dataclass
class RouterRunResult:
    ok: bool
    deferred: bool = False
    provider: str = ""
    model_used: str = ""
    decision: AgentDecisionSchema | None = None
    devil_advocate: DevilAdvocateSchema | None = None
    grounding_status: str = GroundingStatus.PASSED.value
    grounding_notes: str = ""
    raw_outputs: list[str] = field(default_factory=list)
    error: str = ""


def _normalize_decision_payload(parsed: Any) -> Any:
    """Tolerate shapes free models emit: nested decision, rationale, echoes."""
    if not isinstance(parsed, dict):
        return parsed
    nested = parsed.get("decision")
    if isinstance(nested, dict):
        merged = {k: v for k, v in parsed.items() if k != "decision"}
        # Nested decision wins for its own fields; top-level bull/bear etc.
        # fill gaps (the shape in David's 2026-12-23 log).
        merged.update({k: v for k, v in nested.items() if v not in (None, "", [], {})})
        parsed = merged
    if not parsed.get("journal_summary") and parsed.get("rationale"):
        parsed["journal_summary"] = str(parsed["rationale"])
    return parsed


def _extract_json_object(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0].strip() if "\n" in cleaned else cleaned.strip("`")
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start > 0 and end > start:
        return cleaned[start:end + 1]
    return cleaned


def validate_grounding(
    raw_json_str: str,
    snapshots_by_yf: dict[str, dict[str, Any]],
    tolerance_pct: Decimal = Decimal("0.5"),
    whitelist_by_yf: dict[str, str] | None = None,
) -> tuple[bool, AgentDecisionSchema | None, str]:
    """Validate JSON schema, t212_ticker identity and quoted entry_price.

    For BUY/SELL the decision's t212_ticker must be exactly the whitelist
    instrument mapped to its yf_ticker (``whitelist_by_yf`` from the DB, or
    the snapshot's own t212_ticker when no mapping is supplied). A mismatch
    — e.g. quoting AAPL's price while ordering a different instrument — is a
    hard grounding failure. entry_price must match the snapshot within ±0.5%.
    """
    try:
        parsed = json.loads(_extract_json_object(raw_json_str))
        decision = AgentDecisionSchema.model_validate(_normalize_decision_payload(parsed))
    except json.JSONDecodeError as exc:
        hint = " (useknutý/neúplný JSON — zkrať odpověď)" if "Unterminated string" in str(exc) or "Expecting" in str(exc) else ""
        return False, None, f"JSON schema validation failed{hint}: {exc}"
    except ValidationError as exc:
        return False, None, f"JSON schema validation failed: {exc}"

    if decision.action in ("BUY", "SELL"):
        if not decision.yf_ticker or decision.yf_ticker not in snapshots_by_yf:
            return False, None, f"Ticker '{decision.yf_ticker}' not present in authoritative snapshot"
        if whitelist_by_yf is not None:
            expected_t212 = whitelist_by_yf.get(decision.yf_ticker)
            if expected_t212 is None:
                return (
                    False,
                    None,
                    f"Ticker '{decision.yf_ticker}' is not on the season whitelist",
                )
        else:
            expected_t212 = snapshots_by_yf[decision.yf_ticker].get("t212_ticker")
        if expected_t212 and decision.t212_ticker != expected_t212:
            return (
                False,
                None,
                f"t212_ticker mismatch for {decision.yf_ticker}: decision orders "
                f"'{decision.t212_ticker or '(empty)'}' but whitelist instrument is '{expected_t212}'",
            )
        if decision.entry_price is None:
            return False, None, "entry_price is required for BUY/SELL decisions"

        auth_price = Decimal(str(snapshots_by_yf[decision.yf_ticker]["price"]))
        quoted = Decimal(str(decision.entry_price))
        if auth_price > 0:
            diff_pct = (abs(quoted - auth_price) / auth_price) * Decimal("100")
            if diff_pct > tolerance_pct:
                return (
                    False,
                    None,
                    f"Grounding mismatch for {decision.yf_ticker}: quoted {quoted} vs snapshot {auth_price} ({diff_pct:.2f}% > {tolerance_pct}%)",
                )

    return True, decision, "ok"


class LLMRouter:
    """Enforces 4 Antigravity quota thresholds, falls back to openrouter/free, runs hybrid Bear & Grounding Gate."""

    async def get_or_create_policy(self, db: AsyncSession, user_id: str) -> QuotaPolicy:
        res = await db.execute(select(QuotaPolicy).where(QuotaPolicy.user_id == user_id))
        policy = res.scalar_one_or_none()
        if policy is None:
            policy = QuotaPolicy(user_id=user_id)
            db.add(policy)
            await db.flush()
        return policy

    async def check_agy_allowed(
        self,
        db: AsyncSession,
        user_id: str,
        usage: AgyUsageSnapshot,
    ) -> tuple[bool, str]:
        if not usage.available:
            return False, f"agy unavailable: {usage.reason}"

        policy = await self.get_or_create_policy(db, user_id)

        # Threshold 1 & 2: User Reserve Floors (5h & weekly)
        if usage.remaining_5h_pct <= Decimal(policy.floor_5h_pct):
            return False, f"5h reserve floor reached ({usage.remaining_5h_pct}% <= {policy.floor_5h_pct}%)"
        if usage.remaining_weekly_pct <= Decimal(policy.floor_weekly_pct):
            return False, f"Weekly reserve floor reached ({usage.remaining_weekly_pct}% <= {policy.floor_weekly_pct}%)"

        # Threshold 3: Bot 5h window cap (summed deterministically by window_5h_reset_at)
        q5 = select(func.coalesce(func.sum(QuotaUsageLog.delta_5h_pct), 0)).where(
            QuotaUsageLog.user_id == user_id,
            QuotaUsageLog.provider == "agy",
        )
        if usage.window_5h_reset_at is not None:
            q5 = q5.where(QuotaUsageLog.window_5h_reset_at == usage.window_5h_reset_at)
        else:
            q5 = q5.where(QuotaUsageLog.created_at >= utcnow() - timedelta(hours=5))
        bot_5h_used = Decimal(str((await db.execute(q5)).scalar() or 0))
        if bot_5h_used >= Decimal(policy.bot_cap_5h_pct):
            return False, f"Bot 5h window cap reached ({bot_5h_used}% >= {policy.bot_cap_5h_pct}%)"

        # Threshold 4: Bot weekly window cap (summed deterministically by window_weekly_reset_at)
        qw = select(func.coalesce(func.sum(QuotaUsageLog.delta_weekly_pct), 0)).where(
            QuotaUsageLog.user_id == user_id,
            QuotaUsageLog.provider == "agy",
        )
        if usage.window_weekly_reset_at is not None:
            qw = qw.where(QuotaUsageLog.window_weekly_reset_at == usage.window_weekly_reset_at)
        else:
            qw = qw.where(QuotaUsageLog.created_at >= utcnow() - timedelta(days=7))
        bot_wk_used = Decimal(str((await db.execute(qw)).scalar() or 0))
        if bot_wk_used >= Decimal(policy.bot_cap_weekly_pct):
            return False, f"Bot weekly cap reached ({bot_wk_used}% >= {policy.bot_cap_weekly_pct}%)"

        return True, "ok"

    async def check_openrouter_allowed(
        self,
        db: AsyncSession,
        user_id: str,
        priority: str = "routine",
    ) -> tuple[bool, str, str | None]:
        policy = await self.get_or_create_policy(db, user_id)
        cred_res = await db.execute(
            select(EncryptedCredential).where(
                EncryptedCredential.user_id == user_id,
                EncryptedCredential.provider == "openrouter",
            )
        )
        cred = cred_res.scalar_one_or_none()
        if cred is None:
            return False, "OpenRouter API key not configured", None

        api_key = decrypt_secret_dict(cred.encrypted_payload).get("api_key")
        if not api_key:
            return False, "Empty OpenRouter API key", None

        day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        cnt_res = await db.execute(
            select(func.count(QuotaUsageLog.id)).where(
                QuotaUsageLog.user_id == user_id,
                QuotaUsageLog.provider == "openrouter",
                QuotaUsageLog.created_at >= day_start,
            )
        )
        used_today = int(cnt_res.scalar() or 0)
        effective_limit = (
            policy.openrouter_daily_limit
            if priority == "critical"
            else max(0, policy.openrouter_daily_limit - policy.openrouter_urgent_reserve)
        )
        if used_today >= effective_limit:
            return False, f"OpenRouter daily limit reached ({used_today}/{effective_limit}, priority={priority})", None

        return True, "ok", api_key

    async def _call_openrouter_free(
        self,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
    ) -> tuple[bool, str, str]:
        """Call openrouter/free auto-router and return the CONCRETE model ID returned by OpenRouter."""
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://vibetrading-arena.local",
            "X-Title": "VibeTrading Arena",
        }
        payload = {
            "model": "openrouter/free",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "max_tokens": 2000,
        }
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers=headers,
                    json=payload,
                )
                if resp.status_code >= 400:
                    return False, "", f"OpenRouter HTTP {resp.status_code}: {resp.text[:200]}"
                data = resp.json()
                concrete_model = str(data.get("model") or "openrouter/free")
                content = data["choices"][0]["message"]["content"]
                return True, content, concrete_model
        except Exception as exc:
            return False, "", f"OpenRouter error: {exc}"

    async def execute_agent_decision(
        self,
        db: AsyncSession,
        season: ArenaSeason,
        system_prompt: str,
        context_prompt: str,
        snapshots_by_yf: dict[str, dict[str, Any]],
        mcp_token: str,
        priority: str = "routine",
        prompt_version_tag: str = "v1",
        dry_run: bool = False,
        run_kind: str | None = None,
        devil_advocate_prompt: str = DEFAULT_DEVIL_ADVOCATE_PROMPT_V1,
        # Optional dependency injection hooks for clean unit testing
        agy_usage_fn: Callable[[str], Awaitable[AgyUsageSnapshot]] | None = None,
        agy_run_fn: Callable[..., Awaitable[tuple[bool, str, str]]] | None = None,
        openrouter_fn: Callable[[str, str, str], Awaitable[tuple[bool, str, str]]] | None = None,
    ) -> RouterRunResult:
        # dry-run/replay still call the real provider, so they are logged and
        # counted like any other call, only marked with their run_kind.
        effective_run_kind = run_kind or ("dry_run" if dry_run else "live")
        lock = get_season_run_lock(season.user_id, season.id)
        if dry_run:
            return await self._run_pipeline(
                db, season, system_prompt, context_prompt, snapshots_by_yf, mcp_token,
                priority, prompt_version_tag, dry_run, devil_advocate_prompt,
                agy_usage_fn, agy_run_fn, openrouter_fn, effective_run_kind,
            )
        async with lock:
            return await self._run_pipeline(
                db, season, system_prompt, context_prompt, snapshots_by_yf, mcp_token,
                priority, prompt_version_tag, dry_run, devil_advocate_prompt,
                agy_usage_fn, agy_run_fn, openrouter_fn, effective_run_kind,
            )

    async def _run_pipeline(
        self,
        db: AsyncSession,
        season: ArenaSeason,
        system_prompt: str,
        context_prompt: str,
        snapshots_by_yf: dict[str, dict[str, Any]],
        mcp_token: str,
        priority: str,
        prompt_version_tag: str,
        dry_run: bool,
        devil_advocate_prompt: str,
        agy_usage_fn: Callable[[str], Awaitable[AgyUsageSnapshot]] | None,
        agy_run_fn: Callable[..., Awaitable[tuple[bool, str, str]]] | None,
        openrouter_fn: Callable[[str, str, str], Awaitable[tuple[bool, str, str]]] | None,
        run_kind: str = "live",
    ) -> RouterRunResult:
        if not snapshots_by_yf:
            # No authoritative prices -> nothing to ground a trade on. HOLD
            # deterministically instead of burning provider quota and then
            # hard-failing on the model's (correct) refusal to invent data.
            return RouterRunResult(
                ok=True,
                provider="none",
                model_used="no-market-data",
                decision=AgentDecisionSchema(
                    action="HOLD",
                    confidence=0.95,
                    bull_case=["Hotovost bez pozic nemá drawdown; čekání na data je opce zdarma."],
                    bear_case=["Bez market snapshotů nelze ocenit žádný ticker ani potvrdit vstupní cenu."],
                    invalidation_reason="Jakmile dorazí autoritativní MARKET SNAPSHOTS, přehodnotit alokaci.",
                    journal_summary="Žádná tržní data k dispozici — držím hotovost (HOLD) bez volání modelu.",
                ),
                grounding_status=GroundingStatus.PASSED.value,
                grounding_notes="MARKET SNAPSHOTS prázdné: deterministický HOLD, provider nebyl volán, kvóta se nepálí.",
                raw_outputs=[],
            )
        usage_fn = agy_usage_fn or get_agy_usage
        agy_exec = agy_run_fn or run_agy_headless
        or_exec = openrouter_fn or self._call_openrouter_free

        usage_before = await usage_fn(season.user_id)
        agy_ok, agy_reason = await self.check_agy_allowed(db, season.user_id, usage_before)

        provider = ""
        openrouter_key: str | None = None

        if agy_ok:
            provider = "agy"
        else:
            policy = await self.get_or_create_policy(db, season.user_id)
            if priority == "critical" and policy.critical_fallback_mode == "DEFER":
                return await self._defer_run(db, season, f"Critical DEFER: {agy_reason}", usage_before.window_5h_reset_at, dry_run)

            or_ok, or_reason, openrouter_key = await self.check_openrouter_allowed(db, season.user_id, priority)
            if or_ok:
                provider = "openrouter"
            else:
                return await self._defer_run(
                    db,
                    season,
                    f"Both providers exhausted (agy: {agy_reason}; openrouter: {or_reason})",
                    usage_before.window_5h_reset_at,
                    dry_run,
                )

        # Authoritative yf -> t212 mapping for the Grounding Gate
        wl_res = await db.execute(
            select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
        )
        whitelist_by_yf = {w.yf_ticker: w.t212_ticker for w in wl_res.scalars().all()}

        async def _invoke(sys_p: str, usr_p: str, call_kind: str) -> tuple[bool, str, str]:
            """One real provider call = one QuotaUsageLog row, logged immediately.

            Attempt, grounding retry and Devil's Advocate each burn quota, as
            do dry-run/replay calls; all of them are counted (dry-run/replay
            rows are marked in model_used so they can be reported separately).
            """
            usage_before_call = await usage_fn(season.user_id) if provider == "agy" else usage_before
            if provider == "agy":
                ok, out, model = await agy_exec(
                    user_id=season.user_id,
                    prompt=f"{sys_p}\n\n{usr_p}",
                    mcp_token=mcp_token,
                    json_schema=AgentDecisionSchema.model_json_schema(),
                )
            else:
                assert openrouter_key is not None
                ok, out, model = await or_exec(openrouter_key, sys_p, usr_p)
            await self._log_quota_call(
                db, season.user_id, provider, model, priority,
                usage_before_call, usage_fn, call_kind, run_kind,
            )
            return ok, out, model

        raw_outputs: list[str] = []
        # Attempt 1
        ok1, out1, model_used = await _invoke(f"{system_prompt}\n\n{DECISION_JSON_CONTRACT}", context_prompt, "attempt")
        raw_outputs.append(out1)
        if not ok1:
            return RouterRunResult(ok=False, provider=provider, model_used=model_used, error=out1 or model_used, raw_outputs=raw_outputs)

        valid, decision, notes = validate_grounding(out1, snapshots_by_yf, whitelist_by_yf=whitelist_by_yf)
        grounding_status = GroundingStatus.PASSED.value

        # Grounding Gate: 1 automatic retry with explicit error feedback
        if not valid:
            retry_prompt = (
                f"{context_prompt}\n\n[GROUNDING GATE ERROR — OPRAV SVŮJ JSON VÝSTUP]\n"
                f"Předchozí výstup selhal na validaci: {notes}\n"
                "Použij přesná čísla z MARKET SNAPSHOTS a vrať validní JSON. "
                "Zkrať odpověď, ať není useknutá.\n" + DECISION_JSON_CONTRACT
            )
            ok2, out2, model_used2 = await _invoke(f"{system_prompt}\n\n{DECISION_JSON_CONTRACT}", retry_prompt, "grounding_retry")
            raw_outputs.append(out2)
            if model_used2:
                model_used = model_used2
            valid2, decision2, notes2 = validate_grounding(out2, snapshots_by_yf, whitelist_by_yf=whitelist_by_yf) if ok2 else (False, None, "Retry call failed")
            if valid2 and decision2 is not None:
                decision = decision2
                grounding_status = GroundingStatus.PASSED_AFTER_RETRY.value
                notes = f"First attempt failed ({notes}); passed on retry."
            else:
                grounding_status = GroundingStatus.HARD_FAIL.value
                notes = f"Attempt 1: {notes} | Attempt 2: {notes2}"
                if not dry_run:
                    db.add(
                        TradeThesis(
                            user_id=season.user_id,
                            season_id=season.id,
                            t212_ticker="",
                            yf_ticker="",
                            action="HOLD",
                            executed=False,
                            entry_price=Decimal("0"),
                            provider=provider,
                            model_used=model_used,
                            prompt_version_tag=prompt_version_tag,
                            grounding_status=GroundingStatus.HARD_FAIL.value,
                            grounding_notes=notes,
                        )
                    )
                    await db.commit()
                return RouterRunResult(
                    ok=False,
                    provider=provider,
                    model_used=model_used,
                    grounding_status=GroundingStatus.HARD_FAIL.value,
                    grounding_notes=notes,
                    raw_outputs=raw_outputs,
                    error="Blocked by Grounding Gate after retry",
                )

        assert decision is not None
        devil_result: DevilAdvocateSchema | None = None

        # Hybrid Bear Review: 2nd LLM call ONLY when agent proposes BUY
        if decision.action == "BUY":
            da_user = (
                f"Navržený obchod:\n{decision.model_dump_json(indent=2)}\n\n"
                f"Kontext a data:\n{context_prompt}"
            )
            da_ok, da_out, da_model = await _invoke(devil_advocate_prompt, da_user, "devil_advocate")
            raw_outputs.append(da_out)
            if da_ok:
                try:
                    cleaned_da = da_out.strip()
                    if cleaned_da.startswith("```"):
                        cleaned_da = cleaned_da.split("\n", 1)[1].rsplit("```", 1)[0].strip()
                    devil_result = DevilAdvocateSchema.model_validate(json.loads(cleaned_da))
                except Exception as exc:
                    devil_result = DevilAdvocateSchema(
                        approve_trade=False,
                        critical_flaws=[f"Devil's Advocate returned invalid JSON: {exc}"],
                        verdict_summary="Rejected defensively due to unparseable Bear review.",
                    )
            else:
                devil_result = DevilAdvocateSchema(
                    approve_trade=False,
                    critical_flaws=[f"Devil's Advocate call failed: {da_model}"],
                    verdict_summary="Rejected defensively.",
                )

        return RouterRunResult(
            ok=True,
            provider=provider,
            model_used=model_used,
            decision=decision,
            devil_advocate=devil_result,
            grounding_status=grounding_status,
            grounding_notes=notes,
            raw_outputs=raw_outputs,
        )

    async def _log_quota_call(
        self,
        db: AsyncSession,
        user_id: str,
        provider: str,
        model_used: str,
        priority: str,
        usage_before: AgyUsageSnapshot,
        usage_fn: Callable[[str], Awaitable[AgyUsageSnapshot]],
        call_kind: str,
        run_kind: str,
    ) -> None:
        """Persist exactly one QuotaUsageLog row for one real provider call.

        Committed immediately so the record survives a later failure (and the
        dry-run path, which otherwise never commits). Non-live runs and
        non-attempt calls are marked in model_used, e.g.
        "model-x [dry_run:grounding_retry]", but still counted toward the
        provider caps because they consume real quota.
        """
        marker = call_kind if run_kind == "live" else f"{run_kind}:{call_kind}"
        logged_model = f"{model_used} [{marker}]" if marker != "attempt" else model_used
        if provider == "agy":
            try:
                usage_after = await usage_fn(user_id)
            except Exception:
                usage_after = usage_before
            delta_5h = max(Decimal("0"), usage_before.remaining_5h_pct - usage_after.remaining_5h_pct)
            delta_wk = max(Decimal("0"), usage_before.remaining_weekly_pct - usage_after.remaining_weekly_pct)
            db.add(
                QuotaUsageLog(
                    user_id=user_id,
                    provider="agy",
                    model_used=logged_model[:128],
                    delta_5h_pct=delta_5h,
                    delta_weekly_pct=delta_wk,
                    remaining_5h_after=usage_after.remaining_5h_pct,
                    remaining_weekly_after=usage_after.remaining_weekly_pct,
                    window_5h_reset_at=usage_after.window_5h_reset_at or usage_before.window_5h_reset_at,
                    window_weekly_reset_at=usage_after.window_weekly_reset_at or usage_before.window_weekly_reset_at,
                    priority=priority,
                )
            )
        else:
            db.add(
                QuotaUsageLog(
                    user_id=user_id,
                    provider="openrouter",
                    model_used=logged_model[:128],
                    priority=priority,
                )
            )
        await db.commit()

    async def _defer_run(
        self,
        db: AsyncSession,
        season: ArenaSeason,
        reason: str,
        reset_at: datetime | None,
        dry_run: bool,
    ) -> RouterRunResult:
        if not dry_run:
            run_at = reset_at or (utcnow() + timedelta(hours=1))
            db.add(
                ScheduledWakeup(
                    user_id=season.user_id,
                    season_id=season.id,
                    run_at_utc=run_at,
                    priority="routine",
                    context_note=f"Auto-deferred: {reason}",
                    status="deferred",
                )
            )
            # Dedupe: repeated defers for the same season must not spam
            # notifications (one per season per 6h is enough).
            title = f"AI běh odložen (DEFER) — {season.name}"
            recent = await db.execute(
                select(Notification.id).where(
                    Notification.user_id == season.user_id,
                    Notification.title == title,
                    Notification.created_at >= utcnow() - timedelta(hours=6),
                )
            )
            if recent.scalar_one_or_none() is None:
                await send_notification(
                    db,
                    user_id=season.user_id,
                    level="warning",
                    title=title,
                    message=f"{reason}. Další pokus naplánován na {run_at.isoformat()} UTC. Ochranné SL/TP běží dál za 0 tokenů.",
                )
            await db.commit()
        return RouterRunResult(ok=False, deferred=True, error=reason)
