from __future__ import annotations

import os
from datetime import timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Ensure test env & valid Fernet key before importing Settings
os.environ["APP_ENV"] = "test"
os.environ["T212_ENV"] = "sandbox"
os.environ["DEV_AUTH_BYPASS"] = "true"
os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

from app.config import get_settings
from app.db.models import (
    AccountMode,
    ArenaSeason,
    Base,
    MarketCache,
    QuotaPolicy,
    User,
    VirtualCashBalance,
    WhitelistInstrument,
    utcnow,
)

get_settings.cache_clear()


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session

    await engine.dispose()


@pytest_asyncio.fixture
async def seeded_season(db_session: AsyncSession) -> tuple[User, ArenaSeason]:
    user = User(oidc_sub="sub-1", email="trader@example.com", display_name="Test Trader")
    db_session.add(user)
    await db_session.flush()

    db_session.add(QuotaPolicy(user_id=user.id))

    now = utcnow()
    season = ArenaSeason(
        user_id=user.id,
        name="Test Arena",
        season_number=1,
        mode=AccountMode.VIRTUAL_OVERRIDE.value,
        autopilot_enabled=True,
        duration_days=14,
        started_at=now,
        ends_at=now + timedelta(days=14),
        initial_budget_czk=Decimal("1000.00"),
        max_position_pct=Decimal("50.0"),
        max_sector_pct=Decimal("60.0"),
        max_currency_pct=Decimal("80.0"),
        max_risk_per_trade_pct=Decimal("10.0"),
        min_trade_czk=Decimal("100.0"),
        max_trades_per_day=2,
        keep_native_currency_on_sell=True,
    )
    db_session.add(season)
    await db_session.flush()

    db_session.add(
        VirtualCashBalance(
            season_id=season.id,
            currency="CZK",
            amount=Decimal("1000.00"),
            reserved_amount=Decimal("0"),
        )
    )
    db_session.add(
        WhitelistInstrument(
            season_id=season.id,
            t212_ticker="AAPL_US_EQ",
            yf_ticker="AAPL",
            display_name="Apple Inc.",
            currency="USD",
            sector="Technology",
            quantity_precision=6,
        )
    )
    db_session.add(
        MarketCache(
            yf_ticker="AAPL",
            price=Decimal("200.00"),
            prev_close=Decimal("198.00"),
            currency="USD",
            is_regular_market_hours=True,
            fetched_at=now,
        )
    )
    db_session.add(
        MarketCache(
            yf_ticker="USDCZK=X",
            price=Decimal("20.00"),
            prev_close=Decimal("20.00"),
            currency="CZK",
            is_regular_market_hours=True,
            fetched_at=now,
        )
    )
    await db_session.commit()
    return user, season
