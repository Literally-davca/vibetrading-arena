from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ExchangeSchedule, T212InstrumentCache, utcnow
from app.t212_guard.client import Trading212Client

logger = logging.getLogger(__name__)

# Built-in fallback starter catalog for sandbox mode before T212 key is connected
STARTER_CATALOG: list[dict[str, str]] = [
    {"t212_ticker": "AAPL_US_EQ", "short_name": "AAPL", "name": "Apple Inc.", "currency": "USD", "isin": "US0378331005", "type": "STOCK"},
    {"t212_ticker": "MSFT_US_EQ", "short_name": "MSFT", "name": "Microsoft Corporation", "currency": "USD", "isin": "US5949181045", "type": "STOCK"},
    {"t212_ticker": "NVDA_US_EQ", "short_name": "NVDA", "name": "NVIDIA Corporation", "currency": "USD", "isin": "US67066G1040", "type": "STOCK"},
    {"t212_ticker": "GOOGL_US_EQ", "short_name": "GOOGL", "name": "Alphabet Inc. Class A", "currency": "USD", "isin": "US02079K3059", "type": "STOCK"},
    {"t212_ticker": "AMZN_US_EQ", "short_name": "AMZN", "name": "Amazon.com Inc.", "currency": "USD", "isin": "US0231351067", "type": "STOCK"},
    {"t212_ticker": "VWCEd_EQ", "short_name": "VWCE", "name": "Vanguard FTSE All-World UCITS ETF (Acc)", "currency": "EUR", "isin": "IE00BK5BQT80", "type": "ETF"},
    {"t212_ticker": "SXR8d_EQ", "short_name": "SXR8", "name": "iShares Core S&P 500 UCITS ETF (Acc)", "currency": "EUR", "isin": "IE00B5BMR087", "type": "ETF"},
    {"t212_ticker": "SAPd_EQ", "short_name": "SAP", "name": "SAP SE", "currency": "EUR", "isin": "DE0007164600", "type": "STOCK"},
    {"t212_ticker": "AZNl_EQ", "short_name": "AZN", "name": "AstraZeneca PLC", "currency": "GBP", "isin": "GB0009895292", "type": "STOCK"},
]


def suggest_yfinance_ticker(t212_ticker: str, short_name: str = "", currency: str = "USD") -> str:
    """
    Map Trading 212 instrument ticker conventions to Yahoo Finance symbols:
    - AAPL_US_EQ -> AAPL
    - SAPd_EQ / VWCEd_EQ (XETRA) -> SAP.DE / VWCE.DE
    - AZNl_EQ (LSE) -> AZN.L
    - AIRp_EQ (Euronext Paris) -> AIR.PA
    - ASMLa_EQ (Euronext Amsterdam) -> ASML.AS
    """
    raw = t212_ticker.strip()
    base = short_name.strip().upper() if short_name else raw.split("_")[0].upper()

    if raw.endswith("_US_EQ"):
        return base.replace(".", "-")

    prefix = raw.removesuffix("_EQ")
    if prefix.endswith("d") and len(prefix) > 1:
        return f"{prefix[:-1].upper()}.DE"
    if prefix.endswith("l") and len(prefix) > 1:
        return f"{prefix[:-1].upper()}.L"
    if prefix.endswith("p") and len(prefix) > 1:
        return f"{prefix[:-1].upper()}.PA"
    if prefix.endswith("a") and len(prefix) > 1:
        return f"{prefix[:-1].upper()}.AS"
    if prefix.endswith("s") and len(prefix) > 1:
        return f"{prefix[:-1].upper()}.SW"

    if currency.upper() == "GBP":
        return f"{base}.L"
    if currency.upper() == "EUR":
        return f"{base}.DE"
    return base


def starter_whitelist_entries() -> list[dict[str, str]]:
    """Default trading universe for a new season.

    A season created with an empty whitelist can never trade: market
    snapshots are built only from whitelist tickers, so every agent cycle
    deterministically HOLDs with ``empty_market_snapshots``. Seeding the
    starter set makes a new season work out of the box; the user can
    remove/replace entries in Settings.
    """
    entries = []
    for item in STARTER_CATALOG:
        cur = "GBP" if item["currency"] in ("GBX", "GBP") else item["currency"]
        entries.append(
            {
                "t212_ticker": item["t212_ticker"],
                "yf_ticker": suggest_yfinance_ticker(item["t212_ticker"], item["short_name"], cur),
                "display_name": item["name"],
                "currency": cur,
                "sector": item["type"],
            }
        )
    return entries


