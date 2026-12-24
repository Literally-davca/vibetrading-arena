from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Awaitable, Literal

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
from app.observability import log_event, record_event, text_fingerprint
from app.risk_policy import RiskProfile, derive_risk_profile, profile_for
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
action je vždy na nejvyšší úrovni. bull_case a bear_case jsou vždy pole stringů, nikdy jeden string. Buď stručný, ať JSON není useknutý. Když MARKET SNAPSHOTS chybí, vrať action HOLD.
Další kontrolu plánuj jen jako objekt v wakeups_to_schedule, například:
{"run_at_utc":"2026-12-23T14:30:00Z","focus":"Zkontrolovat, zda AAPL po otevření US trhu drží nad SMA20 a zda se změnilo riziko pozice.","context_note":"Po otevření US trhu","priority":"routine"}
focus je volitelné hlavní zaměření příští kontroly. Příští běh se na něj zaměří primárně, ale stále musí zkontrolovat celé portfolio a rizika; focus tedy není jediný úkol. Neplánuj kontrolu do minulosti."""


DEVIL_JSON_CONTRACT = """VÝSTUPNÍ JSON ĎÁBLOVA ADVOKÁTA — PŘESNÝ TVAR (žádné další klíče, žádný markdown):
{"approve_trade":true,"critical_flaws":["..."],"verdict_summary":"..."}
Nejsi portfolio manažer a nevracíš obchodní rozhodnutí. Nikdy nevracej action, t212_ticker, yf_ticker, amount_czk, entry_price, bull_case ani bear_case. approve_trade je povinný boolean na nejvyšší úrovni: true jen když navržený BUY po kritickém posouzení obstojí, jinak false a konkrétní důvody uveď v critical_flaws."""


class WakeupScheduleRequest(BaseModel):
    """One future agent check proposed by the model.

    ``focus`` is the primary emphasis for that check, not a restriction of
    the agent's job. Aliases are accepted because free models frequently use
    purpose/objective/reason instead of the requested field name.
    """

    run_at_utc: str = ""
    focus: str = Field(default="", max_length=1000)
    context_note: str = Field(default="", max_length=2000)
    priority: Literal["routine", "critical"] = "routine"
    recurrence: str | None = None

    @field_validator("focus", "context_note", "run_at_utc", mode="before")
    @classmethod
    def _clean_text(cls, value: Any, info: Any) -> Any:
        if value is None:
            return ""
        text = str(value).strip()
        limit = 1000 if info.field_name == "focus" else 2000
        return text[:limit]

    @field_validator("priority", mode="before")
    @classmethod
    def _clean_priority(cls, value: Any) -> Any:
        if isinstance(value, str):
            lowered = value.strip().lower()
            return lowered if lowered in {"routine", "critical"} else "routine"
        return "routine"


def _normalize_wakeup_request(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    normalized = dict(value)
    if not normalized.get("focus"):
        for alias in ("check_focus", "purpose", "objective", "reason", "topic"):
            if normalized.get(alias):
                normalized["focus"] = normalized[alias]
                break
    if not normalized.get("run_at_utc"):
        for alias in ("run_at", "scheduled_for", "wakeup_at_utc", "time_utc"):
            if normalized.get(alias):
                normalized["run_at_utc"] = normalized[alias]
                break
    if not normalized.get("context_note"):
        for alias in ("note", "context", "why"):
            if normalized.get(alias):
                normalized["context_note"] = normalized[alias]
                break
    return {
        key: normalized[key]
        for key in ("run_at_utc", "focus", "context_note", "priority", "recurrence")
        if key in normalized
    }


def _parse_model_number(value: Any) -> Any:
    """Parse numbers free models emit as text: "70%", "500 Kč", "200,5",
    "1 234.56", "14 dní". Unparseable values pass through unchanged so
    validation still fails loudly instead of inventing a number."""
    if value is None or isinstance(value, (int, float)):
        return value
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return None
    for suffix in ("%", "Kč", "CZK", "USD", "$", "dní", "dny", "den", "days", "day"):
        if text.lower().endswith(suffix.lower()):
            text = text[: -len(suffix)].strip()
            break
    text = text.replace("\u00a0", "").replace(" ", "")
    if "," in text and "." not in text:
        text = text.replace(",", ".")
    elif "," in text:
        text = text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        return value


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
    wakeups_to_schedule: list[WakeupScheduleRequest] = Field(default_factory=list)

    @field_validator("action", mode="before")
    @classmethod
    def _upper_action(cls, v: Any) -> Any:
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("t212_ticker", "yf_ticker", mode="before")
    @classmethod
    def _clean_ticker(cls, v: Any) -> Any:
        # Snapshots/whitelist are keyed by upper-case tickers; a model
        # answering "amzn" means the same instrument, not a new one.
        return "" if v is None else str(v).strip().upper()

    @field_validator("invalidation_reason", "journal_summary", mode="before")
    @classmethod
    def _clean_text(cls, v: Any) -> Any:
        return "" if v is None else str(v)

    @field_validator(
        "amount_czk", "sell_quantity", "entry_price", "stop_loss", "take_profit",
        mode="before",
    )
    @classmethod
    def _coerce_number(cls, v: Any) -> Any:
        return _parse_model_number(v)

    @field_validator("horizon_days", mode="before")
    @classmethod
    def _coerce_horizon(cls, v: Any) -> Any:
        parsed = _parse_model_number(v)
        if parsed is None:
            return 7
        if isinstance(parsed, (int, float)):
            # A planning hint outside 1..90 is clamped, not a reason to
            # burn a grounding retry and hard-fail the whole run.
            return max(1, min(90, int(round(parsed))))
        return parsed

    @field_validator("bull_case", "bear_case", mode="before")
    @classmethod
    def _coerce_case_list(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, str):
            return [v] if v.strip() else []
        if isinstance(v, list):
            coerced = []
            for item in v:
                if isinstance(item, dict):
                    text = next(
                        (str(item[k]) for k in ("point", "text", "argument", "reason", "description")
                         if item.get(k)),
                        "",
                    )
                    coerced.append(text or json.dumps(item, ensure_ascii=False))
                elif item is not None:
                    coerced.append(str(item))
            return [item for item in coerced if item.strip()]
        return v

    @field_validator("monitors_to_upsert", mode="before")
    @classmethod
    def _coerce_dict_list(cls, v: Any) -> Any:
        if v is None:
            return []
        return [v] if isinstance(v, dict) else v

    @field_validator("wakeups_to_schedule", mode="before")
    @classmethod
    def _coerce_wakeup_list(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, dict):
            v = [v]
        if isinstance(v, list):
            return [_normalize_wakeup_request(item) for item in v if item is not None]
        return v

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_confidence(cls, v: Any) -> Any:
        parsed = _parse_model_number(v)
        if parsed is None:
            return 0.5
        if isinstance(parsed, (int, float)):
            if parsed > 1:
                parsed = parsed / 100
            return max(0.0, min(1.0, float(parsed)))
        return parsed


class DevilAdvocateSchema(BaseModel):
    approve_trade: bool
    critical_flaws: list[str] = Field(default_factory=list)
    verdict_summary: str = ""

    @field_validator("approve_trade", mode="before")
    @classmethod
    def _coerce_approve(cls, v: Any) -> Any:
        if isinstance(v, str):
            lowered = v.strip().lower()
            if lowered in {"true", "yes", "approve", "approved", "schvaluji", "ano"}:
                return True
            if lowered in {"false", "no", "reject", "rejected", "neschvaluji", "ne"}:
                return False
        if isinstance(v, int) and v in (0, 1):
            return bool(v)
        return v

    @field_validator("critical_flaws", mode="before")
    @classmethod
    def _coerce_flaws(cls, v: Any) -> Any:
        if isinstance(v, str):
            return [v] if v.strip() else []
        if isinstance(v, list):
            coerced = []
            for item in v:
                if isinstance(item, dict):
                    text = next(
                        (str(item[k]) for k in ("flaw", "risk", "issue", "text", "description")
                         if item.get(k)),
                        "",
                    )
                    coerced.append(text or json.dumps(item, ensure_ascii=False))
                elif item is not None:
                    coerced.append(str(item))
            return [item for item in coerced if item.strip()]
        return v

    @field_validator("verdict_summary", mode="before")
    @classmethod
    def _coerce_summary(cls, v: Any) -> Any:
        return "" if v is None else str(v)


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
    events: list[dict[str, Any]] = field(default_factory=list)


def _normalize_decision_payload(parsed: Any) -> Any:
    """Tolerate shapes free models emit: nested decision, rationale, echoes.

    Also unwraps an agy `--output-format json` envelope if one ever
    reaches the gate (conversation_id/status/response/structured_output/
    usage): the decision lives in structured_output, or serialized in
    response. Validating the envelope itself fails with "action: Field
    required" even though the model answered fine.
    """
    if not isinstance(parsed, dict):
        return parsed
    if "conversation_id" in parsed and (
        "structured_output" in parsed or "response" in parsed or "usage" in parsed
    ):
        structured = parsed.get("structured_output")
        if isinstance(structured, dict) and structured:
            parsed = structured
        elif isinstance(parsed.get("response"), dict):
            parsed = parsed["response"]
        elif isinstance(parsed.get("response"), str):
            try:
                inner = json.loads(_extract_json_object(parsed["response"]))
            except (json.JSONDecodeError, ValueError):
                inner = None
            if isinstance(inner, dict):
                parsed = inner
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


def _normalize_devil_payload(parsed: Any) -> Any:
    """Tolerate review shapes free models emit, without inventing approval.

    A returned AgentDecision (action/tickers/bull_case/bear_case) is *not*
    a review: it has no approve_trade and must stay invalid so the caller
    retries instead of defensively rejecting a trade nobody reviewed.
    That echo was guaranteed for agy while every call was forced through
    AgentDecisionSchema's --json-schema (see _invoke).
    """
    if not isinstance(parsed, dict):
        return parsed
    # agy envelope, same unwrap as decisions
    if "conversation_id" in parsed and (
        "structured_output" in parsed or "response" in parsed or "usage" in parsed
    ):
        structured = parsed.get("structured_output")
        if isinstance(structured, dict) and structured:
            parsed = structured
        elif isinstance(parsed.get("response"), dict):
            parsed = parsed["response"]
        elif isinstance(parsed.get("response"), str):
            try:
                inner = json.loads(_extract_json_object(parsed["response"]))
            except (json.JSONDecodeError, ValueError):
                inner = None
            if isinstance(inner, dict):
                parsed = inner
    for nested_key in ("devil_advocate", "bear_review", "review", "verdict"):
        nested = parsed.get(nested_key)
        if isinstance(nested, dict) and any(
            k in nested for k in ("approve_trade", "approve", "approved")
        ):
            parsed = nested
            break
    normalized = dict(parsed)
    if "approve_trade" not in normalized:
        for alias in ("approve", "approved", "approveTrade", "trade_approved"):
            if alias in normalized:
                normalized["approve_trade"] = normalized[alias]
                break
    if "approve_trade" not in normalized:
        for alias in ("verdict", "decision", "recommendation"):
            value = normalized.get(alias)
            if isinstance(value, str) and value.strip().lower() in {
                "approve", "approved", "reject", "rejected",
            }:
                normalized["approve_trade"] = value.strip().lower().startswith("approve")
                break
    if not normalized.get("critical_flaws"):
        for alias in ("flaws", "risks", "concerns", "critical_issues", "issues"):
            if normalized.get(alias):
                normalized["critical_flaws"] = normalized[alias]
                break
    if not normalized.get("verdict_summary"):
        for alias in ("summary", "verdict", "rationale", "reason", "explanation"):
            value = normalized.get(alias)
            if isinstance(value, str) and value.strip():
                normalized["verdict_summary"] = value
                break
    return {
        key: normalized[key]
        for key in ("approve_trade", "critical_flaws", "verdict_summary")
        if key in normalized
    }


def parse_devil_advocate(raw: str) -> DevilAdvocateSchema:
    """Parse a Bear review; raises ValueError/ValidationError if unusable."""
    parsed = json.loads(_extract_json_object(raw))
    return DevilAdvocateSchema.model_validate(_normalize_devil_payload(parsed))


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



def _extract_narrative(raw: str) -> str:
    """Diary narrative: accept {"narrative": "..."} (incl. agy envelope) or
    plain prose. Shape tolerance only; empty stays empty."""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        payload = json.loads(_extract_json_object(text))
    except Exception:
        return text
    if isinstance(payload, dict):
        for key in ("narrative", "text", "summary"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        structured = payload.get("structured_output")
        if isinstance(structured, dict):
            return _extract_narrative(json.dumps(structured))
        response = payload.get("response")
        if isinstance(response, str) and response.strip():
            return _extract_narrative(response)
    return text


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
        override: bool = False,
    ) -> tuple[bool, str]:
        if not usage.available:
            return False, f"agy unavailable: {usage.reason}"
        if override:
            # Manual run: internal reserve floors / bot caps are bypassed.
            # The provider's real limit cannot be bypassed; if agy itself
            # refuses, that error is surfaced by name.
            return True, "manual override: internal agy reserve floors and bot caps bypassed"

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

    async def check_anthropic_allowed(
        self,
        db: AsyncSession,
        user_id: str,
    ) -> tuple[bool, str, str | None, str]:
        cred_res = await db.execute(
            select(EncryptedCredential).where(
                EncryptedCredential.user_id == user_id,
                EncryptedCredential.provider == "anthropic",
            )
        )
        cred = cred_res.scalar_one_or_none()
        if cred is None:
            return False, "Anthropic API key not configured", None, "claude-sonnet-4-5"

        payload = decrypt_secret_dict(cred.encrypted_payload)
        api_key = payload.get("api_key")
        model = str(payload.get("model") or "claude-sonnet-4-5").strip() or "claude-sonnet-4-5"
        if not api_key:
            return False, "Empty Anthropic API key", None, model

        return True, "ok", api_key, model

    async def _call_anthropic(
        self,
        api_key: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
    ) -> tuple[bool, str, str]:
        """Call Anthropic Messages API and return (ok, text_content, concrete_model_id)."""
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 2048,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        try:
            async with httpx.AsyncClient(timeout=90.0) as client:
                resp = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers=headers,
                    json=payload,
                )
                if resp.status_code >= 400:
                    return False, "", f"Anthropic HTTP {resp.status_code}: {resp.text[:200]}"
                data = resp.json()
                concrete_model = str(data.get("model") or model)
                blocks = data.get("content") or []
                text_parts = [
                    str(b.get("text", ""))
                    for b in blocks
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                content = "\n".join(text_parts).strip()
                if not content:
                    return False, "", f"Anthropic returned empty content ({concrete_model})"
                return True, content, concrete_model
        except Exception as exc:
            return False, "", f"Anthropic error: {exc}"

    async def check_openrouter_allowed(
        self,
        db: AsyncSession,
        user_id: str,
        priority: str = "routine",
        override: bool = False,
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
        if used_today >= effective_limit and not override:
            return False, f"OpenRouter daily limit reached ({used_today}/{effective_limit}, priority={priority})", None
        if override and used_today >= effective_limit:
            return True, "manual override: internal OpenRouter daily limit bypassed", api_key

        return True, "ok", api_key

    async def _call_openrouter_free(
        self,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        log_context: dict[str, Any] | None = None,
        _retry_empty: bool = True,
        model: str = "openrouter/free",
    ) -> tuple[bool, str, str]:
        """Call openrouter/free auto-router and return the CONCRETE model ID returned by OpenRouter."""
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://vibetrading-arena.local",
            "X-Title": "VibeTrading Arena",
        }
        payload = {
            "model": model or "openrouter/free",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            # Reasoning free models (e.g. recursive/flint) burned the old
            # 2000-token budget on hidden thinking and returned empty
            # content with finish_reason="length" after ~90s.
            "max_tokens": 4000,
            "reasoning": {"exclude": True},
        }
        started = time.monotonic()
        context = log_context or {}
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers=headers,
                    json=payload,
                )
                duration_ms = round((time.monotonic() - started) * 1000)
                if resp.status_code >= 400:
                    detail = resp.text[:500]
                    log_event(
                        logger,
                        "MODEL_HTTP_RESPONSE",
                        "error",
                        provider="openrouter",
                        http_status=resp.status_code,
                        duration_ms=duration_ms,
                        detail=detail,
                        **context,
                    )
                    return False, "", f"OpenRouter HTTP {resp.status_code}: {detail[:200]}"
                data = resp.json()
                concrete_model = str(data.get("model") or "openrouter/free")
                choice = (data.get("choices") or [{}])[0]
                content = choice.get("message", {}).get("content") or ""
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                log_event(
                    logger,
                    "MODEL_HTTP_RESPONSE",
                    "ok" if content else "warning",
                    provider="openrouter",
                    model=concrete_model,
                    http_status=resp.status_code,
                    duration_ms=duration_ms,
                    finish_reason=choice.get("finish_reason"),
                    response_id=data.get("id"),
                    prompt_tokens=usage.get("prompt_tokens"),
                    completion_tokens=usage.get("completion_tokens"),
                    total_tokens=usage.get("total_tokens"),
                    output=text_fingerprint(content),
                    **context,
                )
                if not content and _retry_empty:
                    log_event(logger, "MODEL_CALL_RETRY", "warning", provider="openrouter",
                              model=concrete_model, reason="empty content", **context)
                    return await self._call_openrouter_free(
                        api_key, system_prompt, user_prompt,
                        log_context=log_context, _retry_empty=False,
                    )
                if not content:
                    return False, "", (
                        f"OpenRouter returned empty content "
                        f"(model={concrete_model}, finish_reason={choice.get('finish_reason')})"
                    )
                return True, content, concrete_model
        except Exception as exc:
            log_event(
                logger,
                "MODEL_HTTP_RESPONSE",
                "error",
                provider="openrouter",
                duration_ms=round((time.monotonic() - started) * 1000),
                error_type=type(exc).__name__,
                detail=str(exc),
                **context,
            )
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
        event_sink: list[dict[str, Any]] | None = None,
        run_id: str = "",
        focus: str = "",
        trigger_reason: str = "",
        market_data_issue: dict[str, Any] | None = None,
        risk_profile: RiskProfile | None = None,
        quota_override: bool = False,
        # Optional dependency injection hooks for clean unit testing
        agy_usage_fn: Callable[[str], Awaitable[AgyUsageSnapshot]] | None = None,
        agy_run_fn: Callable[..., Awaitable[tuple[bool, str, str]]] | None = None,
        anthropic_fn: Callable[[str, str, str, str], Awaitable[tuple[bool, str, str]]] | None = None,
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
                event_sink=event_sink, run_id=run_id, focus=focus,
                trigger_reason=trigger_reason, market_data_issue=market_data_issue,
                anthropic_fn=anthropic_fn, risk_profile=risk_profile, quota_override=quota_override,
            )
        async with lock:
            return await self._run_pipeline(
                db, season, system_prompt, context_prompt, snapshots_by_yf, mcp_token,
                priority, prompt_version_tag, dry_run, devil_advocate_prompt,
                agy_usage_fn, agy_run_fn, openrouter_fn, effective_run_kind,
                event_sink=event_sink, run_id=run_id, focus=focus,
                trigger_reason=trigger_reason, market_data_issue=market_data_issue,
                anthropic_fn=anthropic_fn, risk_profile=risk_profile, quota_override=quota_override,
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
        event_sink: list[dict[str, Any]] | None = None,
        run_id: str = "",
        focus: str = "",
        trigger_reason: str = "",
        market_data_issue: dict[str, Any] | None = None,
        anthropic_fn: Callable[[str, str, str, str], Awaitable[tuple[bool, str, str]]] | None = None,
        risk_profile: RiskProfile | None = None,
        quota_override: bool = False,
    ) -> RouterRunResult:
        events = event_sink if event_sink is not None else []
        pipeline_started = time.monotonic()
        base_fields: dict[str, Any] = {
            "run_id": run_id or None,
            "user_id": season.user_id,
            "season_id": season.id,
            "season_name": season.name,
            "run_kind": run_kind,
            "dry_run": dry_run,
            "priority": priority,
            "prompt_version": prompt_version_tag,
            "trigger": trigger_reason or None,
            "focus": focus or None,
        }

        def record(event: str, status: str = "ok", **fields: Any) -> dict[str, Any]:
            return record_event(events, logger, event, status, **{**base_fields, **fields})

        record(
            "MODEL_PIPELINE_STARTED",
            snapshot_tickers=sorted(snapshots_by_yf),
            snapshot_count=len(snapshots_by_yf),
            system_prompt=text_fingerprint(system_prompt),
            context_prompt=text_fingerprint(context_prompt),
        )
        if not snapshots_by_yf:
            # No authoritative prices -> nothing to ground a trade on. HOLD
            # deterministically instead of burning provider quota and then
            # hard-failing on the model's (correct) refusal to invent data.
            # Name the actual cause: an empty whitelist and a failed price
            # fetch need different fixes, and "no-market-data" alone sent
            # the user hunting through logs.
            issue = market_data_issue or {}
            issue_reason = str(issue.get("reason") or "empty_market_snapshots")
            issue_tickers = [str(t) for t in (issue.get("tickers") or [])]
            if issue_reason == "empty_whitelist":
                summary = (
                    "Whitelist sezóny je prázdný, takže nejsou žádné tickery, pro které "
                    "by šlo stáhnout ceny — držím hotovost (HOLD) bez volání modelu. "
                    "Přidej instrumenty v Nastavení → Hard Whitelist (nebo startovní sadu)."
                )
                bear = "Bez whitelistu agent nemá povolený žádný instrument k obchodování."
            elif issue_reason == "fetch_failed":
                summary = (
                    f"yfinance nevrátil cenu pro {', '.join(issue_tickers) or 'whitelist tickery'} "
                    "— držím hotovost (HOLD) bez volání modelu. Zkontroluj yf tickery "
                    "v Nastavení (Test ceny) a logy backendu."
                )
                bear = "Bez autoritativní ceny nelze ocenit ticker ani potvrdit vstupní cenu."
            else:
                summary = "Žádná tržní data k dispozici — držím hotovost (HOLD) bez volání modelu."
                bear = "Bez market snapshotů nelze ocenit žádný ticker ani potvrdit vstupní cenu."
            record(
                "MODEL_CALL_SKIPPED",
                "warning",
                reason=issue_reason,
                tickers=issue_tickers,
                action="HOLD",
                provider="none",
                model="no-market-data",
                duration_ms=round((time.monotonic() - pipeline_started) * 1000),
            )
            return RouterRunResult(
                ok=True,
                provider="none",
                model_used="no-market-data",
                decision=AgentDecisionSchema(
                    action="HOLD",
                    confidence=0.95,
                    bull_case=["Hotovost bez pozic nemá drawdown; čekání na data je opce zdarma."],
                    bear_case=[bear],
                    invalidation_reason="Jakmile dorazí autoritativní MARKET SNAPSHOTS, přehodnotit alokaci.",
                    journal_summary=summary,
                ),
                grounding_status=GroundingStatus.PASSED.value,
                grounding_notes=f"MARKET SNAPSHOTS prázdné ({issue_reason}): deterministický HOLD, provider nebyl volán, kvóta se nepálí.",
                raw_outputs=[],
                events=events,
            )
        usage_fn = agy_usage_fn or get_agy_usage
        agy_exec = agy_run_fn or run_agy_headless
        ant_exec = anthropic_fn or self._call_anthropic
        or_exec = openrouter_fn or self._call_openrouter_free

        try:
            usage_before = await usage_fn(season.user_id)
        except Exception as exc:
            record(
                "AGY_USAGE_CHECK",
                "error",
                error_type=type(exc).__name__,
                detail=str(exc),
            )
            usage_before = AgyUsageSnapshot(available=False, reason=f"usage check failed: {exc}")
        preferred_provider = (getattr(season, "preferred_provider", "auto") or "auto").lower()
        preferred_model = (getattr(season, "preferred_model", "") or "").strip()
        if quota_override:
            record(
                "MANUAL_QUOTA_OVERRIDE",
                "warning",
                detail="Manual run bypasses internal quota floors/caps/defers; "
                "the provider's real limit still applies and its error is named.",
                preferred_provider=preferred_provider,
            )
        agy_ok, agy_reason = await self.check_agy_allowed(
            db, season.user_id, usage_before, override=quota_override
        )
        record(
            "PROVIDER_CHECK",
            "ok" if agy_ok else "warning",
            provider="agy",
            allowed=agy_ok,
            reason=agy_reason,
            available=usage_before.available,
            remaining_5h_pct=str(usage_before.remaining_5h_pct),
            remaining_weekly_pct=str(usage_before.remaining_weekly_pct),
            window_5h_reset_at=(
                usage_before.window_5h_reset_at.isoformat()
                if usage_before.window_5h_reset_at
                else None
            ),
        )
        ant_ok, ant_reason, anthropic_key, anthropic_model = (
            await self.check_anthropic_allowed(db, season.user_id)
        )
        if preferred_provider == "anthropic" and preferred_model:
            anthropic_model = preferred_model
        record(
            "PROVIDER_CHECK",
            "ok" if ant_ok else "warning",
            provider="anthropic",
            allowed=ant_ok,
            reason=ant_reason,
            model=anthropic_model if ant_ok else None,
        )
        or_ok, or_reason, openrouter_key = await self.check_openrouter_allowed(
            db, season.user_id, priority, override=quota_override
        )
        record(
            "PROVIDER_CHECK",
            "ok" if or_ok else "warning",
            provider="openrouter",
            allowed=or_ok,
            reason=or_reason,
        )
        allowed = {"agy": agy_ok, "anthropic": ant_ok, "openrouter": or_ok}
        order = ["agy", "anthropic", "openrouter"]
        if preferred_provider in order:
            order = [preferred_provider] + [p for p in order if p != preferred_provider]
        provider = next((p for p in order if allowed[p]), "")
        if not provider:
            policy = await self.get_or_create_policy(db, season.user_id)
            if (
                priority == "critical"
                and policy.critical_fallback_mode == "DEFER"
                and not quota_override
            ):
                return await self._defer_run(
                    db, season, f"Critical DEFER: {agy_reason}",
                    usage_before.window_5h_reset_at, dry_run,
                    events=events, base_fields=base_fields, focus=focus,
                )
            return await self._defer_run(
                db, season,
                f"All providers exhausted (agy: {agy_reason}; anthropic: {ant_reason}; openrouter: {or_reason})",
                usage_before.window_5h_reset_at, dry_run,
                events=events, base_fields=base_fields, focus=focus,
            )
        record(
            "PROVIDER_SELECTED",
            provider=provider,
            preferred_provider=preferred_provider,
            preferred_model=preferred_model or None,
            quota_override=quota_override,
        )

        # Authoritative yf -> t212 mapping for the Grounding Gate
        wl_res = await db.execute(
            select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
        )
        whitelist_by_yf = {w.yf_ticker: w.t212_ticker for w in wl_res.scalars().all()}

        async def _invoke(
            sys_p: str,
            usr_p: str,
            call_kind: str,
            json_schema: dict[str, Any] | None = None,
        ) -> tuple[bool, str, str]:
            """One real provider call = one QuotaUsageLog row, logged immediately.

            Attempt, grounding retry and Devil's Advocate each burn quota, as
            do dry-run/replay calls; all of them are counted (dry-run/replay
            rows are marked in model_used so they can be reported separately).
            """
            call_started = time.monotonic()
            record(
                "MODEL_CALL_STARTED",
                provider=provider,
                call_kind=call_kind,
                system_prompt=text_fingerprint(sys_p),
                user_prompt=text_fingerprint(usr_p),
            )
            try:
                usage_before_call = (
                    await usage_fn(season.user_id) if provider == "agy" else usage_before
                )
            except Exception as exc:
                usage_before_call = usage_before
                record(
                    "AGY_USAGE_CHECK",
                    "warning",
                    provider=provider,
                    call_kind=call_kind,
                    error_type=type(exc).__name__,
                    detail=str(exc),
                )
            ok = False
            out = ""
            model = ""
            call_error = ""
            try:
                if provider == "agy":
                    ok, out, model = await agy_exec(
                        user_id=season.user_id,
                        prompt=f"{sys_p}\n\n{usr_p}",
                        mcp_token=mcp_token,
                        # Schema must match the call: forcing the decision
                        # schema on the Devil's Advocate made agy return a
                        # BUY decision instead of a review (no approve_trade),
                        # so every BUY was defensively rejected.
                        json_schema=json_schema or AgentDecisionSchema.model_json_schema(),
                    )
                elif provider == "anthropic":
                    assert anthropic_key is not None
                    ok, out, model = await ant_exec(anthropic_key, anthropic_model, sys_p, usr_p)
                else:
                    assert openrouter_key is not None
                    if openrouter_fn is None:
                        ok, out, model = await self._call_openrouter_free(
                            openrouter_key,
                            sys_p,
                            usr_p,
                            log_context={
                                "run_id": run_id or None,
                                "season_id": season.id,
                                "call_kind": call_kind,
                                "run_kind": run_kind,
                            },
                            model=preferred_model
                            if preferred_provider == "openrouter" and preferred_model
                            else "openrouter/free",
                        )
                    else:
                        ok, out, model = await or_exec(openrouter_key, sys_p, usr_p)
            except Exception as exc:
                # A provider exception is a failed model call, not a reason
                # to lose the whole trace or skip quota accounting.
                ok, out, model = False, "", ""
                call_error = f"{type(exc).__name__}: {exc}"
                record(
                    "MODEL_CALL_EXCEPTION",
                    "error",
                    provider=provider,
                    call_kind=call_kind,
                    error_type=type(exc).__name__,
                    detail=str(exc),
                )
            duration_ms = round((time.monotonic() - call_started) * 1000)
            # On failure providers return the human-readable reason in either
            # the output or model slot depending on the bridge.
            failure_detail = call_error or ("" if ok else (out or model))
            record(
                "MODEL_CALL_FINISHED",
                "ok" if ok else "error",
                provider=provider,
                call_kind=call_kind,
                model=model or None,
                duration_ms=duration_ms,
                output=text_fingerprint(out),
                detail=failure_detail or None,
            )
            try:
                await self._log_quota_call(
                    db, season.user_id, provider, model, priority,
                    usage_before_call, usage_fn, call_kind, run_kind,
                )
                record(
                    "MODEL_QUOTA_LOGGED",
                    provider=provider,
                    call_kind=call_kind,
                    model=model or None,
                )
            except Exception as exc:
                record(
                    "MODEL_QUOTA_LOG_FAILED",
                    "error",
                    provider=provider,
                    call_kind=call_kind,
                    error_type=type(exc).__name__,
                    detail=str(exc),
                )
                await db.rollback()
            if call_error:
                return False, call_error, model
            return ok, out, model

        raw_outputs: list[str] = []
        # Attempt 1
        ok1, out1, model_used = await _invoke(f"{system_prompt}\n\n{DECISION_JSON_CONTRACT}", context_prompt, "attempt")
        raw_outputs.append(out1)
        if not ok1:
            record(
                "MODEL_PIPELINE_FINISHED",
                "error",
                provider=provider,
                model=model_used or None,
                stage="attempt",
                detail=out1 or model_used,
                duration_ms=round((time.monotonic() - pipeline_started) * 1000),
            )
            return RouterRunResult(
                ok=False,
                provider=provider,
                model_used=model_used,
                error=out1 or model_used,
                raw_outputs=raw_outputs,
                events=events,
            )

        valid, decision, notes = validate_grounding(out1, snapshots_by_yf, whitelist_by_yf=whitelist_by_yf)
        record(
            "GROUNDING_VALIDATED",
            "ok" if valid else "warning",
            provider=provider,
            model=model_used or None,
            attempt=1,
            valid=valid,
            action=decision.action if decision else None,
            detail=notes,
        )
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
            record(
                "GROUNDING_VALIDATED",
                "ok" if valid2 else "error",
                provider=provider,
                model=model_used or None,
                attempt=2,
                valid=valid2,
                action=decision2.action if decision2 else None,
                detail=notes2,
            )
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
                record(
                    "MODEL_PIPELINE_FINISHED",
                    "hard_fail",
                    provider=provider,
                    model=model_used or None,
                    grounding_status=GroundingStatus.HARD_FAIL.value,
                    detail=notes,
                    duration_ms=round((time.monotonic() - pipeline_started) * 1000),
                )
                return RouterRunResult(
                    ok=False,
                    provider=provider,
                    model_used=model_used,
                    grounding_status=GroundingStatus.HARD_FAIL.value,
                    grounding_notes=notes,
                    raw_outputs=raw_outputs,
                    error="Blocked by Grounding Gate after retry",
                    events=events,
                )

        assert decision is not None
        record(
            "MODEL_DECISION",
            provider=provider,
            model=model_used or None,
            action=decision.action,
            yf_ticker=decision.yf_ticker or None,
            t212_ticker=decision.t212_ticker or None,
            confidence=decision.confidence,
            grounding_status=grounding_status,
            monitors_proposed=len(decision.monitors_to_upsert),
            wakeups_proposed=len(decision.wakeups_to_schedule),
            wakeup_focuses=[w.focus for w in decision.wakeups_to_schedule if w.focus],
        )
        # Risk appetite confidence gate: a BUY below the profile's minimum
        # confidence becomes a justified HOLD in code (no Devil call burned
        # on it). Aggressive lowers the bar to 0.35 so the arena actually
        # trades; conservative raises it to 0.65.
        # Effective appetite is normally derived by the scheduler from the
        # loss-budget state; fall back to deriving from budget size alone.
        risk_profile = risk_profile or derive_risk_profile(season)[0]
        if decision.action == "BUY" and decision.confidence < risk_profile.min_buy_confidence:
            record(
                "RISK_GATE_REJECTED",
                "warning",
                provider=provider,
                model=model_used or None,
                action="BUY",
                yf_ticker=decision.yf_ticker or None,
                confidence=decision.confidence,
                min_buy_confidence=risk_profile.min_buy_confidence,
                risk_appetite=risk_profile.appetite,
                detail=(
                    f"BUY confidence {decision.confidence:.2f} is below the "
                    f"{risk_profile.appetite} minimum {risk_profile.min_buy_confidence:.2f}; "
                    "converted to HOLD"
                ),
            )
            notes = (
                f"{notes} | Risk gate: BUY confidence {decision.confidence:.2f} < "
                f"{risk_profile.min_buy_confidence:.2f} ({risk_profile.appetite}), converted to HOLD."
            ).strip(" |")
            decision = decision.model_copy(
                update={
                    "action": "HOLD",
                    "amount_czk": None,
                    "journal_summary": (
                        f"BUY {decision.yf_ticker} zamítnut rizikovým prahem: confidence "
                        f"{decision.confidence:.2f} je pod minimem {risk_profile.min_buy_confidence:.2f} "
                        f"pro rizikovost {risk_profile.label_cs}. Původní zdůvodnění: "
                        f"{decision.journal_summary}"
                    ),
                }
            )

        devil_result: DevilAdvocateSchema | None = None

        # Hybrid Bear Review: 2nd LLM call ONLY when agent proposes BUY
        if decision.action == "BUY":
            da_user = (
                f"Navržený obchod:\n{decision.model_dump_json(indent=2)}\n\n"
                f"Kontext a data:\n{context_prompt}"
            )
            # Strictness follows the user's risk appetite and is appended
            # even for custom devil prompts, like the JSON contract.
            da_system = (
                f"{devil_advocate_prompt}\n\n{risk_profile.devil_strictness_cs}\n\n{DEVIL_JSON_CONTRACT}"
            )
            da_schema = DevilAdvocateSchema.model_json_schema()
            da_ok, da_out, da_model = await _invoke(
                da_system, da_user, "devil_advocate", json_schema=da_schema
            )
            raw_outputs.append(da_out)
            if da_ok:
                try:
                    devil_result = parse_devil_advocate(da_out)
                except Exception as exc:
                    # One retry with the parse error, mirroring the Grounding
                    # Gate: a model echoing the decision back has not
                    # reviewed anything, and rejecting on that alone blocked
                    # every BUY. Only a second unparseable review rejects.
                    record(
                        "DEVIL_ADVOCATE_PARSE_FAILED",
                        "warning",
                        provider=provider,
                        attempt=1,
                        detail=str(exc),
                    )
                    retry_user = (
                        f"{da_user}\n\n[BEAR REVIEW ERROR — OPRAV SVŮJ JSON VÝSTUP]\n"
                        f"Předchozí výstup nebyl platný Bear review: {exc}\n"
                        "Nevracej obchodní rozhodnutí (action/tickery/bull_case/bear_case). "
                        "Vrať pouze review dle následujícího tvaru.\n" + DEVIL_JSON_CONTRACT
                    )
                    da_ok2, da_out2, da_model2 = await _invoke(
                        da_system, retry_user, "devil_advocate_retry", json_schema=da_schema
                    )
                    raw_outputs.append(da_out2)
                    if da_ok2:
                        try:
                            devil_result = parse_devil_advocate(da_out2)
                        except Exception as exc2:
                            devil_result = DevilAdvocateSchema(
                                approve_trade=False,
                                critical_flaws=[
                                    f"Devil's Advocate returned invalid JSON after retry: {exc2}"
                                ],
                                verdict_summary="Rejected defensively due to unparseable Bear review.",
                            )
                    else:
                        devil_result = DevilAdvocateSchema(
                            approve_trade=False,
                            critical_flaws=[
                                f"Devil's Advocate retry call failed: {da_out2 or da_model2}"
                            ],
                            verdict_summary="Rejected defensively.",
                        )
            else:
                devil_result = DevilAdvocateSchema(
                    approve_trade=False,
                    critical_flaws=[f"Devil's Advocate call failed: {da_out or da_model}"],
                    verdict_summary="Rejected defensively.",
                )

        if devil_result is not None:
            record(
                "DEVIL_ADVOCATE_VERDICT",
                "ok" if devil_result.approve_trade else "warning",
                provider=provider,
                approve_trade=devil_result.approve_trade,
                critical_flaws=devil_result.critical_flaws,
                detail=devil_result.verdict_summary,
            )
        record(
            "MODEL_PIPELINE_FINISHED",
            provider=provider,
            model=model_used or None,
            action=decision.action,
            grounding_status=grounding_status,
            duration_ms=round((time.monotonic() - pipeline_started) * 1000),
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
            events=events,
        )

    async def generate_text(
        self,
        db: AsyncSession,
        season: ArenaSeason,
        system_prompt: str,
        user_prompt: str,
        *,
        call_kind: str = "diary_narrative",
    ) -> tuple[bool, str, str, str]:
        """One plain-text model call (diary narrative) with its own contract.

        Returns (ok, text, provider, model_or_error). Provider selection
        honours the season preference and internal quotas; when nothing is
        available the caller falls back to the deterministic text and names
        this reason. The call is quota-logged like every other model call.
        """
        preferred = (getattr(season, "preferred_provider", "auto") or "auto").lower()
        preferred_model = (getattr(season, "preferred_model", "") or "").strip()
        order = ["agy", "anthropic", "openrouter"]
        if preferred in order:
            order = [preferred] + [p for p in order if p != preferred]
        reasons: list[str] = []
        usage = await get_agy_usage(season.user_id)
        for provider in order:
            ok = False
            out = ""
            model = ""
            if provider == "agy":
                allowed, reason = await self.check_agy_allowed(db, season.user_id, usage)
                if not allowed:
                    reasons.append(f"agy: {reason}")
                    continue
                schema = {
                    "type": "object",
                    "properties": {"narrative": {"type": "string"}},
                    "required": ["narrative"],
                }
                ok, out, model = await run_agy_headless(
                    user_id=season.user_id,
                    prompt=f"{system_prompt}\n\n{user_prompt}",
                    mcp_token="",
                    json_schema=schema,
                )
                if ok:
                    out = _extract_narrative(out)
            elif provider == "anthropic":
                allowed, reason, key, model_name = await self.check_anthropic_allowed(
                    db, season.user_id
                )
                if not allowed or key is None:
                    reasons.append(f"anthropic: {reason}")
                    continue
                if preferred == "anthropic" and preferred_model:
                    model_name = preferred_model
                ok, out, model = await self._call_anthropic(key, model_name, system_prompt, user_prompt)
                if ok:
                    out = _extract_narrative(out)
            else:
                allowed, reason, key = await self.check_openrouter_allowed(db, season.user_id)
                if not allowed or key is None:
                    reasons.append(f"openrouter: {reason}")
                    continue
                ok, out, model = await self._call_openrouter_free(
                    key,
                    system_prompt,
                    user_prompt,
                    model=preferred_model if preferred == "openrouter" and preferred_model else "openrouter/free",
                )
                if ok:
                    out = _extract_narrative(out)
            try:
                await self._log_quota_call(
                    db, season.user_id, provider, model, "routine",
                    usage, get_agy_usage, call_kind, "live",
                )
            except Exception:
                await db.rollback()
            if ok and out.strip():
                return True, out.strip(), provider, model
            reasons.append(f"{provider}: {out or model or 'empty response'}")
        return False, "", "", "; ".join(reasons) or "no provider available"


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
                usage_after = await usage_fn(user_id, force=True) if usage_fn is get_agy_usage else await usage_fn(user_id)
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
                    provider=provider,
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
        events: list[dict[str, Any]] | None = None,
        base_fields: dict[str, Any] | None = None,
        focus: str = "",
    ) -> RouterRunResult:
        events = events if events is not None else []
        run_at = reset_at or (utcnow() + timedelta(hours=1))
        if run_at <= utcnow():
            run_at = utcnow() + timedelta(hours=1)
        record_event(
            events,
            logger,
            "MODEL_RUN_DEFERRED",
            "deferred",
            **(base_fields or {}),
            detail=reason,
            retry_at_utc=run_at.isoformat(),
        )
        if not dry_run:
            db.add(
                ScheduledWakeup(
                    user_id=season.user_id,
                    season_id=season.id,
                    run_at_utc=run_at,
                    priority="routine",
                    focus=focus,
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
        return RouterRunResult(ok=False, deferred=True, error=reason, events=events)
