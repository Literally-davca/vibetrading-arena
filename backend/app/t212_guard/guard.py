from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.crypto import decrypt_secret_dict
from app.db.models import (
    AccountMode,
    ArenaSeason,
    EncryptedCredential,
    MarketCache,
    Monitor,
    OrderAuditLog,
    PendingOrder,
    PendingOrderStatus,
    PollTier,
    SeasonStatus,
    VirtualCashBalance,
    BlacklistInstrument,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.market_data.worker import get_fx_rate_to_czk, is_price_stale
from app.notifications.dispatcher import send_notification
from app.risk_policy import (
    CASH_RESERVE_FRACTION,
    LossBudgetState,
    default_stop_loss,
    derive_risk_profile,
    effective_loss_budget_czk,
    effective_max_position_pct,
    effective_max_risk_per_trade_pct,
    loss_budget_state,
    max_amount_for_risk,
    trade_risk_czk,
)
from app.portfolio_policy import max_position_czk
from app.t212_guard.client import T212ApiError, Trading212Client

logger = logging.getLogger(__name__)

SAFETY_BUFFER_PCT = Decimal("0.02")  # 2% safety buffer on BUY CZK -> quantity
FX_FEE_RATE = Decimal("0.0015")      # Trading 212 0.15% FX fee (risk_policy.FX_FEE_RATE)

# Remote (T212) order statuses. Settlement happens ONLY for FILLED
# (partial fills settle the filledQuantity). REJECTED/CANCELLED never
# settle: the reservation is released and the position is untouched.
REMOTE_FILLED = "FILLED"
REMOTE_REJECTED = frozenset({"REJECTED", "CANCELLED", "CANCELED", "EXPIRED"})
REMOTE_PENDING = frozenset({"LOCAL", "NEW", "UNCONFIRMED", "CONFIRMED", "SUBMITTED", "PENDING"})


def parse_remote_order(resp: dict[str, Any], requested_qty: Decimal) -> tuple[str, Decimal, Decimal | None]:
    """Return (remote_status, filled_qty, fill_price) from a T212 order payload.

    filled_qty is only meaningful when remote_status == FILLED; a missing
    status with a positive filledQuantity is treated as FILLED for
    backwards compatibility with payloads that omit the status.
    """
    status = str(resp.get("status", "") or "").upper()
    raw_filled = resp.get("filledQuantity")
    filled_qty = abs(Decimal(str(raw_filled))) if raw_filled not in (None, "") else None
    if not status and filled_qty:
        status = REMOTE_FILLED
    if status == REMOTE_FILLED and filled_qty is None:
        filled_qty = abs(requested_qty)
    fill_price: Decimal | None = None
    raw_value = resp.get("filledValue")
    if raw_value not in (None, "") and filled_qty:
        fill_price = (abs(Decimal(str(raw_value))) / filled_qty).quantize(Decimal("0.000001"))
    return status, (filled_qty or Decimal("0")), fill_price


async def ensure_auto_sl_tp_monitors(
    db: AsyncSession,
    *,
    user_id: str,
    season_id: str,
    t212_ticker: str,
    yf_ticker: str,
    stop_loss: Decimal | None,
    take_profit: Decimal | None,
    expires_at: Any,
) -> None:
    """Create deterministic auto_sl/auto_tp monitors unless active ones exist."""
    for condition, threshold, label in (
        ("auto_sl", stop_loss, "Stop-Loss"),
        ("auto_tp", take_profit, "Take-Profit"),
    ):
        if threshold is None or Decimal(str(threshold)) <= 0:
            continue
        existing = await db.execute(
            select(Monitor).where(
                Monitor.season_id == season_id,
                Monitor.t212_ticker == t212_ticker,
                Monitor.condition == condition,
                Monitor.is_active.is_(True),
            )
        )
        existing_mon = existing.scalar_one_or_none()
        if existing_mon is not None:
            # Keep the deterministic monitor in sync when the stop was
            # raised (dokup / profit protection); never lower an SL.
            new_threshold = Decimal(str(threshold))
            if condition == "auto_sl":
                if new_threshold > Decimal(existing_mon.threshold):
                    existing_mon.threshold = new_threshold
            else:
                existing_mon.threshold = new_threshold
            continue
        db.add(
            Monitor(
                user_id=user_id,
                season_id=season_id,
                t212_ticker=t212_ticker,
                yf_ticker=yf_ticker,
                condition=condition,
                threshold=Decimal(str(threshold)),
                poll_tier=PollTier.FAST.value,
                cooldown_minutes=5,
                expires_at=expires_at,
                reason=f"Deterministic 0-token {label}",
            )
        )


@dataclass
class GuardResult:
    ok: bool
    status_code: str
    detail: str
    order_id: str | None = None
    filled_quantity: Decimal | None = None
    fill_price: Decimal | None = None
    currency: str | None = None
    fx_rate: Decimal | None = None
    fx_fee_czk: Decimal | None = None


def quantize_down(value: Decimal, precision: int) -> Decimal:
    """Always round fractional share quantities DOWN to instrument precision."""
    step = Decimal("1").scaleb(-precision)
    return value.quantize(step, rounding=ROUND_DOWN)


def detect_overnight_split_gap(current_price: Decimal, prev_close: Decimal | None) -> bool:
    """Return True if overnight gap exceeds SPLIT_BREAKER_GAP_PCT (default 25%)."""
    if prev_close is None or prev_close <= 0 or current_price <= 0:
        return False
    settings = get_settings()
    gap_pct = (abs(current_price - prev_close) / prev_close) * Decimal("100")
    return gap_pct > Decimal(str(settings.split_breaker_gap_pct))


class T212Guard:
    """Hard guardrail proxy over Trading 212 with Decimal math, row locks, and 2-phase cash reserve."""

    async def _audit(
        self,
        db: AsyncSession,
        season: ArenaSeason,
        action: str,
        status_code: str,
        detail: str,
        t212_ticker: str | None = None,
        client_cycle_id: str | None = None,
        quantity: Decimal | None = None,
        fill_price: Decimal | None = None,
        fx_rate: Decimal | None = None,
        fx_fee_czk: Decimal | None = None,
        currency: str | None = None,
        commit_if_rejected: bool = True,
    ) -> None:
        db.add(
            OrderAuditLog(
                user_id=season.user_id,
                season_id=season.id,
                client_cycle_id=client_cycle_id,
                action=action,
                t212_ticker=t212_ticker,
                quantity=quantity,
                fill_price=fill_price,
                fx_rate=fx_rate,
                fx_fee_czk=fx_fee_czk,
                currency=currency,
                status_code=status_code,
                detail=detail,
            )
        )
        await db.flush()
        if commit_if_rejected and status_code not in ("200", "202_SUBMITTED"):
            await db.commit()

    async def _get_t212_client(self, db: AsyncSession, user_id: str) -> Trading212Client:
        settings = get_settings()
        provider = "t212_live" if settings.t212_env == "live" else "t212_demo"
        res = await db.execute(
            select(EncryptedCredential).where(
                EncryptedCredential.user_id == user_id,
                EncryptedCredential.provider == provider,
            )
        )
        cred = res.scalar_one_or_none()
        if cred is None:
            raise ValueError(f"Missing encrypted Trading 212 credential for {provider}")
        payload = decrypt_secret_dict(cred.encrypted_payload)
        return Trading212Client(
            api_key=payload.get("api_key", ""),
            api_secret=payload.get("api_secret"),
            env=settings.t212_env,
        )

    async def compute_total_equity_czk(self, db: AsyncSession, season: ArenaSeason) -> Decimal:
        """Mark-to-market total equity (all currency cash pockets + open positions) in CZK."""
        total = Decimal("0")

        cash_res = await db.execute(
            select(VirtualCashBalance).where(VirtualCashBalance.season_id == season.id)
        )
        for pocket in cash_res.scalars().all():
            fx = await get_fx_rate_to_czk(db, pocket.currency)
            total += Decimal(pocket.amount) * fx

        pos_res = await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.quantity > 0,
            )
        )
        for pos in pos_res.scalars().all():
            mc_res = await db.execute(select(MarketCache).where(MarketCache.yf_ticker == pos.yf_ticker))
            mc = mc_res.scalar_one_or_none()
            price = Decimal(mc.price) if mc is not None else Decimal(pos.avg_entry_price)
            fx = await get_fx_rate_to_czk(db, pos.currency)
            total += Decimal(pos.quantity) * price * fx

        return total.quantize(Decimal("0.01"))

    async def compute_loss_budget_state(
        self, db: AsyncSession, season: ArenaSeason, equity_czk: Decimal | None = None
    ) -> LossBudgetState:
        """Loss budget usage: net season loss + downside still open to SLs."""
        equity = equity_czk if equity_czk is not None else await self.compute_total_equity_czk(db, season)
        open_risk = Decimal("0")
        pos_res = await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.quantity > 0,
            )
        )
        for pos in pos_res.scalars().all():
            mc_res = await db.execute(select(MarketCache).where(MarketCache.yf_ticker == pos.yf_ticker))
            mc = mc_res.scalar_one_or_none()
            price = Decimal(mc.price) if mc is not None else Decimal(pos.avg_entry_price)
            fx = await get_fx_rate_to_czk(db, pos.currency)
            qty = Decimal(pos.quantity)
            if pos.stop_loss is not None and Decimal(pos.stop_loss) < price:
                # Only the *additional* drop to the stop counts here; the
                # loss already incurred is in current_loss via equity.
                open_risk += (price - Decimal(pos.stop_loss)) * qty * fx
            elif pos.stop_loss is None:
                # No stop at all: the whole position value is at risk.
                open_risk += price * qty * fx
        return loss_budget_state(
            budget_czk=effective_loss_budget_czk(season),
            initial_budget_czk=Decimal(season.initial_budget_czk),
            equity_czk=equity,
            open_risk_czk=open_risk,
        )

    async def check_and_trigger_kill_switch(self, db: AsyncSession, season: ArenaSeason) -> bool:
        """Freeze new buys if drawdown >= max_drawdown_pct; existing SL/TP remain active.

        The user's loss budget wins when it allows more loss than the
        drawdown cap: someone who explicitly budgets 200 CZK of loss on a
        1000 CZK season must not be kill-switched at the 15 % default.
        A smaller loss budget blocks BUYs earlier in buy_czk instead.
        """
        if season.status != SeasonStatus.ACTIVE.value:
            return season.status == SeasonStatus.KILL_SWITCHED.value

        equity = await self.compute_total_equity_czk(db, season)
        initial = Decimal(season.initial_budget_czk)
        if initial <= 0:
            return False

        drawdown_pct = ((initial - equity) / initial) * Decimal("100")
        loss_budget_pct = (effective_loss_budget_czk(season) / initial) * Decimal("100")
        limit_pct = max(Decimal(season.max_drawdown_pct), loss_budget_pct)
        if drawdown_pct >= limit_pct:
            season.status = SeasonStatus.KILL_SWITCHED.value
            await send_notification(
                db,
                user_id=season.user_id,
                level="critical",
                title=f"Kill-Switch aktivován ({season.name})",
                message=(
                    f"Drawdown dosáhl -{drawdown_pct:.2f} % (limit -{limit_pct:.2f} %, "
                    f"rozpočet na ztrátu {effective_loss_budget_czk(season)} CZK). "
                    "Nové nákupy jsou zmrazeny; existující pozice si dál drží své SL/TP."
                ),
            )
            await db.flush()
            return True
        return False

    async def trigger_split_breaker(
        self,
        db: AsyncSession,
        season: ArenaSeason,
        instrument: WhitelistInstrument,
        current_price: Decimal,
        prev_close: Decimal,
    ) -> None:
        """Halt auto-SL for a ticker when overnight gap exceeds 25% (probable stock split)."""
        instrument.is_ticker_halted = True
        instrument.halt_reason = (
            f"Split Circuit Breaker: overnight gap {prev_close} -> {current_price} (>25%)."
        )
        # Pause auto_sl monitors for this ticker
        mon_res = await db.execute(
            select(Monitor).where(
                Monitor.season_id == season.id,
                Monitor.t212_ticker == instrument.t212_ticker,
                Monitor.condition == "auto_sl",
                Monitor.is_active.is_(True),
            )
        )
        for mon in mon_res.scalars().all():
            mon.is_active = False

        await self._audit(
            db,
            season,
            action="AUTO_SL",
            status_code="SPLIT_BREAKER",
            detail=instrument.halt_reason,
            t212_ticker=instrument.t212_ticker,
        )
        await send_notification(
            db,
            user_id=season.user_id,
            level="critical",
            title=f"Split Circuit Breaker: {instrument.yf_ticker}",
            message=(
                f"Detekován noční gap >25 % ({prev_close} → {current_price}). "
                "Automatický Stop-Loss pro tento ticker byl pozastaven. Ověř prosím stock split."
            ),
        )

    async def buy_czk(
        self,
        db: AsyncSession,
        season_id: str,
        t212_ticker: str,
        amount_czk: Decimal,
        client_cycle_id: str,
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        thesis_id: str | None = None,
    ) -> GuardResult:
        amount_czk = Decimal(str(amount_czk))

        # 1. Row-level lock on ArenaSeason to prevent SL/TP vs MCP races
        s_res = await db.execute(
            select(ArenaSeason).where(ArenaSeason.id == season_id).with_for_update()
        )
        season = s_res.scalar_one_or_none()
        if season is None:
            return GuardResult(False, "404", "Season not found")

        # Idempotency check on client_cycle_id
        dup_res = await db.execute(
            select(PendingOrder).where(PendingOrder.client_cycle_id == client_cycle_id)
        )
        existing_order = dup_res.scalar_one_or_none()
        if existing_order is not None:
            return GuardResult(
                ok=existing_order.status == PendingOrderStatus.FILLED.value,
                status_code="409_IDEMPOTENT",
                detail=f"Duplicate client_cycle_id={client_cycle_id} (status={existing_order.status})",
                order_id=existing_order.id,
            )

        # Season status & Kill-Switch
        if season.status != SeasonStatus.ACTIVE.value:
            msg = f"Season is not active (status={season.status})"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        if await self.check_and_trigger_kill_switch(db, season):
            msg = "Kill-Switch triggered: new buys are frozen"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        # 2. Blacklist + tracked check (patch 3: anything not blacklisted
        # may be bought once tracked and priced; untracked never buys).
        bl_res = await db.execute(
            select(BlacklistInstrument).where(
                BlacklistInstrument.season_id == season.id,
                BlacklistInstrument.t212_ticker == t212_ticker,
            )
        )
        blacklisted = bl_res.scalar_one_or_none()
        if blacklisted is not None:
            msg = (
                f"Ticker {t212_ticker} je na blacklistu arény"
                + (f" (důvod: {blacklisted.reason})" if blacklisted.reason else "")
                + "; nákup je zakázaný"
            )
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)
        wl_res = await db.execute(
            select(WhitelistInstrument).where(
                WhitelistInstrument.season_id == season.id,
                WhitelistInstrument.t212_ticker == t212_ticker,
            )
        )
        instrument = wl_res.scalar_one_or_none()
        if instrument is None:
            msg = (
                f"Ticker {t212_ticker} aréna nesleduje; nejdřív ho přidej do "
                "sledovaných (ověří se katalog T212 a cenová data)"
            )
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        if instrument.is_ticker_halted:
            msg = f"Ticker {t212_ticker} is halted: {instrument.halt_reason}"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        # 3. Dokup (patch 9): buying more of a held position is allowed
        # from free cash — most money where the agent believes most.
        # The position cap below counts existing value + new amount, the
        # stop-loss never moves down, and settlement weighted-averages
        # the entry. An unsettled BUY for the ticker still blocks.
        pos_res = await db.execute(
            select(VirtualPosition)
            .where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.t212_ticker == t212_ticker,
            )
            .with_for_update()
        )
        existing_pos = pos_res.scalar_one_or_none()
        is_dokup = existing_pos is not None and Decimal(existing_pos.quantity) > 0
        old_quantity = Decimal(existing_pos.quantity) if is_dokup else Decimal("0")
        old_avg_entry = Decimal(existing_pos.avg_entry_price or 0) if is_dokup else Decimal("0")
        old_stop_loss = (
            Decimal(existing_pos.stop_loss)
            if is_dokup and existing_pos.stop_loss is not None else None
        )

        # An earlier BUY for this ticker that was committed/sent but not
        # yet settled also blocks a new BUY (the position row is still
        # flat until reconciliation, so the pyramiding check above is
        # not enough on its own).
        inflight_res = await db.execute(
            select(PendingOrder).where(
                PendingOrder.season_id == season.id,
                PendingOrder.side == "BUY",
                PendingOrder.t212_ticker == t212_ticker,
                PendingOrder.status.in_(
                    [
                        PendingOrderStatus.RESERVED.value,
                        PendingOrderStatus.SUBMITTED.value,
                        PendingOrderStatus.NEEDS_RECONCILE.value,
                    ]
                ),
            )
        )
        if inflight_res.scalar_one_or_none() is not None:
            msg = f"An unsettled BUY for {t212_ticker} is already in flight; reconcile it first"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        # 4. Daily trade frequency cap. Submitted (202_SUBMITTED) orders
        # count too, not just filled ones: an order already sent to T212
        # is a trade for cap purposes even before it fills. Pending
        # orders committed before submission are unioned in (deduplicated
        # by client_cycle_id) so a crash between commit and the audit
        # write cannot slip past the cap.
        day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        audit_res = await db.execute(
            select(OrderAuditLog.client_cycle_id).where(
                OrderAuditLog.season_id == season.id,
                OrderAuditLog.action == "BUY",
                OrderAuditLog.status_code.in_(["200", "202_SUBMITTED"]),
                OrderAuditLog.created_at >= day_start,
            )
        )
        counted_cycles = {c for c in audit_res.scalars().all() if c}
        pending_res = await db.execute(
            select(PendingOrder.client_cycle_id).where(
                PendingOrder.season_id == season.id,
                PendingOrder.side == "BUY",
                PendingOrder.status.in_(
                    [
                        PendingOrderStatus.RESERVED.value,
                        PendingOrderStatus.SUBMITTED.value,
                        PendingOrderStatus.NEEDS_RECONCILE.value,
                        PendingOrderStatus.FILLED.value,
                    ]
                ),
                PendingOrder.created_at >= day_start,
            )
        )
        counted_cycles.update(c for c in pending_res.scalars().all() if c)
        trades_today = len(counted_cycles)
        if trades_today >= season.max_trades_per_day:
            msg = f"Daily trade limit reached ({trades_today}/{season.max_trades_per_day})"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        # 5. Min trade size & risk concentration limits
        if amount_czk < Decimal(season.min_trade_czk):
            msg = f"Order {amount_czk} CZK is below min_trade_czk ({season.min_trade_czk} CZK)"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        total_equity_czk = await self.compute_total_equity_czk(db, season)
        # Effective appetite derives automatically from the loss budget and
        # how much of it is already consumed (manual override wins).
        budget_state = await self.compute_loss_budget_state(db, season, total_equity_czk)
        risk_profile, _derivation = derive_risk_profile(season, budget_state)
        eff_max_position_pct = effective_max_position_pct(season, risk_profile)
        # Patch 9: one position max 60 % of the budget; existing value
        # counts, so a dokup cannot creep past the cap. Resize to the
        # headroom when that still meets min_trade (deploy as much as
        # allowed), otherwise reject by name.
        max_pos_czk = max_position_czk(
            initial_budget_czk=season.initial_budget_czk,
            equity_czk=total_equity_czk,
            cap_pct=eff_max_position_pct,
        )
        existing_value_czk = Decimal("0")
        if is_dokup:
            _mc = (
                await db.execute(
                    select(MarketCache).where(MarketCache.yf_ticker == existing_pos.yf_ticker)
                )
            ).scalar_one_or_none()
            _price = Decimal(_mc.price) if _mc is not None else old_avg_entry
            _fx = await get_fx_rate_to_czk(db, existing_pos.currency)
            existing_value_czk = (old_quantity * _price * _fx).quantize(Decimal("0.01"))
        if existing_value_czk + amount_czk > max_pos_czk:
            headroom_czk = (max_pos_czk - existing_value_czk).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            if headroom_czk < Decimal(season.min_trade_czk):
                msg = (
                    f"Position limit 60 %: {t212_ticker} already "
                    f"{existing_value_czk:.2f} CZK, cap {max_pos_czk:.2f} CZK "
                    f"(60 % of budget {season.initial_budget_czk} CZK, "
                    f"max_position_pct {eff_max_position_pct}%), headroom "
                    f"{max(headroom_czk, Decimal('0')):.2f} CZK below "
                    f"min_trade_czk ({season.min_trade_czk} CZK); dokup blocked, "
                    "rebalance into another ticker or trim first"
                )
                await self._audit(db, season, "BUY", "POSITION_LIMIT_60", msg, t212_ticker, client_cycle_id)
                return GuardResult(False, "POSITION_LIMIT_60", msg)
            await self._audit(
                db, season, "BUY", "POSITION_LIMIT_RESIZED",
                (
                    f"Order resized {amount_czk} -> {headroom_czk} CZK: position "
                    f"{existing_value_czk:.2f} + order would exceed cap "
                    f"{max_pos_czk:.2f} CZK (60 % of budget / "
                    f"max_position_pct {eff_max_position_pct}%)"
                ),
                t212_ticker, client_cycle_id, commit_if_rejected=False,
            )
            amount_czk = headroom_czk

        # Sector & currency diversification check
        all_pos_res = await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.quantity > 0,
            )
        )
        all_wl_res = await db.execute(
            select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id)
        )
        wl_by_t212 = {w.t212_ticker: w for w in all_wl_res.scalars().all()}

        sector_exposure_czk = amount_czk
        currency_exposure_czk = amount_czk
        for p in all_pos_res.scalars().all():
            fx_p = await get_fx_rate_to_czk(db, p.currency)
            _mc_p = (
                await db.execute(select(MarketCache).where(MarketCache.yf_ticker == p.yf_ticker))
            ).scalar_one_or_none()
            _price_p = Decimal(_mc_p.price) if _mc_p is not None else Decimal(p.avg_entry_price)
            val_czk = Decimal(p.quantity) * _price_p * fx_p
            w = wl_by_t212.get(p.t212_ticker)
            # "Unknown" is a real bucket for the sector cap, not an
            # exemption: unknown-sector exposure counts towards the
            # limit like any other sector.
            pos_sector = w.sector if w is not None else "Unknown"
            if pos_sector == (instrument.sector or "Unknown"):
                sector_exposure_czk += val_czk
            if p.currency == instrument.currency:
                currency_exposure_czk += val_czk

        if total_equity_czk > 0:
            if (sector_exposure_czk / total_equity_czk) * Decimal("100") > Decimal(season.max_sector_pct):
                msg = f"Sector exposure for {instrument.sector} exceeds max_sector_pct ({season.max_sector_pct}%)"
                await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
                return GuardResult(False, "403", msg)
            if (currency_exposure_czk / total_equity_czk) * Decimal("100") > Decimal(season.max_currency_pct):
                msg = f"Currency exposure for {instrument.currency} exceeds max_currency_pct ({season.max_currency_pct}%)"
                await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
                return GuardResult(False, "403", msg)

        # 6. Market data & Staleness Gate
        mc_res = await db.execute(
            select(MarketCache).where(MarketCache.yf_ticker == instrument.yf_ticker)
        )
        mc = mc_res.scalar_one_or_none()
        if mc is None or is_price_stale(mc.fetched_at, mc.is_regular_market_hours):
            msg = f"Market data for {instrument.yf_ticker} is missing or stale (>5 min)"
            await self._audit(db, season, "BUY", "STALE_DATA", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "STALE_DATA", msg)

        price = Decimal(mc.price)
        if price <= 0:
            return GuardResult(False, "STALE_DATA", "Invalid cached price <= 0")

        # Stop-loss is mandatory for live-money modes: without a valid
        # SL the max-risk-per-trade check cannot be evaluated, so the
        # BUY is refused instead of silently skipping the risk check.
        # (Virtual/paper mode keeps SL optional.)
        is_live_mode = season.mode in (
            AccountMode.VIRTUAL_BUDGET_ON_LIVE.value,
            AccountMode.REAL_SYNC.value,
        )
        if stop_loss is not None and (stop_loss <= 0 or stop_loss >= price):
            msg = f"Invalid stop_loss {stop_loss}: must be > 0 and below current price {price}"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)
        if is_live_mode and stop_loss is None:
            msg = "BUY without stop_loss is refused in live mode (max-risk check requires an SL)"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)
        if stop_loss is None:
            # Paper mode: instead of an unbounded-risk position (which the
            # loss budget would have to count at full value), attach the
            # profile's default stop-loss so the trade risk is bounded and
            # the auto-SL monitor protects it.
            stop_loss = default_stop_loss(price, risk_profile.appetite)
        if old_stop_loss is not None and stop_loss is not None and stop_loss < old_stop_loss:
            # Dokup must not widen risk on the whole position: the
            # existing (possibly profit-locked) stop is the floor.
            await self._audit(
                db, season, "BUY", "SL_NOT_LOWERED",
                f"Dokup stop-loss {stop_loss} below existing {old_stop_loss}; "
                "keeping the higher stop (profit protection never moves down)",
                t212_ticker, client_cycle_id, commit_if_rejected=False,
            )
            stop_loss = old_stop_loss

        # Max risk per trade check (effective cap follows risk appetite)
        eff_max_risk_pct = effective_max_risk_per_trade_pct(season, risk_profile)
        if stop_loss is not None and stop_loss < price and total_equity_czk > 0:
            risk_czk = trade_risk_czk(amount_czk, price, stop_loss)
            max_risk_czk = (total_equity_czk * eff_max_risk_pct) / Decimal("100")
            if risk_czk > max_risk_czk:
                msg = (
                    f"Trade risk ({risk_czk:.2f} CZK) exceeds max_risk_per_trade_pct "
                    f"({eff_max_risk_pct}% = {max_risk_czk:.2f} CZK, "
                    f"risk_appetite={risk_profile.appetite})"
                )
                await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
                return GuardResult(False, "403", msg)

        # Loss budget gate: realized + unrealized loss plus open downside
        # to stop-losses must stay inside the user's season loss budget.
        # While budget remains, bounded risk is explicitly allowed; when
        # the proposed trade's stop-loss risk does not fit what remains,
        # shrink the order to fit instead of rejecting it outright (as
        # long as the shrunk order still meets min_trade_czk).
        if budget_state.exhausted:
            msg = (
                f"Loss budget exhausted: budget {budget_state.budget_czk} CZK, "
                f"current loss {budget_state.current_loss_czk} CZK + open risk "
                f"{budget_state.open_risk_czk} CZK; new BUYs are blocked until "
                "the loss budget is raised in Settings"
            )
            await self._audit(db, season, "BUY", "LOSS_BUDGET_EXHAUSTED", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "LOSS_BUDGET_EXHAUSTED", msg)
        proposed_risk_czk = trade_risk_czk(amount_czk, price, stop_loss)
        if proposed_risk_czk > budget_state.remaining_czk:
            fitted_amount = max_amount_for_risk(budget_state.remaining_czk, price, stop_loss)
            fitted_amount = fitted_amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if fitted_amount < Decimal(season.min_trade_czk):
                msg = (
                    f"Trade risk ({proposed_risk_czk:.2f} CZK) exceeds remaining loss "
                    f"budget ({budget_state.remaining_czk} CZK of {budget_state.budget_czk} CZK) "
                    f"and the largest fitting order ({fitted_amount} CZK) is below "
                    f"min_trade_czk ({season.min_trade_czk} CZK)"
                )
                await self._audit(db, season, "BUY", "LOSS_BUDGET_EXHAUSTED", msg, t212_ticker, client_cycle_id)
                return GuardResult(False, "LOSS_BUDGET_EXHAUSTED", msg)
            await self._audit(
                db,
                season,
                "BUY",
                "LOSS_BUDGET_RESIZED",
                (
                    f"Order resized {amount_czk} -> {fitted_amount} CZK so stop-loss risk "
                    f"fits remaining loss budget {budget_state.remaining_czk} CZK"
                ),
                t212_ticker,
                client_cycle_id,
                commit_if_rejected=False,
            )
            amount_czk = fitted_amount

        # 7. Lock cash balance (prefer native currency pocket if funded, else CZK pocket)
        fx_rate = await get_fx_rate_to_czk(db, instrument.currency)
        cash_res = await db.execute(
            select(VirtualCashBalance)
            .where(VirtualCashBalance.season_id == season.id)
            .with_for_update()
        )
        pockets = {c.currency: c for c in cash_res.scalars().all()}

        # Reserve counts total free cash in CZK across pockets: spending
        # a native-currency pocket must not bypass the 5 % reserve.
        _total_free_czk = Decimal("0")
        for _pocket in pockets.values():
            _fx_pocket = await get_fx_rate_to_czk(db, _pocket.currency)
            _total_free_czk += (
                Decimal(_pocket.amount) - Decimal(_pocket.reserved_amount)
            ) * _fx_pocket
        _reserve_czk = (
            Decimal(season.initial_budget_czk or 0) * CASH_RESERVE_FRACTION
        ).quantize(Decimal("0.01"))
        _fx_fee_rate = FX_FEE_RATE if instrument.currency != "CZK" else Decimal("0")
        _max_by_reserve = (
            (_total_free_czk - _reserve_czk) / (Decimal("1") + _fx_fee_rate)
        ).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if amount_czk > _max_by_reserve:
            if _max_by_reserve < Decimal(season.min_trade_czk):
                msg = (
                    f"Cash reserve: total free cash {_total_free_czk:.2f} CZK, "
                    f"required reserve {_reserve_czk:.2f} CZK (5 % of initial "
                    f"budget) leaves at most {max(_max_by_reserve, Decimal('0')):.2f} "
                    f"CZK, below min_trade_czk ({season.min_trade_czk} CZK); "
                    "BUY blocked until cash is freed (sell/rebalance)"
                )
                await self._audit(db, season, "BUY", "CASH_RESERVE", msg, t212_ticker, client_cycle_id)
                return GuardResult(False, "CASH_RESERVE", msg)
            await self._audit(
                db, season, "BUY", "CASH_RESERVE_RESIZED",
                f"Order resized {amount_czk} -> {_max_by_reserve} CZK so the "
                f"cash reserve {_reserve_czk} CZK (5 % of initial budget) stays covered",
                t212_ticker, client_cycle_id, commit_if_rejected=False,
            )
            amount_czk = _max_by_reserve

        native_pocket = pockets.get(instrument.currency)
        czk_pocket = pockets.get("CZK")

        needed_native = (amount_czk / fx_rate).quantize(Decimal("0.000001"))
        use_native = (
            native_pocket is not None
            and instrument.currency != "CZK"
            and (Decimal(native_pocket.amount) - Decimal(native_pocket.reserved_amount)) >= needed_native
        )

        if use_native and native_pocket is not None:
            spend_pocket = native_pocket
            spend_currency = instrument.currency
            reserve_amount = needed_native
            fx_fee_czk = Decimal("0")
        else:
            if czk_pocket is None:
                msg = "No CZK cash balance available"
                await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
                return GuardResult(False, "403", msg)
            available_czk = Decimal(czk_pocket.amount) - Decimal(czk_pocket.reserved_amount)
            # Patch 8 (season-1 lesson): the FX fee is part of the cash
            # needed, and a BUY must leave a cash reserve of 5 % of the
            # initial budget. Resize down to what fits (like the loss
            # budget), reject by name when even min_trade does not fit.
            fx_rate_fee = FX_FEE_RATE if instrument.currency != "CZK" else Decimal("0")
            cash_reserve_czk = (
                Decimal(season.initial_budget_czk or 0) * CASH_RESERVE_FRACTION
            ).quantize(Decimal("0.01"))
            spendable_czk = available_czk - cash_reserve_czk
            max_amount_czk = (spendable_czk / (Decimal("1") + fx_rate_fee)).quantize(
                Decimal("0.01"), rounding=ROUND_DOWN
            )
            if amount_czk > max_amount_czk:
                if max_amount_czk < Decimal(season.min_trade_czk):
                    msg = (
                        f"Cash reserve: free CZK {available_czk:.2f}, required "
                        f"reserve {cash_reserve_czk:.2f} CZK (5 % of initial "
                        f"budget) plus FX fee leaves at most "
                        f"{max(max_amount_czk, Decimal('0')):.2f} CZK, below "
                        f"min_trade_czk ({season.min_trade_czk} CZK); BUY blocked "
                        "until cash is freed (sell) or the season budget grows"
                    )
                    await self._audit(db, season, "BUY", "CASH_RESERVE", msg, t212_ticker, client_cycle_id)
                    return GuardResult(False, "CASH_RESERVE", msg)
                await self._audit(
                    db, season, "BUY", "CASH_RESERVE_RESIZED",
                    (
                        f"Order resized {amount_czk} -> {max_amount_czk} CZK so "
                        f"cash reserve {cash_reserve_czk} CZK (5 % of initial "
                        "budget) and the FX fee stay covered"
                    ),
                    t212_ticker, client_cycle_id, commit_if_rejected=False,
                )
                amount_czk = max_amount_czk
            spend_pocket = czk_pocket
            spend_currency = "CZK"
            fx_fee_czk = (amount_czk * FX_FEE_RATE).quantize(Decimal("0.01")) if instrument.currency != "CZK" else Decimal("0")
            # Reserve amount + FX fee so a parallel buy cannot spend the
            # fee portion and break the cash reserve.
            reserve_amount = amount_czk + fx_fee_czk

        # Apply 2% safety buffer when sizing quantity from CZK
        effective_czk = amount_czk * (Decimal("1") - SAFETY_BUFFER_PCT)
        effective_native = effective_czk / fx_rate
        qty = quantize_down(effective_native / price, instrument.quantity_precision)
        if qty <= 0:
            msg = "Computed share quantity after 2% safety buffer is <= 0"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        # 8. Phase 1 of 2-phase commit: reserve cash & record pending order.
        # In live modes the pending order + reservation are COMMITTED
        # before anything is sent to T212, so a crash after submission
        # can never lose track of the order (and the same
        # client_cycle_id can never be re-sent: the idempotency check
        # above finds the committed row).
        season_pk, season_user_id = season.id, season.user_id
        season_ends_at = season.ends_at
        inst_yf, inst_currency = instrument.yf_ticker, instrument.currency
        spend_pocket.reserved_amount = Decimal(spend_pocket.reserved_amount) + reserve_amount
        pending = PendingOrder(
            season_id=season_pk,
            client_cycle_id=client_cycle_id,
            side="BUY",
            t212_ticker=t212_ticker,
            yf_ticker=inst_yf,
            requested_quantity=qty,
            reserved_currency=spend_currency,
            reserved_amount=reserve_amount,
            status=PendingOrderStatus.RESERVED.value,
        )
        db.add(pending)
        # Persist SL/TP/thesis on a flat placeholder position so the
        # reconciler can create auto_sl/auto_tp monitors after a
        # deferred fill (PendingOrder has no SL/TP columns).
        if existing_pos is None:
            existing_pos = VirtualPosition(
                season_id=season_pk,
                t212_ticker=t212_ticker,
                yf_ticker=inst_yf,
                quantity=Decimal("0"),
                avg_entry_price=Decimal("0"),
                currency=inst_currency,
                stop_loss=stop_loss,
                take_profit=take_profit,
                latest_thesis_id=thesis_id,
                strategy=getattr(season, "strategy", "balanced") or "balanced",
                highest_price=price,
            )
            db.add(existing_pos)
        elif not is_dokup:
            existing_pos.stop_loss = stop_loss
            existing_pos.take_profit = take_profit
            existing_pos.latest_thesis_id = thesis_id
            existing_pos.strategy = getattr(season, "strategy", "balanced") or "balanced"
            if existing_pos.highest_price is None or price > Decimal(existing_pos.highest_price):
                existing_pos.highest_price = price
        # Dokup: held position stays untouched until the fill settles,
        # so a rejected/pending order cannot move its SL/TP or entry.
        await db.flush()
        pending_id = pending.id

        # 9. Execute order (VIRTUAL_OVERRIDE vs T212 API)
        fill_price = price
        filled_qty = qty
        if is_live_mode:
            # Resolve the client BEFORE committing/submitting: a missing
            # credential means the order was definitely never sent.
            try:
                client = await self._get_t212_client(db, season_user_id)
            except Exception as exc:
                spend_pocket.reserved_amount = max(
                    Decimal("0"), Decimal(spend_pocket.reserved_amount) - reserve_amount
                )
                pending.status = PendingOrderStatus.FAILED.value
                pending.error_message = str(exc)
                await self._audit(db, season, "BUY", "T212_CLIENT_ERROR", str(exc), t212_ticker, client_cycle_id)
                await db.commit()
                return GuardResult(False, "T212_CLIENT_ERROR", str(exc), order_id=pending_id)

            pending.status = PendingOrderStatus.SUBMITTED.value
            await db.commit()  # <-- durable BEFORE the T212 call

            order_resp: dict[str, Any] | None = None
            send_error: Exception | None = None
            try:
                order_resp = await client.place_market_order(t212_ticker, qty)
            except Exception as exc:  # noqa: BLE001 - classified below
                send_error = exc

            # Re-acquire rows (commit expired/released the locks).
            season = (
                await db.execute(
                    select(ArenaSeason).where(ArenaSeason.id == season_pk).with_for_update()
                )
            ).scalar_one()
            pending = (
                await db.execute(
                    select(PendingOrder).where(PendingOrder.id == pending_id).with_for_update()
                )
            ).scalar_one()
            spend_pocket = (
                await db.execute(
                    select(VirtualCashBalance)
                    .where(
                        VirtualCashBalance.season_id == season_pk,
                        VirtualCashBalance.currency == spend_currency,
                    )
                    .with_for_update()
                )
            ).scalar_one()
            existing_pos = (
                await db.execute(
                    select(VirtualPosition)
                    .where(
                        VirtualPosition.season_id == season_pk,
                        VirtualPosition.t212_ticker == t212_ticker,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()

            if send_error is not None:
                exc = send_error
                if isinstance(exc, T212ApiError) and not exc.ambiguous:
                    # Definitive 4xx rejection: order was not placed.
                    spend_pocket.reserved_amount = max(
                        Decimal("0"), Decimal(spend_pocket.reserved_amount) - reserve_amount
                    )
                    pending.status = PendingOrderStatus.FAILED.value
                    pending.error_message = str(exc)
                    await self._audit(db, season, "BUY", f"T212_{exc.status_code}", str(exc), t212_ticker, client_cycle_id)
                    await db.commit()
                    return GuardResult(False, f"T212_{exc.status_code}", str(exc), order_id=pending_id)
                # Ambiguous failure (5xx / transport / crash path): the
                # order may exist at T212. Keep the reservation, mark
                # NEEDS_RECONCILE and never auto-retry this cycle id.
                pending.status = PendingOrderStatus.NEEDS_RECONCILE.value
                pending.error_message = str(exc)
                await self._audit(db, season, "BUY", "NEEDS_RECONCILE", str(exc), t212_ticker, client_cycle_id)
                await db.commit()
                return GuardResult(False, "NEEDS_RECONCILE", str(exc), order_id=pending_id)

            assert order_resp is not None
            pending.t212_order_id = str(order_resp.get("id", "")) or None
            remote_status, remote_filled, remote_price = parse_remote_order(order_resp, qty)

            if remote_status in REMOTE_REJECTED:
                # REJECTED/CANCELLED is NOT a fill: release the
                # reservation, leave cash and position untouched.
                spend_pocket.reserved_amount = max(
                    Decimal("0"), Decimal(spend_pocket.reserved_amount) - reserve_amount
                )
                pending.status = PendingOrderStatus.CANCELLED.value
                pending.error_message = f"T212 order {remote_status}"
                await self._audit(
                    db, season, "BUY", f"T212_{remote_status}",
                    f"Order {pending.t212_order_id} {remote_status}; reservation released, no fill booked",
                    t212_ticker, client_cycle_id,
                )
                await db.commit()
                return GuardResult(
                    False, f"T212_{remote_status}",
                    f"T212 order {remote_status}; no fill booked", order_id=pending_id,
                )

            if remote_status in REMOTE_PENDING:
                # Keep reserved_amount locked; reconciler settles on FILLED.
                await self._audit(
                    db,
                    season,
                    action="BUY",
                    status_code="202_SUBMITTED",
                    detail=f"Order {pending.t212_order_id} submitted ({remote_status}); awaiting T212 fill reconciliation",
                    t212_ticker=t212_ticker,
                    client_cycle_id=client_cycle_id,
                    quantity=qty,
                    currency=inst_currency,
                )
                await db.commit()
                return GuardResult(
                    ok=True,
                    status_code="202_SUBMITTED",
                    detail=f"Submitted to T212 ({remote_status}); pending reconciliation",
                    order_id=pending_id,
                )

            if remote_status != REMOTE_FILLED or remote_filled <= 0:
                pending.status = PendingOrderStatus.NEEDS_RECONCILE.value
                pending.error_message = f"Unexpected T212 status {remote_status!r}"
                await self._audit(db, season, "BUY", "NEEDS_RECONCILE", pending.error_message, t212_ticker, client_cycle_id)
                await db.commit()
                return GuardResult(False, "NEEDS_RECONCILE", pending.error_message, order_id=pending_id)

            # FILLED (possibly partial): settle exactly filledQuantity.
            filled_qty = remote_filled
            if remote_price is not None:
                fill_price = remote_price

        # 10. Phase 2 settle: release reservation, deduct actual cost,
        # create/update position & auto SL/TP monitors. Reached only
        # for a virtual fill or a remote FILLED.
        actual_native_cost = filled_qty * fill_price
        if spend_currency == "CZK" and filled_qty != qty and inst_currency != "CZK":
            # Partial fill: FX fee on the actually filled amount only.
            fx_fee_czk = (actual_native_cost * fx_rate * FX_FEE_RATE).quantize(Decimal("0.01"))
        if spend_currency == "CZK":
            actual_spend = (actual_native_cost * fx_rate + fx_fee_czk).quantize(Decimal("0.000001"))
        else:
            actual_spend = actual_native_cost.quantize(Decimal("0.000001"))

        spend_pocket.reserved_amount = max(Decimal("0"), Decimal(spend_pocket.reserved_amount) - reserve_amount)
        spend_pocket.amount = max(Decimal("0"), Decimal(spend_pocket.amount) - actual_spend)
        pending.status = PendingOrderStatus.FILLED.value

        if existing_pos is None:
            existing_pos = VirtualPosition(
                season_id=season_pk,
                t212_ticker=t212_ticker,
                yf_ticker=inst_yf,
                quantity=filled_qty,
                avg_entry_price=fill_price,
                currency=inst_currency,
                stop_loss=stop_loss,
                take_profit=take_profit,
                latest_thesis_id=thesis_id,
                strategy=getattr(season, "strategy", "balanced") or "balanced",
                highest_price=price,
            )
            db.add(existing_pos)
        else:
            _held_qty = Decimal(existing_pos.quantity or 0)
            if _held_qty > 0:
                # Dokup settlement: weighted-average entry over old+new,
                # stop never below the pre-dokup stop.
                _held_avg = Decimal(existing_pos.avg_entry_price or 0)
                existing_pos.avg_entry_price = (
                    (_held_qty * _held_avg + filled_qty * fill_price)
                    / (_held_qty + filled_qty)
                ).quantize(Decimal("0.000001"))
                existing_pos.quantity = _held_qty + filled_qty
                if (
                    existing_pos.stop_loss is not None
                    and stop_loss is not None
                    and Decimal(existing_pos.stop_loss) > stop_loss
                ):
                    stop_loss = Decimal(existing_pos.stop_loss)
            else:
                existing_pos.quantity = filled_qty
                existing_pos.avg_entry_price = fill_price
            existing_pos.currency = inst_currency
            existing_pos.stop_loss = stop_loss
            existing_pos.take_profit = take_profit
            existing_pos.latest_thesis_id = thesis_id
            existing_pos.strategy = getattr(season, "strategy", "balanced") or "balanced"
            if existing_pos.highest_price is None or price > Decimal(existing_pos.highest_price):
                existing_pos.highest_price = price

        await ensure_auto_sl_tp_monitors(
            db,
            user_id=season_user_id,
            season_id=season_pk,
            t212_ticker=t212_ticker,
            yf_ticker=inst_yf,
            stop_loss=stop_loss,
            take_profit=take_profit,
            expires_at=season_ends_at,
        )

        await self._audit(
            db,
            season,
            action="BUY",
            status_code="200",
            detail=f"Filled BUY {filled_qty} {t212_ticker} @ {fill_price} {inst_currency}",
            t212_ticker=t212_ticker,
            client_cycle_id=client_cycle_id,
            quantity=filled_qty,
            fill_price=fill_price,
            fx_rate=fx_rate,
            fx_fee_czk=fx_fee_czk,
            currency=inst_currency,
        )
        await db.commit()

        return GuardResult(
            ok=True,
            status_code="200",
            detail="Order filled",
            order_id=pending_id,
            filled_quantity=filled_qty,
            fill_price=fill_price,
            currency=inst_currency,
            fx_rate=fx_rate,
            fx_fee_czk=fx_fee_czk,
        )

    async def sell_shares(
        self,
        db: AsyncSession,
        season_id: str,
        t212_ticker: str,
        quantity: Decimal,
        client_cycle_id: str,
        reason: str = "",
        action_label: str = "SELL",
        allow_in_paused: bool = False,
    ) -> GuardResult:
        """Sell shares through the guard.

        Season-state rule: a manual / MCP sell is allowed only while
        the season is ACTIVE. Internal auto SL/TP liquidation may also
        run while PAUSED -- pass ``allow_in_paused=True`` (the scheduler
        passes action_label="AUTO_SL"/"AUTO_TP", which implies it).
        COMPLETED and KILL_SWITCHED seasons never sell through here.
        """
        quantity = Decimal(str(quantity))
        is_auto_liquidation = allow_in_paused or action_label.upper() in ("AUTO_SL", "AUTO_TP")

        s_res = await db.execute(
            select(ArenaSeason).where(ArenaSeason.id == season_id).with_for_update()
        )
        season = s_res.scalar_one_or_none()
        if season is None:
            return GuardResult(False, "404", "Season not found")

        dup_res = await db.execute(
            select(PendingOrder).where(PendingOrder.client_cycle_id == client_cycle_id)
        )
        existing_order = dup_res.scalar_one_or_none()
        if existing_order is not None:
            # Idempotent replay: return the existing order, never sell twice.
            return GuardResult(
                ok=existing_order.status
                in (
                    PendingOrderStatus.FILLED.value,
                    PendingOrderStatus.SUBMITTED.value,
                    PendingOrderStatus.NEEDS_RECONCILE.value,
                    PendingOrderStatus.RESERVED.value,
                ),
                status_code="409_IDEMPOTENT",
                detail=(
                    f"Duplicate client_cycle_id={client_cycle_id} "
                    f"(status={existing_order.status}); existing order returned"
                ),
                order_id=existing_order.id,
            )

        allowed_statuses = {SeasonStatus.ACTIVE.value}
        if is_auto_liquidation:
            allowed_statuses.add(SeasonStatus.PAUSED.value)
        if season.status not in allowed_statuses:
            msg = (
                f"Season is not sellable (status={season.status}); "
                + (
                    "auto SL/TP liquidation is allowed only in ACTIVE/PAUSED"
                    if is_auto_liquidation
                    else "manual/MCP sell requires an ACTIVE season"
                )
            )
            await self._audit(db, season, action_label, "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        wl_res = await db.execute(
            select(WhitelistInstrument).where(
                WhitelistInstrument.season_id == season.id,
                WhitelistInstrument.t212_ticker == t212_ticker,
            )
        )
        instrument = wl_res.scalar_one_or_none()
        if instrument is None:
            # Held position must always stay sellable (blacklist or removed
            # tracking never traps a position; SL/TP protection depends on
            # it). Metadata falls back to the position row.
            held_pos = (
                await db.execute(
                    select(VirtualPosition).where(
                        VirtualPosition.season_id == season.id,
                        VirtualPosition.t212_ticker == t212_ticker,
                        VirtualPosition.quantity > 0,
                    )
                )
            ).scalar_one_or_none()
            if held_pos is None:
                msg = f"Ticker {t212_ticker} aréna nesleduje a nemá v něm pozici"
                await self._audit(db, season, action_label, "403", msg, t212_ticker, client_cycle_id)
                return GuardResult(False, "403", msg)
            instrument = WhitelistInstrument(
                season_id=season.id,
                t212_ticker=t212_ticker,
                yf_ticker=held_pos.yf_ticker,
                display_name=t212_ticker,
                currency=held_pos.currency,
                sector="Unknown",
                quantity_precision=6,
                unlocked_user_shares=Decimal("0"),
                is_ticker_halted=False,
            )

        if instrument.is_ticker_halted:
            msg = f"Ticker {t212_ticker} is halted: {instrument.halt_reason}"
            await self._audit(db, season, action_label, "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        # Lock position row
        pos_res = await db.execute(
            select(VirtualPosition)
            .where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.t212_ticker == t212_ticker,
            )
            .with_for_update()
        )
        pos = pos_res.scalar_one_or_none()
        bot_qty = Decimal(pos.quantity) if pos is not None else Decimal("0")
        unlocked_qty = Decimal(instrument.unlocked_user_shares)

        # Shares already committed to an unsettled SELL are not sellable again.
        inflight_res = await db.execute(
            select(PendingOrder).where(
                PendingOrder.season_id == season.id,
                PendingOrder.side == "SELL",
                PendingOrder.t212_ticker == t212_ticker,
                PendingOrder.status.in_(
                    [
                        PendingOrderStatus.RESERVED.value,
                        PendingOrderStatus.SUBMITTED.value,
                        PendingOrderStatus.NEEDS_RECONCILE.value,
                    ]
                ),
            )
        )
        inflight_qty = sum(
            (Decimal(o.requested_quantity) for o in inflight_res.scalars().all()), Decimal("0")
        )
        max_sellable = bot_qty + unlocked_qty - inflight_qty

        # Always ROUND_DOWN fractional sells to instrument precision
        sell_qty = quantize_down(quantity, instrument.quantity_precision)
        if sell_qty <= 0 or sell_qty > max_sellable:
            msg = f"Sell Cap exceeded: requested {sell_qty} > sellable {max_sellable} ({t212_ticker})"
            await self._audit(db, season, action_label, "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        # Market cache & Staleness Gate
        mc_res = await db.execute(
            select(MarketCache).where(MarketCache.yf_ticker == instrument.yf_ticker)
        )
        mc = mc_res.scalar_one_or_none()
        if mc is None or is_price_stale(mc.fetched_at, mc.is_regular_market_hours):
            msg = f"Market data for {instrument.yf_ticker} is missing or stale (>5 min)"
            await self._audit(db, season, action_label, "STALE_DATA", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "STALE_DATA", msg)

        price = Decimal(mc.price)
        fx_rate = await get_fx_rate_to_czk(db, instrument.currency)
        is_live_mode = season.mode in (
            AccountMode.VIRTUAL_BUDGET_ON_LIVE.value,
            AccountMode.REAL_SYNC.value,
        )
        season_pk, season_user_id, season_mode = season.id, season.user_id, season.mode
        inst_yf, inst_currency = instrument.yf_ticker, instrument.currency
        inst_precision = instrument.quantity_precision
        keep_native = bool(season.keep_native_currency_on_sell)

        pending = PendingOrder(
            season_id=season_pk,
            client_cycle_id=client_cycle_id,
            side="SELL",
            t212_ticker=t212_ticker,
            yf_ticker=inst_yf,
            requested_quantity=sell_qty,
            reserved_currency=inst_currency,
            reserved_amount=Decimal("0"),
            status=PendingOrderStatus.RESERVED.value,
        )
        db.add(pending)
        await db.flush()
        pending_id = pending.id

        fill_price = price
        filled_qty = sell_qty

        if is_live_mode:
            # Client + discrepancy check BEFORE committing/submitting:
            # failures here mean the order was definitely never sent.
            try:
                client = await self._get_t212_client(db, season_user_id)
                if season_mode == AccountMode.VIRTUAL_BUDGET_ON_LIVE.value:
                    real_positions = await client.get_positions()
                    real_qty = Decimal("0")
                    for rp in real_positions:
                        if rp.get("ticker") == t212_ticker:
                            real_qty = Decimal(str(rp.get("quantity", "0")))
                            break
                    if real_qty < sell_qty:
                        instrument.is_ticker_halted = True
                        instrument.halt_reason = (
                            f"Position discrepancy: T212 has {real_qty} < bot ledger {sell_qty}"
                        )
                        pending.status = PendingOrderStatus.CANCELLED.value
                        await self._audit(db, season, action_label, "DISCREPANCY_HALT", instrument.halt_reason, t212_ticker, client_cycle_id)
                        await send_notification(
                            db,
                            user_id=season_user_id,
                            level="critical",
                            title=f"Nesoulad pozice: {t212_ticker}",
                            message=(
                                f"Na účtu T212 je jen {real_qty} ks, ale bot má v knize {sell_qty} ks. "
                                "Ticker byl zastaven pro ruční srovnání; zbytek sledovaných běží dál."
                            ),
                        )
                        await db.commit()
                        return GuardResult(False, "DISCREPANCY_HALT", instrument.halt_reason, order_id=pending_id)
            except Exception as exc:
                pending.status = PendingOrderStatus.FAILED.value
                pending.error_message = str(exc)
                await self._audit(db, season, action_label, "T212_CLIENT_ERROR", str(exc), t212_ticker, client_cycle_id)
                await db.commit()
                return GuardResult(False, "T212_CLIENT_ERROR", str(exc), order_id=pending_id)

            pending.status = PendingOrderStatus.SUBMITTED.value
            await db.commit()  # <-- durable BEFORE the T212 call

            order_resp: dict[str, Any] | None = None
            send_error: Exception | None = None
            try:
                # T212 market sell uses negative quantity
                order_resp = await client.place_market_order(t212_ticker, -sell_qty)
            except Exception as exc:  # noqa: BLE001 - classified below
                send_error = exc

            # Re-acquire rows (commit expired/released the locks).
            season = (
                await db.execute(
                    select(ArenaSeason).where(ArenaSeason.id == season_pk).with_for_update()
                )
            ).scalar_one()
            pending = (
                await db.execute(
                    select(PendingOrder).where(PendingOrder.id == pending_id).with_for_update()
                )
            ).scalar_one()
            instrument = (
                await db.execute(
                    select(WhitelistInstrument).where(
                        WhitelistInstrument.season_id == season_pk,
                        WhitelistInstrument.t212_ticker == t212_ticker,
                    )
                )
            ).scalar_one()
            pos = (
                await db.execute(
                    select(VirtualPosition)
                    .where(
                        VirtualPosition.season_id == season_pk,
                        VirtualPosition.t212_ticker == t212_ticker,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()

            if send_error is not None:
                exc = send_error
                if isinstance(exc, T212ApiError) and not exc.ambiguous:
                    pending.status = PendingOrderStatus.FAILED.value
                    pending.error_message = str(exc)
                    await self._audit(db, season, action_label, f"T212_{exc.status_code}", str(exc), t212_ticker, client_cycle_id)
                    await db.commit()
                    return GuardResult(False, f"T212_{exc.status_code}", str(exc), order_id=pending_id)
                pending.status = PendingOrderStatus.NEEDS_RECONCILE.value
                pending.error_message = str(exc)
                await self._audit(db, season, action_label, "NEEDS_RECONCILE", str(exc), t212_ticker, client_cycle_id)
                await db.commit()
                return GuardResult(False, "NEEDS_RECONCILE", str(exc), order_id=pending_id)

            assert order_resp is not None
            pending.t212_order_id = str(order_resp.get("id", "")) or None
            remote_status, remote_filled, remote_price = parse_remote_order(order_resp, sell_qty)

            if remote_status in REMOTE_REJECTED:
                # REJECTED/CANCELLED is NOT a fill: position and cash
                # stay exactly as they were.
                pending.status = PendingOrderStatus.CANCELLED.value
                pending.error_message = f"T212 order {remote_status}"
                await self._audit(
                    db, season, action_label, f"T212_{remote_status}",
                    f"Order {pending.t212_order_id} {remote_status}; no fill booked",
                    t212_ticker, client_cycle_id,
                )
                await db.commit()
                return GuardResult(
                    False, f"T212_{remote_status}",
                    f"T212 order {remote_status}; no fill booked", order_id=pending_id,
                )

            if remote_status in REMOTE_PENDING:
                await self._audit(
                    db,
                    season,
                    action=action_label,
                    status_code="202_SUBMITTED",
                    detail=f"Order {pending.t212_order_id} submitted ({remote_status}); awaiting T212 fill reconciliation",
                    t212_ticker=t212_ticker,
                    client_cycle_id=client_cycle_id,
                    quantity=sell_qty,
                    currency=inst_currency,
                )
                await db.commit()
                return GuardResult(
                    ok=True,
                    status_code="202_SUBMITTED",
                    detail=f"Submitted to T212 ({remote_status}); pending reconciliation",
                    order_id=pending_id,
                )

            if remote_status != REMOTE_FILLED or remote_filled <= 0:
                pending.status = PendingOrderStatus.NEEDS_RECONCILE.value
                pending.error_message = f"Unexpected T212 status {remote_status!r}"
                await self._audit(db, season, action_label, "NEEDS_RECONCILE", pending.error_message, t212_ticker, client_cycle_id)
                await db.commit()
                return GuardResult(False, "NEEDS_RECONCILE", pending.error_message, order_id=pending_id)

            filled_qty = remote_filled
            if remote_price is not None:
                fill_price = remote_price

        # Settlement: virtual fill or remote FILLED only.
        remaining_to_deduct = filled_qty
        if pos is not None and Decimal(pos.quantity) > 0:
            from_bot = min(Decimal(pos.quantity), remaining_to_deduct)
            pos.quantity = quantize_down(Decimal(pos.quantity) - from_bot, inst_precision)
            remaining_to_deduct -= from_bot
        if remaining_to_deduct > 0:
            instrument.unlocked_user_shares = max(
                Decimal("0"), Decimal(instrument.unlocked_user_shares) - remaining_to_deduct
            )

        # Credit multi-currency cash pocket (native currency or CZK with 0.15% FX fee)
        proceeds_native = filled_qty * fill_price
        if keep_native and inst_currency != "CZK":
            credit_currency = inst_currency
            credit_amount = proceeds_native.quantize(Decimal("0.000001"))
            fx_fee_czk = Decimal("0")
        else:
            credit_currency = "CZK"
            gross_czk = proceeds_native * fx_rate
            fx_fee_czk = (gross_czk * FX_FEE_RATE).quantize(Decimal("0.01")) if inst_currency != "CZK" else Decimal("0")
            credit_amount = (gross_czk - fx_fee_czk).quantize(Decimal("0.000001"))

        pocket_res = await db.execute(
            select(VirtualCashBalance)
            .where(
                VirtualCashBalance.season_id == season_pk,
                VirtualCashBalance.currency == credit_currency,
            )
            .with_for_update()
        )
        pocket = pocket_res.scalar_one_or_none()
        if pocket is None:
            pocket = VirtualCashBalance(
                season_id=season_pk,
                currency=credit_currency,
                amount=credit_amount,
                reserved_amount=Decimal("0"),
            )
            db.add(pocket)
        else:
            pocket.amount = Decimal(pocket.amount) + credit_amount

        # Deactivate auto_sl / auto_tp monitors if position is now flat
        if pos is None or Decimal(pos.quantity) <= 0:
            mon_res = await db.execute(
                select(Monitor).where(
                    Monitor.season_id == season_pk,
                    Monitor.t212_ticker == t212_ticker,
                    Monitor.condition.in_(["auto_sl", "auto_tp"]),
                    Monitor.is_active.is_(True),
                )
            )
            for m in mon_res.scalars().all():
                m.is_active = False

        pending.status = PendingOrderStatus.FILLED.value
        await self._audit(
            db,
            season,
            action=action_label,
            status_code="200",
            detail=f"Filled SELL {filled_qty} {t212_ticker} @ {fill_price} {inst_currency} ({reason})",
            t212_ticker=t212_ticker,
            client_cycle_id=client_cycle_id,
            quantity=filled_qty,
            fill_price=fill_price,
            fx_rate=fx_rate,
            fx_fee_czk=fx_fee_czk,
            currency=credit_currency,
        )
        await db.commit()

        return GuardResult(
            ok=True,
            status_code="200",
            detail="Sell filled",
            order_id=pending_id,
            filled_quantity=filled_qty,
            fill_price=fill_price,
            currency=credit_currency,
            fx_rate=fx_rate,
            fx_fee_czk=fx_fee_czk,
        )
