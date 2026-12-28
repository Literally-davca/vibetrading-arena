from __future__ import annotations

import logging
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AccountMode,
    ArenaSeason,
    MarketCache,
    Monitor,
    OrderAuditLog,
    PendingOrder,
    PendingOrderStatus,
    TradeThesis,
    VirtualCashBalance,
    VirtualPosition,
    WhitelistInstrument,
)
from app.market_data.worker import get_fx_rate_to_czk
from app.notifications.dispatcher import send_notification
from app.t212_guard.client import Trading212Client
from app.t212_guard.guard import (
    FX_FEE_RATE,
    REMOTE_FILLED,
    REMOTE_REJECTED,
    T212Guard,
    ensure_auto_sl_tp_monitors,
    parse_remote_order,
    quantize_down,
)

logger = logging.getLogger(__name__)


async def reconcile_pending_orders(
    db: AsyncSession,
    season: ArenaSeason,
    client: Trading212Client | None = None,
) -> dict[str, int]:
    """
    Reconcile SUBMITTED / NEEDS_RECONCILE orders against Trading 212 API.

    Settlement happens ONLY for FILLED (a partial fill settles exactly
    filledQuantity). REJECTED/CANCELLED releases the reservation and
    leaves position/cash untouched. A reconciled BUY (re)creates the
    auto_sl/auto_tp monitors from the position/thesis SL/TP; a
    reconciled SELL is booked (position reduced, cash credited).

    Race safety: the remote status is fetched without holding locks,
    then the pending-order row is re-read SELECT ... FOR UPDATE and
    its status re-checked before settling, so two concurrent
    reconcilers cannot double-settle (the second one sees FILLED /
    CANCELLED and skips). Each order is committed separately.
    """
    if season.mode == AccountMode.VIRTUAL_OVERRIDE.value:
        return {"reconciled": 0, "cancelled": 0, "still_pending": 0}

    season_id, season_user_id = season.id, season.user_id
    season_ends_at = season.ends_at
    keep_native = bool(season.keep_native_currency_on_sell)

    ids_res = await db.execute(
        select(PendingOrder.id, PendingOrder.t212_order_id).where(
            PendingOrder.season_id == season_id,
            PendingOrder.status.in_(
                [PendingOrderStatus.SUBMITTED.value, PendingOrderStatus.NEEDS_RECONCILE.value]
            ),
        )
    )
    order_refs = [(row[0], row[1]) for row in ids_res.all()]
    if not order_refs:
        return {"reconciled": 0, "cancelled": 0, "still_pending": 0}

    if client is None:
        guard = T212Guard()
        client = await guard._get_t212_client(db, season_user_id)

    reconciled = 0
    cancelled = 0
    still_pending = 0

    for order_id, t212_order_id in order_refs:
        if not t212_order_id:
            # Committed before submission but no T212 id recorded (crash
            # window): never resend, leave for manual reconciliation.
            still_pending += 1
            continue

        try:
            remote = await client.get_order(t212_order_id)
        except Exception as exc:
            logger.warning("Reconcile poll failed for order %s: %s", order_id, exc)
            still_pending += 1
            continue

        remote_status, remote_filled, remote_price = parse_remote_order(
            remote, Decimal("0")
        )
        if remote_status not in REMOTE_REJECTED and remote_status != REMOTE_FILLED:
            still_pending += 1
            continue
        try:
            # Lock season + pending order, then re-check status: an
            # already-settled (FILLED/CANCELLED) order is skipped, which
            # makes settlement idempotent under concurrent reconcilers.
            await db.execute(
                select(ArenaSeason).where(ArenaSeason.id == season_id).with_for_update()
            )
            po = (
                await db.execute(
                    select(PendingOrder)
                    .where(PendingOrder.id == order_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if po is None or po.status not in (
                PendingOrderStatus.SUBMITTED.value,
                PendingOrderStatus.NEEDS_RECONCILE.value,
            ):
                await db.rollback()
                continue

            pocket = (
                await db.execute(
                    select(VirtualCashBalance)
                    .where(
                        VirtualCashBalance.season_id == season_id,
                        VirtualCashBalance.currency == po.reserved_currency,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()

            if remote_status in REMOTE_REJECTED:
                if pocket is not None and Decimal(po.reserved_amount) > 0:
                    pocket.reserved_amount = max(
                        Decimal("0"), Decimal(pocket.reserved_amount) - Decimal(po.reserved_amount)
                    )
                po.status = PendingOrderStatus.CANCELLED.value
                po.error_message = f"T212 order {remote_status}"
                db.add(
                    OrderAuditLog(
                        user_id=season_user_id,
                        season_id=season_id,
                        client_cycle_id=po.client_cycle_id,
                        action=po.side,
                        t212_ticker=po.t212_ticker,
                        status_code=f"RECONCILE_{remote_status}",
                        detail=(
                            f"Order {po.t212_order_id} {remote_status}; "
                            "reservation released, no fill booked."
                        ),
                    )
                )
                await db.commit()
                cancelled += 1
                continue

            # FILLED (possibly partial): settle exactly filledQuantity,
            # falling back to the requested quantity only when the API
            # reports FILLED without a filledQuantity.
            filled_qty = remote_filled if remote_filled > 0 else abs(Decimal(po.requested_quantity))
            filled_value = (
                (filled_qty * remote_price)
                if remote_price is not None
                else abs(Decimal(str(remote.get("filledValue") or "0")))
            )

            inst = (
                await db.execute(
                    select(WhitelistInstrument)
                    .where(
                        WhitelistInstrument.season_id == season_id,
                        WhitelistInstrument.t212_ticker == po.t212_ticker,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            inst_currency = inst.currency if inst else po.reserved_currency
            precision = inst.quantity_precision if inst else 6
            fx_rate = await get_fx_rate_to_czk(db, inst_currency)

            if filled_value <= 0:
                # No filledValue either: price the fill from market cache.
                mc = (
                    await db.execute(
                        select(MarketCache).where(MarketCache.yf_ticker == po.yf_ticker)
                    )
                ).scalar_one_or_none()
                if mc is not None and Decimal(mc.price) > 0:
                    filled_value = filled_qty * Decimal(mc.price)
            fill_price = (
                (filled_value / filled_qty).quantize(Decimal("0.000001"))
                if filled_qty > 0 and filled_value > 0
                else Decimal("0")
            )

            pos = (
                await db.execute(
                    select(VirtualPosition)
                    .where(
                        VirtualPosition.season_id == season_id,
                        VirtualPosition.t212_ticker == po.t212_ticker,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()

            fx_fee_czk = Decimal("0")
            if po.side == "BUY":
                fx_fee_czk = (
                    (filled_value * fx_rate * FX_FEE_RATE).quantize(Decimal("0.01"))
                    if po.reserved_currency == "CZK" and inst_currency != "CZK"
                    else Decimal("0")
                )
                actual_spend = (
                    (filled_value * fx_rate + fx_fee_czk).quantize(Decimal("0.000001"))
                    if po.reserved_currency == "CZK"
                    else filled_value.quantize(Decimal("0.000001"))
                )
                if pocket is not None:
                    pocket.reserved_amount = max(
                        Decimal("0"), Decimal(pocket.reserved_amount) - Decimal(po.reserved_amount)
                    )
                    pocket.amount = max(Decimal("0"), Decimal(pocket.amount) - actual_spend)

                settled_qty = quantize_down(filled_qty, precision)
                if pos is None:
                    pos = VirtualPosition(
                        season_id=season_id,
                        t212_ticker=po.t212_ticker,
                        yf_ticker=po.yf_ticker,
                        quantity=settled_qty,
                        avg_entry_price=fill_price,
                        currency=inst_currency,
                    )
                    db.add(pos)
                    await db.flush()
                elif Decimal(pos.quantity) > 0:
                    # Should not happen (no pyramiding), but book it as a
                    # weighted-average add instead of overwriting.
                    old_qty = Decimal(pos.quantity)
                    new_qty = old_qty + settled_qty
                    if new_qty > 0:
                        pos.avg_entry_price = (
                            (old_qty * Decimal(pos.avg_entry_price) + settled_qty * fill_price)
                            / new_qty
                        ).quantize(Decimal("0.000001"))
                    pos.quantity = quantize_down(new_qty, precision)
                else:
                    pos.quantity = settled_qty
                    pos.avg_entry_price = fill_price
                    pos.currency = inst_currency

                # SL/TP: position first (persisted at reservation time),
                # then the linked/latest BUY thesis.
                stop_loss = Decimal(pos.stop_loss) if pos.stop_loss is not None else None
                take_profit = Decimal(pos.take_profit) if pos.take_profit is not None else None
                if stop_loss is None or take_profit is None:
                    thesis = None
                    if pos.latest_thesis_id:
                        thesis = (
                            await db.execute(
                                select(TradeThesis).where(TradeThesis.id == pos.latest_thesis_id)
                            )
                        ).scalar_one_or_none()
                    if thesis is None:
                        thesis = (
                            await db.execute(
                                select(TradeThesis)
                                .where(
                                    TradeThesis.season_id == season_id,
                                    TradeThesis.t212_ticker == po.t212_ticker,
                                    TradeThesis.action == "BUY",
                                )
                                .order_by(TradeThesis.created_at.desc())
                            )
                        ).scalars().first()
                    if thesis is not None:
                        if stop_loss is None and thesis.stop_loss is not None:
                            stop_loss = Decimal(thesis.stop_loss)
                        if take_profit is None and thesis.take_profit is not None:
                            take_profit = Decimal(thesis.take_profit)
                        if pos.latest_thesis_id is None:
                            pos.latest_thesis_id = thesis.id
                pos.stop_loss = stop_loss
                pos.take_profit = take_profit
                await ensure_auto_sl_tp_monitors(
                    db,
                    user_id=season_user_id,
                    season_id=season_id,
                    t212_ticker=po.t212_ticker,
                    yf_ticker=po.yf_ticker,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    expires_at=season_ends_at,
                )

            elif po.side == "SELL":
                # Release any reservation (normally zero for sells).
                if pocket is not None and Decimal(po.reserved_amount) > 0:
                    pocket.reserved_amount = max(
                        Decimal("0"), Decimal(pocket.reserved_amount) - Decimal(po.reserved_amount)
                    )

                remaining = filled_qty
                if pos is not None and Decimal(pos.quantity) > 0:
                    from_bot = min(Decimal(pos.quantity), remaining)
                    pos.quantity = quantize_down(Decimal(pos.quantity) - from_bot, precision)
                    remaining -= from_bot
                if remaining > 0 and inst is not None:
                    inst.unlocked_user_shares = max(
                        Decimal("0"), Decimal(inst.unlocked_user_shares) - remaining
                    )

                proceeds_native = filled_value if filled_value > 0 else filled_qty * fill_price
                if keep_native and inst_currency != "CZK":
                    credit_currency = inst_currency
                    credit_amount = proceeds_native.quantize(Decimal("0.000001"))
                else:
                    credit_currency = "CZK"
                    gross_czk = proceeds_native * fx_rate
                    fx_fee_czk = (
                        (gross_czk * FX_FEE_RATE).quantize(Decimal("0.01"))
                        if inst_currency != "CZK"
                        else Decimal("0")
                    )
                    credit_amount = (gross_czk - fx_fee_czk).quantize(Decimal("0.000001"))

                credit_pocket = pocket if (pocket is not None and pocket.currency == credit_currency) else None
                if credit_pocket is None:
                    credit_pocket = (
                        await db.execute(
                            select(VirtualCashBalance)
                            .where(
                                VirtualCashBalance.season_id == season_id,
                                VirtualCashBalance.currency == credit_currency,
                            )
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                if credit_pocket is None:
                    db.add(
                        VirtualCashBalance(
                            season_id=season_id,
                            currency=credit_currency,
                            amount=credit_amount,
                            reserved_amount=Decimal("0"),
                        )
                    )
                else:
                    credit_pocket.amount = Decimal(credit_pocket.amount) + credit_amount

                if pos is None or Decimal(pos.quantity) <= 0:
                    mon_res = await db.execute(
                        select(Monitor).where(
                            Monitor.season_id == season_id,
                            Monitor.t212_ticker == po.t212_ticker,
                            Monitor.condition.in_(["auto_sl", "auto_tp"]),
                            Monitor.is_active.is_(True),
                        )
                    )
                    for mon in mon_res.scalars().all():
                        mon.is_active = False
            else:
                await db.rollback()
                still_pending += 1
                continue

            po.status = PendingOrderStatus.FILLED.value
            db.add(
                OrderAuditLog(
                    user_id=season_user_id,
                    season_id=season_id,
                    client_cycle_id=po.client_cycle_id,
                    action=po.side,
                    t212_ticker=po.t212_ticker,
                    quantity=filled_qty,
                    fill_price=fill_price,
                    fx_rate=fx_rate,
                    fx_fee_czk=fx_fee_czk,
                    currency=inst_currency,
                    status_code="200",
                    detail=f"Reconciled FILLED order {po.t212_order_id}",
                )
            )
            await db.commit()
            reconciled += 1
        except Exception as exc:
            await db.rollback()
            logger.warning("Reconcile settlement failed for order %s: %s", order_id, exc)
            still_pending += 1

    return {"reconciled": reconciled, "cancelled": cancelled, "still_pending": still_pending}


async def check_live_position_discrepancies(
    db: AsyncSession,
    season: ArenaSeason,
    client: Trading212Client | None = None,
) -> list[str]:
    """Compare VIRTUAL_BUDGET_ON_LIVE bot positions against T212 /equity/portfolio; halt only mismatched tickers."""
    if season.mode != AccountMode.VIRTUAL_BUDGET_ON_LIVE.value:
        return []

    if client is None:
        client = await T212Guard()._get_t212_client(db, season.user_id)

    remote_positions = await client.get_positions()
    remote_qty_by_ticker = {
        str(p.get("ticker", "")): Decimal(str(p.get("quantity", "0")))
        for p in remote_positions
    }

    pos_res = await db.execute(
        select(VirtualPosition).where(
            VirtualPosition.season_id == season.id,
            VirtualPosition.quantity > 0,
        )
    )
    halted: list[str] = []
    for pos in pos_res.scalars().all():
        real_qty = remote_qty_by_ticker.get(pos.t212_ticker, Decimal("0"))
        if real_qty < Decimal(pos.quantity):
            wl_res = await db.execute(
                select(WhitelistInstrument).where(
                    WhitelistInstrument.season_id == season.id,
                    WhitelistInstrument.t212_ticker == pos.t212_ticker,
                )
            )
            inst = wl_res.scalar_one_or_none()
            if inst is not None and not inst.is_ticker_halted:
                inst.is_ticker_halted = True
                inst.halt_reason = f"Discrepancy sync: T212={real_qty} < bot={pos.quantity}"
                halted.append(pos.t212_ticker)
                await send_notification(
                    db,
                    user_id=season.user_id,
                    level="critical",
                    title=f"Nesoulad pozice při synchronizaci: {pos.t212_ticker}",
                    message=(
                        f"Na T212 je {real_qty} ks vs. {pos.quantity} ks v knize bota. "
                        "Ticker pozastaven, zbytek sledovaných v Autopilotu běží dál."
                    ),
                )

    await db.commit()
    return halted
