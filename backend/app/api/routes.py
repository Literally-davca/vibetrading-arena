from __future__ import annotations

from datetime import date as _date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import delete as sa_delete
from sqlalchemy import update as sa_update
from sqlalchemy import desc, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agy_bridge.bridge import agy_login_manager, get_agy_usage
from app.auth.oidc import get_current_user
from app.db.crypto import decrypt_secret_dict, encrypt_secret_dict
from app.db.models import (
    AccountMode,
    AgentRun,
    ArenaSeason,
    EncryptedCredential,
    MarketCache,
    Monitor,
    Notification,
    OrderAuditLog,
    PendingOrder,
    PollTier,
    PromptProposal,
    PromptVersion,
    QuotaUsageLog,
    QuotaPolicy,
    ScheduledWakeup,
    SeasonFinalEvaluation,
    SeasonStatus,
    SurvivalJournal,
    ThesisEvaluation,
    TradeThesis,
    User,
    UserModelRouting,
    VirtualCashBalance,
    BlacklistInstrument,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.db.session import get_db
from app.evaluator.nightly import (
    export_season_report_csv,
    export_season_report_markdown,
    generate_post_mortem_lessons,
)
from app.evaluator.replay import run_historical_replay
from app.final_evaluation import (
    evaluation_dict,
    evaluation_markdown,
    finish_season,
    get_final_evaluation,
)
from app.agent_economics import (
    daily_summary_sentence,
    detect_anomalies,
    prompt_history,
    proposal_dict,
    season_economy,
    summarize_cost_rows,
)
from app.insights import BENCHMARK_CHOICES, build_diary, build_history, normalize_range
from app.llm_router.router import (
    DEFAULT_PROVIDER_ORDER,
    LOCAL_PROVIDERS,
    MODEL_ACTIONS,
    MODEL_ACTION_IDS,
    OPENAI_COMPATIBLE_PROVIDERS,
    PROVIDER_METADATA,
    LLMRouter,
    is_custom_provider,
    is_known_provider,
    normalize_assignments,
    normalize_model_choice,
    normalize_provider_base_url,
)
from app.market_data.worker import fetch_and_cache_batch
from app.notifications.dispatcher import (
    get_notification_preferences,
    normalize_preferences,
    notify_event,
    preferences_dict,
)
from app.observability import log_event
from app.prompts.builder import ensure_default_prompt_version
from app.rate_limiter.admission import AdmissionController
from app.risk_policy import is_known_risk_appetite, normalize_risk_appetite
from app.scheduler.engine import build_season_hud, run_agent_cycle
from app.t212_guard.catalog import (
    search_t212_catalog,
    starter_whitelist_entries,
    sync_t212_catalog,
    sync_t212_exchanges,
)
from app.t212_guard.guard import T212Guard
from app.ticker_policy import (
    add_blacklist_entry,
    add_tracked_ticker,
    blacklist_keys,
    season_blacklist,
)
from app.t212_guard.reconciler import check_live_position_discrepancies, reconcile_pending_orders

import logging
import secrets

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["arena"])

MAX_AGENTS_PER_USER = 3


def _clean_provider_text(value: Any, *, field: str, allow_spaces: bool = False) -> str:
    """Provider form text: scalars only, no control characters.

    The old ``str(value)`` coercion happily stored lists/dicts as their
    repr and let NUL/newlines through to encryption/PostgreSQL, where
    they surfaced as an unnamed HTTP 500 instead of a form error.
    """
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{field} musí být text")
    text = str(value).strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError(f"{field} nesmí obsahovat řídicí znaky")
    if not allow_spaces and any(ch.isspace() for ch in text):
        raise ValueError(f"{field} nesmí obsahovat mezery")
    return text


def _decrypt_credential_payload(
    cred: EncryptedCredential | None, provider: str
) -> tuple[dict[str, Any], str]:
    """Decrypt one stored credential without letting it break the page.

    A single unreadable record (damaged row, key rotated without
    re-encryption, non-dict payload) used to raise out of
    ``_provider_summaries`` — which create/update called *after* the
    commit — so saving a brand-new provider returned HTTP 500 even
    though it was already stored, and Settings → Model would not load
    at all. Return a named error for that card instead.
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
            user_id=cred.user_id, provider=provider,
            error_type=type(exc).__name__,
        )
        return {}, (
            "Uložený záznam tohoto providera se nepodařilo dešifrovat "
            "(poškozený záznam nebo změněný šifrovací klíč). Zadej údaje "
            "znovu a ulož, nebo providera smaž."
        )


def _encrypt_credential_payload(payload: dict[str, Any]) -> str:
    try:
        return encrypt_secret_dict(payload)
    except Exception as exc:
        log_event(
            logger, "CREDENTIAL_ENCRYPT_FAILED", "error",
            error_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Providera se nepodařilo zašifrovat pro uložení; zkontroluj "
                "ENCRYPTION_KEY na serveru a zkus to znovu."
            ),
        ) from exc


async def _commit_credential(db: AsyncSession, *, action: str) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        log_event(
            logger, "CREDENTIAL_SAVE_CONFLICT", "error",
            action=action, error_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=409,
            detail="Provider se mezitím změnil; obnov stránku a zkus uložení znovu.",
        ) from exc
    except SQLAlchemyError as exc:
        await db.rollback()
        log_event(
            logger, "CREDENTIAL_SAVE_FAILED", "error",
            action=action, error_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Providera se nepodařilo uložit do databáze. Zkus to znovu; "
                "pokud se po obnovení stránky objeví v seznamu, uložení "
                "proběhlo a není třeba ho přidávat podruhé."
            ),
        ) from exc


def _validate_http_url(value: str, *, field: str) -> str:
    """http/https URL with a host and no embedded credentials.

    SSRF protection for actually fetching the URL lives in the fetcher
    (segment A); this only rejects malformed/dangerous shapes at input time.
    """
    v = value.strip()
    if not v or any(ch.isspace() for ch in v) or len(v) > 2048:
        raise ValueError(f"{field} must be a valid URL")
    parsed = urlparse(v)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{field} must be an http(s) URL with a host")
    if parsed.username or parsed.password:
        raise ValueError(f"{field} must not contain embedded credentials")
    return v



def _validate_provider_id(value: Any) -> str:
    provider = str(value or "auto").strip().lower()
    if provider != "auto" and not is_known_provider(provider):
        raise ValueError(f"unknown provider '{provider}'")
    return provider


class CreateSeasonRequest(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    mode: AccountMode = AccountMode.VIRTUAL_OVERRIDE
    duration_days: int = Field(default=30, ge=1, le=365)
    autopilot_enabled: bool = True
    autopilot_reset_cash_on_paper: bool = False
    initial_budget_czk: Decimal = Field(default=Decimal("1000.00"), gt=0, le=Decimal("1000000000"))
    target_benchmark: str = Field(default="^GSPC", min_length=1, max_length=32)
    target_min_return_pct: Decimal = Field(default=Decimal("2.0"), ge=0, le=100)
    max_drawdown_pct: Decimal = Field(default=Decimal("15.0"), gt=0, le=100)
    max_position_pct: Decimal = Field(default=Decimal("50.0"), gt=0, le=100)
    max_sector_pct: Decimal = Field(default=Decimal("60.0"), gt=0, le=100)
    max_currency_pct: Decimal = Field(default=Decimal("80.0"), gt=0, le=100)
    max_risk_per_trade_pct: Decimal = Field(default=Decimal("3.0"), gt=0, le=100)
    min_trade_czk: Decimal = Field(default=Decimal("100.0"), gt=0, le=Decimal("1000000000"))
    max_trades_per_day: int = Field(default=2, ge=0, le=100)
    # Loss budget for the whole season; None = default 20 % of the budget.
    loss_budget_czk: Decimal | None = Field(default=None, ge=0, le=Decimal("1000000000"))
    risk_appetite: Literal["auto", "conservative", "balanced", "aggressive"] = "auto"
    preferred_provider: str = "auto"
    preferred_model: str = Field(default="", max_length=128)
    strategy: Literal["balanced", "dip_buy", "breakout"] = "balanced"
    scanner_enabled: bool = True
    scanner_threshold_pct: Decimal = Field(default=Decimal("2.0"), gt=0, le=50)
    scanner_cooldown_minutes: int = Field(default=60, ge=5, le=1440)
    trailing_enabled: bool = True
    trailing_pct: Decimal = Field(default=Decimal("5.0"), gt=0, le=50)
    trailing_activation_pct: Decimal = Field(default=Decimal("3.0"), ge=0, le=100)
    keep_native_currency_on_sell: bool = True
    rss_feeds: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("preferred_provider", mode="before")
    @classmethod
    def _check_preferred_provider(cls, v: Any) -> Any:
        return _validate_provider_id(v)

    @field_validator("risk_appetite", mode="before")
    @classmethod
    def _normalize_risk_appetite(cls, v: Any) -> Any:
        # Czech spellings are accepted, unknown values still fail Literal.
        return normalize_risk_appetite(v) if is_known_risk_appetite(v) else v

    @model_validator(mode="after")
    def _check_loss_budget(self) -> "CreateSeasonRequest":
        if self.loss_budget_czk is not None and self.loss_budget_czk > self.initial_budget_czk:
            raise ValueError("loss_budget_czk cannot exceed initial_budget_czk")
        return self

    @field_validator("rss_feeds")
    @classmethod
    def _check_rss_feeds(cls, feeds: list[str]) -> list[str]:
        return [_validate_http_url(f, field="rss_feeds entry") for f in feeds]


class WhitelistAddRequest(BaseModel):
    t212_ticker: str = Field(min_length=1, max_length=64)
    yf_ticker: str = Field(min_length=1, max_length=64)
    display_name: str = Field(default="", max_length=128)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    sector: str = Field(default="Unknown", max_length=64)
    quantity_precision: int = Field(default=6, ge=0, le=12)
    # Shares of the user's own holding the bot may sell; never negative.
    unlocked_user_shares: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("1000000000"))

    @field_validator("t212_ticker", "yf_ticker")
    @classmethod
    def _strip_ticker(cls, v: str) -> str:
        v = v.strip()
        if not v or any(ch.isspace() for ch in v):
            raise ValueError("ticker must not be empty or contain whitespace")
        return v

    @field_validator("currency")
    @classmethod
    def _check_currency(cls, v: str) -> str:
        v = v.strip().upper()
        if len(v) != 3 or not v.isalpha():
            raise ValueError("currency must be a 3-letter code")
        return v


class TrackedAddRequest(BaseModel):
    ticker: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="", max_length=500)


class BlacklistAddRequest(BaseModel):
    ticker: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=500)


class _PricingFields(BaseModel):
    """User-entered provider price (USD per 1M tokens) for the real run
    cost. Empty = price unknown, never invented (patch 6)."""

    price_input_per_1m_usd: Decimal | None = Field(default=None, ge=0, le=100000)
    price_output_per_1m_usd: Decimal | None = Field(default=None, ge=0, le=100000)

    @field_validator("price_input_per_1m_usd", "price_output_per_1m_usd", mode="before")
    @classmethod
    def _clean_price(cls, v: Any) -> Any:
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        if isinstance(v, str):
            # Czech form input: "0,048" and "1 000,50" are prices, not
            # validation errors. Normalise to a Decimal string.
            text = "".join(v.split()).replace("\u00a0", "")
            if "," in text and "." in text:
                text = text.replace(".", "").replace(",", ".")
            elif "," in text:
                text = text.replace(",", ".")
            return text
        return v


class _ApiKeyPayload(_PricingFields):
    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(default="", max_length=1024)

    @field_validator("api_key", mode="before")
    @classmethod
    def _strip_key(cls, v: Any) -> str:
        # Empty = keep the stored key (price-only edit); the endpoint
        # names a first save without a key.
        return _clean_provider_text(v, field="api_key")


class _T212CredentialPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(min_length=1, max_length=1024)
    api_secret: str | None = Field(default=None, max_length=1024)

    @field_validator("api_key")
    @classmethod
    def _strip_key(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("api_key must not be empty")
        return v

    @field_validator("api_secret")
    @classmethod
    def _strip_secret(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None


class _AnthropicPayload(_PricingFields):
    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(default="", max_length=1024)
    model: str = Field(default="claude-sonnet-4-5", min_length=1, max_length=128)

    @field_validator("api_key", mode="before")
    @classmethod
    def _clean_key(cls, v: Any) -> str:
        return _clean_provider_text(v, field="api_key")

    @field_validator("model", mode="before")
    @classmethod
    def _clean_model(cls, v: Any) -> str:
        text = _clean_provider_text(v, field="model")
        if not text:
            raise ValueError("model must not be empty")
        return text


class _ApiKeyModelPayload(_PricingFields):
    """OpenAI-compatible providers: api_key + optional model override;
    empty model means the provider default, empty api_key on an already
    configured provider keeps the stored key (model-only edit)."""

    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(default="", max_length=512)
    model: str = Field(default="", max_length=128)

    @field_validator("api_key", mode="before")
    @classmethod
    def _strip_key(cls, v: Any) -> str:
        return _clean_provider_text(v, field="api_key")

    @field_validator("model", mode="before")
    @classmethod
    def _clean_model(cls, v: Any) -> str:
        return _clean_provider_text(v, field="model")


class _DiscordPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    webhook_url: str = Field(min_length=1, max_length=2048)

    @field_validator("webhook_url")
    @classmethod
    def _check_webhook(cls, v: str) -> str:
        v = _validate_http_url(v, field="webhook_url")
        parsed = urlparse(v)
        if parsed.scheme != "https" or parsed.hostname not in (
            "discord.com",
            "discordapp.com",
            "canary.discord.com",
            "ptb.discord.com",
        ):
            raise ValueError("webhook_url must be an https Discord webhook URL")
        return v


class _TelegramPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_token: str = Field(min_length=1, max_length=256)
    chat_id: str = Field(min_length=1, max_length=64)

    @field_validator("bot_token", "chat_id", mode="before")
    @classmethod
    def _coerce_str(cls, v: Any) -> Any:
        return str(v) if isinstance(v, int) else v

    @field_validator("bot_token", "chat_id")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v or any(ch.isspace() for ch in v):
            raise ValueError("value must not be empty or contain whitespace")
        return v



class _LocalProviderPayload(_PricingFields):
    """Ollama / LM Studio: address + model, key optional (usually none)."""

    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(default="", max_length=2048)
    model: str = Field(default="", max_length=128)
    api_key: str = Field(default="", max_length=512)

    @field_validator("base_url", mode="before")
    @classmethod
    def _clean_base_url(cls, v: Any) -> Any:
        text = "" if v is None else str(v).strip()
        return normalize_provider_base_url(text) if text else ""

    @field_validator("model", "api_key", mode="before")
    @classmethod
    def _clean_text(cls, v: Any, info: Any) -> Any:
        return _clean_provider_text(v, field=info.field_name)


class CustomProviderRequest(_PricingFields):
    """One user-defined OpenAI-compatible provider."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=64)
    base_url: str = Field(min_length=1, max_length=2048)
    api_key: str = Field(default="", max_length=512)
    model: str = Field(default="", max_length=128)

    @field_validator("label", "model", "api_key", mode="before")
    @classmethod
    def _clean_text(cls, v: Any, info: Any) -> Any:
        return _clean_provider_text(
            v, field=info.field_name, allow_spaces=info.field_name == "label"
        )

    @field_validator("base_url", mode="before")
    @classmethod
    def _clean_base_url(cls, v: Any) -> Any:
        if v is not None and not isinstance(v, str):
            raise ValueError("base_url musí být text")
        return normalize_provider_base_url(v or "")