async def sync_t212_catalog(db: AsyncSession, client: Trading212Client | None = None, force: bool = False) -> int:
    """Sync T212 /equity/metadata/instruments into DB cache (max 1x per 24h unless forced)."""
    now = utcnow()
    if not force:
        latest_res = await db.execute(select(T212InstrumentCache).limit(1))
        existing = latest_res.scalar_one_or_none()
        if existing is not None:
            upd = existing.updated_at
            if upd.tzinfo is None:
                from datetime import timezone
                upd = upd.replace(tzinfo=timezone.utc)
            if (now - upd) < timedelta(hours=24):
                return 0

    items: list[dict[str, Any]]
    if client is not None:
        raw_items = await client.get_instruments()
        items = [
            {
                "t212_ticker": str(i.get("ticker", "")),
                "short_name": str(i.get("shortName") or i.get("ticker", "").split("_")[0]),
                "name": str(i.get("name") or i.get("shortName") or ""),
                "currency": str(i.get("currencyCode") or "USD").upper(),
                "isin": str(i.get("isin") or ""),
                "type": str(i.get("type") or "STOCK"),
            }
            for i in raw_items
            if i.get("ticker")
        ]
    else:
        # Starter catalog only seeds an EMPTY cache; it must never overwrite
        # a real catalog synced with a user's T212 credentials.
        existing = (await db.execute(select(T212InstrumentCache).limit(1))).scalar_one_or_none()
        if existing is not None:
            return 0
        items = STARTER_CATALOG

    count = 0
    for item in items:
        t212_tk = item["t212_ticker"]
        cur = "GBP" if item["currency"] in ("GBX", "GBP") else item["currency"]
        yf_sym = suggest_yfinance_ticker(t212_tk, item["short_name"], cur)
        res = await db.execute(
            select(T212InstrumentCache).where(T212InstrumentCache.t212_ticker == t212_tk)
        )
        row = res.scalar_one_or_none()
        if row is None:
            row = T212InstrumentCache(
                t212_ticker=t212_tk,
                short_name=item["short_name"],
                name=item["name"],
                isin=item["isin"],
                currency=cur,
                instrument_type=item["type"],
                suggested_yf_ticker=yf_sym,
                updated_at=now,
            )
            db.add(row)
        else:
            row.short_name = item["short_name"]
            row.name = item["name"]
            row.currency = cur
            row.suggested_yf_ticker = yf_sym
            row.updated_at = now
        count += 1

    await db.commit()
    return count


async def sync_t212_exchanges(db: AsyncSession, client: Trading212Client) -> int:
    """Cache /equity/metadata/exchanges (max 1x per 6h) for Market-Hours Gate."""
    now = utcnow()
    exchanges = await client.get_exchanges()
    count = 0
    for ex in exchanges:
        code = str(ex.get("id") or ex.get("name") or "")[:32]
        if not code:
            continue
        res = await db.execute(select(ExchangeSchedule).where(ExchangeSchedule.exchange_code == code))
        row = res.scalar_one_or_none()
        if row is None:
            row = ExchangeSchedule(exchange_code=code, name=str(ex.get("name") or code), schedule_json=ex, updated_at=now)
            db.add(row)
        else:
            row.schedule_json = ex
            row.updated_at = now
        count += 1
    await db.commit()
    return count


async def search_t212_catalog(db: AsyncSession, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Search cached T212 instruments; seeds the starter catalog only if empty."""
    existing = (await db.execute(select(T212InstrumentCache).limit(1))).scalar_one_or_none()
    if existing is None:
        await sync_t212_catalog(db, client=None, force=True)

    q = query.strip()
    stmt = select(T212InstrumentCache)
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(
            or_(
                T212InstrumentCache.t212_ticker.ilike(pattern),
                T212InstrumentCache.short_name.ilike(pattern),
                T212InstrumentCache.name.ilike(pattern),
                T212InstrumentCache.isin.ilike(pattern),
            )
        )
    stmt = stmt.limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "t212_ticker": r.t212_ticker,
            "short_name": r.short_name,
            "name": r.name,
            "isin": r.isin,
            "currency": r.currency,
            "instrument_type": r.instrument_type,
            "suggested_yf_ticker": r.suggested_yf_ticker,
        }
        for r in rows
    ]
