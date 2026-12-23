from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, ROUND_DOWN
from typing import Any

from sqlalchemy import func, select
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
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.market_data.worker import get_fx_rate_to_czk, is_price_stale
from app.notifications.dispatcher import send_notification
from app.t212_guard.client import T212ApiError, Trading212Client

logger = logging.getLogger(__name__)

SAFETY_BUFFER_PCT = Decimal("0.02")  # 2% safety buffer on BUY CZK -> quantity
FX_FEE_RATE = Decimal("0.0015")      # Trading 212 0.15% FX fee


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
        return Trading212Client(api_key=payload["api_key"], env=settings.t212_env)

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

    async def check_and_trigger_kill_switch(self, db: AsyncSession, season: ArenaSeason) -> bool:
        """Freeze new buys if drawdown >= max_drawdown_pct; existing SL/TP remain active."""
        if season.status != SeasonStatus.ACTIVE.value:
            return season.status == SeasonStatus.KILL_SWITCHED.value

        equity = await self.compute_total_equity_czk(db, season)
        initial = Decimal(season.initial_budget_czk)
        if initial <= 0:
            return False

        drawdown_pct = ((initial - equity) / initial) * Decimal("100")
        if drawdown_pct >= Decimal(season.max_drawdown_pct):
            season.status = SeasonStatus.KILL_SWITCHED.value
            await send_notification(
                db,
                user_id=season.user_id,
                level="critical",
                title=f"Kill-Switch aktivován ({season.name})",
                message=(
                    f"Drawdown dosáhl -{drawdown_pct:.2f} % (limit -{season.max_drawdown_pct}%). "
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

        # 2. Hard Whitelist check
        wl_res = await db.execute(
            select(WhitelistInstrument).where(
                WhitelistInstrument.season_id == season.id,
                WhitelistInstrument.t212_ticker == t212_ticker,
            )
        )
        instrument = wl_res.scalar_one_or_none()
        if instrument is None:
            msg = f"Ticker {t212_ticker} is NOT on the season whitelist"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        if instrument.is_ticker_halted:
            msg = f"Ticker {t212_ticker} is halted: {instrument.halt_reason}"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        # 3. No pyramiding in Phase 1 (lock existing position row if present)
        pos_res = await db.execute(
            select(VirtualPosition)
            .where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.t212_ticker == t212_ticker,
            )
            .with_for_update()
        )
        existing_pos = pos_res.scalar_one_or_none()
        if existing_pos is not None and Decimal(existing_pos.quantity) > 0:
            msg = f"Pyramiding is disabled in Phase 1: open position already exists for {t212_ticker}"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        # 4. Daily trade frequency cap
        day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        cnt_res = await db.execute(
            select(func.count(OrderAuditLog.id)).where(
                OrderAuditLog.season_id == season.id,
                OrderAuditLog.action == "BUY",
                OrderAuditLog.status_code == "200",
                OrderAuditLog.created_at >= day_start,
            )
        )
        trades_today = int(cnt_res.scalar() or 0)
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
        max_pos_czk = (total_equity_czk * Decimal(season.max_position_pct)) / Decimal("100")
        if amount_czk > max_pos_czk:
            msg = f"Order {amount_czk} CZK exceeds max_position_pct ({season.max_position_pct}% = {max_pos_czk:.2f} CZK)"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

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
            val_czk = Decimal(p.quantity) * Decimal(p.avg_entry_price) * fx_p
            w = wl_by_t212.get(p.t212_ticker)
            if w is not None and w.sector == instrument.sector and instrument.sector != "Unknown":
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

        # Max risk per trade check (if stop_loss provided)
        if stop_loss is not None and stop_loss < price and total_equity_czk > 0:
            risk_fraction = (price - stop_loss) / price
            risk_czk = amount_czk * risk_fraction
            max_risk_czk = (total_equity_czk * Decimal(season.max_risk_per_trade_pct)) / Decimal("100")
            if risk_czk > max_risk_czk:
                msg = (
                    f"Trade risk ({risk_czk:.2f} CZK) exceeds max_risk_per_trade_pct "
                    f"({season.max_risk_per_trade_pct}% = {max_risk_czk:.2f} CZK)"
                )
                await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
                return GuardResult(False, "403", msg)

        # 7. Lock cash balance (prefer native currency pocket if funded, else CZK pocket)
        fx_rate = await get_fx_rate_to_czk(db, instrument.currency)
        cash_res = await db.execute(
            select(VirtualCashBalance)
            .where(VirtualCashBalance.season_id == season.id)
            .with_for_update()
        )
        pockets = {c.currency: c for c in cash_res.scalars().all()}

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
            if amount_czk > available_czk:
                msg = f"Insufficient free CZK balance ({available_czk:.2f} < {amount_czk:.2f})"
                await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
                return GuardResult(False, "403", msg)
            spend_pocket = czk_pocket
            spend_currency = "CZK"
            reserve_amount = amount_czk
            fx_fee_czk = (amount_czk * FX_FEE_RATE).quantize(Decimal("0.01")) if instrument.currency != "CZK" else Decimal("0")

        # Apply 2% safety buffer when sizing quantity from CZK
        effective_czk = amount_czk * (Decimal("1") - SAFETY_BUFFER_PCT)
        effective_native = effective_czk / fx_rate
        qty = quantize_down(effective_native / price, instrument.quantity_precision)
        if qty <= 0:
            msg = "Computed share quantity after 2% safety buffer is <= 0"
            await self._audit(db, season, "BUY", "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

        # 8. Phase 1 of 2-phase commit: reserve cash & record pending order
        spend_pocket.reserved_amount = Decimal(spend_pocket.reserved_amount) + reserve_amount
        pending = PendingOrder(
            season_id=season.id,
            client_cycle_id=client_cycle_id,
            side="BUY",
            t212_ticker=t212_ticker,
            yf_ticker=instrument.yf_ticker,
            requested_quantity=qty,
            reserved_currency=spend_currency,
            reserved_amount=reserve_amount,
            status=PendingOrderStatus.RESERVED.value,
        )
        db.add(pending)
        await db.flush()

        # 9. Execute order (VIRTUAL_OVERRIDE vs T212 API)
        fill_price = price
        filled_qty = qty
        if season.mode in (AccountMode.VIRTUAL_BUDGET_ON_LIVE.value, AccountMode.REAL_SYNC.value):
            try:
                client = await self._get_t212_client(db, season.user_id)
                pending.status = PendingOrderStatus.SUBMITTED.value
                await db.flush()
                order_resp = await client.place_market_order(t212_ticker, qty)
                pending.t212_order_id = str(order_resp.get("id", ""))
                remote_status = str(order_resp.get("status", "")).upper()
                if remote_status in ("LOCAL", "NEW", "UNCONFIRMED", "CONFIRMED") and not order_resp.get("filledQuantity"):
                    # Keep reserved_amount locked; reconciler.py will settle once T212 reports FILLED
                    await self._audit(
                        db,
                        season,
                        action="BUY",
                        status_code="202_SUBMITTED",
                        detail=f"Order {pending.t212_order_id} submitted ({remote_status}); awaiting T212 fill reconciliation",
                        t212_ticker=t212_ticker,
                        client_cycle_id=client_cycle_id,
                        quantity=qty,
                        currency=instrument.currency,
                    )
                    await db.commit()
                    return GuardResult(
                        ok=True,
                        status_code="202_SUBMITTED",
                        detail=f"Submitted to T212 ({remote_status}); pending reconciliation",
                        order_id=pending.id,
                    )
                if order_resp.get("filledQuantity"):
                    filled_qty = Decimal(str(order_resp["filledQuantity"]))
                if order_resp.get("filledValue") and filled_qty > 0:
                    fill_price = (Decimal(str(order_resp["filledValue"])) / filled_qty).quantize(Decimal("0.000001"))
            except T212ApiError as exc:
                spend_pocket.reserved_amount = max(
                    Decimal("0"), Decimal(spend_pocket.reserved_amount) - reserve_amount
                )
                pending.status = PendingOrderStatus.FAILED.value
                pending.error_message = str(exc)
                await self._audit(db, season, "BUY", f"T212_{exc.status_code}", str(exc), t212_ticker, client_cycle_id)
                await db.commit()
                return GuardResult(False, f"T212_{exc.status_code}", str(exc))
            except Exception as exc:
                pending.status = PendingOrderStatus.NEEDS_RECONCILE.value
                pending.error_message = str(exc)
                await self._audit(db, season, "BUY", "NEEDS_RECONCILE", str(exc), t212_ticker, client_cycle_id)
                await db.commit()
                return GuardResult(False, "NEEDS_RECONCILE", str(exc))

        # 10. Phase 2 settle: release reservation, deduct actual cost, create position & auto SL/TP monitors
        actual_native_cost = filled_qty * fill_price
        if spend_currency == "CZK":
            actual_spend = (actual_native_cost * fx_rate + fx_fee_czk).quantize(Decimal("0.000001"))
        else:
            actual_spend = actual_native_cost.quantize(Decimal("0.000001"))

        spend_pocket.reserved_amount = max(Decimal("0"), Decimal(spend_pocket.reserved_amount) - reserve_amount)
        spend_pocket.amount = max(Decimal("0"), Decimal(spend_pocket.amount) - actual_spend)
        pending.status = PendingOrderStatus.FILLED.value

        if existing_pos is None:
            existing_pos = VirtualPosition(
                season_id=season.id,
                t212_ticker=t212_ticker,
                yf_ticker=instrument.yf_ticker,
                quantity=filled_qty,
                avg_entry_price=fill_price,
                currency=instrument.currency,
                stop_loss=stop_loss,
                take_profit=take_profit,
                latest_thesis_id=thesis_id,
            )
            db.add(existing_pos)
        else:
            existing_pos.quantity = filled_qty
            existing_pos.avg_entry_price = fill_price
            existing_pos.stop_loss = stop_loss
            existing_pos.take_profit = take_profit
            existing_pos.latest_thesis_id = thesis_id

        # Register deterministic 0-token SL/TP monitors
        exp = season.ends_at
        if stop_loss is not None:
            db.add(
                Monitor(
                    user_id=season.user_id,
                    season_id=season.id,
                    t212_ticker=t212_ticker,
                    yf_ticker=instrument.yf_ticker,
                    condition="auto_sl",
                    threshold=stop_loss,
                    poll_tier=PollTier.FAST.value,
                    cooldown_minutes=5,
                    expires_at=exp,
                    reason="Deterministic 0-token Stop-Loss",
                )
            )
        if take_profit is not None:
            db.add(
                Monitor(
                    user_id=season.user_id,
                    season_id=season.id,
                    t212_ticker=t212_ticker,
                    yf_ticker=instrument.yf_ticker,
                    condition="auto_tp",
                    threshold=take_profit,
                    poll_tier=PollTier.FAST.value,
                    cooldown_minutes=5,
                    expires_at=exp,
                    reason="Deterministic 0-token Take-Profit",
                )
            )

        await self._audit(
            db,
            season,
            action="BUY",
            status_code="200",
            detail=f"Filled BUY {filled_qty} {t212_ticker} @ {fill_price} {instrument.currency}",
            t212_ticker=t212_ticker,
            client_cycle_id=client_cycle_id,
            quantity=filled_qty,
            fill_price=fill_price,
            fx_rate=fx_rate,
            fx_fee_czk=fx_fee_czk,
            currency=instrument.currency,
        )
        await db.commit()

        return GuardResult(
            ok=True,
            status_code="200",
            detail="Order filled",
            order_id=pending.id,
            filled_quantity=filled_qty,
            fill_price=fill_price,
            currency=instrument.currency,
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
    ) -> GuardResult:
        quantity = Decimal(str(quantity))

        s_res = await db.execute(
            select(ArenaSeason).where(ArenaSeason.id == season_id).with_for_update()
        )
        season = s_res.scalar_one_or_none()
        if season is None:
            return GuardResult(False, "404", "Season not found")

        dup_res = await db.execute(
            select(PendingOrder).where(PendingOrder.client_cycle_id == client_cycle_id)
        )
        if dup_res.scalar_one_or_none() is not None:
            return GuardResult(False, "409_IDEMPOTENT", f"Duplicate client_cycle_id={client_cycle_id}")

        wl_res = await db.execute(
            select(WhitelistInstrument).where(
                WhitelistInstrument.season_id == season.id,
                WhitelistInstrument.t212_ticker == t212_ticker,
            )
        )
        instrument = wl_res.scalar_one_or_none()
        if instrument is None:
            msg = f"Ticker {t212_ticker} is NOT on the season whitelist"
            await self._audit(db, season, action_label, "403", msg, t212_ticker, client_cycle_id)
            return GuardResult(False, "403", msg)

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
        max_sellable = bot_qty + unlocked_qty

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

        pending = PendingOrder(
            season_id=season.id,
            client_cycle_id=client_cycle_id,
            side="SELL",
            t212_ticker=t212_ticker,
            yf_ticker=instrument.yf_ticker,
            requested_quantity=sell_qty,
            reserved_currency=instrument.currency,
            reserved_amount=Decimal("0"),
            status=PendingOrderStatus.RESERVED.value,
        )
        db.add(pending)
        await db.flush()

        fill_price = price
        filled_qty = sell_qty

        if season.mode in (AccountMode.VIRTUAL_BUDGET_ON_LIVE.value, AccountMode.REAL_SYNC.value):
            try:
                client = await self._get_t212_client(db, season.user_id)
                # Discrepancy check before sending sell in VIRTUAL_BUDGET_ON_LIVE
                if season.mode == AccountMode.VIRTUAL_BUDGET_ON_LIVE.value:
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
                            user_id=season.user_id,
                            level="critical",
                            title=f"Nesoulad pozice: {t212_ticker}",
                            message=(
                                f"Na účtu T212 je jen {real_qty} ks, ale bot má v knize {sell_qty} ks. "
                                "Ticker byl zastaven pro ruční srovnání; zbytek whitelistu běží dál."
                            ),
                        )
                        await db.commit()
                        return GuardResult(False, "DISCREPANCY_HALT", instrument.halt_reason)

                pending.status = PendingOrderStatus.SUBMITTED.value
                await db.flush()
                # T212 market sell uses negative quantity
                order_resp = await client.place_market_order(t212_ticker, -sell_qty)
                pending.t212_order_id = str(order_resp.get("id", ""))
                if order_resp.get("filledQuantity"):
                    filled_qty = abs(Decimal(str(order_resp["filledQuantity"])))
                if order_resp.get("filledValue") and filled_qty > 0:
                    fill_price = (abs(Decimal(str(order_resp["filledValue"]))) / filled_qty).quantize(Decimal("0.000001"))
            except T212ApiError as exc:
                pending.status = PendingOrderStatus.FAILED.value
                pending.error_message = str(exc)
                await self._audit(db, season, action_label, f"T212_{exc.status_code}", str(exc), t212_ticker, client_cycle_id)
                await db.commit()
                return GuardResult(False, f"T212_{exc.status_code}", str(exc))

        # Deduct from bot position first, then unlocked_user_shares
        remaining_to_deduct = filled_qty
        if pos is not None and Decimal(pos.quantity) > 0:
            from_bot = min(Decimal(pos.quantity), remaining_to_deduct)
            pos.quantity = quantize_down(Decimal(pos.quantity) - from_bot, instrument.quantity_precision)
            remaining_to_deduct -= from_bot
        if remaining_to_deduct > 0:
            instrument.unlocked_user_shares = max(
                Decimal("0"), Decimal(instrument.unlocked_user_shares) - remaining_to_deduct
            )

        # Credit multi-currency cash pocket (native currency or CZK with 0.15% FX fee)
        proceeds_native = filled_qty * fill_price
        if season.keep_native_currency_on_sell and instrument.currency != "CZK":
            credit_currency = instrument.currency
            credit_amount = proceeds_native.quantize(Decimal("0.000001"))
            fx_fee_czk = Decimal("0")
        else:
            credit_currency = "CZK"
            gross_czk = proceeds_native * fx_rate
            fx_fee_czk = (gross_czk * FX_FEE_RATE).quantize(Decimal("0.01")) if instrument.currency != "CZK" else Decimal("0")
            credit_amount = (gross_czk - fx_fee_czk).quantize(Decimal("0.000001"))

        pocket_res = await db.execute(
            select(VirtualCashBalance)
            .where(
                VirtualCashBalance.season_id == season.id,
                VirtualCashBalance.currency == credit_currency,
            )
            .with_for_update()
        )
        pocket = pocket_res.scalar_one_or_none()
        if pocket is None:
            pocket = VirtualCashBalance(
                season_id=season.id,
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
                    Monitor.season_id == season.id,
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
            detail=f"Filled SELL {filled_qty} {t212_ticker} @ {fill_price} {instrument.currency} ({reason})",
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
            order_id=pending.id,
            filled_quantity=filled_qty,
            fill_price=fill_price,
            currency=credit_currency,
            fx_rate=fx_rate,
            fx_fee_czk=fx_fee_czk,
        )
