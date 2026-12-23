from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AccountMode,
    ArenaSeason,
    OrderAuditLog,
    PendingOrder,
    PendingOrderStatus,
    VirtualCashBalance,
    VirtualPosition,
    WhitelistInstrument,
)
from app.market_data.worker import get_fx_rate_to_czk
from app.notifications.dispatcher import send_notification
from app.t212_guard.client import Trading212Client
from app.t212_guard.guard import FX_FEE_RATE, T212Guard, quantize_down

logger = logging.getLogger(__name__)


async def reconcile_pending_orders(
    db: AsyncSession,
    season: ArenaSeason,
    client: Trading212Client | None = None,
) -> dict[str, int]:
    """
    Reconcile SUBMITTED / NEEDS_RECONCILE orders against Trading 212 API.
    Releases reserved_amount on FILLED or CANCELLED/REJECTED and settles actual fill price + FX fee.
    """
    if season.mode == AccountMode.VIRTUAL_OVERRIDE.value:
        return {"reconciled": 0, "cancelled": 0, "still_pending": 0}

    p_res = await db.execute(
        select(PendingOrder).where(
            PendingOrder.season_id == season.id,
            PendingOrder.status.in_(
                [PendingOrderStatus.SUBMITTED.value, PendingOrderStatus.NEEDS_RECONCILE.value]
            ),
        )
    )
    orders = list(p_res.scalars().all())
    if not orders:
        return {"reconciled": 0, "cancelled": 0, "still_pending": 0}

    if client is None:
        guard = T212Guard()
        client = await guard._get_t212_client(db, season.user_id)

    reconciled = 0
    cancelled = 0
    still_pending = 0

    for po in orders:
        if not po.t212_order_id:
            still_pending += 1
            continue

        try:
            remote = await client.get_order(po.t212_order_id)
        except Exception as exc:
            logger.warning("Reconcile poll failed for order %s: %s", po.id, exc)
            still_pending += 1
            continue

        remote_status = str(remote.get("status", "")).upper()

        # Lock season + cash pocket + position before mutating
        await db.execute(select(ArenaSeason).where(ArenaSeason.id == season.id).with_for_update())
        pocket_res = await db.execute(
            select(VirtualCashBalance)
            .where(
                VirtualCashBalance.season_id == season.id,
                VirtualCashBalance.currency == po.reserved_currency,
            )
            .with_for_update()
        )
        pocket = pocket_res.scalar_one_or_none()

        if remote_status in ("CANCELLED", "REJECTED"):
            if pocket is not None and Decimal(po.reserved_amount) > 0:
                pocket.reserved_amount = max(
                    Decimal("0"), Decimal(pocket.reserved_amount) - Decimal(po.reserved_amount)
                )
            po.status = PendingOrderStatus.CANCELLED.value
            db.add(
                OrderAuditLog(
                    user_id=season.user_id,
                    season_id=season.id,
                    client_cycle_id=po.client_cycle_id,
                    action=po.side,
                    t212_ticker=po.t212_ticker,
                    status_code=f"RECONCILE_{remote_status}",
                    detail=f"Order {po.t212_order_id} {remote_status}; reservation released.",
                )
            )
            cancelled += 1
            continue

        if remote_status == "FILLED":
            filled_qty = abs(Decimal(str(remote.get("filledQuantity") or po.requested_quantity)))
            filled_value = abs(Decimal(str(remote.get("filledValue") or "0")))
            fill_price = (
                (filled_value / filled_qty).quantize(Decimal("0.000001"))
                if filled_qty > 0 and filled_value > 0
                else Decimal("0")
            )

            wl_res = await db.execute(
                select(WhitelistInstrument).where(
                    WhitelistInstrument.season_id == season.id,
                    WhitelistInstrument.t212_ticker == po.t212_ticker,
                )
            )
            inst = wl_res.scalar_one_or_none()
            inst_currency = inst.currency if inst else "USD"
            precision = inst.quantity_precision if inst else 6
            fx_rate = await get_fx_rate_to_czk(db, inst_currency)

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

                pos_res = await db.execute(
                    select(VirtualPosition)
                    .where(
                        VirtualPosition.season_id == season.id,
                        VirtualPosition.t212_ticker == po.t212_ticker,
                    )
                    .with_for_update()
                )
                pos = pos_res.scalar_one_or_none()
                if pos is None:
                    db.add(
                        VirtualPosition(
                            season_id=season.id,
                            t212_ticker=po.t212_ticker,
                            yf_ticker=po.yf_ticker,
                            quantity=quantize_down(filled_qty, precision),
                            avg_entry_price=fill_price,
                            currency=inst_currency,
                        )
                    )
                else:
                    pos.quantity = quantize_down(filled_qty, precision)
                    pos.avg_entry_price = fill_price

            po.status = PendingOrderStatus.FILLED.value
            db.add(
                OrderAuditLog(
                    user_id=season.user_id,
                    season_id=season.id,
                    client_cycle_id=po.client_cycle_id,
                    action=po.side,
                    t212_ticker=po.t212_ticker,
                    quantity=filled_qty,
                    fill_price=fill_price,
                    fx_rate=fx_rate,
                    currency=inst_currency,
                    status_code="200",
                    detail=f"Reconciled FILLED order {po.t212_order_id}",
                )
            )
            reconciled += 1
            continue

        still_pending += 1

    await db.commit()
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
                        "Ticker pozastaven, zbytek whitelistu v Autopilotu běží dál."
                    ),
                )

    await db.commit()
    return halted
