from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db.models import (
    AccountMode,
    PendingOrder,
    PendingOrderStatus,
    VirtualCashBalance,
    VirtualPosition,
    WhitelistInstrument,
)
from app.t212_guard.catalog import search_t212_catalog, suggest_yfinance_ticker
from app.t212_guard.client import Trading212Client
from app.t212_guard.reconciler import check_live_position_discrepancies, reconcile_pending_orders


def test_t212_client_basic_auth_id_and_secret():
    import base64
    from app.api.routes import CredentialUpsertRequest

    req = CredentialUpsertRequest(
        provider="t212_demo",
        payload={"api_key": "my_key_id", "api_secret": "my_secret_val"},
    )
    assert req.payload == {"api_key": "my_key_id", "api_secret": "my_secret_val"}

    client = Trading212Client(api_key="my_key_id", api_secret="my_secret_val", env="demo")
    expected = "Basic " + base64.b64encode(b"my_key_id:my_secret_val").decode("ascii")
    assert client._headers()["Authorization"] == expected


def test_t212_ticker_auto_mapper():
    assert suggest_yfinance_ticker("AAPL_US_EQ", "AAPL", "USD") == "AAPL"
    assert suggest_yfinance_ticker("SAPd_EQ", "SAP", "EUR") == "SAP.DE"
    assert suggest_yfinance_ticker("VWCEd_EQ", "VWCE", "EUR") == "VWCE.DE"
    assert suggest_yfinance_ticker("AZNl_EQ", "AZN", "GBP") == "AZN.L"
    assert suggest_yfinance_ticker("AIRp_EQ", "AIR", "EUR") == "AIR.PA"


@pytest.mark.asyncio
async def test_t212_catalog_starter_seed_and_search(db_session):
    results = await search_t212_catalog(db_session, "VWCE")
    assert len(results) == 1
    assert results[0]["t212_ticker"] == "VWCEd_EQ"
    assert results[0]["suggested_yf_ticker"] == "VWCE.DE"

    # Verify newly expanded built-in tickers (Anthropic, US, EU ETF, UK, CZ)
    ant = await search_t212_catalog(db_session, "Anthropic")
    assert any(r["t212_ticker"] == "ANT_US_EQ" and r["suggested_yf_ticker"] == "ANT" for r in ant)
    crwd = await search_t212_catalog(db_session, "CRWD")
    assert any(r["t212_ticker"] == "CRWD_US_EQ" for r in crwd)
    vuaa = await search_t212_catalog(db_session, "VUAA")
    assert any(r["t212_ticker"] == "VUAAd_EQ" and r["suggested_yf_ticker"] == "VUAA.DE" for r in vuaa)
    kb = await search_t212_catalog(db_session, "KOMB")
    assert any(r["t212_ticker"] == "KB1_EQ" and r["suggested_yf_ticker"] == "KOMB.PR" for r in kb)


class _FakeT212Client:
    def __init__(self, order_map: dict[str, dict], positions: list[dict] | None = None):
        self._orders = order_map
        self._positions = positions or []

    async def get_order(self, order_id: str) -> dict:
        return self._orders[order_id]

    async def get_positions(self) -> list[dict]:
        return self._positions


@pytest.mark.asyncio
async def test_two_phase_pending_order_reconcile_filled_and_cancelled(db_session, seeded_season):
    _, season = seeded_season
    season.mode = AccountMode.VIRTUAL_BUDGET_ON_LIVE.value

    # Reserve 400 CZK for order-1 (FILLED) and 200 CZK for order-2 (CANCELLED)
    czk = (
        await db_session.execute(
            select(VirtualCashBalance).where(
                VirtualCashBalance.season_id == season.id, VirtualCashBalance.currency == "CZK"
            )
        )
    ).scalar_one()
    czk.reserved_amount = Decimal("600.00")

    po1 = PendingOrder(
        season_id=season.id,
        client_cycle_id="cyc-rec-1",
        side="BUY",
        t212_ticker="AAPL_US_EQ",
        yf_ticker="AAPL",
        requested_quantity=Decimal("0.098000"),
        reserved_currency="CZK",
        reserved_amount=Decimal("400.00"),
        t212_order_id="t212-ord-1",
        status=PendingOrderStatus.NEEDS_RECONCILE.value,
    )
    po2 = PendingOrder(
        season_id=season.id,
        client_cycle_id="cyc-rec-2",
        side="BUY",
        t212_ticker="AAPL_US_EQ",
        yf_ticker="AAPL",
        requested_quantity=Decimal("0.050000"),
        reserved_currency="CZK",
        reserved_amount=Decimal("200.00"),
        t212_order_id="t212-ord-2",
        status=PendingOrderStatus.SUBMITTED.value,
    )
    db_session.add_all([po1, po2])
    await db_session.commit()

    fake_client = _FakeT212Client(
        order_map={
            "t212-ord-1": {"status": "FILLED", "filledQuantity": "0.098", "filledValue": "19.60"},
            "t212-ord-2": {"status": "CANCELLED"},
        }
    )

    summary = await reconcile_pending_orders(db_session, season, client=fake_client)  # type: ignore[arg-type]
    assert summary == {"reconciled": 1, "cancelled": 1, "still_pending": 0}

    await db_session.refresh(czk)
    assert czk.reserved_amount == Decimal("0")
    # 19.60 USD * 20 FX = 392 CZK + 0.15% FX fee (0.59 CZK) = 392.59 CZK deducted -> 607.41 CZK left
    assert czk.amount == Decimal("607.410000")

    pos = (
        await db_session.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id, VirtualPosition.t212_ticker == "AAPL_US_EQ"
            )
        )
    ).scalar_one()
    assert pos.quantity == Decimal("0.098000")
    assert pos.avg_entry_price == Decimal("200.000000")


@pytest.mark.asyncio
async def test_live_discrepancy_halts_only_affected_ticker(db_session, seeded_season):
    _, season = seeded_season
    season.mode = AccountMode.VIRTUAL_BUDGET_ON_LIVE.value

    # Bot ledger thinks it owns 0.5 AAPL, but T212 only has 0.1 AAPL
    db_session.add(
        VirtualPosition(
            season_id=season.id,
            t212_ticker="AAPL_US_EQ",
            yf_ticker="AAPL",
            quantity=Decimal("0.500000"),
            avg_entry_price=Decimal("200.00"),
            currency="USD",
        )
    )
    await db_session.commit()

    fake_client = _FakeT212Client(
        order_map={},
        positions=[{"ticker": "AAPL_US_EQ", "quantity": "0.10"}],
    )
    halted = await check_live_position_discrepancies(db_session, season, client=fake_client)  # type: ignore[arg-type]
    assert halted == ["AAPL_US_EQ"]

    wl = (
        await db_session.execute(
            select(WhitelistInstrument).where(
                WhitelistInstrument.season_id == season.id,
                WhitelistInstrument.t212_ticker == "AAPL_US_EQ",
            )
        )
    ).scalar_one()
    assert wl.is_ticker_halted is True
