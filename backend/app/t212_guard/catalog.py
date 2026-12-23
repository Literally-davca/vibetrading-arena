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
    # --- Expanded built-in universe (used until a real T212 sync lands;
    # the sync endpoint 502s without valid credentials, which used to
    # leave only the 9 instruments above searchable) ---
    {"t212_ticker": "META_US_EQ", "short_name": "META", "name": "Meta Platforms Inc.", "currency": "USD", "isin": "US30303M1027", "type": "STOCK"},
    {"t212_ticker": "TSLA_US_EQ", "short_name": "TSLA", "name": "Tesla Inc.", "currency": "USD", "isin": "US88160R1014", "type": "STOCK"},
    {"t212_ticker": "AVGO_US_EQ", "short_name": "AVGO", "name": "Broadcom Inc.", "currency": "USD", "isin": "US11135F1012", "type": "STOCK"},
    {"t212_ticker": "BRK.B_US_EQ", "short_name": "BRK.B", "name": "Berkshire Hathaway Inc. Class B", "currency": "USD", "isin": "US0846707026", "type": "STOCK"},
    {"t212_ticker": "JPM_US_EQ", "short_name": "JPM", "name": "JPMorgan Chase & Co.", "currency": "USD", "isin": "US46625H1005", "type": "STOCK"},
    {"t212_ticker": "V_US_EQ", "short_name": "V", "name": "Visa Inc.", "currency": "USD", "isin": "US92826C8394", "type": "STOCK"},
    {"t212_ticker": "MA_US_EQ", "short_name": "MA", "name": "Mastercard Inc.", "currency": "USD", "isin": "US57636Q1040", "type": "STOCK"},
    {"t212_ticker": "LLY_US_EQ", "short_name": "LLY", "name": "Eli Lilly and Company", "currency": "USD", "isin": "US5324571083", "type": "STOCK"},
    {"t212_ticker": "UNH_US_EQ", "short_name": "UNH", "name": "UnitedHealth Group Inc.", "currency": "USD", "isin": "US91324P1021", "type": "STOCK"},
    {"t212_ticker": "XOM_US_EQ", "short_name": "XOM", "name": "Exxon Mobil Corporation", "currency": "USD", "isin": "US30231G1022", "type": "STOCK"},
    {"t212_ticker": "COST_US_EQ", "short_name": "COST", "name": "Costco Wholesale Corporation", "currency": "USD", "isin": "US22160K1051", "type": "STOCK"},
    {"t212_ticker": "HD_US_EQ", "short_name": "HD", "name": "Home Depot Inc.", "currency": "USD", "isin": "US4370761029", "type": "STOCK"},
    {"t212_ticker": "PG_US_EQ", "short_name": "PG", "name": "Procter & Gamble Co.", "currency": "USD", "isin": "US7427181091", "type": "STOCK"},
    {"t212_ticker": "NFLX_US_EQ", "short_name": "NFLX", "name": "Netflix Inc.", "currency": "USD", "isin": "US64110L1061", "type": "STOCK"},
    {"t212_ticker": "AMD_US_EQ", "short_name": "AMD", "name": "Advanced Micro Devices Inc.", "currency": "USD", "isin": "US0079031078", "type": "STOCK"},
    {"t212_ticker": "PLTR_US_EQ", "short_name": "PLTR", "name": "Palantir Technologies Inc.", "currency": "USD", "isin": "US69608A1088", "type": "STOCK"},
    {"t212_ticker": "CRM_US_EQ", "short_name": "CRM", "name": "Salesforce Inc.", "currency": "USD", "isin": "US79466L3024", "type": "STOCK"},
    {"t212_ticker": "ORCL_US_EQ", "short_name": "ORCL", "name": "Oracle Corporation", "currency": "USD", "isin": "US68389X1054", "type": "STOCK"},
    {"t212_ticker": "ADBE_US_EQ", "short_name": "ADBE", "name": "Adobe Inc.", "currency": "USD", "isin": "US00724F1012", "type": "STOCK"},
    {"t212_ticker": "INTC_US_EQ", "short_name": "INTC", "name": "Intel Corporation", "currency": "USD", "isin": "US4581401001", "type": "STOCK"},
    {"t212_ticker": "MU_US_EQ", "short_name": "MU", "name": "Micron Technology Inc.", "currency": "USD", "isin": "US5951121038", "type": "STOCK"},
    {"t212_ticker": "QCOM_US_EQ", "short_name": "QCOM", "name": "Qualcomm Inc.", "currency": "USD", "isin": "US7475251036", "type": "STOCK"},
    {"t212_ticker": "TXN_US_EQ", "short_name": "TXN", "name": "Texas Instruments Inc.", "currency": "USD", "isin": "US8825081040", "type": "STOCK"},
    {"t212_ticker": "AMAT_US_EQ", "short_name": "AMAT", "name": "Applied Materials Inc.", "currency": "USD", "isin": "US0382221051", "type": "STOCK"},
    {"t212_ticker": "LRCX_US_EQ", "short_name": "LRCX", "name": "Lam Research Corporation", "currency": "USD", "isin": "US5128071082", "type": "STOCK"},
    {"t212_ticker": "SHOP_US_EQ", "short_name": "SHOP", "name": "Shopify Inc.", "currency": "USD", "isin": "CA82509L1076", "type": "STOCK"},
    {"t212_ticker": "UBER_US_EQ", "short_name": "UBER", "name": "Uber Technologies Inc.", "currency": "USD", "isin": "US90353T1007", "type": "STOCK"},
    {"t212_ticker": "ABNB_US_EQ", "short_name": "ABNB", "name": "Airbnb Inc.", "currency": "USD", "isin": "US0090661010", "type": "STOCK"},
    {"t212_ticker": "COIN_US_EQ", "short_name": "COIN", "name": "Coinbase Global Inc.", "currency": "USD", "isin": "US19260Q1076", "type": "STOCK"},
    {"t212_ticker": "MSTR_US_EQ", "short_name": "MSTR", "name": "Strategy (MicroStrategy) Inc.", "currency": "USD", "isin": "US5949724083", "type": "STOCK"},
    {"t212_ticker": "SPY_US_EQ", "short_name": "SPY", "name": "SPDR S&P 500 ETF Trust", "currency": "USD", "isin": "US78462F1030", "type": "ETF"},
    {"t212_ticker": "QQQ_US_EQ", "short_name": "QQQ", "name": "Invesco QQQ Trust", "currency": "USD", "isin": "US46090E1038", "type": "ETF"},
    {"t212_ticker": "VOO_US_EQ", "short_name": "VOO", "name": "Vanguard S&P 500 ETF", "currency": "USD", "isin": "US9229083632", "type": "ETF"},
    {"t212_ticker": "GLD_US_EQ", "short_name": "GLD", "name": "SPDR Gold Shares", "currency": "USD", "isin": "US78463V1070", "type": "ETF"},
    {"t212_ticker": "EUNLd_EQ", "short_name": "EUNL", "name": "iShares Core MSCI World UCITS ETF (Acc)", "currency": "EUR", "isin": "IE00B4L5Y983", "type": "ETF"},
    {"t212_ticker": "IS3Nd_EQ", "short_name": "IS3N", "name": "iShares Core MSCI EM IMI UCITS ETF (Acc)", "currency": "EUR", "isin": "IE00BKM4GZ66", "type": "ETF"},
    {"t212_ticker": "XDWDd_EQ", "short_name": "XDWD", "name": "Xtrackers MSCI World UCITS ETF 1C", "currency": "EUR", "isin": "IE00BJ0KDQ92", "type": "ETF"},
    {"t212_ticker": "SXRAd_EQ", "short_name": "SXRA", "name": "iShares Core EURO STOXX 50 UCITS ETF (Acc)", "currency": "EUR", "isin": "IE00B53L4350", "type": "ETF"},
    {"t212_ticker": "QDVEEd_EQ", "short_name": "QDVE", "name": "iShares S&P 500 Information Technology Sector UCITS ETF", "currency": "EUR", "isin": "IE00B3WJKG14", "type": "ETF"},
    {"t212_ticker": "ASMLa_EQ", "short_name": "ASML", "name": "ASML Holding N.V.", "currency": "EUR", "isin": "NL0010273215", "type": "STOCK"},
    {"t212_ticker": "AIRp_EQ", "short_name": "AIR", "name": "Airbus SE", "currency": "EUR", "isin": "NL0000235190", "type": "STOCK"},
    {"t212_ticker": "MCp_EQ", "short_name": "MC", "name": "LVMH Moet Hennessy Louis Vuitton SE", "currency": "EUR", "isin": "FR0000121014", "type": "STOCK"},
    {"t212_ticker": "ORp_EQ", "short_name": "OR", "name": "L'Oreal SA", "currency": "EUR", "isin": "FR0000120321", "type": "STOCK"},
    {"t212_ticker": "RMSp_EQ", "short_name": "RMS", "name": "Hermes International SCA", "currency": "EUR", "isin": "FR0000052292", "type": "STOCK"},
    {"t212_ticker": "SIEEd_EQ", "short_name": "SIE", "name": "Siemens AG", "currency": "EUR", "isin": "DE0007236101", "type": "STOCK"},
    {"t212_ticker": "ALVd_EQ", "short_name": "ALV", "name": "Allianz SE", "currency": "EUR", "isin": "DE0008404005", "type": "STOCK"},
    {"t212_ticker": "DTEd_EQ", "short_name": "DTE", "name": "Deutsche Telekom AG", "currency": "EUR", "isin": "DE0005557508", "type": "STOCK"},
    {"t212_ticker": "RHMd_EQ", "short_name": "RHM", "name": "Rheinmetall AG", "currency": "EUR", "isin": "DE0007030009", "type": "STOCK"},
    {"t212_ticker": "IFXd_EQ", "short_name": "IFX", "name": "Infineon Technologies AG", "currency": "EUR", "isin": "DE0006231004", "type": "STOCK"},
    {"t212_ticker": "BMWd_EQ", "short_name": "BMW", "name": "Bayerische Motoren Werke AG", "currency": "EUR", "isin": "DE0005190003", "type": "STOCK"},
    {"t212_ticker": "ADSd_EQ", "short_name": "ADS", "name": "Adidas AG", "currency": "EUR", "isin": "DE000A1EWWW0", "type": "STOCK"},
    {"t212_ticker": "NESNs_EQ", "short_name": "NESN", "name": "Nestle SA", "currency": "CHF", "isin": "CH0038863350", "type": "STOCK"},
    {"t212_ticker": "NOVNs_EQ", "short_name": "NOVN", "name": "Novartis AG", "currency": "CHF", "isin": "CH0012005267", "type": "STOCK"},
    {"t212_ticker": "SHELl_EQ", "short_name": "SHEL", "name": "Shell PLC", "currency": "GBP", "isin": "GB00BP6MXD84", "type": "STOCK"},
    {"t212_ticker": "HSBAl_EQ", "short_name": "HSBA", "name": "HSBC Holdings PLC", "currency": "GBP", "isin": "GB0005405286", "type": "STOCK"},
    {"t212_ticker": "ULVRl_EQ", "short_name": "ULVR", "name": "Unilever PLC", "currency": "GBP", "isin": "GB00B10RZP78", "type": "STOCK"},
    {"t212_ticker": "CEZ1_EQ", "short_name": "CEZ", "name": "CEZ a.s.", "currency": "CZK", "isin": "CZ0005112300", "type": "STOCK"},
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

    if raw == "CEZ1_EQ":
        return "CEZ.PR"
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
    for item in STARTER_CATALOG[:9]:  # seed set only; catalog search offers the rest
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
        # Built-in catalog fills in MISSING rows only; it must never
        # overwrite a real catalog synced with a user's T212 credentials.
        # (Returning early when any row existed meant an expanded
        # built-in catalog never reached an already-seeded database.)
        have = {
            r for r in (await db.execute(select(T212InstrumentCache.t212_ticker))).scalars().all()
        }
        items = [i for i in STARTER_CATALOG if i["t212_ticker"] not in have]
        if not items:
            return 0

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
    await sync_t212_catalog(db, client=None, force=True)  # fills missing built-ins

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
