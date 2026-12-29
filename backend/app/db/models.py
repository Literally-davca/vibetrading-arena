from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base

JSONVariant = JSON().with_variant(JSONB(), "postgresql")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


class AccountMode(str, Enum):
    VIRTUAL_OVERRIDE = "VIRTUAL_OVERRIDE"
    VIRTUAL_BUDGET_ON_LIVE = "VIRTUAL_BUDGET_ON_LIVE"
    REAL_SYNC = "REAL_SYNC"


class SeasonStatus(str, Enum):
    ACTIVE = "active"
    PAUSED = "paused"
    KILL_SWITCHED = "kill_switched"
    COMPLETED = "completed"


class GroundingStatus(str, Enum):
    PASSED = "passed"
    PASSED_AFTER_RETRY = "passed_after_retry"
    HARD_FAIL = "hard_fail"


class PendingOrderStatus(str, Enum):
    RESERVED = "reserved"
    SUBMITTED = "submitted"
    FILLED = "filled"
    CANCELLED = "cancelled"
    FAILED = "failed"
    NEEDS_RECONCILE = "needs_reconcile"


class PollTier(str, Enum):
    FAST = "fast"      # 60s
    NORMAL = "normal"  # 5m
    SLOW = "slow"      # 15m


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    oidc_sub: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(255), default="")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    credentials: Mapped[list["EncryptedCredential"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    seasons: Mapped[list["ArenaSeason"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class EncryptedCredential(Base):
    __tablename__ = "encrypted_credentials"
    __table_args__ = (UniqueConstraint("user_id", "provider", name="uq_user_provider"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str] = mapped_column(String(64))  # t212_demo, t212_live, openrouter, discord, telegram
    encrypted_payload: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user: Mapped["User"] = relationship(back_populates="credentials")


class PromptVersion(Base):
    __tablename__ = "prompt_versions"
    # Prompts are per-user; user_id NULL = system seed (e.g. "v1"), readable by
    # everyone but never creatable/overwritable through the API.
    __table_args__ = (UniqueConstraint("user_id", "version_tag", name="uq_prompt_user_tag"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    version_tag: Mapped[str] = mapped_column(String(64), index=True)
    system_prompt: Mapped[str] = mapped_column(Text)
    bootstrap_prompt: Mapped[str] = mapped_column(Text)
    devil_advocate_prompt: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Provenance (patch 6): system seed / user-created / created by
    # approving an agent proposal. Agent proposals themselves live in
    # prompt_proposals and never become a version without approval.
    source: Mapped[str] = mapped_column(String(32), default="user", server_default="user")
    parent_version_tag: Mapped[str] = mapped_column(String(64), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PromptProposal(Base):
    """Agent-proposed prompt change (patch 6). Proposal only: the agent
    never applies it; the owner approves (creating a new PromptVersion)
    or rejects it. ``suggested_change`` is the plain-words change,
    ``proposed_system_prompt`` an optional full replacement text."""

    __tablename__ = "prompt_proposals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    season_id: Mapped[str | None] = mapped_column(
        ForeignKey("arena_seasons.id", ondelete="CASCADE"), nullable=True, index=True
    )
    parent_version_tag: Mapped[str] = mapped_column(String(64), default="")
    title: Mapped[str] = mapped_column(String(200), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    suggested_change: Mapped[str] = mapped_column(Text, default="")
    proposed_system_prompt: Mapped[str] = mapped_column(Text, default="")
    # agent_run | final_evaluation
    source: Mapped[str] = mapped_column(String(32), default="agent_run")
    # pending | approved | rejected
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    resulting_version_tag: Mapped[str] = mapped_column(String(64), default="")
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ArenaSeason(Base):
    __tablename__ = "arena_seasons"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    season_number: Mapped[int] = mapped_column(Integer, default=1)
    mode: Mapped[str] = mapped_column(String(32), default=AccountMode.VIRTUAL_OVERRIDE.value)

    # Autopilot & configurable duration
    autopilot_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    autopilot_reset_cash_on_paper: Mapped[bool] = mapped_column(Boolean, default=False)
    duration_days: Mapped[int] = mapped_column(Integer, default=30)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # Budget & survival rules
    initial_budget_czk: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("1000.00"))
    target_benchmark: Mapped[str] = mapped_column(String(32), default="^GSPC")
    target_min_return_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("2.0"))
    max_drawdown_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("15.0"))

    # Risk & diversification limits (configurable per season)
    max_position_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("50.0"))
    max_sector_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("60.0"))
    max_currency_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("80.0"))
    max_risk_per_trade_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("3.0"))
    min_trade_czk: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("100.0"))
    max_trades_per_day: Mapped[int] = mapped_column(Integer, default=2)
    # How much the user can afford to lose over the whole season. NULL =
    # default 20 % of initial_budget_czk (see app.risk_policy). While
    # budget remains the agent may take bounded risk; exhausted budget
    # blocks new BUYs in the guard.
    loss_budget_czk: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    # auto (derived from the loss budget, see app.risk_policy) or a manual
    # override: conservative | balanced | aggressive
    risk_appetite: Mapped[str] = mapped_column(
        String(32), default="auto", server_default="auto"
    )
    # Multi-agent: which provider/model this agent prefers. "auto" keeps the
    # quota-driven order; a named provider is tried first, others stay as
    # named fallback. preferred_model applies to openrouter/anthropic.
    preferred_provider: Mapped[str] = mapped_column(
        String(32), default="auto", server_default="auto"
    )
    preferred_model: Mapped[str] = mapped_column(String(128), default="", server_default="")
    # Strategy agent: balanced | dip_buy | breakout (see app.strategy).
    strategy: Mapped[str] = mapped_column(String(32), default="balanced", server_default="balanced")
    # Sharp-move scanner: wake the agent when a tracked ticker moves
    # scanner_threshold_pct within 15 minutes (0-token, no model call).
    scanner_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    scanner_threshold_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("2.0"), server_default="2.0")
    scanner_cooldown_minutes: Mapped[int] = mapped_column(Integer, default=60, server_default="60")
    # Trailing take-profit: ratchet the stop-loss up behind the highest
    # price once the position is up trailing_activation_pct; never down.
    trailing_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    trailing_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("5.0"), server_default="5.0")
    trailing_activation_pct: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("3.0"), server_default="3.0")
    keep_native_currency_on_sell: Mapped[bool] = mapped_column(Boolean, default=True)

    status: Mapped[str] = mapped_column(String(32), default=SeasonStatus.ACTIVE.value, index=True)
    prompt_version_id: Mapped[str | None] = mapped_column(ForeignKey("prompt_versions.id"), nullable=True)
    post_mortem_lessons: Mapped[list] = mapped_column(JSONVariant, default=list)
    bootstrap_completed: Mapped[bool] = mapped_column(Boolean, default=False)
    rss_feeds: Mapped[list] = mapped_column(JSONVariant, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship(back_populates="seasons")
    whitelist: Mapped[list["WhitelistInstrument"]] = relationship(back_populates="season", cascade="all, delete-orphan")
    blacklist: Mapped[list["BlacklistInstrument"]] = relationship(back_populates="season", cascade="all, delete-orphan")
    cash_balances: Mapped[list["VirtualCashBalance"]] = relationship(back_populates="season", cascade="all, delete-orphan")
    positions: Mapped[list["VirtualPosition"]] = relationship(back_populates="season", cascade="all, delete-orphan")


class WhitelistInstrument(Base):
    __tablename__ = "whitelist_instruments"
    __table_args__ = (UniqueConstraint("season_id", "t212_ticker", name="uq_season_t212_ticker"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    t212_ticker: Mapped[str] = mapped_column(String(64))
    yf_ticker: Mapped[str] = mapped_column(String(64), index=True)
    display_name: Mapped[str] = mapped_column(String(128), default="")
    currency: Mapped[str] = mapped_column(String(12), default="USD")
    sector: Mapped[str] = mapped_column(String(64), default="Unknown")
    quantity_precision: Mapped[int] = mapped_column(Integer, default=6)
    unlocked_user_shares: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    is_ticker_halted: Mapped[bool] = mapped_column(Boolean, default=False)
    halt_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Tracked-instrument provenance (patch 3): the table keeps its historic
    # name, but rows are no longer an allowlist — they are the tickers this
    # arena tracks. Anything not on the season blacklist may be added.
    added_by: Mapped[str] = mapped_column(String(16), default="user", server_default="user")
    add_reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    season: Mapped["ArenaSeason"] = relationship(back_populates="whitelist")


class BlacklistInstrument(Base):
    """Per-arena blacklist (patch 3). Blocks tracking and buying everywhere
    (snapshots, scanner, strategies, MCP). The user manages it; the agent may
    only ADD entries with a short reason, never remove them. A held position
    keeps SL/TP protection and may still be sold."""

    __tablename__ = "blacklist_instruments"
    __table_args__ = (UniqueConstraint("season_id", "t212_ticker", name="uq_season_blacklist_t212"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    t212_ticker: Mapped[str] = mapped_column(String(64))
    yf_ticker: Mapped[str] = mapped_column(String(64), default="", index=True)
    display_name: Mapped[str] = mapped_column(String(128), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    added_by: Mapped[str] = mapped_column(String(16), default="user", server_default="user")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    season: Mapped["ArenaSeason"] = relationship(back_populates="blacklist")


class VirtualCashBalance(Base):
    __tablename__ = "virtual_cash_balances"
    __table_args__ = (UniqueConstraint("season_id", "currency", name="uq_season_currency"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    currency: Mapped[str] = mapped_column(String(12))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0"))
    reserved_amount: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    season: Mapped["ArenaSeason"] = relationship(back_populates="cash_balances")


class PendingOrder(Base):
    __tablename__ = "pending_orders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    client_cycle_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    side: Mapped[str] = mapped_column(String(8))  # BUY | SELL
    t212_ticker: Mapped[str] = mapped_column(String(64))
    yf_ticker: Mapped[str] = mapped_column(String(64))
    requested_quantity: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    reserved_currency: Mapped[str] = mapped_column(String(12), default="CZK")
    reserved_amount: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0"))
    t212_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default=PendingOrderStatus.RESERVED.value, index=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class VirtualPosition(Base):
    __tablename__ = "virtual_positions"
    __table_args__ = (UniqueConstraint("season_id", "t212_ticker", name="uq_season_position_ticker"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    t212_ticker: Mapped[str] = mapped_column(String(64))
    yf_ticker: Mapped[str] = mapped_column(String(64))
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    avg_entry_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0"))
    currency: Mapped[str] = mapped_column(String(12), default="USD")
    stop_loss: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    take_profit: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    latest_thesis_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    strategy: Mapped[str] = mapped_column(String(32), default="balanced", server_default="balanced")
    highest_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    season: Mapped["ArenaSeason"] = relationship(back_populates="positions")


class QuotaPolicy(Base):
    __tablename__ = "quota_policies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True)
    # 4 independent Antigravity thresholds
    floor_5h_pct: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("40.00"))
    floor_weekly_pct: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("30.00"))
    bot_cap_5h_pct: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("25.00"))
    bot_cap_weekly_pct: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("35.00"))
    # OpenRouter Free daily limits
    openrouter_daily_limit: Mapped[int] = mapped_column(Integer, default=50)
    openrouter_urgent_reserve: Mapped[int] = mapped_column(Integer, default=10)
    critical_fallback_mode: Mapped[str] = mapped_column(String(16), default="FALLBACK")  # FALLBACK | DEFER
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class QuotaUsageLog(Base):
    __tablename__ = "quota_usage_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str] = mapped_column(String(32))  # agy | openrouter
    model_used: Mapped[str] = mapped_column(String(128), default="")
    delta_5h_pct: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("0"))
    delta_weekly_pct: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("0"))
    remaining_5h_after: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    remaining_weekly_after: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    window_5h_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    window_weekly_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    priority: Mapped[str] = mapped_column(String(16), default="routine")
    # Real model-call cost (patch 6). One row = one provider call.
    # cost_* are NULL when the price is unknown — never an invented zero.
    # Free models/local servers are an explicit 0 with cost_source naming
    # why. Cost is a separate report item / season goal, never deducted
    # from the arena cash.
    season_id: Mapped[str | None] = mapped_column(
        ForeignKey("arena_seasons.id", ondelete="SET NULL"), nullable=True, index=True
    )
    call_kind: Mapped[str] = mapped_column(String(32), default="", server_default="")
    run_kind: Mapped[str] = mapped_column(String(16), default="live", server_default="live")
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    cost_czk: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    fx_usd_czk: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    # provider_reported | user_pricing | free_model | free_local |
    # quota_included | unknown
    cost_source: Mapped[str] = mapped_column(String(32), default="unknown", server_default="unknown")
    cost_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class Monitor(Base):
    __tablename__ = "monitors"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    t212_ticker: Mapped[str] = mapped_column(String(64))
    yf_ticker: Mapped[str] = mapped_column(String(64), index=True)
    condition: Mapped[str] = mapped_column(String(24))  # price_above | price_below | auto_sl | auto_tp
    threshold: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    poll_tier: Mapped[str] = mapped_column(String(16), default=PollTier.NORMAL.value)
    cooldown_minutes: Mapped[int] = mapped_column(Integer, default=60)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ScheduledWakeup(Base):
    __tablename__ = "scheduled_wakeups"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    run_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    recurrence: Mapped[str | None] = mapped_column(String(64), nullable=True)  # none | daily_us_open | cron
    priority: Mapped[str] = mapped_column(String(16), default="routine")  # routine | critical
    # Optional primary emphasis for this check. It guides the next run but
    # never replaces the agent's full portfolio/risk responsibilities.
    focus: Mapped[str] = mapped_column(Text, default="")
    context_note: Mapped[str] = mapped_column(Text, default="")
    # pending | deferred | running | executed | superseded | cancelled
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MarketCache(Base):
    __tablename__ = "market_cache"

    yf_ticker: Mapped[str] = mapped_column(String(64), primary_key=True)
    price: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    prev_close: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    currency: Mapped[str] = mapped_column(String(12), default="USD")
    is_regular_market_hours: Mapped[bool] = mapped_column(Boolean, default=False)
    rsi_14: Mapped[Decimal | None] = mapped_column(Numeric(10, 4), nullable=True)
    atr_14: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    sma_20: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    sma_50: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    volume: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    avg_volume: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    price_history_json: Mapped[list] = mapped_column(
        JSONVariant, default=list, server_default="[]"
    )
    sanitized_news_json: Mapped[list] = mapped_column(JSONVariant, default=list)
    daily_ohlcv_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ExchangeSchedule(Base):
    __tablename__ = "exchange_schedules"

    exchange_code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    schedule_json: Mapped[dict] = mapped_column(JSONVariant, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class T212InstrumentCache(Base):
    __tablename__ = "t212_instruments_cache"

    t212_ticker: Mapped[str] = mapped_column(String(64), primary_key=True)
    short_name: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    isin: Mapped[str] = mapped_column(String(32), default="")
    currency: Mapped[str] = mapped_column(String(12), default="USD")
    instrument_type: Mapped[str] = mapped_column(String(32), default="STOCK")
    suggested_yf_ticker: Mapped[str] = mapped_column(String(64), default="")
    # starter = built-in seed (not proof of tradability), t212 = real sync.
    source: Mapped[str] = mapped_column(String(16), default="starter", server_default="starter")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TradeThesis(Base):
    __tablename__ = "trade_theses"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    t212_ticker: Mapped[str] = mapped_column(String(64))
    yf_ticker: Mapped[str] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(16))  # BUY | SELL | HOLD
    executed: Mapped[bool] = mapped_column(Boolean, default=False)
    entry_price: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    stop_loss: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    take_profit: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    horizon_days: Mapped[int] = mapped_column(Integer, default=7)
    confidence: Mapped[Decimal] = mapped_column(Numeric(5, 4), default=Decimal("0.5"))
    bull_case: Mapped[list] = mapped_column(JSONVariant, default=list)
    bear_case: Mapped[list] = mapped_column(JSONVariant, default=list)
    devil_advocate_verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    invalidation_reason: Mapped[str] = mapped_column(Text, default="")
    provider: Mapped[str] = mapped_column(String(32))  # agy | openrouter
    model_used: Mapped[str] = mapped_column(String(128))  # concrete model ID returned by provider
    prompt_version_tag: Mapped[str] = mapped_column(String(64), default="v1")
    grounding_status: Mapped[str] = mapped_column(String(32), default=GroundingStatus.PASSED.value)
    grounding_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    strategy: Mapped[str] = mapped_column(String(32), default="balanced", server_default="balanced")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ThesisEvaluation(Base):
    __tablename__ = "thesis_evaluations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    thesis_id: Mapped[str] = mapped_column(ForeignKey("trade_theses.id", ondelete="CASCADE"), unique=True, index=True)
    triple_barrier_outcome: Mapped[str] = mapped_column(String(24))  # TP | SL | TIME_EXPIRED | OPEN
    realized_return_pct: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0"))
    benchmark_return_pct: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0"))
    alpha_vs_benchmark_pct: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0"))
    brier_score: Mapped[Decimal | None] = mapped_column(Numeric(8, 6), nullable=True)
    mae_pct: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0"))
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SurvivalJournal(Base):
    __tablename__ = "survival_journal"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    entry_type: Mapped[str] = mapped_column(String(32), default="run")  # bootstrap | run | weekly_summary | post_mortem
    summary: Mapped[str] = mapped_column(Text)
    hud_snapshot: Mapped[dict] = mapped_column(JSONVariant, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class AgentRun(Base):
    """Read-only record of one agent run: inputs, prompt, raw outputs, verdict.

    Lets the owner see what data the agent reasoned over and how it reasoned,
    including failed/hard-fail attempts. Never stores credentials or tokens.
    """

    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    trigger_reason: Mapped[str] = mapped_column(String(64), default="scheduled")
    focus: Mapped[str] = mapped_column(Text, default="")
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    deferred: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(32), default="ok")
    error: Mapped[str] = mapped_column(Text, default="")
    provider: Mapped[str] = mapped_column(String(32), default="")
    model_used: Mapped[str] = mapped_column(String(128), default="")
    prompt_version_tag: Mapped[str] = mapped_column(String(64), default="v1")
    summary: Mapped[str] = mapped_column(Text, default="")
    input_snapshot: Mapped[dict] = mapped_column(JSONVariant, default=dict)
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    prompt_preview: Mapped[str] = mapped_column(Text, default="")
    raw_outputs: Mapped[list] = mapped_column(JSONVariant, default=list)
    grounding_status: Mapped[str] = mapped_column(String(32), default="")
    grounding_notes: Mapped[str] = mapped_column(Text, default="")
    decision: Mapped[dict | None] = mapped_column(JSONVariant, nullable=True)
    devil_advocate: Mapped[dict | None] = mapped_column(JSONVariant, nullable=True)
    # Impartial advisor record (patch 6): advice, stance, reason,
    # confidence, whether the agent followed it and why. None = the
    # agent did not invoke the advisor in this run (at most once/run).
    advisor: Mapped[dict | None] = mapped_column(JSONVariant, nullable=True)
    execution: Mapped[dict | None] = mapped_column(JSONVariant, nullable=True)
    # Ordered operational timeline: provider selection, every model call,
    # grounding, execution and scheduling. Contents are sanitized and never
    # include prompts, raw outputs, credentials or tokens.
    events: Mapped[list] = mapped_column(JSONVariant, default=list)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class OrderAuditLog(Base):
    __tablename__ = "order_audit_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    season_id: Mapped[str] = mapped_column(ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True)
    client_cycle_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(32))  # BUY | SELL | MONITOR | WAKEUP | AUTO_SL | AUTO_TP
    t212_ticker: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    fill_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    fx_fee_czk: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(12), nullable=True)
    status_code: Mapped[str] = mapped_column(String(64))  # 200 | 403 | RATE_LIMIT_BUDGET_EXCEEDED | SPLIT_BREAKER | STALE_DATA
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    level: Mapped[str] = mapped_column(String(16), default="info")  # info | warning | critical
    title: Mapped[str] = mapped_column(String(200))
    message: Mapped[str] = mapped_column(Text)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class NotificationPreference(Base):
    """Per-user notification channels + events (in-app / Discord / e-mail)."""

    __tablename__ = "notification_preferences"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True
    )
    # {"in_app": true, "discord": true, "telegram": false, "email": false}
    channels: Mapped[dict] = mapped_column(JSONVariant, default=dict)
    # {"trade": true, "loss_budget": true, "run_failed": true}
    events: Mapped[dict] = mapped_column(JSONVariant, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class UserModelRouting(Base):
    """Per-user model assignment per action (decision / devil's advocate /
    diary / post-mortem) plus one global fallback.

    ``assignments`` shape (normalized by app.llm_router.router):
    {"decision": {"primary": {"provider": "nvidia", "model": "..."},
                  "fallback": {"provider": "groq", "model": ""}}, ...}
    ``global_fallback`` is one {"provider": ..., "model": ...} choice;
    provider "auto" means "no explicit choice" everywhere.
    """

    __tablename__ = "user_model_routing"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True
    )
    assignments: Mapped[dict] = mapped_column(
        JSONVariant, default=dict, server_default="{}"
    )
    global_fallback: Mapped[dict] = mapped_column(
        JSONVariant, default=dict, server_default="{}"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class SeasonFinalEvaluation(Base):
    """Structured end-of-season evaluation (early finish or period end).

    ``metrics`` holds deterministic numbers computed from runs, theses and
    orders; ``report`` holds the sectioned findings/recommendations
    (prompt vs system split). One row per season, created exactly once.
    """

    __tablename__ = "season_final_evaluations"
    __table_args__ = (UniqueConstraint("season_id", name="uq_final_eval_season"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    season_id: Mapped[str] = mapped_column(
        ForeignKey("arena_seasons.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # early | period_end
    trigger: Mapped[str] = mapped_column(String(16), default="early")
    # completed | completed_without_model
    status: Mapped[str] = mapped_column(String(32), default="completed")
    reason: Mapped[str] = mapped_column(Text, default="")
    metrics: Mapped[dict] = mapped_column(JSONVariant, default=dict, server_default="{}")
    report: Mapped[dict] = mapped_column(JSONVariant, default=dict, server_default="{}")
    provider: Mapped[str] = mapped_column(String(32), default="")
    model_used: Mapped[str] = mapped_column(String(128), default="")
    model_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


Index("ix_order_audit_season_created", OrderAuditLog.season_id, OrderAuditLog.created_at)
Index("ix_quota_usage_user_created", QuotaUsageLog.user_id, QuotaUsageLog.created_at)
