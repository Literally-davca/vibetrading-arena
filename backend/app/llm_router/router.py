from __future__ import annotations

import asyncio
import json
import ipaddress
import logging
import re
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Awaitable, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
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
    UserModelRouting,
    BlacklistInstrument,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.notifications.dispatcher import send_notification
from app.observability import log_event, record_event, text_fingerprint
from app.risk_policy import (
    CASH_RESERVE_FRACTION,
    FX_FEE_RATE,
    RiskProfile,
    derive_risk_profile,
    profile_for,
    tp_sl_band,
)
from app.prompts.builder import DEFAULT_DEVIL_ADVOCATE_PROMPT_V1
from app.agent_economics import parse_provider_usage, usd_czk_rate

logger = logging.getLogger(__name__)

# Reasoning models spend the same output budget on hidden thinking and on
# the visible answer. A tiny connection-test budget (the old 64 tokens)
# therefore returned HTTP 200 with empty content and
# finish_reason="length" for models such as Qwen on custom gateways: the
# key, address and model were fine, the answer simply never got a token.
# Empty + length is its own failure class: retry with a materially larger
# budget (never unchanged), and only then fail with a named, actionable
# reason. The steps are caps, not forced generation lengths.
_OUTPUT_BUDGET_STEPS = (1024, 4096, 8192, 16384)
_LENGTH_FINISH_REASONS = {
    "length",
    "max_tokens",
    "max_output_tokens",
    "max_completion_tokens",
    "incomplete",
}
_DIRECT_ANSWER_RETRY_NOTE = (
    "\n\nRetry note: the previous attempt produced no visible answer "
    "because reasoning consumed the whole output budget. Do not reason "
    "step by step; return only the final answer immediately, in exactly "
    "the format requested above."
)


def _next_output_budget(current: int) -> int | None:
    # Materially larger, never a token gesture: 4000 -> 4096 would
    # almost certainly burn the same reasoning and fail identically.
    for step in _OUTPUT_BUDGET_STEPS:
        if step > current and step >= current * 3 // 2:
            return step
    return None


def _redact_secret(text: str, secret: str | None) -> str:
    if not secret:
        return text
    if len(secret) >= 8:
        return text.replace(secret, "<redacted>")
    # A very short key must not redact every matching letter out of an
    # otherwise readable Czech error message; redact it as a token.
    return re.sub(
        r"(?<![A-Za-z0-9])" + re.escape(secret) + r"(?![A-Za-z0-9])",
        "<redacted>", text,
    )