class ProviderProbeRequest(BaseModel):
    """List-models / test input; unsaved form values may override stored."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=64)
    base_url: str = Field(default="", max_length=2048)
    api_key: str = Field(default="", max_length=512)
    model: str = Field(default="", max_length=128)

    @field_validator("provider")
    @classmethod
    def _check_provider(cls, v: str) -> str:
        return _validate_provider_id(v)

    @field_validator("label", "api_key", "model", mode="before")
    @classmethod
    def _clean_text(cls, v: Any, info: Any) -> Any:
        return _clean_provider_text(
            v, field=info.field_name, allow_spaces=info.field_name == "label"
        )

    @field_validator("base_url", mode="before")
    @classmethod
    def _clean_base_url(cls, v: Any) -> Any:
        text = "" if v is None else str(v).strip()
        return normalize_provider_base_url(text) if text else ""

# Typed credential payloads per provider — no arbitrary dicts are stored.
CREDENTIAL_PAYLOAD_MODELS: dict[str, type[BaseModel]] = {
    "t212_demo": _T212CredentialPayload,
    "t212_live": _T212CredentialPayload,
    "anthropic": _AnthropicPayload,
    "openrouter": _ApiKeyPayload,
    **{
        provider: _ApiKeyModelPayload
        for provider in OPENAI_COMPATIBLE_PROVIDERS
        if provider not in LOCAL_PROVIDERS
    },
    **{provider: _LocalProviderPayload for provider in LOCAL_PROVIDERS},
    "discord": _DiscordPayload,
    "telegram": _TelegramPayload,
}


class CredentialUpsertRequest(BaseModel):
    provider: str
    payload: dict[str, Any]

    @field_validator("provider")
    @classmethod
    def _check_provider(cls, v: str) -> str:
        provider = str(v or "").strip().lower()
        if provider not in CREDENTIAL_PAYLOAD_MODELS:
            raise ValueError(f"unsupported credential provider '{provider}'")
        return provider

    @model_validator(mode="after")
    def _validate_payload(self) -> "CredentialUpsertRequest":
        model = CREDENTIAL_PAYLOAD_MODELS[self.provider]
        try:
            typed = model.model_validate(self.payload)
        except ValidationError as exc:
            raise ValueError(
                f"Invalid payload for provider '{self.provider}': "
                + "; ".join(
                    f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
                )
            ) from exc
        self.payload = typed.model_dump(mode="json", exclude_none=True)
        return self


class QuotaPolicyUpdateRequest(BaseModel):
    floor_5h_pct: Decimal = Field(default=Decimal("40.0"), ge=0, le=100)
    floor_weekly_pct: Decimal = Field(default=Decimal("30.0"), ge=0, le=100)
    bot_cap_5h_pct: Decimal = Field(default=Decimal("25.0"), ge=0, le=100)
    bot_cap_weekly_pct: Decimal = Field(default=Decimal("35.0"), ge=0, le=100)
    openrouter_daily_limit: int = Field(default=50, ge=0, le=100000)
    openrouter_urgent_reserve: int = Field(default=10, ge=0, le=100000)
    critical_fallback_mode: Literal["FALLBACK", "DEFER"] = "FALLBACK"

    @model_validator(mode="after")
    def _reserve_within_limit(self) -> "QuotaPolicyUpdateRequest":
        if self.openrouter_urgent_reserve > self.openrouter_daily_limit:
            raise ValueError("openrouter_urgent_reserve must not exceed openrouter_daily_limit")
        return self


class AgyCodeSubmitRequest(BaseModel):
    code: str = Field(min_length=1, max_length=512)


class PromptVersionCreateRequest(BaseModel):
    version_tag: str = Field(
        min_length=2, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
    )
    system_prompt: str = Field(min_length=10, max_length=20000)
    bootstrap_prompt: str = Field(min_length=10, max_length=20000)
    devil_advocate_prompt: str = Field(min_length=10, max_length=20000)


class ReplayRequest(BaseModel):
    yf_ticker: str = Field(min_length=1, max_length=64)
    lookback_days: int = Field(default=30, ge=7, le=180)
    max_llm_calls: int = Field(default=5, ge=1, le=15)
    prompt_version_tag: str | None = Field(default=None, max_length=64)


async def _get_user_season(db: AsyncSession, user: User, season_id: str) -> ArenaSeason:
    res = await db.execute(
        select(ArenaSeason).where(ArenaSeason.id == season_id, ArenaSeason.user_id == user.id)
    )
    season = res.scalar_one_or_none()
    if season is None:
        raise HTTPException(status_code=404, detail="Season not found")
    return season


@router.get("/seasons")
async def list_seasons(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(
        select(ArenaSeason)
        .where(ArenaSeason.user_id == user.id)
        .order_by(desc(ArenaSeason.created_at))
    )
    seasons = res.scalars().all()
    return [await build_season_hud(db, s) for s in seasons]


@router.post("/seasons")
async def create_season(
    req: CreateSeasonRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Up to MAX_AGENTS_PER_USER live agents (active/paused seasons) per
    # user, so agents can compete with the same budget/tracked tickers but a
    # different model/risk. Rollover completes the old season first, so it
    # does not trip this limit; cash/positions move, never copy.
    live_count = int(
        (
            await db.execute(
                select(func.count(ArenaSeason.id)).where(
                    ArenaSeason.user_id == user.id,
                    ArenaSeason.status.in_(
                        [SeasonStatus.ACTIVE.value, SeasonStatus.PAUSED.value]
                    ),
                )
            )
        ).scalar()
        or 0
    )
    if live_count >= MAX_AGENTS_PER_USER:
        raise HTTPException(
            status_code=409,
            detail=f"Maximum {MAX_AGENTS_PER_USER} active agents per user; finish one before creating another",
        )
    pv = await ensure_default_prompt_version(db)
    now = utcnow()
    season = ArenaSeason(
        user_id=user.id,
        name=req.name,
        season_number=1,
        mode=req.mode.value,
        autopilot_enabled=req.autopilot_enabled,
        autopilot_reset_cash_on_paper=req.autopilot_reset_cash_on_paper,
        duration_days=req.duration_days,
        started_at=now,
        ends_at=now + timedelta(days=req.duration_days),
        initial_budget_czk=req.initial_budget_czk,
        target_benchmark=req.target_benchmark,
        target_min_return_pct=req.target_min_return_pct,
        max_drawdown_pct=req.max_drawdown_pct,
        max_position_pct=req.max_position_pct,
        max_sector_pct=req.max_sector_pct,
        max_currency_pct=req.max_currency_pct,
        max_risk_per_trade_pct=req.max_risk_per_trade_pct,
        min_trade_czk=req.min_trade_czk,
        max_trades_per_day=req.max_trades_per_day,
        loss_budget_czk=req.loss_budget_czk,
        risk_appetite=req.risk_appetite,
        preferred_provider=req.preferred_provider,
        preferred_model=req.preferred_model.strip(),
        strategy=req.strategy,
        scanner_enabled=req.scanner_enabled,
        scanner_threshold_pct=req.scanner_threshold_pct,
        scanner_cooldown_minutes=req.scanner_cooldown_minutes,
        trailing_enabled=req.trailing_enabled,
        trailing_pct=req.trailing_pct,
        trailing_activation_pct=req.trailing_activation_pct,
        keep_native_currency_on_sell=req.keep_native_currency_on_sell,
        prompt_version_id=pv.id,
        rss_feeds=req.rss_feeds,
    )
    db.add(season)
    await db.flush()
    db.add(
        VirtualCashBalance(
            season_id=season.id,
            currency="CZK",
            amount=req.initial_budget_czk,
            reserved_amount=Decimal("0"),
        )
    )
    # Seed starter tracked tickers so a new arena has snapshots at once.
    # Anything not blacklisted may be added later by user or agent.
    for entry in starter_whitelist_entries():
        db.add(WhitelistInstrument(
            season_id=season.id, added_by="starter",
            add_reason="Startovní sada sledovaných tickerů.", **entry,
        ))
    await db.commit()
    await db.refresh(season)
    return await build_season_hud(db, season)


class RiskSettingsRequest(BaseModel):
    """Partial update; omitted fields stay unchanged.

    ``loss_budget_czk: null`` cannot be distinguished from omitted here, so
    resetting to the 20 % default is done by sending the explicit amount.
    """

    loss_budget_czk: Decimal | None = Field(default=None, ge=0, le=Decimal("1000000000"))
    risk_appetite: Literal["auto", "conservative", "balanced", "aggressive"] | None = None
    strategy: Literal["balanced", "dip_buy", "breakout"] | None = None
    scanner_enabled: bool | None = None
    scanner_threshold_pct: Decimal | None = Field(default=None, gt=0, le=50)
    scanner_cooldown_minutes: int | None = Field(default=None, ge=5, le=1440)
    trailing_enabled: bool | None = None
    trailing_pct: Decimal | None = Field(default=None, gt=0, le=50)
    trailing_activation_pct: Decimal | None = Field(default=None, ge=0, le=100)

    @field_validator("risk_appetite", mode="before")
    @classmethod
    def _normalize_risk_appetite(cls, v: Any) -> Any:
        return normalize_risk_appetite(v) if is_known_risk_appetite(v) else v

    @model_validator(mode="after")
    def _check_not_empty(self) -> "RiskSettingsRequest":
        if all(
            getattr(self, f) is None
            for f in ("loss_budget_czk", "risk_appetite", "strategy", "scanner_enabled",
                      "scanner_threshold_pct", "scanner_cooldown_minutes",
                      "trailing_enabled", "trailing_pct", "trailing_activation_pct")
        ):
            raise ValueError("Provide at least one risk/strategy setting")
        return self


@router.patch("/seasons/{season_id}/risk-settings")
async def update_risk_settings(
    season_id: str,
    req: RiskSettingsRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    if req.loss_budget_czk is not None:
        if req.loss_budget_czk > Decimal(season.initial_budget_czk):
            raise HTTPException(
                status_code=422,
                detail="loss_budget_czk cannot exceed the season initial_budget_czk",
            )
        season.loss_budget_czk = req.loss_budget_czk
    if req.risk_appetite is not None:
        season.risk_appetite = req.risk_appetite
    for field in ("strategy", "scanner_enabled", "scanner_threshold_pct",
                  "scanner_cooldown_minutes", "trailing_enabled", "trailing_pct",
                  "trailing_activation_pct"):
        value = getattr(req, field)
        if value is not None:
            setattr(season, field, value)
    await db.commit()
    await db.refresh(season)
    return await build_season_hud(db, season)


@router.post("/seasons/{season_id}/autopilot")
async def toggle_autopilot(
    season_id: str,
    enabled: bool = Query(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    if enabled and season.status in (
        SeasonStatus.COMPLETED.value,
        SeasonStatus.KILL_SWITCHED.value,
    ):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot enable autopilot on a {season.status} season",
        )
    season.autopilot_enabled = enabled
    await db.commit()
    return {"season_id": season.id, "autopilot_enabled": season.autopilot_enabled}


async def _reactivate_auto_sl_tp_monitors(db: AsyncSession, season: ArenaSeason) -> int:
    """Ensure every open position with SL/TP has an active auto_sl/auto_tp monitor.

    Monitors deactivated by an older emergency-pause (or a split breaker)
    are reactivated with the position's current threshold; missing ones are
    created. Returns how many monitors were (re)activated/created.
    """
    positions = (
        await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.quantity > 0,
            )
        )
    ).scalars().all()
    touched = 0
    for pos in positions:
        for condition, threshold in (
            ("auto_sl", pos.stop_loss),
            ("auto_tp", pos.take_profit),
        ):
            if threshold is None:
                continue
            mon = (
                await db.execute(
                    select(Monitor)
                    .where(
                        Monitor.season_id == season.id,
                        Monitor.t212_ticker == pos.t212_ticker,
                        Monitor.condition == condition,
                    )
                    .order_by(desc(Monitor.created_at))
                )
            ).scalars().first()
            if mon is None:
                db.add(
                    Monitor(
                        user_id=season.user_id,
                        season_id=season.id,
                        t212_ticker=pos.t212_ticker,
                        yf_ticker=pos.yf_ticker,
                        condition=condition,
                        threshold=threshold,
                        poll_tier=PollTier.FAST.value,
                        cooldown_minutes=5,
                        expires_at=season.ends_at,
                        reason=f"Deterministic 0-token {condition} (restored on unpause)",
                        is_active=True,
                    )
                )
                touched += 1
            elif not mon.is_active:
                mon.is_active = True
                mon.threshold = threshold
                mon.expires_at = season.ends_at
                touched += 1
    return touched


@router.post("/seasons/{season_id}/emergency-pause")
async def emergency_pause(
    season_id: str,
    paused: bool = Query(default=True),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    if paused:
        if season.status == SeasonStatus.PAUSED.value:
            return {"season_id": season.id, "status": season.status}
        if season.status != SeasonStatus.ACTIVE.value:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot pause a {season.status} season",
            )
        season.status = SeasonStatus.PAUSED.value
        # Monitors are deliberately NOT deactivated: the scheduler already
        # skips paused seasons, so SL/TP (and price) monitors stay armed and
        # simply resume on unpause instead of being lost forever.
    else:
        # Unpause must never resurrect a completed / kill-switched season.
        if season.status != SeasonStatus.PAUSED.value:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot unpause a season in status {season.status}; only a paused season can be resumed",
            )
        season.status = SeasonStatus.ACTIVE.value
        # Belt and braces for monitors an older pause switched off.
        await _reactivate_auto_sl_tp_monitors(db, season)
    await db.commit()
    return {"season_id": season.id, "status": season.status}


class FinishSeasonRequest(BaseModel):
    confirm: bool = False
    reason: str = Field(default="", max_length=500)


@router.post("/seasons/{season_id}/finish")
async def finish_season_early(
    season_id: str,
    req: FinishSeasonRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """End the agent early and store its structured final evaluation.

    Positions and cash stay untouched; the agent simply stops trading.
    The same evaluation is created automatically at period end.
    """
    season = await _get_user_season(db, user, season_id)
    existing = await get_final_evaluation(db, season.id)
    if existing is not None:
        return {"season_id": season.id, "status": season.status,
                "evaluation": evaluation_dict(existing)}
    if not req.confirm:
        raise HTTPException(
            status_code=400,
            detail="Předčasné ukončení vyžaduje potvrzení (confirm=true).",
        )
    if season.status not in (
        SeasonStatus.ACTIVE.value,
        SeasonStatus.PAUSED.value,
        SeasonStatus.KILL_SWITCHED.value,
    ):
        raise HTTPException(
            status_code=409, detail=f"Cannot finish a {season.status} season"
        )
    evaluation = await finish_season(
        db, season, trigger="early", reason=req.reason.strip()
    )
    await db.commit()
    return {"season_id": season.id, "status": season.status,
            "evaluation": evaluation_dict(evaluation)}


@router.get("/seasons/{season_id}/final-evaluation")
async def get_season_final_evaluation(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    evaluation = await get_final_evaluation(db, season.id)
    return {
        "season_id": season.id,
        "status": season.status,
        "evaluation": evaluation_dict(evaluation) if evaluation else None,
    }


@router.get("/seasons/{season_id}/final-evaluation/export")
async def export_final_evaluation(
    season_id: str,
    format: str = Query(default="md", pattern="^(md|json)$"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    evaluation = await get_final_evaluation(db, season.id)
    if evaluation is None:
        raise HTTPException(status_code=404, detail="Závěrečné vyhodnocení zatím neexistuje.")
    if format == "json":
        import json as _json

        return PlainTextResponse(
            content=_json.dumps(evaluation_dict(evaluation), ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="season_{season.season_number}_final_evaluation.json"'
            },
        )
    return PlainTextResponse(
        content=evaluation_markdown(season, evaluation),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="season_{season.season_number}_final_evaluation.md"'
        },
    )


@router.delete("/seasons/{season_id}")
async def delete_season(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    # Dependent rows without ON DELETE CASCADE must go first (FK order).
    thesis_ids = select(TradeThesis.id).where(TradeThesis.season_id == season.id)
    await db.execute(
        sa_delete(ThesisEvaluation).where(ThesisEvaluation.thesis_id.in_(thesis_ids))
    )
    for model in (
        TradeThesis,
        Monitor,
        ScheduledWakeup,
        PendingOrder,
        SurvivalJournal,
        OrderAuditLog,
        SeasonFinalEvaluation,
    ):
        await db.execute(sa_delete(model).where(model.season_id == season.id))
    # Tracked/blacklist/cash/positions cascade via ORM relationships.
    await db.delete(season)
    await db.commit()
    return {"status": "deleted", "id": season_id}


@router.delete("/seasons/{season_id}/monitors/{monitor_id}")
async def delete_monitor(
    season_id: str,
    monitor_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    mon = (
        await db.execute(
            select(Monitor).where(
                Monitor.id == monitor_id,
                Monitor.season_id == season.id,
                Monitor.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if mon is None:
        raise HTTPException(status_code=404, detail="Monitor not found")
    await db.delete(mon)
    await db.commit()
    return {"status": "deleted", "id": monitor_id}


# A wakeup the user may still change: waiting its turn (pending) or waiting
# out a quota deferral (deferred). Running/executed/superseded/cancelled
# checks are history and must not be rewritten under the scheduler.
EDITABLE_WAKEUP_STATUSES = ("pending", "deferred")


class WakeupUpdateRequest(BaseModel):
    """Partial edit of a scheduled check; omitted fields stay unchanged.

    ``focus: ""`` clears the focus (distinguished from omitted via
    ``model_fields_set``). ``run_at_utc`` must be in the future; a naive
    timestamp is read as UTC, matching how wakeups are stored.
    """

    focus: str | None = Field(default=None, max_length=1000)
    context_note: str | None = Field(default=None, max_length=2000)
    priority: Literal["routine", "critical"] | None = None
    run_at_utc: datetime | None = None

    @field_validator("focus", "context_note", mode="before")
    @classmethod
    def _strip_text(cls, v: Any) -> Any:
        return v.strip() if isinstance(v, str) else v

    @field_validator("priority", mode="before")
    @classmethod
    def _normalize_priority(cls, v: Any) -> Any:
        if isinstance(v, str):
            lowered = v.strip().lower()
            aliases = {
                "routine": "routine",
                "běžná": "routine",
                "bezna": "routine",
                "normal": "routine",
                "critical": "critical",
                "kritická": "critical",
                "kriticka": "critical",
                "urgent": "critical",
            }
            return aliases.get(lowered, v)
        return v

    @model_validator(mode="after")
    def _check_not_empty_and_future(self) -> "WakeupUpdateRequest":
        if not self.model_fields_set:
            raise ValueError("Provide focus, context_note, priority and/or run_at_utc")
        if "run_at_utc" in self.model_fields_set:
            if self.run_at_utc is None:
                raise ValueError("run_at_utc cannot be null")
            run_at = self.run_at_utc
            if run_at.tzinfo is None:
                run_at = run_at.replace(tzinfo=timezone.utc)
            self.run_at_utc = run_at.astimezone(timezone.utc)
            if self.run_at_utc <= utcnow():
                raise ValueError("run_at_utc must be in the future")
        return self


def _wakeup_dict(w: ScheduledWakeup) -> dict[str, Any]:
    run_at = w.run_at_utc if w.run_at_utc.tzinfo else w.run_at_utc.replace(tzinfo=timezone.utc)
    return {
        "id": w.id,
        "run_at_utc": run_at.isoformat(),
        "priority": w.priority,
        "status": w.status,
        "focus": w.focus,
        "context_note": w.context_note,
        "overdue_seconds": max(0, int((utcnow() - run_at).total_seconds())),
        "last_attempt_at": w.last_attempt_at.isoformat() if w.last_attempt_at else None,
        "editable": w.status in EDITABLE_WAKEUP_STATUSES,
    }


async def _get_owned_wakeup(
    db: AsyncSession, user: User, season: ArenaSeason, wakeup_id: str
) -> ScheduledWakeup:
    wakeup = (
        await db.execute(
            select(ScheduledWakeup).where(
                ScheduledWakeup.id == wakeup_id,
                ScheduledWakeup.season_id == season.id,
                ScheduledWakeup.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if wakeup is None:
        # Same answer for another user's/season's wakeup as for a missing
        # one: existence across accounts is not disclosed.
        raise HTTPException(status_code=404, detail="Scheduled check not found")
    return wakeup


def _audit_wakeup_change(
    db: AsyncSession, user: User, season: ArenaSeason, *, status_code: str, detail: str
) -> None:
    db.add(
        OrderAuditLog(
            user_id=user.id,
            season_id=season.id,
            action="WAKEUP",
            status_code=status_code,
            detail=detail[:2000],
        )
    )


@router.patch("/seasons/{season_id}/wakeups/{wakeup_id}")
async def update_wakeup(
    season_id: str,
    wakeup_id: str,
    req: WakeupUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    wakeup = await _get_owned_wakeup(db, user, season, wakeup_id)
    if wakeup.status not in EDITABLE_WAKEUP_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Scheduled check is {wakeup.status} and can no longer be edited; "
                "only a pending check can be changed"
            ),
        )
    changes: dict[str, Any] = {}
    described: list[str] = []
    if "focus" in req.model_fields_set and (req.focus or "") != wakeup.focus:
        changes["focus"] = req.focus or ""
        described.append(f"focus: {wakeup.focus!r} -> {changes['focus']!r}")
    if "context_note" in req.model_fields_set and (req.context_note or "") != wakeup.context_note:
        changes["context_note"] = req.context_note or ""
        described.append("context_note updated")
    if "priority" in req.model_fields_set and req.priority != wakeup.priority:
        changes["priority"] = req.priority
        described.append(f"priority: {wakeup.priority} -> {req.priority}")
    if "run_at_utc" in req.model_fields_set and req.run_at_utc is not None:
        current = (
            wakeup.run_at_utc
            if wakeup.run_at_utc.tzinfo
            else wakeup.run_at_utc.replace(tzinfo=timezone.utc)
        )
        if req.run_at_utc != current:
            changes["run_at_utc"] = req.run_at_utc
            described.append(
                f"run_at_utc: {current.isoformat()} -> {req.run_at_utc.isoformat()}"
            )
    if not changes:
        return {"status": "unchanged", "wakeup": _wakeup_dict(wakeup)}
    # Conditional update: if the scheduler claimed the wakeup (running)
    # between the read above and here, rowcount is 0 and nothing changes.
    result = await db.execute(
        sa_update(ScheduledWakeup)
        .where(
            ScheduledWakeup.id == wakeup.id,
            ScheduledWakeup.status.in_(EDITABLE_WAKEUP_STATUSES),
        )
        .values(**changes)
    )
    if result.rowcount != 1:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Scheduled check just started or finished and can no longer be edited",
        )
    _audit_wakeup_change(
        db,
        user,
        season,
        status_code="WAKEUP_UPDATED",
        detail=f"User edited scheduled check {wakeup.id}: " + "; ".join(described),
    )
    await db.commit()
    await db.refresh(wakeup)
    log_event(
        logger,
        "WAKEUP_UPDATED",
        season_id=season.id,
        wakeup_id=wakeup.id,
        changed_fields=sorted(changes),
        focus=wakeup.focus or None,
        run_at_utc=wakeup.run_at_utc.isoformat(),
        priority=wakeup.priority,
    )
    return {"status": "updated", "wakeup": _wakeup_dict(wakeup)}


@router.post("/seasons/{season_id}/wakeups/{wakeup_id}/cancel")
async def cancel_wakeup(
    season_id: str,
    wakeup_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    wakeup = await _get_owned_wakeup(db, user, season, wakeup_id)
    if wakeup.status == "cancelled":
        # Idempotent: cancelling twice is the same outcome, not an error.
        return {"status": "cancelled", "wakeup": _wakeup_dict(wakeup)}
    if wakeup.status not in EDITABLE_WAKEUP_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Scheduled check is {wakeup.status} and can no longer be cancelled; "
                "only a pending check can be cancelled"
            ),
        )
    result = await db.execute(
        sa_update(ScheduledWakeup)
        .where(
            ScheduledWakeup.id == wakeup.id,
            ScheduledWakeup.status.in_(EDITABLE_WAKEUP_STATUSES),
        )
        .values(status="cancelled")
    )
    if result.rowcount != 1:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Scheduled check just started or finished and can no longer be cancelled",
        )
    _audit_wakeup_change(
        db,
        user,
        season,
        status_code="WAKEUP_CANCELLED",
        detail=(
            f"User cancelled scheduled check {wakeup.id} "
            f"(was {wakeup.status}, run_at_utc={wakeup.run_at_utc.isoformat()}, "
            f"focus={wakeup.focus!r})"
        ),
    )
    await db.commit()
    await db.refresh(wakeup)
    log_event(
        logger,
        "WAKEUP_CANCELLED",
        season_id=season.id,
        wakeup_id=wakeup.id,
        focus=wakeup.focus or None,
        run_at_utc=wakeup.run_at_utc.isoformat(),
    )
    return {"status": "cancelled", "wakeup": _wakeup_dict(wakeup)}


@router.post("/seasons/{season_id}/dry-run")
async def trigger_dry_run(
    season_id: str,
    is_bootstrap: bool = Query(default=False),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    return await run_agent_cycle(
        db=db,
        season=season,
        is_bootstrap=is_bootstrap,
        dry_run=True,
        trigger_reason="manual_dry_run",
    )


@router.get("/seasons/{season_id}/whitelist")
async def list_whitelist(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    res = await db.execute(
        select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
    )
    return [
        {
            "id": w.id,
            "t212_ticker": w.t212_ticker,
            "yf_ticker": w.yf_ticker,
            "display_name": w.display_name,
            "currency": w.currency,
            "sector": w.sector,
            "unlocked_user_shares": str(w.unlocked_user_shares),
            "is_ticker_halted": w.is_ticker_halted,
            "halt_reason": w.halt_reason,
            "added_by": getattr(w, "added_by", "user") or "user",
            "add_reason": getattr(w, "add_reason", "") or "",
            "created_at": w.created_at.isoformat() if getattr(w, "created_at", None) else None,
        }
        for w in res.scalars().all()
    ]


@router.get("/seasons/{season_id}/tracked")
async def list_tracked(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await list_whitelist(season_id, user=user, db=db)


@router.post("/seasons/{season_id}/tracked")
async def add_tracked(
    season_id: str,
    req: TrackedAddRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Add a tracked ticker after T212 catalog + price verification."""
    season = await _get_user_season(db, user, season_id)
    result = await add_tracked_ticker(
        db, season, req.ticker, added_by="user", reason=req.reason
    )
    if not result.ok:
        await db.rollback()
        raise HTTPException(status_code=422, detail=result.detail)
    await db.commit()
    return result.as_dict()


