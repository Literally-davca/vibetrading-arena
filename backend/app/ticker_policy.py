"""Tracked tickers + per-arena blacklist (patch 3).

Replaces the whitelist model: anything that is not on the arena blacklist
may be tracked and bought, provided it resolves in the Trading 212 catalog
(checked BEFORE tracking, so the agent never tracks something it cannot
buy) and real price data exists for it. The user manages the blacklist;
the agent may only add entries with a short reason, never remove them.

``WhitelistInstrument`` rows are the tracked instruments (historic table
name kept to preserve metadata: currency, sector, precision, unlocked
shares, halt state). Existing whitelist rows therefore become the initial
tracked set with nothing lost.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    ArenaSeason,
    BlacklistInstrument,
    MarketCache,
    Monitor,
    T212InstrumentCache,
    VirtualPosition,
    WhitelistInstrument,
)
from app.t212_guard.catalog import STARTER_CATALOG, suggest_yfinance_ticker, sync_t212_catalog

logger = logging.getLogger(__name__)

_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-_]{0,31}$")
MAX_TRACK_PROPOSALS_PER_CYCLE = 5
MAX_BLACKLIST_PROPOSALS_PER_CYCLE = 5


@dataclass
class TickerResult:
    ok: bool
    status: str  # added | already_tracked | already_blacklisted | rejected
    detail: str
    t212_ticker: str = ""
    yf_ticker: str = ""
    candidates: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "detail": self.detail,
            "t212_ticker": self.t212_ticker,
            "yf_ticker": self.yf_ticker,
            "candidates": self.candidates,
        }


def normalize_ticker(raw: Any) -> str:
    """Upper-case, strip. Returns '' for shapes that cannot be a ticker."""
    text = str(raw or "").strip().upper()
    if not text or " " in text or not _TICKER_RE.match(text):
        return ""
    return text


async def season_blacklist(db: AsyncSession, season_id: str) -> list[BlacklistInstrument]:
    res = await db.execute(
        select(BlacklistInstrument).where(BlacklistInstrument.season_id == season_id)
    )
    return list(res.scalars().all())


def blacklist_keys(entries: list[BlacklistInstrument]) -> tuple[set[str], set[str]]:
    """(t212 tickers, yf tickers) blocked for this arena."""
    return (
        {e.t212_ticker.upper() for e in entries if e.t212_ticker},
        {e.yf_ticker.upper() for e in entries if e.yf_ticker},
    )


def is_blacklisted(
    entries: list[BlacklistInstrument], t212_ticker: str = "", yf_ticker: str = ""
) -> BlacklistInstrument | None:
    t212_set, yf_set = blacklist_keys(entries)
    for entry in entries:
        if t212_ticker and t212_ticker.upper() in t212_set and entry.t212_ticker.upper() == t212_ticker.upper():
            return entry
        if yf_ticker and yf_ticker.upper() in yf_set and entry.yf_ticker.upper() == yf_ticker.upper():
            return entry
    return None


async def _catalog_rows(db: AsyncSession) -> list[T212InstrumentCache]:
    # Fill missing built-ins so a fresh install can resolve starter tickers
    # before any T212 key is connected; real synced rows are never touched.
    await sync_t212_catalog(db, client=None, force=True)
    res = await db.execute(select(T212InstrumentCache))
    return list(res.scalars().all())


def _resolve_in_rows(
    rows: list[T212InstrumentCache], raw: str
) -> tuple[T212InstrumentCache | None, list[T212InstrumentCache]]:
    """Resolve a user/agent supplied ticker against the T212 catalog.

    Accepts a full t212 ticker (NVDA_US_EQ), a yf ticker (VWCE.DE, BRK-B),
    a bare symbol (NVDA) or an ISIN. Returns (row, candidates); candidates
    non-empty with row None means ambiguous — the caller must name the
    exact t212 ticker instead of us guessing an exchange.
    """
    text = normalize_ticker(raw)
    if not text:
        return None, []
    exact = [r for r in rows if r.t212_ticker.upper() == text]
    if exact:
        return exact[0], []
    by_isin = [r for r in rows if r.isin and r.isin.upper() == text]
    if len(by_isin) == 1:
        return by_isin[0], []
    if len(by_isin) > 1:
        return None, by_isin
    # A bare symbol that exists on several exchanges is ambiguous even if
    # one variant's yf ticker equals it (SHEL vs SHEL.L): never guess.
    by_short = [r for r in rows if (r.short_name or "").upper() == text]
    if len(by_short) > 1:
        return None, by_short
    by_yf = [r for r in rows if (r.suggested_yf_ticker or "").upper() == text]
    if len(by_yf) == 1:
        return by_yf[0], []
    if len(by_yf) > 1:
        return None, by_yf
    if len(by_short) == 1:
        return by_short[0], []
    return None, []


async def resolve_catalog_ticker(
    db: AsyncSession, raw: str
) -> tuple[T212InstrumentCache | None, list[T212InstrumentCache]]:
    rows = await _catalog_rows(db)
    return _resolve_in_rows(rows, raw)


async def _tracked_capacity_detail(db: AsyncSession, season: ArenaSeason, new_yf: str) -> str:
    """Rate-limit capacity for one more tracked ticker ('' = fits).

    The data source budget is global/per-user distinct tickers; positions
    and active monitors consume it too. Degradation is explicit: the add
    is rejected with the named limit instead of silently never pricing.
    """
    settings = get_settings()
    user_seasons = (
        await db.execute(select(ArenaSeason.id).where(ArenaSeason.user_id == season.user_id))
    ).scalars().all()
    user_yf: set[str] = set()
    if user_seasons:
        user_yf |= set(
            (
                await db.execute(
                    select(WhitelistInstrument.yf_ticker).where(
                        WhitelistInstrument.season_id.in_(user_seasons)
                    )
                )
            ).scalars().all()
        )
        user_yf |= set(
            (
                await db.execute(
                    select(VirtualPosition.yf_ticker).where(
                        VirtualPosition.season_id.in_(user_seasons),
                        VirtualPosition.quantity > 0,
                    )
                )
            ).scalars().all()
        )
    if new_yf not in user_yf and len(user_yf) >= settings.per_user_max_tickers:
        return (
            f"Rate limit datového zdroje: sleduješ už {len(user_yf)} tickerů "
            f"(limit {settings.per_user_max_tickers} na uživatele). Odeber některý "
            "sledovaný ticker, nebo počkej."
        )
    global_yf = set(
        (await db.execute(select(WhitelistInstrument.yf_ticker).distinct())).scalars().all()
    ) | set(
        (
            await db.execute(
                select(VirtualPosition.yf_ticker).where(VirtualPosition.quantity > 0).distinct()
            )
        ).scalars().all()
    )
    if new_yf not in global_yf and len(global_yf) >= settings.global_yfinance_max_tickers:
        return (
            f"Rate limit datového zdroje: globálně se sleduje {len(global_yf)} tickerů "
            f"(limit {settings.global_yfinance_max_tickers}). Nový ticker by nedostal "
            "cenová data, proto se nepřidává."
        )
    return ""


async def add_tracked_ticker(
    db: AsyncSession,
    season: ArenaSeason,
    raw_ticker: str,
    *,
    added_by: str,
    reason: str = "",
    verify_price: bool = True,
) -> TickerResult:
    """Add a ticker to the arena's tracked set after catalog + price checks."""
    text = normalize_ticker(raw_ticker)
    if not text:
        return TickerResult(
            False, "rejected",
            f"Neplatný tvar tickeru '{raw_ticker}'. Použij např. NVDA, VWCE.DE nebo NVDA_US_EQ.",
        )
    entries = await season_blacklist(db, season.id)
    row, candidates = await resolve_catalog_ticker(db, text)
    if row is None and candidates:
        names = sorted(c.t212_ticker for c in candidates)
        return TickerResult(
            False, "rejected",
            f"Ticker '{text}' je nejednoznačný, na Trading 212 existuje více variant: "
            f"{', '.join(names)}. Uveď přesný t212 ticker.",
            candidates=names,
        )
    if row is None:
        return TickerResult(
            False, "rejected",
            f"Ticker '{text}' není v katalogu Trading 212, takže ho nelze koupit a "
            "nebude se sledovat. Může jít o špatně zadaný ticker, nebo katalog "
            "není synchronizovaný (Nastavení → katalog T212).",
        )
    yf_ticker = (row.suggested_yf_ticker or suggest_yfinance_ticker(
        row.t212_ticker, row.short_name, row.currency
    )).upper()
    blocked = is_blacklisted(entries, row.t212_ticker, yf_ticker)
    if blocked is not None:
        return TickerResult(
            False, "rejected",
            f"Ticker {row.t212_ticker} je na blacklistu této arény"
            + (f" (důvod: {blocked.reason})" if blocked.reason else "")
            + ", sledování i nákup jsou zakázané.",
            t212_ticker=row.t212_ticker, yf_ticker=yf_ticker,
        )
    existing = (
        await db.execute(
            select(WhitelistInstrument).where(
                WhitelistInstrument.season_id == season.id,
                WhitelistInstrument.t212_ticker == row.t212_ticker,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return TickerResult(
            True, "already_tracked",
            f"Ticker {row.t212_ticker} už aréna sleduje.",
            t212_ticker=row.t212_ticker, yf_ticker=existing.yf_ticker,
        )
    capacity = await _tracked_capacity_detail(db, season, yf_ticker)
    if capacity:
        return TickerResult(
            False, "rejected", capacity,
            t212_ticker=row.t212_ticker, yf_ticker=yf_ticker,
        )
    if verify_price:
        cache = (
            await db.execute(select(MarketCache).where(MarketCache.yf_ticker == yf_ticker))
        ).scalar_one_or_none()
        if cache is None or not cache.price or Decimal(cache.price) <= 0:
            from app.market_data.worker import fetch_and_cache_batch

            await fetch_and_cache_batch(db, [yf_ticker], refresh_daily=True, probe=True)
            cache = (
                await db.execute(select(MarketCache).where(MarketCache.yf_ticker == yf_ticker))
            ).scalar_one_or_none()
        if cache is None or not cache.price or Decimal(cache.price) <= 0:
            return TickerResult(
                False, "rejected",
                f"Chybí cenová data pro {yf_ticker} ({row.t212_ticker}), ticker se "
                "nebude sledovat. Může jít o špatné mapování na Yahoo symbol.",
                t212_ticker=row.t212_ticker, yf_ticker=yf_ticker,
            )
    instrument = WhitelistInstrument(
        season_id=season.id,
        t212_ticker=row.t212_ticker,
        yf_ticker=yf_ticker,
        display_name=row.name or row.short_name,
        currency="GBP" if row.currency in ("GBX", "GBP") else row.currency,
        sector=row.instrument_type or "STOCK",
        added_by=added_by if added_by in ("agent", "user", "starter") else "user",
        add_reason=(reason or "").strip()[:500],
    )
    db.add(instrument)
    await db.flush()
    logger.info(
        "tracked ticker added season=%s t212=%s yf=%s by=%s catalog_source=%s",
        season.id, row.t212_ticker, yf_ticker, instrument.added_by, row.source,
    )
    return TickerResult(
        True, "added",
        f"Ticker {row.t212_ticker} ({yf_ticker}) přidán do sledovaných"
        + (" podle vestavěného katalogu, reálný katalog T212 zatím není synchronizovaný."
           if row.source == "starter" else " podle katalogu Trading 212."),
        t212_ticker=row.t212_ticker, yf_ticker=yf_ticker,
    )


async def add_blacklist_entry(
    db: AsyncSession,
    season: ArenaSeason,
    raw_ticker: str,
    *,
    reason: str,
    added_by: str,
) -> TickerResult:
    """Add to the arena blacklist. Reason is mandatory; removal is user-only
    (there is deliberately no agent path to delete)."""
    clean_reason = (reason or "").strip()
    if not clean_reason:
        return TickerResult(
            False, "rejected",
            "Blacklist vyžaduje krátký důvod, proč se ticker nemá sledovat ani kupovat.",
        )
    text = normalize_ticker(raw_ticker)
    if not text:
        return TickerResult(
            False, "rejected",
            f"Neplatný tvar tickeru '{raw_ticker}'. Použij např. NVDA, VWCE.DE nebo NVDA_US_EQ.",
        )
    row, candidates = await resolve_catalog_ticker(db, text)
    if row is None and candidates:
        names = sorted(c.t212_ticker for c in candidates)
        return TickerResult(
            False, "rejected",
            f"Ticker '{text}' je nejednoznačný: {', '.join(names)}. Uveď přesný t212 ticker.",
            candidates=names,
        )
    if row is not None:
        t212_ticker = row.t212_ticker
        yf_ticker = (row.suggested_yf_ticker or suggest_yfinance_ticker(
            row.t212_ticker, row.short_name, row.currency
        )).upper()
        display_name = row.name or row.short_name
    else:
        # Blacklisting an unknown symbol is still useful (it blocks the
        # agent from proposing it again), so keep the raw form.
        t212_ticker = text
        yf_ticker = text
        display_name = ""
    entries = await season_blacklist(db, season.id)
    if is_blacklisted(entries, t212_ticker, yf_ticker) is not None:
        return TickerResult(
            True, "already_blacklisted",
            f"Ticker {t212_ticker} už na blacklistu této arény je.",
            t212_ticker=t212_ticker, yf_ticker=yf_ticker,
        )
    entry = BlacklistInstrument(
        season_id=season.id,
        t212_ticker=t212_ticker,
        yf_ticker=yf_ticker,
        display_name=display_name,
        reason=clean_reason[:500],
        added_by=added_by if added_by in ("agent", "user") else "user",
    )
    db.add(entry)
    # Blacklist blocks watching too: drop the tracked row and deactivate
    # price monitors, unless a position is held (then metadata + SL/TP
    # protection must stay; selling remains allowed).
    held = (
        await db.execute(
            select(VirtualPosition).where(
                VirtualPosition.season_id == season.id,
                VirtualPosition.t212_ticker == t212_ticker,
                VirtualPosition.quantity > 0,
            )
        )
    ).scalar_one_or_none()
    if held is None:
        tracked = (
            await db.execute(
                select(WhitelistInstrument).where(
                    WhitelistInstrument.season_id == season.id,
                    WhitelistInstrument.t212_ticker == t212_ticker,
                )
            )
        ).scalar_one_or_none()
        if tracked is not None and not tracked.unlocked_user_shares:
            await db.delete(tracked)
    monitors = (
        await db.execute(
            select(Monitor).where(
                Monitor.season_id == season.id,
                Monitor.t212_ticker == t212_ticker,
                Monitor.is_active.is_(True),
            )
        )
    ).scalars().all()
    for mon in monitors:
        if mon.condition in ("price_above", "price_below"):
            mon.is_active = False
    await db.flush()
    logger.info(
        "blacklist added season=%s t212=%s by=%s held_position=%s",
        season.id, t212_ticker, entry.added_by, held is not None,
    )
    return TickerResult(
        True, "added",
        f"Ticker {t212_ticker} přidán na blacklist arény (důvod: {entry.reason})."
        + (" Držená pozice zůstává chráněná SL/TP a lze ji prodat." if held is not None else ""),
        t212_ticker=t212_ticker, yf_ticker=yf_ticker,
    )


def starter_catalog_tickers() -> set[str]:
    return {item["t212_ticker"] for item in STARTER_CATALOG}
