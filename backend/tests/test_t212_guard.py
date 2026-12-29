from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db.models import (
    MarketCache,
    Monitor,
    SeasonStatus,
    VirtualCashBalance,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.market_data.worker import normalize_currency_and_price
from app.t212_guard.guard import T212Guard, detect_overnight_split_gap, quantize_down


@pytest.mark.asyncio
async def test_hard_whitelist_dokup_and_idempotence(db_session, seeded_season):
    _, season = seeded_season
    guard = T212Guard()

    # 1. Unlisted ticker -> 403
    res_unlisted = await guard.buy_czk(db_session, season.id, "TSLA_US_EQ", Decimal("300"), "cyc-1")
    assert not res_unlisted.ok
    assert res_unlisted.status_code == "403"

    # 2. Valid BUY with 2% safety buffer: 400 CZK * 0.98 = 392 CZK / 20 FX = 19.6 USD / 200 = 0.098 shares
    res_buy = await guard.buy_czk(
        db_session,
        season.id,
        "AAPL_US_EQ",
        Decimal("400"),
        "cyc-buy-1",
        stop_loss=Decimal("185.00"),
        take_profit=Decimal("230.00"),
    )
    assert res_buy.ok
    assert res_buy.filled_quantity == Decimal("0.098000")

    # 3. Idempotent retry with same client_cycle_id -> 409_IDEMPOTENT
    res_dup = await guard.buy_czk(db_session, season.id, "AAPL_US_EQ", Decimal("400"), "cyc-buy-1")
    assert res_dup.status_code == "409_IDEMPOTENT"

    # 4. Dokup (patch 9): buying more of a held position is allowed
    # within the position cap (existing ~392 + 100 <= 50 % equity cap).
    res_dokup = await guard.buy_czk(db_session, season.id, "AAPL_US_EQ", Decimal("100"), "cyc-buy-2")
    assert res_dokup.ok, res_dokup.detail


@pytest.mark.asyncio
async def test_sell_cap_round_down_and_multi_currency_pocket(db_session, seeded_season):
    _, season = seeded_season
    guard = T212Guard()

    res_buy = await guard.buy_czk(db_session, season.id, "AAPL_US_EQ", Decimal("400"), "cyc-sell-buy")
    assert res_buy.ok
    assert res_buy.filled_quantity == Decimal("0.098000")

    # Attempt to sell more than owned -> 403
    res_over = await guard.sell_shares(db_session, season.id, "AAPL_US_EQ", Decimal("0.20"), "cyc-sell-over")
    assert not res_over.ok
    assert res_over.status_code == "403"

    # Sell fractional shares with ROUND_DOWN precision check
    assert quantize_down(Decimal("0.0980009"), 6) == Decimal("0.098000")
    res_sell = await guard.sell_shares(db_session, season.id, "AAPL_US_EQ", Decimal("0.0980009"), "cyc-sell-ok")
    assert res_sell.ok
    assert res_sell.currency == "USD"  # keep_native_currency_on_sell=True

    usd_pocket = (
        await db_session.execute(
            select(VirtualCashBalance).where(
                VirtualCashBalance.season_id == season.id,
                VirtualCashBalance.currency == "USD",
            )
        )
    ).scalar_one()
    assert usd_pocket.amount == Decimal("19.600000")


@pytest.mark.asyncio
async def test_kill_switch_and_split_circuit_breaker_and_gbp_normalization(db_session, seeded_season):
    _, season = seeded_season
    guard = T212Guard()

    # GBp / GBX normalization
    norm_p, norm_c, norm_prev = normalize_currency_and_price(Decimal("8450"), "GBp", Decimal("8500"))
    assert norm_c == "GBP"
    assert norm_p == Decimal("84.500000")
    assert norm_prev == Decimal("85.000000")

    # Split Circuit Breaker (>25% overnight gap)
    assert detect_overnight_split_gap(Decimal("20.00"), Decimal("200.00")) is True
    assert detect_overnight_split_gap(Decimal("195.00"), Decimal("200.00")) is False

    # Trigger split breaker halts ticker and disables auto_sl
    wl = (await db_session.execute(select(WhitelistInstrument).where(WhitelistInstrument.season_id == season.id))).scalar_one()
    db_session.add(
        Monitor(
            user_id=season.user_id,
            season_id=season.id,
            t212_ticker="AAPL_US_EQ",
            yf_ticker="AAPL",
            condition="auto_sl",
            threshold=Decimal("180"),
            expires_at=utcnow() + timedelta(days=5),
        )
    )
    await db_session.flush()
    await guard.trigger_split_breaker(db_session, season, wl, Decimal("20"), Decimal("200"))
    assert wl.is_ticker_halted is True

    # Kill-Switch (-15% drawdown)
    czk = (
        await db_session.execute(
            select(VirtualCashBalance).where(VirtualCashBalance.season_id == season.id, VirtualCashBalance.currency == "CZK")
        )
    ).scalar_one()
    czk.amount = Decimal("800.00")  # -20% drawdown
    await db_session.flush()
    triggered = await guard.check_and_trigger_kill_switch(db_session, season)
    assert triggered is True
    assert season.status == SeasonStatus.KILL_SWITCHED.value