@router.get("/seasons/{season_id}/blacklist")
async def list_blacklist(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    entries = await season_blacklist(db, season.id)
    return [
        {
            "id": e.id,
            "t212_ticker": e.t212_ticker,
            "yf_ticker": e.yf_ticker,
            "display_name": e.display_name,
            "reason": e.reason,
            "added_by": e.added_by,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in entries
    ]


@router.post("/seasons/{season_id}/blacklist")
async def add_blacklist(
    season_id: str,
    req: BlacklistAddRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    result = await add_blacklist_entry(
        db, season, req.ticker, reason=req.reason, added_by="user"
    )
    if not result.ok:
        await db.rollback()
        raise HTTPException(status_code=422, detail=result.detail)
    await db.commit()
    return result.as_dict()


@router.delete("/seasons/{season_id}/blacklist/{entry_id}")
async def delete_blacklist(
    season_id: str,
    entry_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Only the user removes blacklist entries; the agent has no such path."""
    season = await _get_user_season(db, user, season_id)
    entry = (
        await db.execute(
            select(BlacklistInstrument).where(
                BlacklistInstrument.id == entry_id,
                BlacklistInstrument.season_id == season.id,
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        raise HTTPException(status_code=404, detail="Blacklist entry not found")
    await db.delete(entry)
    await db.commit()
    return {"status": "deleted", "id": entry_id}


@router.post("/seasons/{season_id}/whitelist")
async def add_whitelist_instrument(
    season_id: str,
    req: WhitelistAddRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    bl_t212, bl_yf = blacklist_keys(await season_blacklist(db, season.id))
    if req.t212_ticker.upper() in bl_t212 or req.yf_ticker.upper() in bl_yf:
        raise HTTPException(
            status_code=422,
            detail=f"Ticker '{req.t212_ticker}' je na blacklistu arény; sledování je zakázané.",
        )
    existing = (
        await db.execute(
            select(WhitelistInstrument).where(
                WhitelistInstrument.season_id == season.id,
                WhitelistInstrument.t212_ticker == req.t212_ticker,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Ticker '{req.t212_ticker}' už aréna sleduje",
        )
    inst = WhitelistInstrument(
        season_id=season.id,
        t212_ticker=req.t212_ticker,
        yf_ticker=req.yf_ticker,
        display_name=req.display_name or req.yf_ticker,
        currency=req.currency.upper(),
        sector=req.sector,
        quantity_precision=req.quantity_precision,
        unlocked_user_shares=req.unlocked_user_shares,
    )
    db.add(inst)
    await db.commit()
    return {"id": inst.id, "t212_ticker": inst.t212_ticker, "yf_ticker": inst.yf_ticker}


@router.post("/seasons/{season_id}/whitelist/starter")
async def add_starter_whitelist(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Add the starter tracked set. Idempotent; blacklisted tickers are skipped."""
    season = await _get_user_season(db, user, season_id)
    existing = {
        w.t212_ticker
        for w in (
            await db.execute(
                select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
            )
        ).scalars().all()
    }
    bl_t212, bl_yf = blacklist_keys(await season_blacklist(db, season.id))
    added = []
    for entry in starter_whitelist_entries():
        if entry["t212_ticker"] in existing:
            continue
        if entry["t212_ticker"].upper() in bl_t212 or entry["yf_ticker"].upper() in bl_yf:
            continue
        db.add(WhitelistInstrument(
            season_id=season.id, added_by="starter",
            add_reason="Startovní sada sledovaných tickerů.", **entry,
        ))
        added.append(entry["t212_ticker"])
    await db.commit()
    # Warm the cache now so the next agent cycle has snapshots immediately
    # instead of waiting for the scheduler's minute tick.
    tickers = [e["yf_ticker"] for e in starter_whitelist_entries()]
    updated = await fetch_and_cache_batch(db, tickers, refresh_daily=True)
    return {"added": added, "priced": sorted(updated)}


@router.delete("/seasons/{season_id}/whitelist/{instrument_id}")
async def delete_whitelist_instrument(
    season_id: str,
    instrument_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    res = await db.execute(
        select(WhitelistInstrument).where(
            WhitelistInstrument.id == instrument_id,
            WhitelistInstrument.season_id == season.id,
        )
    )
    inst = res.scalar_one_or_none()
    if inst is None:
        raise HTTPException(status_code=404, detail="Tracked instrument not found")
    held = (
        await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.t212_ticker == inst.t212_ticker,
                VirtualPosition.quantity > 0,
            )
        )
    ).scalar_one_or_none()
    if held is not None or inst.unlocked_user_shares:
        raise HTTPException(
            status_code=409,
            detail="Ticker má otevřenou pozici nebo odemčené akcie; sledování nejde odebrat, dokud pozice běží (SL/TP ochrana).",
        )
    await db.delete(inst)
    await db.commit()
    return {"status": "deleted", "id": instrument_id}


@router.post("/seasons/{season_id}/whitelist/{instrument_id}/unhalt")
async def unhalt_whitelist_instrument(
    season_id: str,
    instrument_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    res = await db.execute(
        select(WhitelistInstrument).where(
            WhitelistInstrument.id == instrument_id,
            WhitelistInstrument.season_id == season.id,
        )
    )
    inst = res.scalar_one_or_none()
    if inst is None:
        raise HTTPException(status_code=404, detail="Tracked instrument not found")
    inst.is_ticker_halted = False
    inst.halt_reason = None
    await db.commit()
    return {"status": "unhalted", "id": instrument_id, "t212_ticker": inst.t212_ticker}


@router.get("/t212/catalog")
async def get_t212_catalog(
    q: str = Query(default=""),
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await search_t212_catalog(db, q, limit=limit)


@router.post("/t212/catalog/sync")
async def trigger_t212_catalog_sync(
    force: bool = Query(default=True),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # The catalog is global/shared: only a user who actually connected T212
    # credentials may refresh it, and a user without credentials must never
    # overwrite the real catalog with the built-in starter catalog.
    has_cred = (
        await db.execute(
            select(EncryptedCredential.id).where(
                EncryptedCredential.user_id == user.id,
                EncryptedCredential.provider.in_(["t212_demo", "t212_live"]),
            )
        )
    ).first()
    if has_cred is None:
        raise HTTPException(
            status_code=403,
            detail="Connect Trading 212 credentials before refreshing the shared catalog",
        )
    try:
        client = await T212Guard()._get_t212_client(db, user.id)
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="Stored Trading 212 credentials do not match the configured environment",
        ) from exc
    try:
        inst_count = await sync_t212_catalog(db, client=client, force=force)
        ex_count = await sync_t212_exchanges(db, client=client)
    except Exception as exc:
        await db.rollback()
        logger.warning("T212 catalog sync failed: %s", exc)
        raise HTTPException(
            status_code=502,
            detail=(
                "Trading 212 catalog sync failed (check the stored API key/secret "
                f"and demo/live environment): {str(exc)[:200]}"
            ),
        ) from exc
    return {"status": "synced", "instruments": inst_count, "exchanges": ex_count}


@router.post("/seasons/{season_id}/reconcile")
async def manual_reconcile_season(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    orders_summary = await reconcile_pending_orders(db, season)
    halted_tickers = await check_live_position_discrepancies(db, season)
    return {"orders": orders_summary, "halted_tickers": halted_tickers}


@router.post("/market/test-ticker")
async def test_yfinance_ticker(
    yf_ticker: str = Query(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    updated = await fetch_and_cache_batch(db, [yf_ticker], refresh_daily=True)
    row = updated.get(yf_ticker)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Ticker {yf_ticker} could not be fetched from yfinance")
    return {
        "yf_ticker": row.yf_ticker,
        "price": str(row.price),
        "currency": row.currency,
        "rsi_14": str(row.rsi_14) if row.rsi_14 is not None else None,
        "atr_14": str(row.atr_14) if row.atr_14 is not None else None,
    }


@router.get("/seasons/{season_id}/monitors")
async def get_monitors_and_budgets(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    mon_res = await db.execute(
        select(Monitor).where(Monitor.season_id == season.id, Monitor.is_active.is_(True))
    )
    wu_res = await db.execute(
        select(ScheduledWakeup)
        .where(
            ScheduledWakeup.season_id == season.id,
            ScheduledWakeup.status.in_(["pending", "deferred", "running"]),
        )
        .order_by(ScheduledWakeup.run_at_utc.asc())
    )
    budgets = await AdmissionController().get_budget_overview(db, user.id)
    return {
        "budgets": budgets,
        "monitors": [
            {
                "id": m.id,
                "t212_ticker": m.t212_ticker,
                "yf_ticker": m.yf_ticker,
                "condition": m.condition,
                "threshold": str(m.threshold),
                "poll_tier": m.poll_tier,
                "cooldown_minutes": m.cooldown_minutes,
                "expires_at": m.expires_at.isoformat(),
                "reason": m.reason,
            }
            for m in mon_res.scalars().all()
        ],
        "wakeups": [_wakeup_dict(w) for w in wu_res.scalars().all()],
    }


@router.get("/seasons/{season_id}/journal")
async def get_journal_and_audit(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    j_res = await db.execute(
        select(SurvivalJournal)
        .where(SurvivalJournal.season_id == season.id)
        .order_by(desc(SurvivalJournal.created_at))
        .limit(50)
    )
    a_res = await db.execute(
        select(OrderAuditLog)
        .where(OrderAuditLog.season_id == season.id)
        .order_by(desc(OrderAuditLog.created_at))
        .limit(100)
    )
    return {
        "journal": [
            {
                "id": j.id,
                "entry_type": j.entry_type,
                "summary": j.summary,
                "hud_snapshot": j.hud_snapshot,
                "created_at": j.created_at.isoformat(),
            }
            for j in j_res.scalars().all()
        ],
        "audit_log": [
            {
                "id": a.id,
                "action": a.action,
                "t212_ticker": a.t212_ticker,
                "quantity": str(a.quantity) if a.quantity is not None else None,
                "fill_price": str(a.fill_price) if a.fill_price is not None else None,
                "currency": a.currency,
                "fx_fee_czk": str(a.fx_fee_czk) if a.fx_fee_czk is not None else None,
                "status_code": a.status_code,
                "detail": a.detail,
                "created_at": a.created_at.isoformat(),
            }
            for a in a_res.scalars().all()
        ],
    }


@router.get("/seasons/{season_id}/evaluations")
async def get_evaluations(
    season_id: str,
    provider: str | None = None,
    model_used: str | None = None,
    prompt_version: str | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    q = (
        select(TradeThesis, ThesisEvaluation)
        .outerjoin(ThesisEvaluation, ThesisEvaluation.thesis_id == TradeThesis.id)
        .where(TradeThesis.season_id == season.id)
        .order_by(desc(TradeThesis.created_at))
    )
    if provider:
        q = q.where(TradeThesis.provider == provider)
    if model_used:
        q = q.where(TradeThesis.model_used == model_used)
    if prompt_version:
        q = q.where(TradeThesis.prompt_version_tag == prompt_version)

    rows = list((await db.execute(q)).all())
    return {
        "items": [
            {
                "thesis_id": th.id,
                "yf_ticker": th.yf_ticker,
                "action": th.action,
                "executed": th.executed,
                "provider": th.provider,
                "model_used": th.model_used,
                "prompt_version": th.prompt_version_tag,
                "confidence": str(th.confidence),
                "grounding_status": th.grounding_status,
                "grounding_notes": th.grounding_notes,
                "bull_case": th.bull_case,
                "bear_case": th.bear_case,
                "devil_advocate_verdict": th.devil_advocate_verdict,
                "invalidation_reason": th.invalidation_reason,
                "outcome": ev.triple_barrier_outcome if ev else "OPEN",
                "realized_return_pct": str(ev.realized_return_pct) if ev else None,
                "alpha_vs_benchmark_pct": str(ev.alpha_vs_benchmark_pct) if ev else None,
                "brier_score": str(ev.brier_score) if ev and ev.brier_score is not None else None,
                "mae_pct": str(ev.mae_pct) if ev else None,
                "created_at": th.created_at.isoformat(),
            }
            for th, ev in rows
        ]
    }


def _agent_run_live_dict(r: AgentRun) -> dict[str, Any]:
    """Lightweight live view of a run: status + timeline, no prompt payload."""
    started = r.started_at or r.created_at
    if started is not None and started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    stale = bool(
        r.status == "running"
        and started is not None
        and started < utcnow() - timedelta(minutes=30)
    )
    return {
        "id": r.id,
        "status": r.status,
        "is_running": r.status == "running" and not stale,
        "stale": stale,
        "trigger_reason": r.trigger_reason,
        "focus": r.focus,
        "dry_run": r.dry_run,
        "ok": r.ok,
        "deferred": r.deferred,
        "error": r.error,
        "provider": r.provider,
        "model_used": r.model_used,
        "summary": r.summary,
        "grounding_status": r.grounding_status,
        "decision": r.decision,
        "events": r.events or [],
        "started_at": started.isoformat() if started else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "duration_ms": r.duration_ms,
        "created_at": r.created_at.isoformat(),
    }


@router.get("/seasons/{season_id}/agent-runs/live")
async def get_live_agent_run(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Latest run of the season for realtime polling (běží / hotovo)."""
    season = await _get_user_season(db, user, season_id)
    res = await db.execute(
        select(AgentRun)
        .where(AgentRun.season_id == season.id)
        .order_by(desc(AgentRun.created_at))
        .limit(1)
    )
    run = res.scalars().first()
    return {"run": _agent_run_live_dict(run) if run is not None else None}


@router.get("/seasons/{season_id}/agent-runs")
async def get_agent_runs(
    season_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Read-only reasoning trace: inputs, prompt, raw attempts, verdict."""
    season = await _get_user_season(db, user, season_id)
    res = await db.execute(
        select(AgentRun)
        .where(AgentRun.season_id == season.id)
        .order_by(desc(AgentRun.created_at))
        .limit(limit)
    )
    return {
        "items": [
            {
                "id": r.id,
                "created_at": r.created_at.isoformat(),
                "trigger_reason": r.trigger_reason,
                "focus": r.focus,
                "dry_run": r.dry_run,
                "ok": r.ok,
                "deferred": r.deferred,
                "status": r.status,
                "is_running": _agent_run_live_dict(r)["is_running"],
                "stale": _agent_run_live_dict(r)["stale"],
                "error": r.error,
                "provider": r.provider,
                "model_used": r.model_used,
                "prompt_version": r.prompt_version_tag,
                "summary": r.summary,
                "input_snapshot": r.input_snapshot,
                "system_prompt": r.system_prompt,
                "prompt_preview": r.prompt_preview,
                "raw_outputs": r.raw_outputs,
                "grounding_status": r.grounding_status,
                "grounding_notes": r.grounding_notes,
                "decision": r.decision,
                "devil_advocate": r.devil_advocate,
                "advisor": r.advisor,
                "execution": r.execution,
                "events": r.events or [],
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                "duration_ms": r.duration_ms,
            }
            for r in res.scalars().all()
        ]
    }


@router.post("/seasons/{season_id}/post-mortem")
async def trigger_post_mortem(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    lessons = await generate_post_mortem_lessons(db, season)
    season.post_mortem_lessons = lessons
    await db.commit()
    return {"season_id": season.id, "lessons": lessons}


@router.post("/seasons/{season_id}/replay")
async def trigger_historical_replay(
    season_id: str,
    req: ReplayRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    return await run_historical_replay(
        db=db,
        season=season,
        yf_ticker=req.yf_ticker,
        lookback_days=req.lookback_days,
        max_llm_calls=req.max_llm_calls,
        prompt_version_tag=req.prompt_version_tag,
    )


@router.get("/seasons/{season_id}/export")
async def export_season(
    season_id: str,
    format: str = Query(default="md", pattern="^(csv|md)$"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    if format == "csv":
        content = await export_season_report_csv(db, season)
        return PlainTextResponse(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="season_{season.season_number}_orders.csv"'},
        )
    content = await export_season_report_markdown(db, season)
    return PlainTextResponse(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="season_{season.season_number}_report.md"'},
    )


@router.post("/settings/credentials")
async def upsert_credential(
    req: CredentialUpsertRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(EncryptedCredential).where(
            EncryptedCredential.user_id == user.id,
            EncryptedCredential.provider == req.provider,
        )
    )
    cred = res.scalar_one_or_none()
    payload = dict(req.payload)
    if payload.get("api_key") == "" and req.provider not in LOCAL_PROVIDERS:
        # Model-only edit: keep the stored key; a first save needs one.
        # (Local providers legitimately run without a key.)
        stored_payload, decrypt_error = _decrypt_credential_payload(
            cred, req.provider
        )
        stored = stored_payload.get("api_key")
        if decrypt_error:
            raise HTTPException(status_code=409, detail=decrypt_error)
        if not stored:
            raise HTTPException(
                status_code=422,
                detail=f"API klíč pro {req.provider} nesmí být prázdný.",
            )
        payload["api_key"] = str(stored)
    enc = _encrypt_credential_payload(payload)
    if cred is None:
        cred = EncryptedCredential(user_id=user.id, provider=req.provider, encrypted_payload=enc)
        db.add(cred)
    else:
        cred.encrypted_payload = enc
    await _commit_credential(db, action="upsert_credential")
    return {"status": "saved", "provider": req.provider}


@router.delete("/settings/credentials/{provider}")
async def delete_credential(
    provider: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    provider = provider.strip().lower()
    if provider not in CREDENTIAL_PAYLOAD_MODELS and not is_custom_provider(provider):
        raise HTTPException(status_code=400, detail=f"Unsupported provider '{provider}'")
    cred = (
        await db.execute(
            select(EncryptedCredential).where(
                EncryptedCredential.user_id == user.id,
                EncryptedCredential.provider == provider,
            )
        )
    ).scalar_one_or_none()
    if cred is None:
        raise HTTPException(status_code=404, detail=f"No stored credential for '{provider}'")
    await db.delete(cred)
    await db.commit()
    return {"status": "deleted", "provider": provider}


@router.get("/settings/credentials/status")
async def get_credentials_status(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return masked configuration status for each provider — NEVER returns raw secrets."""
    res = await db.execute(
        select(EncryptedCredential.provider, EncryptedCredential.updated_at).where(
            EncryptedCredential.user_id == user.id
        )
    )
    configured = {row[0]: row[1].isoformat() for row in res.all()}
    providers = [
        "t212_demo", "t212_live", "anthropic", "openrouter",
        *OPENAI_COMPATIBLE_PROVIDERS, "discord", "telegram",
        *sorted(p for p in configured if is_custom_provider(p)),
    ]
    return {
        p: {"configured": p in configured, "updated_at": configured.get(p)}
        for p in providers
    }


class ModelChoiceRequest(BaseModel):
    """One provider/model pick; provider "auto" = no explicit choice,
    empty model = credential/default model."""

    model_config = ConfigDict(extra="forbid")

    provider: str = "auto"

    @field_validator("provider", mode="before")
    @classmethod
    def _check_provider(cls, v: Any) -> Any:
        return _validate_provider_id(v)
    model: str = Field(default="", max_length=128)

    @field_validator("model", mode="before")
    @classmethod
    def _clean_model(cls, v: Any) -> Any:
        return "" if v is None else str(v).strip()


class ActionAssignmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    primary: ModelChoiceRequest = Field(default_factory=ModelChoiceRequest)
    fallback: ModelChoiceRequest | None = None


class ModelRoutingUpdateRequest(BaseModel):
    """PUT replaces the whole routing; actions missing from the payload
    reset to auto."""

    model_config = ConfigDict(extra="forbid")

    assignments: dict[str, ActionAssignmentRequest] = Field(default_factory=dict)
    global_fallback: ModelChoiceRequest | None = None

    @field_validator("assignments")
    @classmethod
    def _known_actions(
        cls, v: dict[str, ActionAssignmentRequest]
    ) -> dict[str, ActionAssignmentRequest]:
        unknown = sorted(set(v) - set(MODEL_ACTION_IDS))
        if unknown:
            raise ValueError(
                f"unknown model-routing action(s): {', '.join(unknown)} "
                f"(allowed: {', '.join(MODEL_ACTION_IDS)})"
            )
        return v


async def _provider_summaries(db: AsyncSession, user: User) -> list[dict[str, Any]]:
    """Provider cards for Settings → Model. Never includes a stored key;
    label/address/model of local and custom providers are shown so the
    form can be edited (they are not secrets)."""
    creds = (
        await db.execute(
            select(EncryptedCredential).where(
                EncryptedCredential.user_id == user.id
            )
        )
    ).scalars().all()
    by_provider = {c.provider: c for c in creds}
    try:
        agy_configured = (await get_agy_usage(user.id)).available
    except Exception:
        agy_configured = False
    summaries: list[dict[str, Any]] = []
    for provider in [*DEFAULT_PROVIDER_ORDER, *LOCAL_PROVIDERS]:
        meta = PROVIDER_METADATA[provider]
        cred = by_provider.get(provider)
        payload, decrypt_error = _decrypt_credential_payload(cred, provider)
        summaries.append(
            {
                "id": provider,
                "label": meta["label"],
                "kind": meta.get("kind", "preset"),
                "default_model": meta["default_model"],
                "key_url": meta["key_url"],
                "base_url": str(payload.get("base_url") or meta.get("base_url") or ""),
                "model": str(payload.get("model") or ""),
                "price_input_per_1m_usd": (
                    str(payload["price_input_per_1m_usd"])
                    if payload.get("price_input_per_1m_usd") is not None else ""
                ),
                "price_output_per_1m_usd": (
                    str(payload["price_output_per_1m_usd"])
                    if payload.get("price_output_per_1m_usd") is not None else ""
                ),
                "configured": (
                    agy_configured if provider == "agy" else cred is not None
                ),
                "error": decrypt_error,
            }
        )
    for provider in sorted(p for p in by_provider if is_custom_provider(p)):
        payload, decrypt_error = _decrypt_credential_payload(
            by_provider[provider], provider
        )
        summaries.append(
            {
                "id": provider,
                "label": str(payload.get("label") or "Vlastní provider"),
                "kind": "custom",
                "default_model": "",
                "key_url": "",
                "base_url": str(payload.get("base_url") or ""),
                "model": str(payload.get("model") or ""),
                "price_input_per_1m_usd": (
                    str(payload["price_input_per_1m_usd"])
                    if payload.get("price_input_per_1m_usd") is not None else ""
                ),
                "price_output_per_1m_usd": (
                    str(payload["price_output_per_1m_usd"])
                    if payload.get("price_output_per_1m_usd") is not None else ""
                ),
                "configured": True,
                "error": decrypt_error,
            }
        )
    return summaries


async def _model_routing_response(db: AsyncSession, user: User) -> dict[str, Any]:
    row = (
        await db.execute(
            select(UserModelRouting).where(UserModelRouting.user_id == user.id)
        )
    ).scalar_one_or_none()
    return {
        "assignments": normalize_assignments(row.assignments if row else None),
        "global_fallback": normalize_model_choice(
            row.global_fallback if row else None
        ),
        "actions": MODEL_ACTIONS,
        "providers": await _provider_summaries(db, user),
    }


@router.get("/settings/model-routing")
async def get_model_routing(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _model_routing_response(db, user)


@router.put("/settings/model-routing")
async def update_model_routing(
    req: ModelRoutingUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    assignments = normalize_assignments(
        {
            action_id: {
                "primary": entry.primary.model_dump(),
                "fallback": entry.fallback.model_dump() if entry.fallback else None,
            }
            for action_id, entry in req.assignments.items()
        }
    )
    global_fallback = normalize_model_choice(
        req.global_fallback.model_dump() if req.global_fallback else None
    )
    row = (
        await db.execute(
            select(UserModelRouting).where(UserModelRouting.user_id == user.id)
        )
    ).scalar_one_or_none()
    if row is None:
        row = UserModelRouting(user_id=user.id)
        db.add(row)
    row.assignments = assignments
    row.global_fallback = global_fallback
    await db.commit()
    return await _model_routing_response(db, user)


def _custom_provider_summary(
    provider: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Summary built from the just-saved payload.

    Create/update used to rebuild *all* summaries after the commit
    (decrypting every credential and probing agy usage), so an
    unrelated broken record turned a successful save into HTTP 500.
    """
    return {
        "id": provider,
        "label": str(payload.get("label") or "Vlastní provider"),
        "kind": "custom",
        "default_model": "",
        "key_url": "",
        "base_url": str(payload.get("base_url") or ""),
        "model": str(payload.get("model") or ""),
        "price_input_per_1m_usd": (
            str(payload["price_input_per_1m_usd"])
            if payload.get("price_input_per_1m_usd") is not None else ""
        ),
        "price_output_per_1m_usd": (
            str(payload["price_output_per_1m_usd"])
            if payload.get("price_output_per_1m_usd") is not None else ""
        ),
        "configured": True,
        "error": "",
    }


@router.post("/settings/model-providers/custom")
async def create_custom_provider(
    req: CustomProviderRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Add a user-defined OpenAI-compatible provider (encrypted at rest)."""
    existing = set(
        (
            await db.execute(
                select(EncryptedCredential.provider).where(
                    EncryptedCredential.user_id == user.id
                )
            )
        ).scalars().all()
    )
    if sum(1 for p in existing if is_custom_provider(p)) >= 20:
        raise HTTPException(
            status_code=409, detail="Maximum 20 vlastních providerů na uživatele."
        )
    provider = f"custom-{secrets.token_hex(4)}"
    while provider in existing:
        provider = f"custom-{secrets.token_hex(4)}"
    payload = req.model_dump(mode="json", exclude_none=True)
    db.add(
        EncryptedCredential(
            user_id=user.id,
            provider=provider,
            encrypted_payload=_encrypt_credential_payload(payload),
        )
    )
    await _commit_credential(db, action="create_custom_provider")
    return _custom_provider_summary(provider, payload)


@router.put("/settings/model-providers/custom/{provider}")
async def update_custom_provider(
    provider: str,
    req: CustomProviderRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    provider = provider.strip().lower()
    if not is_custom_provider(provider):
        raise HTTPException(status_code=400, detail=f"Unsupported provider '{provider}'")
    cred = (
        await db.execute(
            select(EncryptedCredential).where(
                EncryptedCredential.user_id == user.id,
                EncryptedCredential.provider == provider,
            )
        )
    ).scalar_one_or_none()
    if cred is None:
        raise HTTPException(status_code=404, detail="Vlastní provider nenalezen.")
    payload = req.model_dump(mode="json", exclude_none=True)
    if not payload["api_key"]:
        # Empty key in the edit form means "keep the stored one". A
        # record that no longer decrypts cannot keep its key: name it
        # (409) instead of HTTP 500; entering a new key overwrites it.
        stored_payload, decrypt_error = _decrypt_credential_payload(
            cred, provider
        )
        if decrypt_error:
            raise HTTPException(status_code=409, detail=decrypt_error)
        payload["api_key"] = str(stored_payload.get("api_key") or "")
        if not payload["api_key"]:
            raise HTTPException(
                status_code=422,
                detail="API klíč vlastního providera nesmí být prázdný.",
            )
    cred.encrypted_payload = _encrypt_credential_payload(payload)
    await _commit_credential(db, action="update_custom_provider")
    return _custom_provider_summary(provider, payload)


async def _probe_descriptor(
    db: AsyncSession, user: User, req: ProviderProbeRequest
) -> dict[str, Any]:
    return await LLMRouter().resolve_provider_descriptor(
        db,
        user.id,
        req.provider,
        api_key_override=req.api_key or None,
        base_url_override=req.base_url or None,
        model_override=req.model or None,
        label_override=req.label or None,
    )


@router.post("/settings/model-providers/models")
async def list_models_for_provider(
    req: ProviderProbeRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Available models from the provider API (dropdown source).

    Works with unsaved form values. Failure is a named 200 result, not
    an HTTP error, so the UI can fall back to manual model entry.
    """
    if req.provider in ("agy", "anthropic", "openrouter"):
        return {
            "ok": False,
            "provider": req.provider,
            "models": [],
            "detail": "Tento provider seznam modelů přes API nenabízí; zadej model ručně.",
        }
    descriptor = await _probe_descriptor(db, user, req)
    ok, models, error = await LLMRouter().list_provider_models(descriptor)
    return {"ok": ok, "provider": req.provider, "models": models, "detail": error}


@router.post("/settings/model-providers/test")
async def test_model_provider(
    req: ProviderProbeRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """One tiny call proving key/address/model work; error is named."""
    if req.provider == "agy":
        usage = await get_agy_usage(user.id)
        return {
            "ok": usage.available,
            "provider": "agy",
            "label": "Antigravity (agy)",
            "model": "",
            "detail": "agy je přihlášený." if usage.available else usage.reason,
            "duration_ms": 0,
        }
    router_llm = LLMRouter()
    if req.provider == "anthropic":
        allowed, reason, key, model = await router_llm.check_anthropic_allowed(
            db, user.id
        )
        key = req.api_key or key
        model = req.model or model
        if not key:
            return {"ok": False, "provider": req.provider, "label": "Anthropic",
                    "model": model, "detail": reason, "duration_ms": 0}
        ok, _out, model_or_error = await router_llm._call_anthropic(
            key, model, "Reply with exactly: OK", "OK"
        )
        return {
            "ok": ok, "provider": req.provider, "label": "Anthropic",
            "model": model_or_error if ok else model,
            "detail": f"Odpověděl model {model_or_error}." if ok else model_or_error,
            "duration_ms": 0,
        }
    if req.provider == "openrouter":
        allowed, reason, key = await router_llm.check_openrouter_allowed(
            db, user.id, override=True
        )
        key = req.api_key or key
        model = req.model or "openrouter/free"
        if not key:
            return {"ok": False, "provider": req.provider, "label": "OpenRouter",
                    "model": model, "detail": reason, "duration_ms": 0}
        ok, _out, model_or_error = await router_llm._call_openrouter_free(
            key, "Reply with exactly: OK", "OK", model=model
        )
        return {
            "ok": ok, "provider": req.provider, "label": "OpenRouter",
            "model": model_or_error if ok else model,
            "detail": f"Odpověděl model {model_or_error}." if ok else model_or_error,
            "duration_ms": 0,
        }
    descriptor = await _probe_descriptor(db, user, req)
    if not descriptor["model"]:
        return {
            "ok": False, "provider": req.provider,
            "label": descriptor["label"], "model": "",
            "detail": descriptor["reason"] or "Není vybraný model.",
            "duration_ms": 0,
        }
    return await router_llm.test_provider(descriptor)



@router.get("/prompts")
async def list_prompt_versions(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await ensure_default_prompt_version(db)
    # Own prompts plus system seeds (user_id IS NULL); other users' prompts
    # are never exposed.
    res = await db.execute(
        select(PromptVersion)
        .where(or_(PromptVersion.user_id == user.id, PromptVersion.user_id.is_(None)))
        .order_by(desc(PromptVersion.created_at))
    )
    return [
        {
            "id": pv.id,
            "version_tag": pv.version_tag,
            "system_prompt": pv.system_prompt,
            "bootstrap_prompt": pv.bootstrap_prompt,
            "devil_advocate_prompt": pv.devil_advocate_prompt,
            "is_active": pv.is_active,
            "is_system": pv.user_id is None,
            "source": getattr(pv, "source", "user") or "user",
            "parent_version_tag": getattr(pv, "parent_version_tag", "") or "",
            "created_at": pv.created_at.isoformat(),
        }
        for pv in res.scalars().all()
    ]


@router.post("/prompts")
async def create_prompt_version(
    req: PromptVersionCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # "v1" is the system seed the scheduler/builder look up by tag; a user
    # copy would shadow/duplicate it, so the tag is reserved outright.
    if req.version_tag.lower() == "v1":
        raise HTTPException(
            status_code=403, detail="Prompt version 'v1' is a reserved system version"
        )
    await ensure_default_prompt_version(db)
    conflict = (
        await db.execute(
            select(PromptVersion).where(
                PromptVersion.version_tag == req.version_tag,
                or_(
                    PromptVersion.user_id == user.id,
                    PromptVersion.user_id.is_(None),
                ),
            )
        )
    ).scalars().first()
    if conflict is not None:
        scope = "system" if conflict.user_id is None else "your"
        raise HTTPException(
            status_code=409,
            detail=f"Prompt version '{req.version_tag}' already exists in {scope} prompts",
        )
    pv = PromptVersion(
        user_id=user.id,
        version_tag=req.version_tag,
        system_prompt=req.system_prompt,
        bootstrap_prompt=req.bootstrap_prompt,
        devil_advocate_prompt=req.devil_advocate_prompt,
        is_active=True,
        source="user",
    )
    db.add(pv)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail=f"Prompt version '{req.version_tag}' already exists"
        ) from exc
    return {"id": pv.id, "version_tag": pv.version_tag, "is_system": False}


@router.get("/settings/quotas")
async def get_quotas(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(select(QuotaPolicy).where(QuotaPolicy.user_id == user.id))
    policy = res.scalar_one_or_none()
    if policy is None:
        policy = QuotaPolicy(user_id=user.id)
        db.add(policy)
        await db.commit()
        await db.refresh(policy)

    agy_usage = await get_agy_usage(user.id)
    usage_rows = list(
        (
            await db.execute(
                select(QuotaUsageLog)
                .where(QuotaUsageLog.user_id == user.id)
                .order_by(QuotaUsageLog.created_at.desc())
                .limit(2000)
            )
        ).scalars().all()
    )
    day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    openrouter_today = 0
    for r in usage_rows:
        created = r.created_at
        if created is not None and created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if r.provider == "openrouter" and created is not None and created >= day_start:
            openrouter_today += 1
    return {
        "model_costs": summarize_cost_rows(usage_rows),
        "openrouter_used_today": openrouter_today,
        "policy": {
            "floor_5h_pct": str(policy.floor_5h_pct),
            "floor_weekly_pct": str(policy.floor_weekly_pct),
            "bot_cap_5h_pct": str(policy.bot_cap_5h_pct),
            "bot_cap_weekly_pct": str(policy.bot_cap_weekly_pct),
            "openrouter_daily_limit": policy.openrouter_daily_limit,
            "openrouter_urgent_reserve": policy.openrouter_urgent_reserve,
            "critical_fallback_mode": policy.critical_fallback_mode,
        },
        "agy_live": {
            "available": agy_usage.available,
            "remaining_5h_pct": str(agy_usage.remaining_5h_pct),
            "remaining_weekly_pct": str(agy_usage.remaining_weekly_pct),
            "window_5h_reset_at": agy_usage.window_5h_reset_at.isoformat() if agy_usage.window_5h_reset_at else None,
            "window_weekly_reset_at": agy_usage.window_weekly_reset_at.isoformat() if agy_usage.window_weekly_reset_at else None,
            "buckets": agy_usage.buckets or {},
            "reason": agy_usage.reason,
        },
    }


@router.put("/settings/quotas")
async def update_quotas(
    req: QuotaPolicyUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(QuotaPolicy).where(QuotaPolicy.user_id == user.id))
    policy = res.scalar_one_or_none()
    if policy is None:
        policy = QuotaPolicy(user_id=user.id)
        db.add(policy)
    for k, v in req.model_dump().items():
        setattr(policy, k, v)
    await db.commit()
    return {"status": "updated"}


@router.post("/agy/login/start")
async def agy_login_start(user: User = Depends(get_current_user)):
    return await agy_login_manager.start_login(user.id)


@router.post("/agy/login/code")
async def agy_login_submit_code(
    req: AgyCodeSubmitRequest,
    user: User = Depends(get_current_user),
):
    return await agy_login_manager.submit_code(user.id, req.code)


@router.get("/notifications")
async def list_notifications(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    res = await db.execute(
        select(Notification)
        .where(Notification.user_id == user.id)
        .order_by(desc(Notification.created_at))
        .limit(30)
    )
    return [
        {
            "id": n.id,
            "level": n.level,
            "title": n.title,
            "message": n.message,
            "is_read": n.is_read,
            "created_at": n.created_at.isoformat(),
        }
        for n in res.scalars().all()
    ]


@router.post("/notifications/read-all")
async def mark_notifications_read(
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    res = await db.execute(
        sa_update(Notification)
        .where(Notification.user_id == user.id, Notification.is_read.is_(False))
        .values(is_read=True)
    )
    await db.commit()
    return {"marked_read": res.rowcount or 0}


# --- Manual run, history/benchmark, multi-agent, notifications, diary -----


class RunNowRequest(BaseModel):
    focus: str = Field(default="", max_length=2000)


@router.post("/seasons/{season_id}/run-now")
async def run_check_now(
    season_id: str,
    req: RunNowRequest | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Run a check immediately, focus optional.

    Manual runs bypass internal quota floors/caps/defers by the user's
    explicit choice (logged as MANUAL_QUOTA_OVERRIDE); a real provider
    limit still fails by name.
    """
    season = await _get_user_season(db, user, season_id)
    if season.status in (SeasonStatus.COMPLETED.value, SeasonStatus.KILL_SWITCHED.value):
        raise HTTPException(status_code=409, detail=f"Cannot run a {season.status} season")
    return await run_agent_cycle(
        db=db,
        season=season,
        trigger_reason="manual_run_now",
        focus=(req.focus.strip() if req else ""),
        manual=True,
        quota_override=True,
    )


@router.get("/seasons/{season_id}/history")
async def get_history(
    season_id: str,
    range: str = Query(default="all"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    hud = await build_season_hud(db, season)
    return await build_history(
        db, season, range_key=normalize_range(range),
        current_equity_czk=Decimal(hud["equity_czk"]),
    )


class BenchmarkRequest(BaseModel):
    yf_ticker: str = Field(min_length=1, max_length=32)

    @field_validator("yf_ticker")
    @classmethod
    def _clean(cls, v: str) -> str:
        v = v.strip().upper()
        if not v or any(ch.isspace() for ch in v):
            raise ValueError("yf_ticker must not be empty or contain whitespace")
        return v


@router.patch("/seasons/{season_id}/benchmark")
async def update_benchmark(
    season_id: str,
    req: BenchmarkRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    season.target_benchmark = req.yf_ticker
    await db.commit()
    return {
        "season_id": season.id,
        "benchmark_ticker": season.target_benchmark,
        "choices": BENCHMARK_CHOICES,
    }


class AgentSettingsRequest(BaseModel):
    preferred_provider: str | None = None
    strategy: Literal["balanced", "dip_buy", "breakout"] | None = None
    preferred_model: str | None = Field(default=None, max_length=128)
    risk_appetite: Literal["auto", "conservative", "balanced", "aggressive"] | None = None

    @field_validator("preferred_provider", mode="before")
    @classmethod
    def _check_preferred_provider(cls, v: Any) -> Any:
        return None if v is None else _validate_provider_id(v)

    @field_validator("risk_appetite", mode="before")
    @classmethod
    def _normalize_risk(cls, v: Any) -> Any:
        return normalize_risk_appetite(v) if is_known_risk_appetite(v) else v


@router.patch("/seasons/{season_id}/agent-settings")
async def update_agent_settings(
    season_id: str,
    req: AgentSettingsRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    if req.preferred_provider is not None:
        season.preferred_provider = req.preferred_provider
    if req.preferred_model is not None:
        season.preferred_model = req.preferred_model.strip()
    if req.risk_appetite is not None:
        season.risk_appetite = req.risk_appetite
    if req.strategy is not None:
        season.strategy = req.strategy
    await db.commit()
    return await build_season_hud(db, season)


class CloneAgentRequest(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=128)
    strategy: Literal["balanced", "dip_buy", "breakout"] | None = None
    preferred_provider: str = "auto"
    preferred_model: str = Field(default="", max_length=128)
    risk_appetite: Literal["auto", "conservative", "balanced", "aggressive"] = "auto"

    @field_validator("preferred_provider", mode="before")
    @classmethod
    def _check_preferred_provider(cls, v: Any) -> Any:
        return _validate_provider_id(v)

    @field_validator("risk_appetite", mode="before")
    @classmethod
    def _normalize_risk(cls, v: Any) -> Any:
        return normalize_risk_appetite(v) if is_known_risk_appetite(v) else v


@router.post("/seasons/{season_id}/clone-agent")
async def clone_agent(
    season_id: str,
    req: CloneAgentRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Competing agent: same budget, duration, loss budget, tracked tickers and blacklist as
    the source season; only name/model/risk differ. Max 3 live per user."""
    source = await _get_user_season(db, user, season_id)
    live_count = int(
        (
            await db.execute(
                select(func.count(ArenaSeason.id)).where(
                    ArenaSeason.user_id == user.id,
                    ArenaSeason.status.in_(
                        [SeasonStatus.ACTIVE.value, SeasonStatus.PAUSED.value]
                    ),
                )
            )
        ).scalar()
        or 0
    )
    if live_count >= MAX_AGENTS_PER_USER:
        raise HTTPException(
            status_code=409,
            detail=f"Maximum {MAX_AGENTS_PER_USER} active agents per user",
        )
    now = utcnow()
    # Distinct name: rollover idempotence keys on (user, name, number), so
    # competing agents must not share a name.
    base_name = (req.name or f"{source.name} — agent {live_count + 1}").strip()
    existing_names = {
        n
        for (n,) in (
            await db.execute(
                select(ArenaSeason.name).where(ArenaSeason.user_id == user.id)
            )
        ).all()
    }
    name = base_name
    suffix = 2
    while name in existing_names:
        name = f"{base_name} ({suffix})"
        suffix += 1
    clone = ArenaSeason(
        user_id=user.id,
        name=name[:128],
        season_number=1,
        mode=source.mode,
        autopilot_enabled=source.autopilot_enabled,
        autopilot_reset_cash_on_paper=source.autopilot_reset_cash_on_paper,
        duration_days=source.duration_days,
        started_at=now,
        ends_at=now + timedelta(days=source.duration_days),
        initial_budget_czk=source.initial_budget_czk,
        target_benchmark=source.target_benchmark,
        target_min_return_pct=source.target_min_return_pct,
        max_drawdown_pct=source.max_drawdown_pct,
        max_position_pct=source.max_position_pct,
        max_sector_pct=source.max_sector_pct,
        max_currency_pct=source.max_currency_pct,
        max_risk_per_trade_pct=source.max_risk_per_trade_pct,
        min_trade_czk=source.min_trade_czk,
        max_trades_per_day=source.max_trades_per_day,
        loss_budget_czk=source.loss_budget_czk,
        risk_appetite=req.risk_appetite,
        preferred_provider=req.preferred_provider,
        preferred_model=req.preferred_model.strip(),
        strategy=req.strategy or getattr(source, "strategy", "balanced") or "balanced",
        scanner_enabled=getattr(source, "scanner_enabled", True),
        scanner_threshold_pct=getattr(source, "scanner_threshold_pct", Decimal("2.0")),
        scanner_cooldown_minutes=getattr(source, "scanner_cooldown_minutes", 60),
        trailing_enabled=getattr(source, "trailing_enabled", True),
        trailing_pct=getattr(source, "trailing_pct", Decimal("5.0")),
        trailing_activation_pct=getattr(source, "trailing_activation_pct", Decimal("3.0")),
        keep_native_currency_on_sell=source.keep_native_currency_on_sell,
        prompt_version_id=source.prompt_version_id,
        post_mortem_lessons=list(source.post_mortem_lessons or []),
        rss_feeds=list(source.rss_feeds or []),
    )
    db.add(clone)
    await db.flush()
    db.add(
        VirtualCashBalance(
            season_id=clone.id,
            currency="CZK",
            amount=source.initial_budget_czk,
            reserved_amount=Decimal("0"),
        )
    )
    wl = (
        await db.execute(
            select(WhitelistInstrument).where(WhitelistInstrument.season_id == source.id)
        )
    ).scalars().all()
    for w in wl:
        db.add(
            WhitelistInstrument(
                season_id=clone.id,
                t212_ticker=w.t212_ticker,
                yf_ticker=w.yf_ticker,
                display_name=w.display_name,
                currency=w.currency,
                sector=w.sector,
                quantity_precision=w.quantity_precision,
                # Unlocked user shares belong to the source agent only;
                # copying them would let two agents sell the same shares.
                unlocked_user_shares=Decimal("0"),
                added_by=getattr(w, "added_by", "user") or "user",
                add_reason=getattr(w, "add_reason", "") or "",
            )
        )
    for entry in await season_blacklist(db, source.id):
        db.add(BlacklistInstrument(
            season_id=clone.id,
            t212_ticker=entry.t212_ticker,
            yf_ticker=entry.yf_ticker,
            display_name=entry.display_name,
            reason=entry.reason,
            added_by=entry.added_by,
        ))
    await db.commit()
    await db.refresh(clone)
    return await build_season_hud(db, clone)


@router.get("/agents/comparison")
async def agents_comparison(
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    # Patch 10: history of ALL agents (active, paused, finished,
    # kill-switched), not only the currently running ones, so the UI can
    # filter active/inactive and compare across seasons. The clone limit
    # still counts only active/paused agents (see clone_agent).
    seasons = (
        await db.execute(
            select(ArenaSeason)
            .where(ArenaSeason.user_id == user.id)
            .order_by(ArenaSeason.created_at.asc())
        )
    ).scalars().all()
    agents = []
    for season in seasons:
        hud = await build_season_hud(db, season)
        trades = int(
            (
                await db.execute(
                    select(func.count(OrderAuditLog.id)).where(
                        OrderAuditLog.season_id == season.id,
                        OrderAuditLog.action.in_(["BUY", "SELL", "AUTO_SL", "AUTO_TP"]),
                        OrderAuditLog.status_code == "200",
                    )
                )
            ).scalar()
            or 0
        )
        evals = (
            await db.execute(
                select(ThesisEvaluation)
                .join(TradeThesis, TradeThesis.id == ThesisEvaluation.thesis_id)
                .where(TradeThesis.season_id == season.id)
            )
        ).scalars().all()
        closed = [e for e in evals if e.triple_barrier_outcome in ("TP", "SL", "TIME_EXPIRED")]
        wins = [e for e in closed if Decimal(e.realized_return_pct) > 0]

        async def _run_count(*conditions) -> int:
            return int(
                (
                    await db.execute(
                        select(func.count(AgentRun.id)).where(
                            AgentRun.season_id == season.id, *conditions
                        )
                    )
                ).scalar()
                or 0
            )

        agents.append(
            {
                **hud,
                "trades": trades,
                "closed_theses": len(closed),
                "win_rate_pct": (
                    str((Decimal(len(wins)) / Decimal(len(closed)) * 100).quantize(Decimal("0.1")))
                    if closed
                    else None
                ),
                # Patch 10 comparison/history fields. Model costs ride in
                # the HUD (model_cost_known_czk and friends).
                "is_active": season.status
                in (SeasonStatus.ACTIVE.value, SeasonStatus.PAUSED.value),
                "started_at": season.started_at.isoformat() if season.started_at else None,
                "ends_at": season.ends_at.isoformat() if season.ends_at else None,
                "runs_total": await _run_count(),
                "runs_live": await _run_count(AgentRun.dry_run.is_(False)),
                "hard_fails": await _run_count(
                    AgentRun.grounding_status == "hard_fail"
                ),
            }
        )
    agents.sort(key=lambda a: Decimal(a["pnl_pct"]), reverse=True)
    return {"max_agents": MAX_AGENTS_PER_USER, "agents": agents}


class NotificationSettingsRequest(BaseModel):
    channels: dict[str, bool] | list[str] | None = None
    events: dict[str, bool] | list[str] | None = None


@router.get("/settings/notifications")
async def get_notification_settings(
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    pref = await get_notification_preferences(db, user.id)
    await db.commit()
    return preferences_dict(pref)


@router.put("/settings/notifications")
async def update_notification_settings(
    req: NotificationSettingsRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    pref = await get_notification_preferences(db, user.id)
    channels, events = normalize_preferences(
        req.channels if req.channels is not None else pref.channels,
        req.events if req.events is not None else pref.events,
    )
    pref.channels = channels
    pref.events = events
    await db.commit()
    return preferences_dict(pref)


@router.post("/settings/notifications/test")
async def test_notification(
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    result = await notify_event(
        db, user.id, "trade", "Test upozornění — VibeTrading Arena",
        "Pokud tohle vidíš, kanál funguje.",
    )
    await db.commit()
    return result


@router.get("/seasons/{season_id}/diary")
async def get_diary(
    season_id: str,
    day: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    parsed = None
    if day:
        try:
            parsed = _date.fromisoformat(day)
        except ValueError:
            raise HTTPException(status_code=422, detail="day must be YYYY-MM-DD")
    return await build_diary(db, season, parsed)


@router.post("/seasons/{season_id}/diary/narrative")
async def generate_diary_narrative(
    season_id: str,
    day: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Hybrid diary: deterministic summary always; model narrative on demand.

    Without an available model/quota the deterministic version is returned
    with the named reason instead of an error.
    """
    season = await _get_user_season(db, user, season_id)
    parsed = None
    if day:
        try:
            parsed = _date.fromisoformat(day)
        except ValueError:
            raise HTTPException(status_code=422, detail="day must be YYYY-MM-DD")
    diary = await build_diary(db, season, parsed)
    router_llm = LLMRouter()
    ok, narrative, provider, model_or_error = await router_llm.generate_text(
        db,
        season,
        "Jsi agent obchodní arény. Napiš stručný deníkový zápis česky, "
        "jen z dodaných faktů, nic si nevymýšlej. Vrať JSON "
        '{"narrative": "..."} nebo prostý text.',
        diary["deterministic"],
    )
    if not ok:
        return {**diary, "narrative_unavailable_reason": model_or_error}
    db.add(
        SurvivalJournal(
            season_id=season.id,
            entry_type="diary",
            summary=narrative[:500],
            hud_snapshot={
                "date": diary["date"],
                "deterministic": diary["deterministic"],
                "narrative": narrative,
                "narrative_provider": provider,
                "narrative_model": model_or_error,
            },
        )
    )
    await db.commit()
    return await build_diary(db, season, parsed)


# --- Patch 6: model costs, prompt history, proposals -----------------------


@router.get("/seasons/{season_id}/economy")
async def get_season_economy(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Run costs + coverage goal + anomalies + today's one-sentence summary."""
    season = await _get_user_season(db, user, season_id)
    hud = await build_season_hud(db, season)
    economy = await season_economy(
        db, season, equity_czk=Decimal(hud["equity_czk"])
    )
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
    cost_rows = list(
        (
            await db.execute(
                select(QuotaUsageLog).where(QuotaUsageLog.season_id == season.id)
            )
        ).scalars().all()
    )
    anomalies = detect_anomalies(
        runs=runs, orders=orders, cost_rows=cost_rows,
        season_active=season.status == SeasonStatus.ACTIVE.value,
    )
    day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)

    def _today(row) -> bool:
        created = row.created_at
        if created is None:
            return False
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return created >= day_start

    today_costs = [r for r in cost_rows if _today(r)]
    summary_sentence = daily_summary_sentence(
        season_name=season.name,
        day_runs=[r for r in runs if _today(r)],
        day_orders=[o for o in orders if _today(o)],
        day_cost_czk=sum(
            (Decimal(r.cost_czk) for r in today_costs if r.cost_czk is not None),
            Decimal("0"),
        ),
        unknown_cost_calls=sum(1 for r in today_costs if r.cost_usd is None),
        pnl_czk=Decimal(hud["pnl_czk"]),
        anomalies=anomalies,
    )
    advisor_runs = list(
        (
            await db.execute(
                select(AgentRun)
                .where(
                    AgentRun.season_id == season.id,
                    AgentRun.advisor.is_not(None),
                )
                .order_by(AgentRun.created_at)
            )
        ).scalars().all()
    )
    advised = [
        r for r in advisor_runs if (r.advisor or {}).get("status") == "advised"
    ]
    advisor_cost = economy["costs"]["by_call_kind"].get("advisor", {})
    return {
        "season_id": season.id,
        "equity_czk": hud["equity_czk"],
        "pnl_czk": hud["pnl_czk"],
        "advisor": {
            "invoked": len(advisor_runs),
            "advised": len(advised),
            "skipped": len(advisor_runs) - len(advised),
            "followed": sum(
                1 for r in advised if (r.advisor or {}).get("followed")
            ),
            "ignored": sum(
                1 for r in advised if not (r.advisor or {}).get("followed")
            ),
            "ignored_without_reason": sum(
                1 for r in advised
                if (r.advisor or {}).get("ignored_without_reason")
            ),
            # Advisor price separately visible inside the run cost.
            "cost_czk": advisor_cost.get("cost_czk"),
            "cost_usd": advisor_cost.get("cost_usd"),
            "unknown_cost_calls": advisor_cost.get("unknown_cost_calls", 0),
            "records": [
                {
                    "run_id": r.id,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    **(r.advisor or {}),
                }
                for r in advisor_runs[-20:]
            ],
        },
        **economy,
        "anomalies": anomalies,
        "daily_summary_sentence": summary_sentence,
    }


@router.get("/seasons/{season_id}/prompt-history")
async def get_prompt_history(
    season_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    season = await _get_user_season(db, user, season_id)
    return await prompt_history(db, season)


class ProposalDecisionRequest(BaseModel):
    assign_to_season: bool = True


async def _get_owned_proposal(
    db: AsyncSession, user: User, season_id: str, proposal_id: str
) -> PromptProposal:
    season = await _get_user_season(db, user, season_id)
    proposal = (
        await db.execute(
            select(PromptProposal).where(
                PromptProposal.id == proposal_id,
                PromptProposal.season_id == season.id,
                PromptProposal.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if proposal is None:
        raise HTTPException(status_code=404, detail="Návrh promptu nenalezen.")
    return proposal


@router.post("/seasons/{season_id}/prompt-proposals/{proposal_id}/approve")
async def approve_prompt_proposal(
    season_id: str,
    proposal_id: str,
    req: ProposalDecisionRequest | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Owner approval creates a NEW prompt version (old one untouched).

    The agent only proposed; nothing applied before this call. With
    assign_to_season the season switches to the new version at once.
    """
    season = await _get_user_season(db, user, season_id)
    proposal = await _get_owned_proposal(db, user, season_id, proposal_id)
    if proposal.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"Návrh už je rozhodnutý ({proposal.status}).",
        )
    parent = None
    if proposal.parent_version_tag:
        parent = (
            await db.execute(
                select(PromptVersion).where(
                    PromptVersion.version_tag == proposal.parent_version_tag,
                    or_(
                        PromptVersion.user_id == user.id,
                        PromptVersion.user_id.is_(None),
                    ),
                )
            )
        ).scalars().first()
    if parent is None:
        parent = await ensure_default_prompt_version(db)
    system_prompt = proposal.proposed_system_prompt.strip()
    if not system_prompt:
        system_prompt = (
            parent.system_prompt.rstrip()
            + "\n\n=== SCHVÁLENÁ ÚPRAVA OD AGENTA (návrh "
            + proposal.id[:8]
            + ") ===\n"
            + proposal.suggested_change.strip()
            + "\n"
        )
    base_tag = f"{parent.version_tag}-agent-{proposal.id[:6]}"[:64]
    tag = base_tag
    suffix = 2
    while (
        await db.execute(
            select(PromptVersion.id).where(
                PromptVersion.version_tag == tag,
                or_(
                    PromptVersion.user_id == user.id,
                    PromptVersion.user_id.is_(None),
                ),
            )
        )
    ).scalars().first() is not None:
        tag = f"{base_tag}-{suffix}"[:64]
        suffix += 1
    version = PromptVersion(
        user_id=user.id,
        version_tag=tag,
        system_prompt=system_prompt[:20000],
        bootstrap_prompt=parent.bootstrap_prompt,
        devil_advocate_prompt=parent.devil_advocate_prompt,
        is_active=True,
        source="agent_proposal",
        parent_version_tag=parent.version_tag,
    )
    db.add(version)
    await db.flush()
    proposal.status = "approved"
    proposal.resulting_version_tag = tag
    proposal.decided_at = utcnow()
    assigned = bool(req.assign_to_season) if req is not None else True
    if assigned:
        season.prompt_version_id = version.id
    await db.commit()
    return {
        "proposal": proposal_dict(proposal),
        "version_tag": tag,
        "assigned_to_season": assigned,
    }


@router.post("/seasons/{season_id}/prompt-proposals/{proposal_id}/reject")
async def reject_prompt_proposal(
    season_id: str,
    proposal_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    proposal = await _get_owned_proposal(db, user, season_id, proposal_id)
    if proposal.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"Návrh už je rozhodnutý ({proposal.status}).",
        )
    proposal.status = "rejected"
    proposal.decided_at = utcnow()
    await db.commit()
    return {"proposal": proposal_dict(proposal)}