def _content_text(value: Any) -> str:
    """Visible text from the content shapes providers actually return."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts: list[str] = []
        for part in value:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                # Chat Completions parts use text; Responses-style parts
                # use output_text. Reasoning/thinking parts are not the
                # visible answer and must never be returned as one.
                if part.get("type") in ("reasoning", "thinking"):
                    continue
                text = part.get("text") or part.get("output_text") or ""
                if text:
                    parts.append(str(text))
        return "".join(parts).strip()
    if isinstance(value, dict):
        return _content_text(value.get("text") or value.get("output_text") or "")
    return ""


def _reasoning_tokens(usage: dict[str, Any]) -> int | None:
    candidates: list[Any] = [usage.get("reasoning_tokens")]
    for key in ("completion_tokens_details", "output_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict):
            candidates.append(details.get("reasoning_tokens"))
    for candidate in candidates:
        try:
            if candidate is not None:
                return int(candidate)
        except (TypeError, ValueError):
            continue
    return None


def _chat_completion_parts(
    data: dict[str, Any],
) -> tuple[str, str | None, int, str, str]:
    """(content, finish_reason, reasoning_chars, refusal, provider_error).

    Tolerates message/delta/text choices and Responses-style output_text.
    Reasoning text is measured for diagnosis only; it is not an answer.
    """
    provider_error = ""
    error = data.get("error")
    if isinstance(error, dict):
        provider_error = str(error.get("message") or error.get("code") or "").strip()
    elif isinstance(error, str):
        provider_error = error.strip()

    choices = data.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else {}
    if not isinstance(choice, dict):
        choice = {}
    message = choice.get("message")
    if not isinstance(message, dict):
        message = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
    content = _content_text(message.get("content"))
    if not content:
        content = _content_text(choice.get("text"))
    if not content:
        content = _content_text(data.get("output_text"))
    finish_reason = choice.get("finish_reason") or choice.get("stop_reason")
    reasoning_chars = sum(
        len(_content_text(message.get(key)))
        for key in ("reasoning_content", "reasoning", "thinking")
    )
    refusal = _content_text(message.get("refusal"))
    return (
        content,
        str(finish_reason) if finish_reason is not None else None,
        reasoning_chars,
        refusal,
        provider_error,
    )


def _empty_content_is_length(
    finish_reason: str | None,
    *,
    budget: int,
    usage: dict[str, Any],
    reasoning_chars: int = 0,
) -> bool:
    if (finish_reason or "").strip().lower() in _LENGTH_FINISH_REASONS:
        return True
    reasoning_tokens = _reasoning_tokens(usage)
    if reasoning_tokens is not None and reasoning_tokens >= max(1, int(budget * 0.9)):
        return True
    completion_tokens = usage.get("completion_tokens") or usage.get("output_tokens")
    try:
        return bool(
            reasoning_chars
            and completion_tokens is not None
            and int(completion_tokens) >= budget
        )
    except (TypeError, ValueError):
        return False


def _empty_content_reason(
    label: str,
    model: str,
    finish_reason: str | None,
    *,
    budget: int,
    length: bool,
    refusal: str = "",
    provider_error: str = "",
) -> str:
    if provider_error:
        return f"{label} returned an error in the response body (model={model}): {provider_error[:200]}"
    if refusal:
        return (
            f"{label} odmítl odpovědět (model={model}, "
            f"finish_reason={finish_reason}): {refusal[:200]}"
        )
    if length:
        return (
            f"{label} returned empty content (model={model}, "
            f"finish_reason={finish_reason}): model spotřeboval celý "
            f"limit {budget} tokenů na přemýšlení (reasoning/thinking) "
            "a nevrátil viditelnou odpověď ani po zvýšení limitu. "
            "Adresa a klíč odpověděly; zvol model bez reasoning/thinking, "
            "nebo u providera thinking vypni či omez."
        )
    return (
        f"{label} returned empty content (model={model}, "
        f"finish_reason={finish_reason}): provider nevrátil žádný text "
        f"ani při limitu {budget} tokenů a nešlo o vyčerpání limitu, "
        "takže zvýšení limitu nepomůže. Zkontroluj zvolený model, "
        "případně zkus jiný model u stejného providera."
    )


def _budget_limit_from_error(detail: str, current: int) -> int | None:
    """Provider-named output cap from a 400, when it is below the request."""
    low = detail.lower()
    if not any(
        marker in low
        for marker in (
            "max_tokens", "max_completion_tokens", "max output",
            "maximum output", "output token",
        )
    ):
        return None
    if not any(
        marker in low
        for marker in ("too large", "too high", "exceed", "at most", "maximum", "<=", "must be less")
    ):
        return None
    numbers = [int(n) for n in re.findall(r"\b\d{3,6}\b", detail)]
    plausible = [n for n in numbers if 256 <= n < current]
    if plausible:
        return max(plausible)
    return current // 2 if current > 512 else None

# ---------------------------------------------------------------------------
# Providers and per-action model routing
#
# Every model call belongs to one action. The user may assign a primary
# provider/model (plus a fallback) per action and one global fallback; the
# call chain is: action primary -> action fallback -> global fallback ->
# the historical order (season preferred_provider first, then
# agy/anthropic/openrouter/nvidia/groq/zai). Provider "auto" means "no
# explicit choice" and is skipped in the explicit stages. When a call
# fails (ok=False) the next candidate in the chain is tried and a
# PROVIDER_FALLBACK event names the reason.
# ---------------------------------------------------------------------------

#: Historical/default provider order (preferred_provider moves to front).
#: Presets without a stored key are skipped with a named reason; local and
#: custom providers join the chain only when explicitly referenced, so an
#: unconfigured Ollama on localhost is never probed by every run.
DEFAULT_PROVIDER_ORDER = [
    "agy", "anthropic", "openrouter", "nvidia", "groq", "zai",
    "openai", "gemini", "mistral", "deepseek", "xai", "together",
    "fireworks", "cerebras",
]

#: Local OpenAI-compatible servers (no key; address is user-configurable).
LOCAL_PROVIDERS: dict[str, dict[str, str]] = {
    "ollama": {
        "label": "Ollama (lokální)",
        "base_url": "http://localhost:11434/v1",
        "default_model": "",
        "key_url": "https://ollama.com/download",
    },
    "lmstudio": {
        "label": "LM Studio (lokální)",
        "base_url": "http://localhost:1234/v1",
        "default_model": "",
        "key_url": "https://lmstudio.ai/download",
    },
}

#: User-defined providers are stored as encrypted credentials under an id
#: like "custom-1a2b3c4d" (short on purpose: provider columns are
#: VARCHAR(32) on PostgreSQL).
CUSTOM_PROVIDER_RE = re.compile(r"^custom-[0-9a-f]{8}$")


def is_custom_provider(provider: str) -> bool:
    return bool(CUSTOM_PROVIDER_RE.match((provider or "").strip().lower()))


def is_known_provider(provider: str) -> bool:
    provider = (provider or "").strip().lower()
    return (
        provider in DEFAULT_PROVIDER_ORDER
        or provider in LOCAL_PROVIDERS
        or is_custom_provider(provider)
    )


#: Providers the user can pick in an assignment ("auto" = no explicit choice).
#: Custom ids are validated by pattern, not by this list.
ROUTING_PROVIDERS = ["auto", *DEFAULT_PROVIDER_ORDER, *LOCAL_PROVIDERS]

#: OpenAI-compatible chat/completions providers (Bearer key, or no key for
#: local servers). base_url/default_model/key_url verified against the
#: providers' documentation 2026-12-27; "endpoint" is kept for the three
#: original providers (tests and older payloads name it).
OPENAI_COMPATIBLE_PROVIDERS: dict[str, dict[str, str]] = {
    "nvidia": {
        "label": "NVIDIA",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "endpoint": "https://integrate.api.nvidia.com/v1/chat/completions",
        "default_model": "z-ai/glm-5.3-flash",
        "key_url": "https://build.nvidia.com",
    },
    "groq": {
        "label": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "endpoint": "https://api.groq.com/openai/v1/chat/completions",
        "default_model": "openai/gpt-oss-120b",
        "key_url": "https://console.groq.com/keys",
    },
    "zai": {
        "label": "z.ai",
        "base_url": "https://api.z.ai/api/paas/v4",
        "endpoint": "https://api.z.ai/api/paas/v4/chat/completions",
        "default_model": "glm-4.7-flash",
        "key_url": "https://z.ai/manage-apikey/apikey-list",
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-5.4-mini",
        "key_url": "https://platform.openai.com/api-keys",
    },
    "gemini": {
        "label": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_model": "gemini-3.5-flash-lite",
        "key_url": "https://aistudio.google.com/apikey",
    },
    "mistral": {
        "label": "Mistral",
        "base_url": "https://api.mistral.ai/v1",
        "default_model": "mistral-small-latest",
        "key_url": "https://console.mistral.ai/api-keys",
    },
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "default_model": "deepseek-flash",
        "key_url": "https://platform.deepseek.com/api_keys",
    },
    "xai": {
        "label": "xAI (Grok)",
        "base_url": "https://api.x.ai/v1",
        "default_model": "grok-4.3",
        "key_url": "https://console.x.ai",
    },
    "together": {
        "label": "Together AI",
        "base_url": "https://api.together.ai/v1",
        "default_model": "meta-models/Muse-Glimmer-30B",
        "key_url": "https://api.together.ai/settings/api-keys",
    },
    "fireworks": {
        "label": "Fireworks AI",
        "base_url": "https://api.fireworks.ai/inference/v1",
        "default_model": "accounts/fireworks/models/deepseek-v4p1-flash",
        "key_url": "https://fireworks.ai/account/api-keys",
    },
    "cerebras": {
        "label": "Cerebras",
        "base_url": "https://api.cerebras.ai/v1",
        "default_model": "gpt-oss-120b",
        "key_url": "https://cloud.cerebras.ai",
    },
    **LOCAL_PROVIDERS,
}

#: Hosts that must never be a model endpoint, even for a user-defined
#: provider: cloud metadata services. Private/loopback addresses are
#: allowed for custom/local providers because pointing the arena at the
#: user's own LAN/localhost model server is the whole point of the
#: feature, and only the authenticated owner can configure it; metadata
#: endpoints are never a model server, so they stay blocked, as do
#: link-local/reserved/multicast/unspecified addresses and redirects.
_BLOCKED_PROVIDER_HOSTS = {
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
}
_BLOCKED_PROVIDER_IPS = {
    "169.254.169.254",  # AWS/Azure/GCP IMDS
    "169.254.170.2",  # ECS task metadata
    "100.100.100.200",  # Alibaba metadata
    "fd00:ec2::254",
}


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if (
        str(ip) in _BLOCKED_PROVIDER_IPS
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return True
    if ip.is_loopback or ip.is_private:
        # The owner's own localhost/LAN model server is the point of
        # local/custom providers. (Python marks ::1 reserved, hence the
        # early return after the hard blocks above.)
        return False
    return bool(ip.is_reserved)


def normalize_provider_base_url(raw: str) -> str:
    """Canonical base URL: no trailing slash, no /chat/completions suffix.

    Users paste whatever the provider docs show — the base, the full
    chat endpoint, or the models endpoint — all mean the same base.
    Raises ValueError with a named reason for anything unusable.
    """
    url = (raw or "").strip()
    if not url or any(ch.isspace() for ch in url) or len(url) > 2048:
        raise ValueError("Adresa API musí být platná URL bez mezer.")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("Adresa API musí začínat http:// nebo https://.")
    if parts.username or parts.password:
        raise ValueError("Adresa API nesmí obsahovat přihlašovací údaje.")
    if parts.query or parts.fragment:
        raise ValueError("Adresa API nesmí obsahovat query ani fragment.")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise ValueError("Adresa API nemá hostitele.")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("Adresa API má neplatný port.") from exc
    if host in _BLOCKED_PROVIDER_HOSTS:
        raise ValueError(f"Hostitel {host} není povolený (metadata služba).")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and _ip_is_blocked(ip):
        raise ValueError(f"Adresa {host} není povolená jako API endpoint.")
    path = parts.path.rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    netloc = f"[{host}]" if ":" in host else host
    if port:
        netloc = f"{netloc}:{port}"
    return f"{parts.scheme.lower()}://{netloc}{path}"


def validate_provider_host_resolves(base_url: str) -> None:
    """Block DNS names resolving to metadata/link-local addresses.

    Runs right before a call to a user-defined/local endpoint. Private
    and loopback results are fine (the user's own server); a name that
    resolves to a metadata or link-local address is not a model server.
    Resolution failure is left to the HTTP call, which names it better.
    """
    host = (urlsplit(base_url).hostname or "").rstrip(".").lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        return
    try:
        ipaddress.ip_address(host)
        return  # literal already checked in normalize_provider_base_url
    except ValueError:
        pass
    if host in _BLOCKED_PROVIDER_HOSTS:
        raise ValueError(f"Hostitel {host} není povolený (metadata služba).")
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except Exception:
        return
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]))
        except ValueError:
            continue
        if _ip_is_blocked(ip):
            raise ValueError(
                f"Hostitel {host} se překládá na nepovolenou adresu {ip}."
            )


#: Provider metadata for the settings UI. ``key_url`` is where the user
#: creates the API key ("" = no API key, e.g. the agy login).
PROVIDER_METADATA: dict[str, dict[str, str]] = {
    "agy": {"label": "Antigravity (agy)", "default_model": "", "key_url": ""},
    "anthropic": {
        "label": "Anthropic",
        "default_model": "claude-sonnet-4-5",
        "key_url": "",
    },
    "openrouter": {
        "label": "OpenRouter",
        "default_model": "openrouter/free",
        "key_url": "",
    },
    **{
        provider: {
            "label": meta["label"],
            "default_model": meta["default_model"],
            "key_url": meta["key_url"],
            "base_url": meta["base_url"],
            "kind": "local" if provider in LOCAL_PROVIDERS else "preset",
        }
        for provider, meta in OPENAI_COMPATIBLE_PROVIDERS.items()
    },
}

#: Actions a model can be assigned to, with plain-Czech guidance for the UI.
MODEL_ACTIONS: list[dict[str, Any]] = [
    {
        "id": "decision",
        "label_cs": "Rozhodnutí agenta",
        "recommendation_cs": (
            "Hlavní rozhodování o obchodech — sem patří silný model. "
            "Doporučeno agy, Anthropic nebo NVIDIA."
        ),
        "recommended_providers": ["agy", "anthropic", "nvidia"],
    },
    {
        "id": "devil_advocate",
        "label_cs": "Ďáblův advokát (kritika nákupu)",
        "recommendation_cs": (
            "Kritizuje navržený nákup. Ideálně jiný model než u rozhodnutí, "
            "ať kritika není od stejného modelu, který obchod navrhl."
        ),
        "recommended_providers": ["agy", "anthropic", "nvidia", "groq"],
    },
    {
        "id": "advisor",
        "label_cs": "Nestranný rádce",
        "recommendation_cs": (
            "Druhý názor, který si agent může dobrovolně vyvolat před "
            "obchodem. Vždy běží na jiném modelu než rozhodovací agent "
            "(stejný model se přeskočí), má vlastní podklady a má "
            "kritizovat a nabízet alternativy, ne potvrzovat. Rozhodnutí "
            "zůstává na agentovi."
        ),
        "recommended_providers": ["anthropic", "nvidia", "groq", "openrouter"],
    },
    {
        "id": "diary_narrative",
        "label_cs": "Deníkový zápis",
        "recommendation_cs": (
            "Jen převypráví hotová fakta do deníku — stačí levný a rychlý "
            "model, třeba Groq, z.ai nebo OpenRouter."
        ),
        "recommended_providers": ["groq", "zai", "openrouter"],
    },
    {
        "id": "post_mortem",
        "label_cs": "Poučení po sezóně (post-mortem)",
        "recommendation_cs": (
            "Shrnutí poučení na konci — stačí levný model, třeba Groq, "
            "z.ai nebo OpenRouter."
        ),
        "recommended_providers": ["groq", "zai", "openrouter"],
    },
]

MODEL_ACTION_IDS = [action["id"] for action in MODEL_ACTIONS]


def normalize_model_choice(raw: Any) -> dict[str, str]:
    """One {"provider", "model"} choice; unknown/garbage becomes auto.

    Stored routing JSON is user data from the DB — never trust its shape.
    An unknown provider must not silently route somewhere unexpected, so
    it degrades to "auto" (the historical order), never to a guess.
    """
    if not isinstance(raw, dict):
        return {"provider": "auto", "model": ""}
    provider = str(raw.get("provider") or "auto").strip().lower()
    if provider != "auto" and not is_known_provider(provider):
        provider = "auto"
    model = str(raw.get("model") or "").strip()[:128]
    return {"provider": provider, "model": model}


def normalize_assignments(raw: Any) -> dict[str, dict[str, dict[str, str]]]:
    """All four actions, each {"primary": choice, "fallback": choice}."""
    raw = raw if isinstance(raw, dict) else {}
    assignments: dict[str, dict[str, dict[str, str]]] = {}
    for action_id in MODEL_ACTION_IDS:
        entry = raw.get(action_id)
        entry = entry if isinstance(entry, dict) else {}
        assignments[action_id] = {
            "primary": normalize_model_choice(entry.get("primary")),
            "fallback": normalize_model_choice(entry.get("fallback")),
        }
    return assignments


def resolve_routing_chain(
    action: str,
    assignments: Any,
    global_fallback: Any,
    preferred_provider: str = "auto",
    preferred_model: str = "",
) -> list[dict[str, str]]:
    """Ordered candidates for one action: [{provider, model, source}].

    Chain: action primary -> action fallback -> global fallback ->
    historical order (preferred_provider first). "auto" choices are
    skipped in the explicit stages (the historical order at the end is
    what auto means). Duplicates collapse by (provider, model), so the
    same provider with a different model stays as its own candidate.
    ``preferred_model`` fills an empty model for the preferred provider
    (agy ignores model names — it always runs its own default).
    """
    normalized = normalize_assignments(assignments)
    entry = normalized.get(action) or {
        "primary": {"provider": "auto", "model": ""},
        "fallback": {"provider": "auto", "model": ""},
    }
    preferred = (preferred_provider or "auto").strip().lower()
    if preferred != "auto" and not is_known_provider(preferred):
        preferred = "auto"
    preferred_model = (preferred_model or "").strip()[:128]

    staged: list[tuple[dict[str, str], str]] = [
        (entry["primary"], "assignment_primary"),
        (entry["fallback"], "assignment_fallback"),
        (normalize_model_choice(global_fallback), "global_fallback"),
    ]
    default_order = list(DEFAULT_PROVIDER_ORDER)
    if preferred != "auto":
        default_order = [preferred] + [p for p in default_order if p != preferred]
    staged.extend(
        ({"provider": provider, "model": ""}, "default_order")
        for provider in default_order
    )

    chain: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for choice, source in staged:
        provider = choice["provider"]
        if provider == "auto":
            continue
        model = choice["model"]
        if not model and provider == preferred and preferred_model:
            model = preferred_model
        if provider == "agy":
            model = ""
        key = (provider, model)
        if key in seen:
            continue
        seen.add(key)
        chain.append({"provider": provider, "model": model, "source": source})
    return chain

# Per-(user_id, season_id) lock for mutating agent runs
_SEASON_RUN_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def get_season_run_lock(user_id: str, season_id: str) -> asyncio.Lock:
    key = (user_id, season_id)
    if key not in _SEASON_RUN_LOCKS:
        _SEASON_RUN_LOCKS[key] = asyncio.Lock()
    return _SEASON_RUN_LOCKS[key]


DECISION_JSON_CONTRACT = """VÝSTUPNÍ JSON — PŘESNÝ TVAR (žádné další klíče, žádné vnořené decision, žádný markdown):
{"action":"HOLD","t212_ticker":"","yf_ticker":"","amount_czk":null,"sell_quantity":null,"sell_pct":null,"sell_amount_czk":null,"sell_all":false,"thesis_changed":false,"tranche_count":1,"rebalance":null,"rebalance_reason":"","position_comparison":[],"target_weights":[],"stop_loss_update":null,"entry_price":null,"stop_loss":null,"take_profit":null,"horizon_days":7,"confidence":0.5,"bull_case":["..."],"bear_case":["..."],"invalidation_reason":"...","journal_summary":"...","monitors_to_upsert":[],"wakeups_to_schedule":[],"tickers_to_track":[],"blacklist_to_add":[],"prompt_proposal":null,"advisor_request":null}
action je vždy na nejvyšší úrovni. bull_case a bear_case jsou vždy pole stringů, nikdy jeden string. Buď stručný, ať JSON není useknutý. Když MARKET SNAPSHOTS chybí, vrať action HOLD.
Sledované tickery: co není na blacklistu arény, smíš si sám přidat do sledování přes tickers_to_track, například [{"ticker":"NVDA","reason":"proč ho sledovat"}] (max 5 za běh). Ticker se ověří v katalogu Trading 212 a cenových datech; koupit ho půjde až v dalším běhu, kdy bude v MARKET SNAPSHOTS. Blacklist: přes blacklist_to_add smíš ticker jen PŘIDAT, vždy s krátkým důvodem, například [{"ticker":"XYZ","reason":"neověřená firma, pochybné výkazy"}]; z blacklistu nikdy nic neodebíráš, to smí jen uživatel. Blacklistovaný ticker nesleduj ani nekupuj.
Další kontrolu plánuj jen jako objekt v wakeups_to_schedule, například:
{"run_at_utc":"2026-12-23T14:30:00Z","focus":"Zkontrolovat, zda AAPL po otevření US trhu drží nad SMA20 a zda se změnilo riziko pozice.","context_note":"Po otevření US trhu","priority":"routine"}
focus je volitelné hlavní zaměření příští kontroly. Příští běh se na něj zaměří primárně, ale stále musí zkontrolovat celé portfolio a rizika; focus tedy není jediný úkol. Neplánuj kontrolu do minulosti.
Ticker přepisuj ZNAK PO ZNAKU včetně velikosti písmen přesně tak, jak je v MARKET SNAPSHOTS / sledovaných tickerech (např. t212_ticker "VWCEd_EQ", nikdy "VWCED_EQ"); yf_ticker a t212_ticker nikdy neupravuj na velká písmena ani neodvozuj z názvu. Když si nejsi jistý přesným tvarem, vrať HOLD.
Nestranného rádce (jiný model, vlastní podklady, kritika a alternativy) vyvoláš polem advisor_request, například {"question":"Je nákup AAPL teď obhajitelný, nebo je lepší čekat/alternativa?"}. POVINNĚ ho vyvolej, když navrhuješ BUY a platí aspoň jedno: částka >= 25 % počátečního rozpočtu sezóny; jistota >= 0.80 (riziko přeceňení) nebo těsně nad minimem pro nákup; instrument není v CZK (FX poplatek); po nákupu by v hotovosti zbylo méně než 5 % počátečního rozpočtu; nebo jde o první nákup tohoto tickeru v sezóně. V ostatních případech je dobrovolný. Když povinného rádce nevyvoláš, kód ho vyvolá sám. Rádce nerozhoduje — po jeho radě dostaneš šanci rozhodnutí potvrdit nebo změnit a konečné rozhodnutí je tvoje.
Před BUY vždy započítej FX poplatek 0,15 % z částky při nákupu v jiné měně než CZK (a znovu při prodeji) a nech v hotovosti rezervu aspoň 5 % počátečního rozpočtu sezóny; nákup, který rezervu poruší, guard zmenší nebo zamítne. Malý nákup, jehož očekávaný zisk FX poplatky spolknou, nedělej.
TP/SL nastav podle zbývající délky sezóny a horizon_days (konkrétní pásmo je v kontextu běhu); bariéry mimo pásmo kód přitáhne do pásma.
SPRÁVA PORTFOLIA (patch 9): Neinvestované peníze nad rezervu 5 % jsou vyhozené oknem — investuj co nejvíc prostředků, pokud je to v danou dobu vhodné, nejvíc do toho, čemu nejvíc věříš; počet akcií není omezený, jedna pozice max 60 % rozpočtu (guard zmenší/zamítne). Není to nucený nákup bez dat: bez snapshotu/jistoty/rozpočtu na ztrátu nekupuj a HOLD s volnou hotovostí konkrétně zdůvodni chybějící podmínkou. BUY držené pozice je dokup z volné hotovosti. Částečný prodej: action SELL + sell_pct (0–100) nebo sell_amount_czk nebo sell_quantity; prodej celé pozice při změně teze: SELL + sell_all=true + thesis_changed=true. Rebalancování v jednom rozhodnutí: action BUY nového/silnějšího titulu + rebalance={"sell_t212_ticker":"...","sell_yf_ticker":"...","sell_pct":40,"sell_price":123.4,"reason":"slabší teze, uvolnit hotovost pro lepší příležitost"} + rebalance_reason; prodejní noha se provede první, i když máš volnou hotovost. Samotné uvolnění hotovosti bez nákupu: HOLD + rebalance. Nákup na více kroků: amount_czk je celková zamýšlená částka a tranche_count 2–5, teď se provede jen první tranše, zbytek je plán k přehodnocení v dalších bězích. Před každým BUY porovnej držené pozice mezi sebou i s kandidátem (váha vs cílová váha, P&L, jistota, riziko) do position_comparison=[{"yf_ticker":"...","weight_pct":..,"target_weight_pct":..,"confidence":..,"verdict":"dokup/držet/trim/prodat"}] a cílové váhy podle jistoty a rizika do target_weights (součet max ~95 %, jedna max 60 %). Ochrana zisku: stop-loss se při zisku sám posouvá (breakeven/trailing); ručně ho smíš jen zvýšit přes stop_loss_update={"t212_ticker":"...","yf_ticker":"...","stop_loss":123.4,"reason":"..."}, nikdy snížit.
Úpravu vlastního systémového promptu smíš jen NAVRHNOUT přes prompt_proposal, například {"reason":"proč","suggested_change":"konkrétní změna"}; návrh se uplatní až po schválení uživatelem, nikdy sám. Bez konkrétního důvodu nech prompt_proposal null."""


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
    # Patch 9 portfolio management. Partial sell by percent/CZK, whole
    # sell on thesis change, tranche buys, one-decision rebalance
    # (sell leg executed first), position comparison + target weights
    # recorded with the decision, stop-loss only ever raised.
    sell_pct: float | None = None
    sell_amount_czk: float | None = None
    sell_all: bool = False
    thesis_changed: bool = False
    tranche_count: int = 1
    target_amount_czk: float | None = None
    rebalance: dict[str, Any] | None = None
    rebalance_reason: str = ""
    position_comparison: list[dict[str, Any]] = Field(default_factory=list)
    target_weights: list[dict[str, Any]] = Field(default_factory=list)
    stop_loss_update: dict[str, Any] | None = None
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
    # Patch 3: agent adds own tracked tickers / blacklist entries (reason
    # required for blacklist, enforced at execution). Tolerant shapes:
    # "NVDA", {"ticker": "NVDA", "reason": "..."}, aliases below.
    tickers_to_track: list[dict[str, Any]] = Field(default_factory=list)
    blacklist_to_add: list[dict[str, Any]] = Field(default_factory=list)
    # Agent may only PROPOSE a prompt change; it applies only after the
    # owner approves it (patch 6). {reason, suggested_change,
    # proposed_system_prompt?} — anything else is dropped.
    prompt_proposal: dict[str, Any] | None = None
    # Voluntary impartial-advisor call (patch 6): {question} / true / text.
    # The advisor always runs on a different model; the agent decides.
    advisor_request: dict[str, Any] | None = None
    # After an advisor consultation the agent declares whether it followed
    # the advice and why (ignoring advice must be recorded with a reason).
    advisor_response: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def _portfolio_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        data = dict(data)
        for canonical, aliases in (
            ("sell_pct", ("sell_percent", "partial_sell_pct", "trim_pct")),
            ("sell_amount_czk", ("partial_sell_amount_czk",)),
            ("sell_all", ("sell_entire_position", "close_position")),
            ("thesis_changed", ("thesis_broken", "thesis_invalidated")),
            ("tranche_count", ("tranches", "tranche", "installments")),
            ("target_amount_czk", ("target_amount", "total_amount_czk")),
            ("rebalance", ("rebalancing", "fund_from", "sell_to_buy")),
            ("rebalance_reason", ("rebalancing_reason",)),
            ("position_comparison", ("comparison", "positions_comparison")),
            ("target_weights", ("weights", "target_allocation", "allocation")),
            ("stop_loss_update", ("raise_stop_loss", "new_stop_loss")),
        ):
            if data.get(canonical) in (None, "", []):
                for alias in aliases:
                    if data.get(alias) not in (None, "", []):
                        data[canonical] = data[alias]
                        break
        return data

    @field_validator("sell_all", "thesis_changed", mode="before")
    @classmethod
    def _coerce_bool(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.strip().lower() in {"true", "yes", "ano", "1", "all", "celou", "vše", "vse"}
        return bool(v) if v is not None else False

    @field_validator("tranche_count", mode="before")
    @classmethod
    def _coerce_tranches(cls, v: Any) -> Any:
        parsed = _parse_model_number(v)
        if isinstance(parsed, str):
            digits = "".join(ch for ch in parsed if ch.isdigit())
            parsed = int(digits) if digits else 1
        if parsed is None:
            return 1
        return max(1, min(5, int(round(float(parsed)))))

    @field_validator("rebalance", "stop_loss_update", mode="before")
    @classmethod
    def _clean_portfolio_dict(cls, v: Any, info: Any) -> Any:
        if v is None or v is False:
            return None
        if isinstance(v, list):
            v = next((x for x in v if isinstance(x, dict)), None)
            if v is None:
                return None
        if isinstance(v, (int, float)) and info.field_name == "stop_loss_update":
            return {"stop_loss": float(v)}
        if not isinstance(v, dict):
            return None
        def pick(*names: str) -> Any:
            for name in names:
                if v.get(name) not in (None, ""):
                    return v[name]
            return None
        if info.field_name == "stop_loss_update":
            stop = _parse_model_number(pick("stop_loss", "new_stop_loss", "sl", "price"))
            if not isinstance(stop, (int, float)) or stop <= 0:
                return None
            return {
                "t212_ticker": str(pick("t212_ticker", "ticker", "sell_t212_ticker") or "").strip(),
                "yf_ticker": str(pick("yf_ticker", "sell_yf_ticker") or "").strip().upper(),
                "stop_loss": float(stop),
                "reason": str(pick("reason", "why", "note") or "").strip()[:500],
            }
        sell_pct = _parse_model_number(pick("sell_pct", "sell_percent", "percent", "pct", "fraction"))
        sell_amount = _parse_model_number(pick("sell_amount_czk", "amount_czk", "amount"))
        sell_qty = _parse_model_number(pick("sell_quantity", "quantity", "qty"))
        sell_price = _parse_model_number(pick("sell_price", "entry_price", "price"))
        sell_all = pick("sell_all", "all", "whole")
        cleaned = {
            "sell_t212_ticker": str(pick(
                "sell_t212_ticker", "t212_ticker", "from_ticker", "source_ticker", "ticker") or "").strip(),
            "sell_yf_ticker": str(pick(
                "sell_yf_ticker", "yf_ticker", "from_yf_ticker", "source_yf_ticker") or "").strip().upper(),
            "sell_pct": float(sell_pct) if isinstance(sell_pct, (int, float)) and sell_pct > 0 else None,
            "sell_amount_czk": float(sell_amount) if isinstance(sell_amount, (int, float)) and sell_amount > 0 else None,
            "sell_quantity": float(sell_qty) if isinstance(sell_qty, (int, float)) and sell_qty > 0 else None,
            "sell_all": sell_all.strip().lower() in {"true", "yes", "ano", "1"}
            if isinstance(sell_all, str) else bool(sell_all),
            "sell_price": float(sell_price) if isinstance(sell_price, (int, float)) and sell_price > 0 else None,
            "reason": str(pick("reason", "why", "note", "důvod", "duvod") or "").strip()[:1000],
        }
        if not (cleaned["sell_t212_ticker"] or cleaned["sell_yf_ticker"]):
            return None
        return cleaned

    @field_validator("position_comparison", "target_weights", mode="before")
    @classmethod
    def _clean_weight_rows(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, str):
            return [{"note": v.strip()[:1000]}] if v.strip() else []
        if isinstance(v, dict):
            # {"AAPL": 40, "MSFT": {"target_weight_pct": 30}} shape.
            rows = []
            for ticker, value in v.items():
                if isinstance(value, dict):
                    rows.append({"yf_ticker": str(ticker).strip().upper(), **value})
                else:
                    rows.append({"yf_ticker": str(ticker).strip().upper(),
                                 "target_weight_pct": value})
            v = rows
        if not isinstance(v, list):
            return []
        cleaned: list[dict[str, Any]] = []
        for item in v[:20]:
            if isinstance(item, str) and item.strip():
                cleaned.append({"note": item.strip()[:1000]})
                continue
            if not isinstance(item, dict):
                continue
            row: dict[str, Any] = {}
            for key in ("t212_ticker", "yf_ticker", "ticker", "verdict", "reason", "note"):
                if item.get(key) not in (None, ""):
                    row[key] = str(item[key]).strip()[:500]
            if row.get("yf_ticker"):
                row["yf_ticker"] = row["yf_ticker"].upper()
            for key, aliases in (
                ("weight_pct", ("weight_pct", "current_weight_pct", "weight")),
                ("target_weight_pct", ("target_weight_pct", "target_pct", "target_weight", "target")),
                ("confidence", ("confidence", "jistota")),
                ("unrealized_pnl_pct", ("unrealized_pnl_pct", "pnl_pct")),
                ("risk_pct", ("risk_pct", "volatility_pct")),
            ):
                raw = next((item[a] for a in aliases if item.get(a) not in (None, "")), None)
                parsed = _parse_model_number(raw)
                if isinstance(parsed, (int, float)):
                    row[key] = float(parsed)
            if row:
                cleaned.append(row)
        return cleaned

    @field_validator("prompt_proposal", mode="before")
    @classmethod
    def _clean_prompt_proposal(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            return {"reason": "", "suggested_change": v.strip()} if v.strip() else None
        if isinstance(v, dict):
            cleaned = {
                key: str(v.get(key) or "").strip()
                for key in ("title", "reason", "suggested_change", "proposed_system_prompt")
            }
            if not cleaned["suggested_change"]:
                cleaned["suggested_change"] = str(
                    v.get("change") or v.get("proposal") or ""
                ).strip()
            return cleaned if (cleaned["suggested_change"] or cleaned["proposed_system_prompt"]) else None
        return None

    @field_validator("advisor_request", mode="before")
    @classmethod
    def _clean_advisor_request(cls, v: Any) -> Any:
        if v is None or v is False:
            return None
        if v is True:
            return {"question": ""}
        if isinstance(v, str):
            return {"question": v.strip()[:1000]} if v.strip() else None
        if isinstance(v, dict):
            question = str(
                v.get("question") or v.get("focus") or v.get("topic") or ""
            ).strip()[:1000]
            return {"question": question}
        return None

    @field_validator("advisor_response", mode="before")
    @classmethod
    def _clean_advisor_response(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            return None
        followed = v.get("followed")
        if isinstance(followed, str):
            followed = followed.strip().lower() in {
                "true", "yes", "ano", "1", "followed", "poslechl",
            }
        reason = str(v.get("reason") or v.get("why") or "").strip()[:1000]
        if followed is None and not reason:
            return None
        return {"followed": bool(followed), "reason": reason}

    @field_validator("action", mode="before")
    @classmethod
    def _upper_action(cls, v: Any) -> Any:
        if not isinstance(v, str):
            return v
        action = v.strip().upper()
        # Portfolio verbs models use instead of BUY/SELL/HOLD.
        return {
            "ADD": "BUY", "TOP_UP": "BUY", "TOPUP": "BUY", "DOKUP": "BUY",
            "TRIM": "SELL", "REDUCE": "SELL", "PARTIAL_SELL": "SELL",
            "EXIT": "SELL", "REBALANCE": "BUY", "REBALANCING": "BUY",
        }.get(action, action)

    @field_validator("yf_ticker", mode="before")
    @classmethod
    def _clean_yf_ticker(cls, v: Any) -> Any:
        # Snapshots/tracked yf_tickers are keyed in uppercase; "amzn" -> "AMZN".
        return "" if v is None else str(v).strip().upper()

    @field_validator("t212_ticker", mode="before")
    @classmethod
    def _clean_t212_ticker(cls, v: Any) -> Any:
        # Trading 212 tickers are case-sensitive (e.g. VWCEd_EQ, SXR8d_EQ, AZNl_EQ);
        # never uppercase them or every EU/UK BUY/SELL will fail Grounding Gate.
        return "" if v is None else str(v).strip()

    @field_validator("invalidation_reason", "journal_summary", "rebalance_reason", mode="before")
    @classmethod
    def _clean_text(cls, v: Any) -> Any:
        return "" if v is None else str(v)

    @field_validator(
        "amount_czk", "sell_quantity", "sell_pct", "sell_amount_czk",
        "target_amount_czk", "entry_price", "stop_loss", "take_profit",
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

    @field_validator("tickers_to_track", "blacklist_to_add", mode="before")
    @classmethod
    def _coerce_ticker_proposals(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, (str, dict)):
            v = [v]
        if not isinstance(v, list):
            return v
        coerced: list[dict[str, Any]] = []
        for item in v:
            if item is None:
                continue
            if isinstance(item, str):
                if item.strip():
                    # T212 tickers are case-sensitive (VWCEd_EQ); never uppercase.
                    coerced.append({"ticker": item.strip(), "reason": ""})
                continue
            if isinstance(item, dict):
                ticker = ""
                for alias in ("ticker", "t212_ticker", "yf_ticker", "symbol", "name"):
                    if item.get(alias):
                        ticker = str(item[alias]).strip()
                        break
                reason = ""
                for alias in ("reason", "why", "note", "důvod", "duvod"):
                    if item.get(alias):
                        reason = str(item[alias]).strip()[:500]
                        break
                if ticker:
                    coerced.append({"ticker": ticker, "reason": reason})
        return coerced[:10]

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
    # Provider that actually reviewed the BUY (may differ from `provider`,
    # which is the decision provider, when devil_advocate is routed else).
    devil_provider: str = ""
    # Impartial advisor record (patch 6) when the agent invoked it:
    # {status, provider, model, stance, recommendation, risks,
    #  alternatives, followed, ...}; None when not invoked.
    advisor: dict[str, Any] | None = None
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
    # Patch 9 aliases free models emit for portfolio fields.
    for canonical, aliases in (
        ("sell_pct", ("sell_percent", "partial_sell_pct", "trim_pct")),
        ("sell_amount_czk", ("partial_sell_amount_czk",)),
        ("sell_all", ("sell_entire_position", "close_position")),
        ("thesis_changed", ("thesis_broken", "thesis_invalidated")),
        ("tranche_count", ("tranches", "tranche", "installments")),
        ("target_amount_czk", ("target_amount", "total_amount_czk")),
        ("rebalance", ("rebalancing", "fund_from", "sell_to_buy")),
        ("rebalance_reason", ("rebalancing_reason",)),
        ("position_comparison", ("comparison", "positions_comparison", "compare_positions")),
        ("target_weights", ("weights", "target_allocation", "allocation")),
        ("stop_loss_update", ("raise_stop_loss", "new_stop_loss")),
    ):
        if parsed.get(canonical) in (None, "", []):
            for alias in aliases:
                if parsed.get(alias) not in (None, "", []):
                    parsed[canonical] = parsed[alias]
                    break
    if isinstance(parsed.get("rebalance"), dict) and not parsed.get("rebalance_reason"):
        parsed["rebalance_reason"] = str(parsed["rebalance"].get("reason") or "")
    if not parsed.get("amount_czk") and parsed.get("target_amount_czk"):
        parsed["amount_czk"] = parsed["target_amount_czk"]
    # REBALANCE without a buy leg is a cash-freeing trim, not a BUY.
    if str(parsed.get("action") or "").strip().upper() in ("REBALANCE", "REBALANCING") \
            and not parsed.get("amount_czk"):
        parsed["action"] = "HOLD"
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


class AdvisorSchema(BaseModel):
    """Impartial advisor advice: stance, reason and confidence required
    in substance; the advisor only advises, it never trades or changes
    settings (it gets no trading tools)."""

    stance: str = "caution"  # agree | disagree | caution | alternative
    recommendation: str = ""
    reason: str = ""
    confidence: float = 0.5
    risks: list[str] = Field(default_factory=list)
    alternatives: list[str] = Field(default_factory=list)
    what_would_change_mind: str = ""

    @field_validator("stance", mode="before")
    @classmethod
    def _clean_stance(cls, v: Any) -> Any:
        text = str(v or "").strip().lower()
        aliases = {
            "agree": "agree", "approve": "agree", "approved": "agree",
            "souhlas": "agree", "souhlasim": "agree", "souhlasím": "agree",
            "disagree": "disagree", "reject": "disagree",
            "nesouhlas": "disagree", "nesouhlasim": "disagree",
            "nesouhlasím": "disagree", "against": "disagree",
            "caution": "caution", "careful": "caution",
            "opatrnost": "caution", "opatrně": "caution",
            "alternative": "alternative", "alternativa": "alternative",
        }
        return aliases.get(text, "caution")

    @field_validator("confidence", mode="before")
    @classmethod
    def _clean_confidence(cls, v: Any) -> Any:
        if isinstance(v, str):
            text = v.strip().rstrip("%").replace(",", ".")
            try:
                v = float(text)
            except ValueError:
                return {"high": 0.8, "vysoká": 0.8, "medium": 0.5,
                        "střední": 0.5, "low": 0.3, "nízká": 0.3}.get(
                            text.lower(), 0.5)
        try:
            value = float(v)
        except (TypeError, ValueError):
            return 0.5
        if value > 1:  # percent shape
            value = value / 100
        return max(0.0, min(1.0, value))

    @field_validator("risks", "alternatives", mode="before")
    @classmethod
    def _clean_list(cls, v: Any) -> Any:
        if isinstance(v, str):
            return [v] if v.strip() else []
        if isinstance(v, list):
            out = []
            for item in v:
                if isinstance(item, dict):
                    text = next(
                        (str(item[k]) for k in
                         ("risk", "alternative", "text", "description", "ticker")
                         if item.get(k)), "")
                    out.append(text or json.dumps(item, ensure_ascii=False))
                elif item is not None:
                    out.append(str(item))
            return [i for i in out if i.strip()]
        return []

    @field_validator(
        "recommendation", "reason", "what_would_change_mind", mode="before"
    )
    @classmethod
    def _clean_text(cls, v: Any) -> Any:
        return "" if v is None else str(v)


def parse_advisor(raw: str) -> AdvisorSchema:
    """Parse advisor advice tolerantly; raises if unusable.

    Shapes seen from free models: nested {advice:{...}}, Czech keys,
    stance as verdict, risks as one string, confidence as percent/text.
    Advice without a reason is rejected by name by the caller.
    """
    parsed = json.loads(_extract_json_object(raw))
    if isinstance(parsed, dict):
        for key in ("advice", "advisor", "recommendation_obj", "result"):
            nested = parsed.get(key)
            if isinstance(nested, dict) and nested:
                parsed = nested
                break
    if not isinstance(parsed, dict):
        raise ValueError("advisor odpověď není JSON objekt")
    normalized = dict(parsed)
    aliases = {
        "stance": ("verdict", "postoj", "position", "view"),
        "recommendation": ("doporučení", "doporuceni", "advice_text",
                           "summary", "shrnutí", "conclusion"),
        "reason": ("důvod", "duvod", "rationale", "why", "explanation",
                   "zdůvodnění", "argument"),
        "confidence": ("jistota", "certainty", "confidence_pct"),
        "risks": ("rizika", "concerns", "warnings", "critical_flaws"),
        "alternatives": ("alternativy", "options", "other_options"),
        "what_would_change_mind": ("co_by_zmenilo_nazor",
                                   "what_changes_mind", "invalidation"),
    }
    for canonical, names in aliases.items():
        if not normalized.get(canonical):
            for name in names:
                if normalized.get(name):
                    normalized[canonical] = normalized[name]
                    break
    if isinstance(normalized.get("recommendation"), dict):
        normalized["recommendation"] = json.dumps(
            normalized["recommendation"], ensure_ascii=False)
    return AdvisorSchema.model_validate(
        {k: normalized[k] for k in AdvisorSchema.model_fields
         if k in normalized}
    )


def season_days_left(season: Any, horizon_days: int | None = None) -> int:
    """Days the barriers have to be hit: min(season left, horizon)."""
    days = int(getattr(season, "duration_days", 0) or 0) or 30
    ends_at = getattr(season, "ends_at", None)
    if ends_at is not None:
        if ends_at.tzinfo is None:
            ends_at = ends_at.replace(tzinfo=timezone.utc)
        days = max(1, (ends_at - datetime.now(timezone.utc)).days + 1)
    if horizon_days:
        days = min(days, int(horizon_days))
    return max(1, days)


def adjust_tp_sl_to_band(
    decision: "AgentDecisionSchema", season: Any
) -> tuple["AgentDecisionSchema", str]:
    """Clamp BUY TP/SL into the band for the remaining season length.

    Season 1 set barriers a short season could never reach (0 TP, 0 SL
    of 27 theses). Only distances are clamped; direction/entry stay the
    agent's. Returns (decision, note) with note empty when unchanged.
    """
    if decision.action != "BUY" or not decision.entry_price:
        return decision, ""
    entry = Decimal(str(decision.entry_price))
    if entry <= 0:
        return decision, ""
    days = season_days_left(season, decision.horizon_days)
    sl_min, sl_max, tp_min, tp_max = tp_sl_band(days)
    updates: dict[str, Any] = {}
    notes: list[str] = []
    if decision.stop_loss:
        sl = Decimal(str(decision.stop_loss))
        dist = (entry - sl) / entry * Decimal("100")
        if dist > sl_max:
            updates["stop_loss"] = float(entry * (1 - sl_max / 100))
            notes.append(f"SL {dist:.1f} % -> {sl_max} %")
        elif 0 < dist < sl_min:
            updates["stop_loss"] = float(entry * (1 - sl_min / 100))
            notes.append(f"SL {dist:.1f} % -> {sl_min} %")
    if decision.take_profit:
        tp = Decimal(str(decision.take_profit))
        dist = (tp - entry) / entry * Decimal("100")
        if dist > tp_max:
            updates["take_profit"] = float(entry * (1 + tp_max / 100))
            notes.append(f"TP {dist:.1f} % -> {tp_max} %")
        elif 0 < dist < tp_min:
            updates["take_profit"] = float(entry * (1 + tp_min / 100))
            notes.append(f"TP {dist:.1f} % -> {tp_min} %")
    if not updates:
        return decision, ""
    note = (
        f"TP/SL přitaženo do pásma pro {days} dní do konce sezóny/horizontu "
        f"({'; '.join(notes)})."
    )
    return decision.model_copy(update=updates), note


def mandatory_advisor_reasons(
    decision: "AgentDecisionSchema",
    season: Any,
    snapshot: dict[str, Any] | None,
    risk_profile: RiskProfile,
    *,
    held_tickers: set[str] | None = None,
) -> list[str]:
    """When the impartial advisor MUST be consulted (patch 8).

    Season 1 never invoked it (0/27 runs). The agent is told the same
    rules in the contract; code enforces them so a forgotten
    advisor_request cannot skip the second opinion on a big/foreign/
    overconfident first buy.
    """
    if decision.action != "BUY":
        return []
    reasons: list[str] = []
    initial = Decimal(str(getattr(season, "initial_budget_czk", 0) or 0))
    amount = Decimal(str(decision.amount_czk or 0))
    if initial > 0 and amount >= initial * Decimal("0.25"):
        reasons.append("částka >= 25 % počátečního rozpočtu")
    if decision.confidence >= 0.80:
        reasons.append("jistota >= 0.80 (riziko přeceňení)")
    elif decision.confidence < risk_profile.min_buy_confidence + 0.10:
        reasons.append("jistota těsně nad minimem pro nákup")
    currency = str((snapshot or {}).get("currency") or "").upper()
    if currency and currency != "CZK":
        reasons.append(f"instrument v {currency} (FX poplatek)")
    held = {str(t).lower() for t in (held_tickers or set())}
    if decision.t212_ticker and decision.t212_ticker.lower() not in held:
        reasons.append("první nákup tohoto tickeru v sezóně")
    if getattr(decision, "rebalance", None):
        reasons.append("rebalancování (prodej slabší pozice pro tento nákup)")
    return reasons


def validate_grounding(
    raw_json_str: str,
    snapshots_by_yf: dict[str, dict[str, Any]],
    tolerance_pct: Decimal = Decimal("0.5"),
    whitelist_by_yf: dict[str, str] | None = None,
    blacklist_t212: set[str] | None = None,
    blacklist_yf: set[str] | None = None,
    held_t212: set[str] | None = None,
) -> tuple[bool, AgentDecisionSchema | None, str]:
    """Validate JSON schema, t212_ticker identity and quoted entry_price.

    For BUY the decision's t212_ticker must be exactly the tracked
    instrument mapped to its yf_ticker (``whitelist_by_yf`` from the DB, or
    the snapshot's own t212_ticker when no mapping is supplied) and must
    not be on the arena blacklist. SELL of a held position stays allowed
    even when blacklisted (protection/exit), with identity still checked
    against the snapshot. A mismatch — e.g. quoting AAPL's price while
    ordering a different instrument — is a hard grounding failure.
    entry_price must match the snapshot within ±0.5%.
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
        held = held_t212 or set()
        held_by_lower = {h.lower(): h for h in held}
        is_held_sell = decision.action == "SELL" and decision.t212_ticker.lower() in held_by_lower
        bl_t212_upper = {b.upper() for b in (blacklist_t212 or set())}
        bl_yf_upper = {b.upper() for b in (blacklist_yf or set())}
        if decision.action == "BUY" and (
            decision.t212_ticker.upper() in bl_t212_upper
            or decision.yf_ticker.upper() in bl_yf_upper
        ):
            return (
                False,
                None,
                f"Ticker '{decision.yf_ticker}' is on the arena blacklist; buying is blocked",
            )
        if whitelist_by_yf is not None:
            expected_t212 = whitelist_by_yf.get(decision.yf_ticker)
            if expected_t212 is None and not is_held_sell:
                return (
                    False,
                    None,
                    f"Ticker '{decision.yf_ticker}' is not tracked by this arena; "
                    "add it via tickers_to_track first and buy in a later run",
                )
            if expected_t212 is None:
                expected_t212 = (
                    snapshots_by_yf[decision.yf_ticker].get("t212_ticker")
                    or held_by_lower.get(decision.t212_ticker.lower())
                )
        else:
            expected_t212 = snapshots_by_yf[decision.yf_ticker].get("t212_ticker")
        if expected_t212:
            if decision.t212_ticker.lower() == expected_t212.lower():
                # Canonicalize case (e.g. VWCED_EQ -> VWCEd_EQ) for the exact same instrument
                decision.t212_ticker = expected_t212
            else:
                return (
                    False,
                    None,
                    f"t212_ticker mismatch for {decision.yf_ticker}: decision orders "
                    f"'{decision.t212_ticker or '(empty)'}' but tracked instrument is '{expected_t212}'",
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

    # Patch 9 rebalance sell leg: same grounding as a SELL (held/tracked
    # identity, snapshot price within tolerance), never the buy ticker.
    rebalance = getattr(decision, "rebalance", None)
    if rebalance:
        sell_yf = str(rebalance.get("sell_yf_ticker") or "").upper()
        sell_t212 = str(rebalance.get("sell_t212_ticker") or "")
        if decision.action == "BUY" and sell_t212 and \
                sell_t212.lower() == decision.t212_ticker.lower():
            return False, None, "Rebalance sell leg is the same ticker as the BUY"
        if not (rebalance.get("sell_all") or rebalance.get("sell_pct")
                or rebalance.get("sell_amount_czk") or rebalance.get("sell_quantity")):
            return False, None, (
                "Rebalance sell leg lacks sell_pct/sell_amount_czk/"
                "sell_quantity/sell_all"
            )
        held_by_lower = {h.lower(): h for h in (held_t212 or set())}
        if sell_t212 and held_t212 is not None and sell_t212.lower() not in held_by_lower:
            return False, None, (
                f"Rebalance sell ticker '{sell_t212}' is not a held position"
            )
        if sell_t212 and sell_t212.lower() in held_by_lower:
            rebalance["sell_t212_ticker"] = held_by_lower[sell_t212.lower()]
        if sell_yf:
            if sell_yf not in snapshots_by_yf:
                return False, None, (
                    f"Rebalance sell ticker '{sell_yf}' not present in "
                    "authoritative snapshot"
                )
            expected = (whitelist_by_yf or {}).get(sell_yf) or \
                snapshots_by_yf[sell_yf].get("t212_ticker")
            if expected and sell_t212 and sell_t212.lower() != expected.lower():
                return False, None, (
                    f"Rebalance t212_ticker mismatch for {sell_yf}: "
                    f"'{sell_t212}' vs tracked '{expected}'"
                )
            if expected and not sell_t212:
                rebalance["sell_t212_ticker"] = expected
            sell_price = rebalance.get("sell_price")
            if sell_price:
                auth = Decimal(str(snapshots_by_yf[sell_yf]["price"]))
                quoted = Decimal(str(sell_price))
                if auth > 0 and abs(quoted - auth) / auth * Decimal("100") > tolerance_pct:
                    return False, None, (
                        f"Grounding mismatch for rebalance sell {sell_yf}: "
                        f"quoted {quoted} vs snapshot {auth}"
                    )
        elif not sell_t212:
            return False, None, "Rebalance sell leg lacks a ticker"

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


def _merge_usage_sink(
    sink: list[dict[str, Any]], provider: str, model: str
) -> dict[str, Any]:
    """Sum usage entries of one logical call (e.g. OpenRouter empty-retry
    is two real calls billed as one row). No entry = the provider/fake
    returned no usage: tokens and price unknown, named as such — except
    free/local/agy where the source is known without usage."""
    if not sink:
        return parse_provider_usage(provider, model, {})
    if len(sink) == 1:
        return sink[0]
    def _sum(key: str) -> int | None:
        values = [e.get(key) for e in sink if e.get(key) is not None]
        return sum(values) if values else None
    costs = [e["cost_usd"] for e in sink if e.get("cost_usd") is not None]
    merged = dict(sink[-1])
    merged.update(
        prompt_tokens=_sum("prompt_tokens"),
        completion_tokens=_sum("completion_tokens"),
        total_tokens=_sum("total_tokens"),
        cost_usd=sum(costs, Decimal("0")) if len(costs) == len(sink) else None,
    )
    if merged["cost_usd"] is None and costs:
        merged["cost_source"] = "unknown"
        merged["cost_note"] = "Část volání nemá známou cenu; součet je neznámý."
    return merged


def _safe_decrypt_credential(
    cred: Any, provider: str
) -> tuple[dict[str, Any], str]:
    """Decrypt a stored provider credential; never raise into a run.

    One unreadable record (damaged row / rotated ENCRYPTION_KEY) must
    degrade to a named "not usable" reason for that provider, not an
    unhandled exception that kills the test button or the agent cycle.
    """
    if cred is None:
        return {}, ""
    try:
        payload = decrypt_secret_dict(cred.encrypted_payload)
        if not isinstance(payload, dict):
            raise ValueError("stored payload is not an object")
        return payload, ""
    except Exception as exc:
        log_event(
            logger, "CREDENTIAL_DECRYPT_FAILED", "error",
            provider=provider, error_type=type(exc).__name__,
        )
        return {}, (
            f"Uložený záznam providera {provider} se nepodařilo dešifrovat "
            "(poškozený záznam nebo změněný šifrovací klíč); zadej údaje "
            "znovu v Nastavení → Model a ulož."
        )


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

        payload, decrypt_error = _safe_decrypt_credential(cred, "anthropic")
        if decrypt_error:
            return False, decrypt_error, None, "claude-sonnet-4-5"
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
        usage_sink: list[dict[str, Any]] | None = None,
    ) -> tuple[bool, str, str]:
        """Call Anthropic Messages API and return (ok, text, concrete_model).

        An empty reply whose stop_reason is max_tokens (thinking blocks
        only) retries with a larger output budget, like every other
        provider; an empty reply for any other reason is named with its
        stop_reason instead of a bare "empty content".
        """
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        budget = 2048
        system = system_prompt
        try:
            async with httpx.AsyncClient(timeout=90.0) as client:
                while True:
                    payload = {
                        "model": model,
                        "max_tokens": budget,
                        "system": system,
                        "messages": [{"role": "user", "content": user_prompt}],
                    }
                    resp = await client.post(
                        "https://api.anthropic.com/v1/messages",
                        headers=headers,
                        json=payload,
                    )
                    if resp.status_code == 400:
                        capped = _budget_limit_from_error(resp.text[:1000], budget)
                        if capped is not None and capped < budget:
                            budget = capped
                            continue
                    if resp.status_code >= 400:
                        return False, "", f"Anthropic HTTP {resp.status_code}: {resp.text[:200]}"
                    data = resp.json()
                    if not isinstance(data, dict):
                        data = {}
                    concrete_model = str(data.get("model") or model)
                    if usage_sink is not None:
                        usage_sink.append(
                            parse_provider_usage("anthropic", concrete_model, data)
                        )
                    blocks = data.get("content") or []
                    text_parts = [
                        str(b.get("text", ""))
                        for b in blocks
                        if isinstance(b, dict) and b.get("type") == "text"
                    ]
                    thinking_chars = sum(
                        len(str(b.get("thinking") or ""))
                        for b in blocks
                        if isinstance(b, dict) and b.get("type") == "thinking"
                    )
                    content = "\n".join(text_parts).strip()
                    if content:
                        return True, content, concrete_model
                    stop_reason = data.get("stop_reason")
                    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                    length = _empty_content_is_length(
                        str(stop_reason) if stop_reason is not None else None,
                        budget=budget, usage=usage,
                        reasoning_chars=thinking_chars,
                    )
                    next_budget = _next_output_budget(budget) if length else None
                    if next_budget is not None:
                        log_event(
                            logger, "MODEL_CALL_RETRY", "warning",
                            provider="anthropic", model=concrete_model,
                            reason="empty content length",
                            finish_reason=stop_reason,
                            from_max_tokens=budget, to_max_tokens=next_budget,
                        )
                        budget = next_budget
                        if _DIRECT_ANSWER_RETRY_NOTE not in system:
                            system += _DIRECT_ANSWER_RETRY_NOTE
                        continue
                    error = data.get("error")
                    provider_error = ""
                    if isinstance(error, dict):
                        provider_error = str(error.get("message") or "")
                    return False, "", _empty_content_reason(
                        "Anthropic", concrete_model,
                        str(stop_reason) if stop_reason is not None else None,
                        budget=budget, length=length,
                        provider_error=provider_error,
                    )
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

        payload, decrypt_error = _safe_decrypt_credential(cred, "openrouter")
        if decrypt_error:
            return False, decrypt_error, None
        api_key = payload.get("api_key")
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
        model: str = "openrouter/free",
        usage_sink: list[dict[str, Any]] | None = None,
        max_tokens: int = 4000,
    ) -> tuple[bool, str, str]:
        """Call OpenRouter and return the CONCRETE model ID it reports.

        Reasoning is excluded from the response, but it still counts
        against the output budget on the provider side. An empty reply
        with finish_reason="length" therefore retries with a larger
        budget instead of the old unchanged retry, which could only
        fail the same way again.
        """
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://vibetrading-arena.local",
            "X-Title": "VibeTrading Arena",
        }
        budget = max_tokens
        system = system_prompt
        started = time.monotonic()
        context = log_context or {}
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                while True:
                    payload = {
                        "model": model or "openrouter/free",
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user_prompt},
                        ],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.2,
                        "max_tokens": budget,
                        "reasoning": {"exclude": True},
                        # Ask OpenRouter to return the real cost of the
                        # call (usage.cost) so a paid model is priced by
                        # the provider, not guessed.
                        "usage": {"include": True},
                    }
                    attempt_started = time.monotonic()
                    resp = await client.post(
                        "https://openrouter.ai/api/v1/chat/completions",
                        headers=headers,
                        json=payload,
                    )
                    duration_ms = round((time.monotonic() - attempt_started) * 1000)
                    if resp.status_code == 400:
                        capped = _budget_limit_from_error(resp.text[:1000], budget)
                        if capped is not None and capped < budget:
                            budget = capped
                            continue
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
                    if not isinstance(data, dict):
                        data = {}
                    concrete_model = str(data.get("model") or "openrouter/free")
                    content, finish_reason, reasoning_chars, refusal, provider_error = (
                        _chat_completion_parts(data)
                    )
                    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                    if usage_sink is not None:
                        usage_sink.append(
                            parse_provider_usage("openrouter", concrete_model, data)
                        )
                    log_event(
                        logger,
                        "MODEL_HTTP_RESPONSE",
                        "ok" if content else "warning",
                        provider="openrouter",
                        model=concrete_model,
                        http_status=resp.status_code,
                        duration_ms=duration_ms,
                        finish_reason=finish_reason,
                        response_id=data.get("id"),
                        prompt_tokens=usage.get("prompt_tokens"),
                        completion_tokens=usage.get("completion_tokens"),
                        total_tokens=usage.get("total_tokens"),
                        reasoning_tokens=_reasoning_tokens(usage),
                        max_tokens=budget,
                        output=text_fingerprint(content),
                        **context,
                    )
                    if content:
                        return True, content, concrete_model
                    length = _empty_content_is_length(
                        finish_reason, budget=budget, usage=usage,
                        reasoning_chars=reasoning_chars,
                    )
                    next_budget = (
                        _next_output_budget(budget)
                        if length and not refusal and not provider_error
                        else None
                    )
                    if next_budget is not None:
                        log_event(
                            logger, "MODEL_CALL_RETRY", "warning",
                            provider="openrouter", model=concrete_model,
                            reason="empty content length",
                            finish_reason=finish_reason,
                            from_max_tokens=budget, to_max_tokens=next_budget,
                            **context,
                        )
                        budget = next_budget
                        if _DIRECT_ANSWER_RETRY_NOTE not in system:
                            system += _DIRECT_ANSWER_RETRY_NOTE
                        continue
                    return False, "", _empty_content_reason(
                        "OpenRouter", concrete_model, finish_reason,
                        budget=budget, length=length, refusal=refusal,
                        provider_error=provider_error,
                    )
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

    async def resolve_provider_descriptor(
        self,
        db: AsyncSession,
        user_id: str,
        provider: str,
        *,
        api_key_override: str | None = None,
        base_url_override: str | None = None,
        model_override: str | None = None,
        label_override: str | None = None,
    ) -> dict[str, Any]:
        """Everything a call needs for one OpenAI-compatible provider.

        Presets take their base URL from the registry and the key/model
        from the encrypted credential; local servers need no key and take
        an optional address/model from their credential; custom providers
        carry label/address/key/model in their encrypted credential.
        Overrides (from the settings form, before saving) win over stored
        values so "list models" and "test" work on unsaved input. The key
        only ever lives in this dict and the Authorization header.
        """
        provider = (provider or "").strip().lower()
        cred = (
            await db.execute(
                select(EncryptedCredential).where(
                    EncryptedCredential.user_id == user_id,
                    EncryptedCredential.provider == provider,
                )
            )
        ).scalar_one_or_none()
        payload, decrypt_error = _safe_decrypt_credential(cred, provider)
        if is_custom_provider(provider):
            label = str(payload.get("label") or "Vlastní provider")
            base_url = str(payload.get("base_url") or "")
            default_model = ""
            kind = "custom"
            key_url = ""
            configured = cred is not None
        elif provider in OPENAI_COMPATIBLE_PROVIDERS:
            meta = OPENAI_COMPATIBLE_PROVIDERS[provider]
            label = meta["label"]
            base_url = str(payload.get("base_url") or meta["base_url"])
            default_model = meta["default_model"]
            kind = "local" if provider in LOCAL_PROVIDERS else "preset"
            key_url = meta["key_url"]
            configured = cred is not None
        else:
            return {
                "provider": provider, "label": provider, "kind": "unknown",
                "base_url": "", "api_key": "", "model": "",
                "default_model": "", "key_url": "", "configured": False,
                "allowed": False,
                "reason": f"Neznámý provider '{provider}'.",
            }
        api_key = str(payload.get("api_key") or "").strip()
        model = str(payload.get("model") or "").strip() or default_model
        if label_override:
            label = label_override.strip()[:64] or label
        if base_url_override:
            base_url = base_url_override
        if api_key_override is not None and api_key_override.strip():
            api_key = api_key_override.strip()
        if model_override is not None and model_override.strip():
            model = model_override.strip()
        descriptor: dict[str, Any] = {
            "provider": provider, "label": label, "kind": kind,
            "base_url": "", "api_key": api_key, "model": model,
            # User-entered provider price (USD per 1M tokens) for the
            # real run cost; empty = price unknown, never invented.
            "price_input_per_1m_usd": payload.get("price_input_per_1m_usd"),
            "price_output_per_1m_usd": payload.get("price_output_per_1m_usd"),
            "default_model": default_model, "key_url": key_url,
            "configured": configured, "allowed": False, "reason": "",
        }
        if decrypt_error and not (api_key_override and base_url_override):
            descriptor["reason"] = decrypt_error
            return descriptor
        try:
            descriptor["base_url"] = normalize_provider_base_url(base_url)
        except ValueError as exc:
            descriptor["reason"] = (
                f"{label}: neplatná adresa API ({exc})"
                if base_url
                else f"{label} není nastavený (chybí adresa API)."
            )
            return descriptor
        if kind == "preset" and not api_key:
            descriptor["reason"] = (
                f"{label} API key not configured "
                f"(add it in Settings; create a key at {key_url})"
            )
            return descriptor
        if kind == "custom" and not configured and not base_url_override:
            descriptor["reason"] = f"{label} není nastavený (chybí adresa API)."
            return descriptor
        if not model:
            # Local/custom servers have no sensible default model; the
            # user picks one from the model list in Settings.
            descriptor["reason"] = (
                f"{label}: není vybraný model "
                "(Nastavení → Model → Načíst modely)."
            )
            return descriptor
        descriptor["allowed"] = True
        descriptor["reason"] = "ok"
        return descriptor

    async def check_openai_compatible_allowed(
        self,
        db: AsyncSession,
        user_id: str,
        provider: str,
    ) -> tuple[bool, str, str | None, str]:
        """(allowed, reason, api_key, model) for OpenAI-compatible providers.

        A missing key/model is unavailable with a named reason, never a
        silent zero. Local servers are allowed without a key.
        """
        descriptor = await self.resolve_provider_descriptor(db, user_id, provider)
        if not descriptor["allowed"]:
            return False, descriptor["reason"], None, descriptor["model"]
        return True, "ok", descriptor["api_key"] or None, descriptor["model"]

    async def _call_openai_compatible(
        self,
        provider: str,
        api_key: str | None,
        model: str,
        system_prompt: str,
        user_prompt: str,
        log_context: dict[str, Any] | None = None,
        descriptor: dict[str, Any] | None = None,
        max_tokens: int = 4000,
        usage_sink: list[dict[str, Any]] | None = None,
    ) -> tuple[bool, str, str]:
        """One chat/completions call (preset, local or custom provider).

        Returns (ok, text, concrete_model); on failure (False, "",
        named_reason). HTTP errors and empty content (with the model's
        finish_reason) are named, and the api_key is redacted from every
        detail/log line — it must never reach the log. Redirects are
        never followed: a model endpoint has no reason to redirect, and
        following one would re-open the SSRF hole for custom addresses.

        Reasoning models (Qwen/DeepSeek/GLM and friends, including on
        custom gateways) spend this same budget on hidden thinking. An
        empty reply with finish_reason="length" is therefore retried
        with a materially larger budget and a direct-answer note, never
        unchanged; only when even the largest budget comes back empty
        does the call fail, with the cause and the remedy named.
        """
        if descriptor is None:
            meta = OPENAI_COMPATIBLE_PROVIDERS.get(provider)
            if meta is None:
                return False, "", (
                    f"Provider '{provider}' není nastavený "
                    "(chybí adresa API)."
                )
            descriptor = {
                "label": meta["label"], "base_url": meta["base_url"],
                "kind": "local" if provider in LOCAL_PROVIDERS else "preset",
                "default_model": meta["default_model"],
            }
        label = str(descriptor.get("label") or provider)
        model = (model or "").strip() or str(descriptor.get("model") or "") \
            or str(descriptor.get("default_model") or "")
        if not model:
            return False, "", f"{label}: není vybraný model."
        try:
            base_url = normalize_provider_base_url(str(descriptor.get("base_url") or ""))
            if descriptor.get("kind") in ("custom", "local"):
                validate_provider_host_resolves(base_url)
        except ValueError as exc:
            return False, "", f"{label}: {exc}"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        budget = max_tokens
        system = system_prompt
        # Parameter adaptations learned from the provider's own 400s are
        # kept across budget retries: a model that wants
        # max_completion_tokens wants it at every budget.
        budget_key = "max_tokens"
        send_temperature = True
        started = time.monotonic()
        context = log_context or {}

        def _redact(text: str) -> str:
            return _redact_secret(text, api_key)

        try:
            async with httpx.AsyncClient(
                timeout=90.0, follow_redirects=False
            ) as client:
                while True:
                    payload: dict[str, Any] = {
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user_prompt},
                        ],
                        budget_key: budget,
                    }
                    if send_temperature:
                        payload["temperature"] = 0.2
                    attempt_started = time.monotonic()
                    resp = await client.post(
                        f"{base_url}/chat/completions",
                        headers=headers, json=payload,
                    )
                    # Newer models reject max_tokens (want
                    # max_completion_tokens) or a fixed temperature, and
                    # a raised budget can exceed a model's output cap;
                    # the provider names the parameter, so adapt instead
                    # of failing the whole call.
                    for _ in range(4):
                        if resp.status_code != 400:
                            break
                        detail_low = resp.text[:1000].lower()
                        capped = _budget_limit_from_error(resp.text[:1000], budget)
                        if capped is not None and capped < budget:
                            budget = capped
                        elif (
                            "max_tokens" in detail_low
                            and budget_key == "max_tokens"
                            and (
                                "max_completion_tokens" in detail_low
                                or "unsupported" in detail_low
                                or "not supported" in detail_low
                            )
                        ):
                            budget_key = "max_completion_tokens"
                        elif "temperature" in detail_low and send_temperature:
                            send_temperature = False
                        else:
                            break
                        payload = {
                            "model": model,
                            "messages": [
                                {"role": "system", "content": system},
                                {"role": "user", "content": user_prompt},
                            ],
                            budget_key: budget,
                        }
                        if send_temperature:
                            payload["temperature"] = 0.2
                        resp = await client.post(
                            f"{base_url}/chat/completions",
                            headers=headers, json=payload,
                        )
                    duration_ms = round((time.monotonic() - attempt_started) * 1000)
                    if 300 <= resp.status_code < 400:
                        detail = (
                            f"{label} vrátil přesměrování (HTTP {resp.status_code}); "
                            "zkontroluj adresu API."
                        )
                        log_event(
                            logger, "MODEL_HTTP_RESPONSE", "error",
                            provider=provider, model=model,
                            http_status=resp.status_code,
                            duration_ms=duration_ms, detail=detail, **context,
                        )
                        return False, "", detail
                    if resp.status_code >= 400:
                        detail = _redact(resp.text[:500])
                        log_event(
                            logger,
                            "MODEL_HTTP_RESPONSE",
                            "error",
                            provider=provider,
                            model=model,
                            http_status=resp.status_code,
                            duration_ms=duration_ms,
                            detail=detail,
                            **context,
                        )
                        return False, "", f"{label} HTTP {resp.status_code}: {detail[:200]}"
                    data = resp.json()
                    if not isinstance(data, dict):
                        data = {}
                    concrete_model = str(data.get("model") or model)
                    content, finish_reason, reasoning_chars, refusal, provider_error = (
                        _chat_completion_parts(data)
                    )
                    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                    if usage_sink is not None:
                        usage_sink.append(
                            parse_provider_usage(
                                provider, concrete_model, data,
                                pricing={
                                    "price_input_per_1m_usd": (descriptor or {}).get("price_input_per_1m_usd"),
                                    "price_output_per_1m_usd": (descriptor or {}).get("price_output_per_1m_usd"),
                                },
                            )
                        )
                    log_event(
                        logger,
                        "MODEL_HTTP_RESPONSE",
                        "ok" if content else "warning",
                        provider=provider,
                        model=concrete_model,
                        http_status=resp.status_code,
                        duration_ms=duration_ms,
                        finish_reason=finish_reason,
                        response_id=data.get("id"),
                        prompt_tokens=usage.get("prompt_tokens"),
                        completion_tokens=usage.get("completion_tokens"),
                        total_tokens=usage.get("total_tokens"),
                        reasoning_tokens=_reasoning_tokens(usage),
                        max_tokens=budget,
                        output=text_fingerprint(content),
                        **context,
                    )
                    if content:
                        return True, content, concrete_model
                    length = _empty_content_is_length(
                        finish_reason, budget=budget, usage=usage,
                        reasoning_chars=reasoning_chars,
                    )
                    next_budget = (
                        _next_output_budget(budget)
                        if length and not refusal and not provider_error
                        else None
                    )
                    if next_budget is not None:
                        log_event(
                            logger, "MODEL_CALL_RETRY", "warning",
                            provider=provider, model=concrete_model,
                            reason="empty content length",
                            finish_reason=finish_reason,
                            from_max_tokens=budget, to_max_tokens=next_budget,
                            **context,
                        )
                        budget = next_budget
                        if _DIRECT_ANSWER_RETRY_NOTE not in system:
                            system += _DIRECT_ANSWER_RETRY_NOTE
                        continue
                    return False, "", _redact(_empty_content_reason(
                        label, concrete_model, finish_reason,
                        budget=budget, length=length, refusal=refusal,
                        provider_error=provider_error,
                    ))
        except Exception as exc:
            detail = _redact(str(exc))
            log_event(
                logger,
                "MODEL_HTTP_RESPONSE",
                "error",
                provider=provider,
                model=model,
                duration_ms=round((time.monotonic() - started) * 1000),
                error_type=type(exc).__name__,
                detail=detail,
                **context,
            )
            return False, "", f"{label} error: {detail}"

    async def list_provider_models(
        self, descriptor: dict[str, Any]
    ) -> tuple[bool, list[str], str]:
        """GET {base}/models -> (ok, model_ids, named_error).

        Shapes in the wild: {"data": [{"id": ...}]} (most), a bare list
        (Together), {"models": [...]} (some gateways). Anything else is
        a named failure so the UI falls back to manual entry instead of
        showing an empty dropdown as if the provider had no models.
        """
        label = str(descriptor.get("label") or descriptor.get("provider") or "")
        api_key = str(descriptor.get("api_key") or "")
        try:
            base_url = normalize_provider_base_url(str(descriptor.get("base_url") or ""))
            if descriptor.get("kind") in ("custom", "local"):
                validate_provider_host_resolves(base_url)
        except ValueError as exc:
            return False, [], f"{label}: {exc}"
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        def _redact(text: str) -> str:
            return text.replace(api_key, "<redacted>") if api_key else text

        try:
            async with httpx.AsyncClient(
                timeout=30.0, follow_redirects=False
            ) as client:
                resp = await client.get(f"{base_url}/models", headers=headers)
            if 300 <= resp.status_code < 400:
                return False, [], (
                    f"{label} vrátil přesměrování (HTTP {resp.status_code}); "
                    "zkontroluj adresu API."
                )
            if resp.status_code >= 400:
                detail = _redact(resp.text[:300])
                return False, [], f"{label} HTTP {resp.status_code}: {detail[:200]}"
            data = resp.json()
        except Exception as exc:
            return False, [], f"{label} error: {_redact(str(exc))}"
        items: Any = None
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            for key in ("data", "models"):
                if isinstance(data.get(key), list):
                    items = data[key]
                    break
        if items is None:
            return False, [], (
                f"{label} nevrátil seznam modelů v rozpoznatelném tvaru; "
                "zadej model ručně."
            )
        models: list[str] = []
        for item in items:
            if isinstance(item, dict):
                model_id = str(item.get("id") or item.get("key") or item.get("name") or "").strip()
            else:
                model_id = str(item or "").strip()
            if model_id and model_id not in models:
                models.append(model_id[:128])
        if not models:
            return False, [], (
                f"{label} vrátil prázdný seznam modelů"
                + (" (běží server a je stažený nějaký model?)."
                   if descriptor.get("kind") == "local"
                   else "; zadej model ručně.")
            )
        return True, models[:500], ""

    async def test_provider(
        self, descriptor: dict[str, Any]
    ) -> dict[str, Any]:
        """One tiny chat call; named success/failure for the settings UI.

        The budget is a cap, not a target: a normal model answers in a
        few tokens, while a reasoning model gets room to think and
        still answer. The old 64-token cap failed every reasoning
        model with empty content / finish_reason="length" even though
        key, address and model were all correct; empty+length retries
        inside _call_openai_compatible raise it further.
        """
        started = time.monotonic()
        ok, out, model_or_error = await self._call_openai_compatible(
            str(descriptor.get("provider") or ""),
            str(descriptor.get("api_key") or "") or None,
            str(descriptor.get("model") or ""),
            "You are a connection test. Reply with exactly: OK",
            "OK",
            descriptor=descriptor,
            max_tokens=1024,
        )
        return {
            "ok": ok,
            "provider": descriptor.get("provider"),
            "label": descriptor.get("label"),
            "model": model_or_error if ok else str(descriptor.get("model") or ""),
            "detail": (
                f"Odpověděl model {model_or_error}."
                if ok
                else model_or_error
            ),
            "duration_ms": round((time.monotonic() - started) * 1000),
        }

    async def get_model_routing(
        self, db: AsyncSession, user_id: str
    ) -> tuple[dict[str, dict[str, dict[str, str]]], dict[str, str]]:
        """(assignments, global_fallback) for a user, normalized.

        No stored row = all-auto, i.e. exactly the historical behaviour.
        """
        res = await db.execute(
            select(UserModelRouting).where(UserModelRouting.user_id == user_id)
        )
        row = res.scalar_one_or_none()
        if row is None:
            return normalize_assignments(None), normalize_model_choice(None)
        return (
            normalize_assignments(row.assignments),
            normalize_model_choice(row.global_fallback),
        )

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
        openai_compatible_fn: Callable[[str, str, str, str, str], Awaitable[tuple[bool, str, str]]] | None = None,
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
                openai_compatible_fn=openai_compatible_fn,
            )
        async with lock:
            return await self._run_pipeline(
                db, season, system_prompt, context_prompt, snapshots_by_yf, mcp_token,
                priority, prompt_version_tag, dry_run, devil_advocate_prompt,
                agy_usage_fn, agy_run_fn, openrouter_fn, effective_run_kind,
                event_sink=event_sink, run_id=run_id, focus=focus,
                trigger_reason=trigger_reason, market_data_issue=market_data_issue,
                anthropic_fn=anthropic_fn, risk_profile=risk_profile, quota_override=quota_override,
                openai_compatible_fn=openai_compatible_fn,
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
        openai_compatible_fn: Callable[[str, str, str, str, str], Awaitable[tuple[bool, str, str]]] | None = None,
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
        _empty_issue = (market_data_issue or {}).get("reason")
        if not snapshots_by_yf and _empty_issue not in ("empty_whitelist", "empty_tracked"):
            # No authoritative prices -> nothing to ground a trade on. HOLD
            # deterministically instead of burning provider quota and then
            # hard-failing on the model's (correct) refusal to invent data.
            # Name the actual cause: no tracked tickers and a failed price
            # fetch need different fixes, and "no-market-data" alone sent
            # the user hunting through logs.
            issue = market_data_issue or {}
            issue_reason = str(issue.get("reason") or "empty_market_snapshots")
            issue_tickers = [str(t) for t in (issue.get("tickers") or [])]
            if issue_reason in ("empty_whitelist", "empty_tracked"):
                summary = (
                    "Aréna nesleduje žádné tickery, takže nejsou ceny — držím "
                    "hotovost (HOLD) bez volání modelu."
                )
                bear = "Bez sledovaných tickerů agent nemá co obchodovat."
            elif issue_reason == "fetch_failed":
                summary = (
                    f"yfinance nevrátil cenu pro {', '.join(issue_tickers) or 'sledované tickery'} "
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
        assignments, global_fallback = await self.get_model_routing(db, season.user_id)
        # Providers named explicitly somewhere (assignment / global fallback /
        # season preference): their check is always recorded, so a missing
        # key for a provider the user actually picked is named in the trace.
        # Unconfigured optional providers stay silent, as before.
        referenced = {preferred_provider, global_fallback["provider"]}
        for _entry in assignments.values():
            referenced.add(_entry["primary"]["provider"])
            referenced.add(_entry["fallback"]["provider"])

        # provider -> {allowed, reason, key, model(credential/default)}
        provider_info: dict[str, dict[str, Any]] = {}
        agy_ok, agy_reason = await self.check_agy_allowed(
            db, season.user_id, usage_before, override=quota_override
        )
        provider_info["agy"] = {"allowed": agy_ok, "reason": agy_reason, "key": None, "model": ""}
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
        provider_info["anthropic"] = {
            "allowed": ant_ok, "reason": ant_reason,
            "key": anthropic_key, "model": anthropic_model,
        }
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
        provider_info["openrouter"] = {
            "allowed": or_ok, "reason": or_reason,
            "key": openrouter_key, "model": "openrouter/free",
        }
        record(
            "PROVIDER_CHECK",
            "ok" if or_ok else "warning",
            provider="openrouter",
            allowed=or_ok,
            reason=or_reason,
        )
        # Presets always; local/custom only when referenced (assignment,
        # global fallback or season preference), so an unconfigured local
        # server is never probed and a deleted custom provider referenced
        # by old routing is named instead of crashing the chain.
        _compat = list(OPENAI_COMPATIBLE_PROVIDERS)
        for _provider in sorted(referenced):
            if _provider not in _compat and is_known_provider(_provider) \
                    and _provider not in ("agy", "anthropic", "openrouter", "auto"):
                _compat.append(_provider)
        for _provider in _compat:
            _descriptor = await self.resolve_provider_descriptor(
                db, season.user_id, _provider
            )
            provider_info[_provider] = {
                "allowed": _descriptor["allowed"],
                "reason": _descriptor["reason"],
                "key": _descriptor["api_key"] or None,
                "model": _descriptor["model"],
                "descriptor": _descriptor,
            }
            if _descriptor["allowed"] or _provider in referenced:
                record(
                    "PROVIDER_CHECK",
                    "ok" if _descriptor["allowed"] else "warning",
                    provider=_provider,
                    allowed=_descriptor["allowed"],
                    reason=_descriptor["reason"],
                    model=_descriptor["model"] if _descriptor["allowed"] else None,
                )

        def _chain(action: str) -> list[dict[str, str]]:
            return resolve_routing_chain(
                action, assignments, global_fallback,
                preferred_provider, preferred_model,
            )

        decision_chain = _chain("decision")
        provider = next(
            (c["provider"] for c in decision_chain if provider_info[c["provider"]]["allowed"]),
            "",
        )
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
            exhausted = "; ".join(
                f"{name}: {provider_info[name]['reason']}"
                for name in provider_info
            )
            return await self._defer_run(
                db, season,
                f"All providers exhausted ({exhausted})",
                usage_before.window_5h_reset_at, dry_run,
                events=events, base_fields=base_fields, focus=focus,
            )
        record(
            "PROVIDER_SELECTED",
            provider=provider,
            action="decision",
            chain=[
                f"{c['provider']}:{c['model']}" if c["model"] else c["provider"]
                for c in decision_chain
            ],
            preferred_provider=preferred_provider,
            preferred_model=preferred_model or None,
            quota_override=quota_override,
        )

        # Authoritative yf -> t212 mapping for the Grounding Gate
        wl_res = await db.execute(
            select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
        )
        whitelist_by_yf = {w.yf_ticker: w.t212_ticker for w in wl_res.scalars().all()}
        _bl_rows = (
            await db.execute(
                select(BlacklistInstrument).where(BlacklistInstrument.season_id == season.id)
            )
        ).scalars().all()
        blacklist_t212 = {e.t212_ticker.upper() for e in _bl_rows if e.t212_ticker}
        blacklist_yf = {e.yf_ticker.upper() for e in _bl_rows if e.yf_ticker}
        held_t212 = {
            t for t in (
                await db.execute(
                    select(VirtualPosition.t212_ticker).where(
                        VirtualPosition.season_id == season.id,
                        VirtualPosition.quantity > 0,
                    )
                )
            ).scalars().all() if t
        }

        async def _invoke_one(
            candidate: dict[str, str],
            sys_p: str,
            usr_p: str,
            call_kind: str,
            json_schema: dict[str, Any] | None = None,
            allow_tools: bool = True,
        ) -> tuple[bool, str, str]:
            """One real provider call = one QuotaUsageLog row, logged immediately.

            Attempt, grounding retry and Devil's Advocate each burn quota, as
            do dry-run/replay calls; all of them are counted (dry-run/replay
            rows are marked in model_used so they can be reported separately).
            """
            call_provider = candidate["provider"]
            info = provider_info[call_provider]
            # Assignment model wins, then the credential/default model.
            effective_model = candidate["model"] or info["model"]
            call_started = time.monotonic()
            record(
                "MODEL_CALL_STARTED",
                provider=call_provider,
                call_kind=call_kind,
                model=effective_model or None,
                source=candidate["source"],
                system_prompt=text_fingerprint(sys_p),
                user_prompt=text_fingerprint(usr_p),
            )
            try:
                usage_before_call = (
                    await usage_fn(season.user_id) if call_provider == "agy" else usage_before
                )
            except Exception as exc:
                usage_before_call = usage_before
                record(
                    "AGY_USAGE_CHECK",
                    "warning",
                    provider=call_provider,
                    call_kind=call_kind,
                    error_type=type(exc).__name__,
                    detail=str(exc),
                )
            ok = False
            out = ""
            model = ""
            call_error = ""
            usage_sink: list[dict[str, Any]] = []
            try:
                if call_provider == "agy":
                    _agy_kwargs: dict[str, Any] = {}
                    if agy_run_fn is None:
                        _agy_kwargs["usage_sink"] = usage_sink
                    ok, out, model = await agy_exec(
                        user_id=season.user_id,
                        prompt=f"{sys_p}\n\n{usr_p}",
                        # The impartial advisor only advises: no trading
                        # tools, no settings changes.
                        mcp_token=mcp_token if allow_tools else "",
                        **_agy_kwargs,
                        # Schema must match the call: forcing the decision
                        # schema on the Devil's Advocate made agy return a
                        # BUY decision instead of a review (no approve_trade),
                        # so every BUY was defensively rejected.
                        json_schema=json_schema or AgentDecisionSchema.model_json_schema(),
                    )
                elif call_provider == "anthropic":
                    if anthropic_fn is None:
                        ok, out, model = await self._call_anthropic(
                            info["key"], effective_model, sys_p, usr_p,
                            usage_sink=usage_sink,
                        )
                        # Anthropic returns tokens but no price; price it
                        # from the user's entered pricing when present.
                        if usage_sink and usage_sink[-1].get("cost_usd") is None:
                            _pricing = await self._provider_pricing(
                                db, season.user_id, "anthropic"
                            )
                            if _pricing.get("price_input_per_1m_usd") is not None:
                                usage_sink[-1] = parse_provider_usage(
                                    "anthropic", model or effective_model,
                                    {"usage": {
                                        "input_tokens": usage_sink[-1].get("prompt_tokens"),
                                        "output_tokens": usage_sink[-1].get("completion_tokens"),
                                    }},
                                    pricing=_pricing,
                                )
                    else:
                        ok, out, model = await ant_exec(
                            info["key"], effective_model, sys_p, usr_p
                        )
                elif call_provider == "openrouter":
                    if openrouter_fn is None:
                        ok, out, model = await self._call_openrouter_free(
                            info["key"],
                            sys_p,
                            usr_p,
                            log_context={
                                "run_id": run_id or None,
                                "season_id": season.id,
                                "call_kind": call_kind,
                                "run_kind": run_kind,
                            },
                            model=effective_model or "openrouter/free",
                            usage_sink=usage_sink,
                        )
                    else:
                        ok, out, model = await or_exec(info["key"], sys_p, usr_p)
                else:
                    if openai_compatible_fn is None:
                        ok, out, model = await self._call_openai_compatible(
                            call_provider,
                            info["key"],
                            effective_model,
                            sys_p,
                            usr_p,
                            descriptor=info.get("descriptor"),
                            log_context={
                                "run_id": run_id or None,
                                "season_id": season.id,
                                "call_kind": call_kind,
                                "run_kind": run_kind,
                            },
                            usage_sink=usage_sink,
                        )
                    else:
                        ok, out, model = await openai_compatible_fn(
                            call_provider, info["key"], effective_model, sys_p, usr_p
                        )
            except Exception as exc:
                # A provider exception is a failed model call, not a reason
                # to lose the whole trace or skip quota accounting.
                ok, out, model = False, "", ""
                call_error = f"{type(exc).__name__}: {exc}"
                record(
                    "MODEL_CALL_EXCEPTION",
                    "error",
                    provider=call_provider,
                    call_kind=call_kind,
                    error_type=type(exc).__name__,
                    detail=str(exc),
                )
            duration_ms = round((time.monotonic() - call_started) * 1000)
            # On failure providers return the human-readable reason in either
            # the output or model slot depending on the bridge.
            failure_detail = call_error or ("" if ok else (out or model))
            _usage = _merge_usage_sink(usage_sink, call_provider, model or effective_model)
            record(
                "MODEL_CALL_FINISHED",
                "ok" if ok else "error",
                provider=call_provider,
                call_kind=call_kind,
                model=model or None,
                duration_ms=duration_ms,
                output=text_fingerprint(out),
                detail=failure_detail or None,
                prompt_tokens=_usage.get("prompt_tokens"),
                completion_tokens=_usage.get("completion_tokens"),
                total_tokens=_usage.get("total_tokens"),
                cost_usd=str(_usage["cost_usd"]) if _usage.get("cost_usd") is not None else None,
                cost_source=_usage.get("cost_source"),
            )
            try:
                await self._log_quota_call(
                    db, season.user_id, call_provider, model, priority,
                    usage_before_call, usage_fn, call_kind, run_kind,
                    season_id=season.id, usage=_usage,
                )
                record(
                    "MODEL_QUOTA_LOGGED",
                    provider=call_provider,
                    call_kind=call_kind,
                    model=model or None,
                )
            except Exception as exc:
                record(
                    "MODEL_QUOTA_LOG_FAILED",
                    "error",
                    provider=call_provider,
                    call_kind=call_kind,
                    error_type=type(exc).__name__,
                    detail=str(exc),
                )
                await db.rollback()
            if call_error:
                return False, call_error, model
            return ok, out, model

        async def _invoke(
            action: str,
            sys_p: str,
            usr_p: str,
            call_kind: str,
            raw_outputs: list[str],
            json_schema: dict[str, Any] | None = None,
            exclude_identity: tuple[str, str] | None = None,
            allow_tools: bool = True,
        ) -> tuple[bool, str, str, str]:
            """Try the action's routing chain until a call succeeds.

            Unavailable candidates (no key / quota) are skipped without a
            call; a failed call (ok=False) moves to the next candidate
            with a PROVIDER_FALLBACK event naming the reason. Quota is
            logged per actual call inside _invoke_one. Returns
            (ok, output, model, provider) of the successful call, or of
            the last failed one.
            """
            candidates = [
                c for c in _chain(action) if provider_info[c["provider"]]["allowed"]
            ]
            if exclude_identity is not None:
                # Advisor rule: always a different model than the deciding
                # agent. Same provider+model candidates are named and
                # skipped; the chain falls through to a different model.
                ex_provider, ex_model = exclude_identity
                kept = []
                for c in candidates:
                    cand_model = c["model"] or provider_info[c["provider"]]["model"]
                    cand_l = (cand_model or "").strip().lower()
                    ex_l = (ex_model or "").strip().lower()
                    # Generic routers (openrouter/free, agy-default) do
                    # not name a concrete model, so same provider cannot
                    # prove a different model: treat as same (patch 8).
                    generic = (
                        cand_l in ("openrouter/free", "agy-default")
                        or ex_l in ("openrouter/free", "agy-default")
                        or cand_l.endswith("/free") or ex_l.endswith("/free")
                    )
                    same = (
                        c["provider"] == ex_provider
                        and (generic or not cand_model or not ex_model
                             or cand_l == ex_l)
                    )
                    if same:
                        record(
                            "ADVISOR_SKIPPED_SAME_MODEL", "warning",
                            action=action, call_kind=call_kind,
                            provider=c["provider"], model=cand_model or None,
                            detail=(
                                "Rádce přeskočen: stejný model jako "
                                f"rozhodovací agent ({ex_provider}/{ex_model or 'výchozí'}); "
                                "zkouší se další model v řetězci."
                            ),
                        )
                    else:
                        kept.append(c)
                candidates = kept
            ok, out, model, used_provider = False, "", "", provider
            for index, candidate in enumerate(candidates):
                ok, out, model = await _invoke_one(
                    candidate, sys_p, usr_p, call_kind,
                    json_schema=json_schema, allow_tools=allow_tools,
                )
                raw_outputs.append(out)
                used_provider = candidate["provider"]
                if ok:
                    break
                if index + 1 < len(candidates):
                    record(
                        "PROVIDER_FALLBACK",
                        "warning",
                        action=action,
                        call_kind=call_kind,
                        from_provider=candidate["provider"],
                        to_provider=candidates[index + 1]["provider"],
                        model=model or None,
                        detail=out or model or "provider call failed",
                    )
            return ok, out, model, used_provider

        raw_outputs: list[str] = []
        # Attempt 1
        ok1, out1, model_used, provider = await _invoke(
            "decision",
            f"{system_prompt}\n\n{DECISION_JSON_CONTRACT}",
            context_prompt,
            "attempt",
            raw_outputs,
        )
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

        valid, decision, notes = validate_grounding(out1, snapshots_by_yf, whitelist_by_yf=whitelist_by_yf, blacklist_t212=blacklist_t212, blacklist_yf=blacklist_yf, held_t212=held_t212)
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
                "Oprav POUZE pole uvedená v chybové hlášce a ostatní rozhodnutí "
                "nech stejné. Když hláška uvádí přesný ticker (např. "
                "\"tracked instrument is 'VWCEd_EQ'\"), zkopíruj ho do "
                "t212_ticker ZNAK PO ZNAKU včetně velikosti písmen — nikdy ho "
                "nepřepisuj na velká písmena. Cenu přepiš přesně ze snapshotu. "
                "Když přesný tvar neumíš zaručit, vrať HOLD. "
                "Zkrať odpověď, ať není useknutá.\n" + DECISION_JSON_CONTRACT
            )
            # Grounding retry is the same action (decision), same chain.
            ok2, out2, model_used2, provider2 = await _invoke(
                "decision",
                f"{system_prompt}\n\n{DECISION_JSON_CONTRACT}",
                retry_prompt,
                "grounding_retry",
                raw_outputs,
            )
            if ok2:
                provider = provider2
            if model_used2:
                model_used = model_used2
            valid2, decision2, notes2 = validate_grounding(out2, snapshots_by_yf, whitelist_by_yf=whitelist_by_yf, blacklist_t212=blacklist_t212, blacklist_yf=blacklist_yf, held_t212=held_t212) if ok2 else (False, None, "Retry call failed")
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
                # Patch 8: a hard fail is a failed run, not a HOLD
                # thesis. Season 1 stored 9 synthetic HOLD theses, so
                # runs (HOLD 15 / NONE 9) and theses (HOLD 24) disagreed
                # and calibration statistics were polluted.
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
                    # Sell leg existed to fund this BUY; no BUY, no trim.
                    "rebalance": None,
                    "journal_summary": (
                        f"BUY {decision.yf_ticker} zamítnut rizikovým prahem: confidence "
                        f"{decision.confidence:.2f} je pod minimem {risk_profile.min_buy_confidence:.2f} "
                        f"pro rizikovost {risk_profile.label_cs}. Původní zdůvodnění: "
                        f"{decision.journal_summary}"
                    ),
                }
            )

        # TP/SL band for the remaining season length (patch 8).
        decision, tp_sl_note = adjust_tp_sl_to_band(decision, season)
        if tp_sl_note:
            record(
                "TP_SL_ADJUSTED", "warning",
                provider=provider, model=model_used or None,
                action=decision.action,
                yf_ticker=decision.yf_ticker or None,
                detail=tp_sl_note,
            )
            notes = f"{notes} | {tp_sl_note}".strip(" |")

        # --- Impartial advisor (patch 6), at most once per run, only when
        # the agent voluntarily asks. Different model enforced in _invoke;
        # same market data as the agent but NOT the agent's reasoning;
        # advice only (no tools); the agent then confirms or revises its
        # decision and declares whether it followed the advice and why.
        advisor_record: dict[str, Any] | None = None
        advisor_mandatory_reasons = mandatory_advisor_reasons(
            decision, season,
            snapshots_by_yf.get(decision.yf_ticker or ""),
            risk_profile, held_tickers=held_t212,
        )
        if decision.advisor_request is None and advisor_mandatory_reasons:
            record(
                "ADVISOR_MANDATORY", "warning",
                provider=provider, model=model_used or None,
                action=decision.action,
                yf_ticker=decision.yf_ticker or None,
                detail=(
                    "Povinná konzultace rádce (agent ji nevyvolal): "
                    + "; ".join(advisor_mandatory_reasons)
                ),
            )
            decision = decision.model_copy(update={
                "advisor_request": {
                    "question": (
                        f"Je nákup {decision.yf_ticker} za "
                        f"{decision.amount_czk} Kč teď obhajitelný? "
                        "Povinná konzultace: "
                        + "; ".join(advisor_mandatory_reasons)
                        + ". Posuď i FX poplatky, hotovostní rezervu a TP/SL "
                        "vzhledem ke zbývající délce sezóny."
                    )
                }
            })
        if decision.advisor_request is not None:
            question = str(decision.advisor_request.get("question") or "")
            original = decision
            advisor_system = (
                "Jsi nestranný rádce obchodního agenta. Jen radíš: "
                "neobchoduješ, neměníš nastavení a nemáš žádné nástroje. "
                "Dostáváš stejná tržní data, pozice a riziko jako agent, "
                "ale NE jeho zdůvodnění — posuď situaci samostatně. "
                "Nepotvrzuj automaticky navrženou akci; hledej kritiku, "
                "protiargumenty a alternativy (včetně nedělat nic). "
                "Odpověz POUZE JSON objektem: "
                '{"stance":"agree|disagree|caution|alternative",'
                '"recommendation":"...","reason":"důvod rady",'
                '"confidence":0.0,"risks":["..."],'
                '"alternatives":["..."],'
                '"what_would_change_mind":"..."}. '
                "Rada musí mít důvod a jistotu 0-1."
            )
            advisor_user = (
                f"Otázka agenta: {question or '(bez konkrétní otázky)'}\n"
                f"Navržená akce (bez agentova zdůvodnění): "
                f"{original.action} {original.yf_ticker or ''} "
                f"částka {original.amount_czk if original.amount_czk is not None else '-'} Kč, "
                f"jistota agenta {original.confidence:.2f}.\n\n"
                f"Stejná data, pozice a riziko jako agent:\n{context_prompt}"
            )
            record(
                "ADVISOR_INVOKED", provider=provider,
                model=model_used or None, detail=question or None,
            )
            adv_ok, adv_out, adv_model, adv_provider = await _invoke(
                "advisor", advisor_system, advisor_user, "advisor",
                raw_outputs, json_schema=AdvisorSchema.model_json_schema(),
                exclude_identity=(provider, model_used),
                allow_tools=False,
            )
            advice: AdvisorSchema | None = None
            adv_error = ""
            if adv_ok:
                try:
                    advice = parse_advisor(adv_out)
                    if not advice.reason.strip() and not advice.recommendation.strip():
                        adv_error = "rada bez důvodu i doporučení"
                        advice = None
                except Exception as exc:
                    adv_error = f"nečitelná rada: {exc}"
            else:
                adv_error = (
                    "žádný jiný model než agent není dostupný"
                    if not adv_out and not adv_model
                    else f"volání rádce selhalo: {adv_out or adv_model}"
                )
            if advice is None:
                advisor_record = {
                    "status": "skipped", "question": question,
                    "provider": adv_provider or None,
                    "model": adv_model or None,
                    "reason": adv_error,
                    "agent_action_before": original.action,
                    "agent_action_after": original.action,
                    "followed": None,
                    "mandatory_reasons": advisor_mandatory_reasons,
                }
                record(
                    "ADVISOR_SKIPPED", "warning",
                    provider=adv_provider or provider,
                    detail=adv_error,
                )
            else:
                record(
                    "ADVISOR_ADVICE", provider=adv_provider,
                    model=adv_model or None, stance=advice.stance,
                    confidence=advice.confidence,
                    detail=advice.recommendation or advice.reason,
                )
                revision_user = (
                    f"{context_prompt}\n\n"
                    "[NESTRANNÝ RÁDCE — jiný model, stejná data, bez tvého "
                    "zdůvodnění]\n"
                    f"Postoj: {advice.stance}; doporučení: "
                    f"{advice.recommendation}; důvod: {advice.reason}; "
                    f"jistota rádce: {advice.confidence:.2f}; rizika: "
                    f"{'; '.join(advice.risks) or '-'}; alternativy: "
                    f"{'; '.join(advice.alternatives) or '-'}; co by "
                    f"změnilo jeho názor: {advice.what_would_change_mind or '-'}.\n"
                    "Rádce jen radí, rozhodnutí je tvoje. Vrať konečné "
                    "rozhodnutí ve stejném JSON tvaru jako předtím, "
                    "advisor_request nech null (rádce nejvýš jednou za běh) "
                    'a přidej "advisor_response":{"followed":true/false,'
                    '"reason":"proč radu následuješ, nebo proč ji '
                    'ignoruješ"} — ignorování rady musí mít důvod.'
                )
                rev_ok, rev_out, rev_model, rev_provider = await _invoke(
                    "decision", f"{system_prompt}\n\n{DECISION_JSON_CONTRACT}",
                    revision_user, "advisor_revision", raw_outputs,
                )
                revised: AgentDecisionSchema | None = None
                if rev_ok:
                    g_ok, candidate_decision, g_notes = validate_grounding(
                        rev_out, snapshots_by_yf,
                        blacklist_t212=blacklist_t212,
                        blacklist_yf=blacklist_yf,
                        held_t212=held_t212,
                    )
                    if g_ok and candidate_decision is not None:
                        revised = candidate_decision
                    else:
                        record(
                            "ADVISOR_REVISION_REJECTED", "warning",
                            detail=f"revize neprošla Grounding Gate: {g_notes}",
                        )
                if revised is not None:
                    # At most once per run: a second advisor request in
                    # the revision is dropped, named in the record.
                    second_request = revised.advisor_request is not None
                    decision = revised.model_copy(
                        update={"advisor_request": None}
                    )
                    if decision.action == "BUY" and (
                        decision.confidence < risk_profile.min_buy_confidence
                    ):
                        decision = decision.model_copy(update={
                            "action": "HOLD", "amount_czk": None,
                            "rebalance": None,
                            "journal_summary": (
                                "BUY po radě rádce zamítnut rizikovým "
                                f"prahem {risk_profile.min_buy_confidence:.2f}. "
                                + decision.journal_summary
                            ),
                        })
                else:
                    second_request = False
                    record(
                        "ADVISOR_REVISION_FAILED", "warning",
                        detail="agent po radě neodpověděl použitelně; "
                               "platí původní rozhodnutí",
                    )
                declared = decision.advisor_response or {}
                changed = (
                    decision.action != original.action
                    or (decision.yf_ticker or "") != (original.yf_ticker or "")
                    or decision.amount_czk != original.amount_czk
                )
                if declared:
                    followed = bool(declared.get("followed"))
                    follow_reason = str(declared.get("reason") or "")
                    follow_source = "agent_declared"
                elif advice.stance == "agree":
                    followed = not changed
                    follow_reason = ""
                    follow_source = "inferred"
                else:
                    followed = changed
                    follow_reason = ""
                    follow_source = "inferred"
                advisor_record = {
                    "status": "advised",
                    "question": question,
                    "provider": adv_provider,
                    "model": adv_model or None,
                    "agent_provider": provider,
                    "agent_model": model_used or None,
                    "stance": advice.stance,
                    "recommendation": advice.recommendation,
                    "reason": advice.reason,
                    "confidence": advice.confidence,
                    "risks": advice.risks,
                    "alternatives": advice.alternatives,
                    "what_would_change_mind": advice.what_would_change_mind,
                    "agent_action_before": original.action,
                    "agent_ticker_before": original.yf_ticker,
                    "agent_action_after": decision.action,
                    "agent_ticker_after": decision.yf_ticker,
                    "decision_changed": changed,
                    "followed": followed,
                    "follow_reason": follow_reason,
                    "follow_source": follow_source,
                    "ignored_without_reason": (
                        not followed and not follow_reason
                    ),
                    "second_request_dropped": second_request,
                    "mandatory_reasons": advisor_mandatory_reasons,
                }
                record(
                    "ADVISOR_FOLLOWED" if followed else "ADVISOR_IGNORED",
                    "ok" if followed else "warning",
                    provider=adv_provider, stance=advice.stance,
                    detail=follow_reason or (
                        "agent radu ignoroval bez uvedeného důvodu"
                        if not followed else "agent radu následoval"
                    ),
                )

        devil_result: DevilAdvocateSchema | None = None
        devil_provider = ""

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
            da_ok, da_out, da_model, devil_provider = await _invoke(
                "devil_advocate", da_system, da_user, "devil_advocate",
                raw_outputs, json_schema=da_schema,
            )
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
                        provider=devil_provider or provider,
                        attempt=1,
                        detail=str(exc),
                    )
                    retry_user = (
                        f"{da_user}\n\n[BEAR REVIEW ERROR — OPRAV SVŮJ JSON VÝSTUP]\n"
                        f"Předchozí výstup nebyl platný Bear review: {exc}\n"
                        "Nevracej obchodní rozhodnutí (action/tickery/bull_case/bear_case). "
                        "Vrať pouze review dle následujícího tvaru.\n" + DEVIL_JSON_CONTRACT
                    )
                    da_ok2, da_out2, da_model2, devil_provider = await _invoke(
                        "devil_advocate", da_system, retry_user,
                        "devil_advocate_retry", raw_outputs, json_schema=da_schema,
                    )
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
                provider=devil_provider or provider,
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
            devil_provider=devil_provider,
            advisor=advisor_record,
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
        agy_usage_fn: Callable[[str], Awaitable[AgyUsageSnapshot]] | None = None,
        agy_run_fn: Callable[..., Awaitable[tuple[bool, str, str]]] | None = None,
        anthropic_fn: Callable[[str, str, str, str], Awaitable[tuple[bool, str, str]]] | None = None,
        openrouter_fn: Callable[[str, str, str], Awaitable[tuple[bool, str, str]]] | None = None,
        openai_compatible_fn: Callable[[str, str, str, str, str], Awaitable[tuple[bool, str, str]]] | None = None,
    ) -> tuple[bool, str, str, str]:
        """One plain-text model call (diary narrative / post-mortem).

        Returns (ok, text, provider, model_or_error). The action is the
        ``call_kind`` (diary_narrative / post_mortem; anything else is
        treated as diary_narrative) and the same routing chain as the
        decision pipeline applies: action primary -> action fallback ->
        global fallback -> historical order, trying the next candidate
        after a failed call. When nothing succeeds the caller falls back
        to the deterministic text and names the joined reasons. Every
        actual call is quota-logged.
        """
        action = call_kind if call_kind in MODEL_ACTION_IDS else "diary_narrative"
        preferred = (getattr(season, "preferred_provider", "auto") or "auto").lower()
        preferred_model = (getattr(season, "preferred_model", "") or "").strip()
        assignments, global_fallback = await self.get_model_routing(db, season.user_id)
        chain = resolve_routing_chain(
            action, assignments, global_fallback, preferred, preferred_model
        )
        usage_fn = agy_usage_fn or get_agy_usage
        agy_exec = agy_run_fn or run_agy_headless
        reasons: list[str] = []
        usage = await usage_fn(season.user_id)
        for index, candidate in enumerate(chain):
            provider = candidate["provider"]
            ok = False
            out = ""
            model = ""
            usage_sink: list[dict[str, Any]] = []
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
                _agy_kwargs = {"usage_sink": usage_sink} if agy_run_fn is None else {}
                ok, out, model = await agy_exec(
                    user_id=season.user_id,
                    prompt=f"{system_prompt}\n\n{user_prompt}",
                    mcp_token="",
                    json_schema=schema,
                    **_agy_kwargs,
                )
            elif provider == "anthropic":
                allowed, reason, key, model_name = await self.check_anthropic_allowed(
                    db, season.user_id
                )
                if not allowed or key is None:
                    reasons.append(f"anthropic: {reason}")
                    continue
                effective = candidate["model"] or model_name
                if anthropic_fn is not None:
                    ok, out, model = await anthropic_fn(key, effective, system_prompt, user_prompt)
                else:
                    ok, out, model = await self._call_anthropic(
                        key, effective, system_prompt, user_prompt,
                        usage_sink=usage_sink,
                    )
                    if usage_sink and usage_sink[-1].get("cost_usd") is None:
                        _pricing = await self._provider_pricing(db, season.user_id, "anthropic")
                        if _pricing.get("price_input_per_1m_usd") is not None:
                            usage_sink[-1] = parse_provider_usage(
                                "anthropic", model or effective,
                                {"usage": {
                                    "input_tokens": usage_sink[-1].get("prompt_tokens"),
                                    "output_tokens": usage_sink[-1].get("completion_tokens"),
                                }},
                                pricing=_pricing,
                            )
            elif provider == "openrouter":
                allowed, reason, key = await self.check_openrouter_allowed(db, season.user_id)
                if not allowed or key is None:
                    reasons.append(f"openrouter: {reason}")
                    continue
                if openrouter_fn is not None:
                    ok, out, model = await openrouter_fn(key, system_prompt, user_prompt)
                else:
                    ok, out, model = await self._call_openrouter_free(
                        key,
                        system_prompt,
                        user_prompt,
                        model=candidate["model"] or "openrouter/free",
                        usage_sink=usage_sink,
                    )
            else:
                descriptor = await self.resolve_provider_descriptor(
                    db, season.user_id, provider
                )
                if not descriptor["allowed"]:
                    reasons.append(f"{provider}: {descriptor['reason']}")
                    continue
                effective = candidate["model"] or descriptor["model"]
                if openai_compatible_fn is not None:
                    ok, out, model = await openai_compatible_fn(
                        provider, descriptor["api_key"] or None, effective,
                        system_prompt, user_prompt,
                    )
                else:
                    ok, out, model = await self._call_openai_compatible(
                        provider, descriptor["api_key"] or None, effective,
                        system_prompt, user_prompt, descriptor=descriptor,
                        usage_sink=usage_sink,
                    )
            if ok:
                out = _extract_narrative(out)
            try:
                await self._log_quota_call(
                    db, season.user_id, provider, model, "routine",
                    usage, usage_fn, call_kind, "live",
                    season_id=season.id,
                    usage=_merge_usage_sink(usage_sink, provider, model),
                )
            except Exception:
                await db.rollback()
            if ok and out.strip():
                return True, out.strip(), provider, model
            failure = out or model or "empty response"
            reasons.append(f"{provider}: {failure}")
            if index + 1 < len(chain):
                log_event(
                    logger,
                    "PROVIDER_FALLBACK",
                    "warning",
                    action=action,
                    call_kind=call_kind,
                    from_provider=provider,
                    to_provider=chain[index + 1]["provider"],
                    detail=failure,
                )
        return False, "", "", "; ".join(reasons) or "no provider available"

    async def _provider_pricing(
        self, db: AsyncSession, user_id: str, provider: str
    ) -> dict[str, Any]:
        """User-entered price per 1M tokens from the provider credential."""
        cred = (
            await db.execute(
                select(EncryptedCredential).where(
                    EncryptedCredential.user_id == user_id,
                    EncryptedCredential.provider == provider,
                )
            )
        ).scalar_one_or_none()
        if cred is None:
            return {}
        payload, _decrypt_error = _safe_decrypt_credential(cred, provider)
        return {
            "price_input_per_1m_usd": payload.get("price_input_per_1m_usd"),
            "price_output_per_1m_usd": payload.get("price_output_per_1m_usd"),
        }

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
        season_id: str | None = None,
        usage: dict[str, Any] | None = None,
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
        usage = usage or parse_provider_usage(provider, model_used, {})
        cost_usd = usage.get("cost_usd")
        fx_rate = await usd_czk_rate(db) if cost_usd is not None and cost_usd > 0 else None
        cost_czk = None
        cost_note = str(usage.get("cost_note") or "")
        if cost_usd is not None:
            if cost_usd == 0:
                cost_czk = Decimal("0")
            elif fx_rate is not None:
                cost_czk = (Decimal(cost_usd) * fx_rate).quantize(Decimal("0.000001"))
            else:
                cost_note = (
                    cost_note + " Kurz USD/CZK není v cache, cena v Kč je zatím neznámá."
                ).strip()
        cost_fields = {
            "season_id": season_id,
            "call_kind": call_kind[:32],
            "run_kind": run_kind[:16],
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "cost_usd": cost_usd,
            "cost_czk": cost_czk,
            "fx_usd_czk": fx_rate,
            "cost_source": str(usage.get("cost_source") or "unknown")[:32],
            "cost_note": cost_note,
        }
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
                    **cost_fields,
                )
            )
        else:
            db.add(
                QuotaUsageLog(
                    user_id=user_id,
                    provider=provider,
                    model_used=logged_model[:128],
                    priority=priority,
                    **cost_fields,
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
