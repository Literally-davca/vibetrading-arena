from __future__ import annotations

import asyncio
import html
import logging
import warnings
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import feedparser
import pandas as pd
import yfinance as yf
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    ArenaSeason,
    BlacklistInstrument,
    MarketCache,
    Monitor,
    SeasonStatus,
    VirtualPosition,
    WhitelistInstrument,
    utcnow,
)
from app.notifications.dispatcher import send_notification
from app.strategy import append_price_history
from app.security.ssrf import safe_get_sync

logger = logging.getLogger(__name__)

FX_PAIRS = ["USDCZK=X", "EURCZK=X", "GBPCZK=X"]

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MARKDOWN_RE = re.compile(r"[`*_#\[\]()]")
_WHITESPACE_RE = re.compile(r"\s+")

# Runtime state for /health & backoff
_market_worker_state: dict[str, Any] = {
    "last_successful_batch_at": None,
    "consecutive_failures": 0,
    "backoff_until": None,
}


def get_market_worker_health() -> dict[str, Any]:
    last_ok = _market_worker_state["last_successful_batch_at"]
    backoff = _market_worker_state["backoff_until"]
    return {
        "last_successful_batch_at": last_ok.isoformat() if isinstance(last_ok, datetime) else last_ok,
        "consecutive_failures": _market_worker_state["consecutive_failures"],
        "backoff_until": backoff.isoformat() if isinstance(backoff, datetime) else backoff,
    }


def normalize_currency_and_price(
    price: Decimal,
    currency: str | None,
    prev_close: Decimal | None = None,
) -> tuple[Decimal, str, Decimal | None]:
    """Normalize London pence subunits (GBp / GBX) to GBP by dividing by 100."""
    cur = (currency or "USD").strip()
    if cur in ("GBp", "GBX", "GBx"):
        norm_price = (price / Decimal("100")).quantize(Decimal("0.000001"))
        norm_prev = (
            (prev_close / Decimal("100")).quantize(Decimal("0.000001"))
            if prev_close is not None
            else None
        )
        return norm_price, "GBP", norm_prev
    return price, cur.upper(), prev_close


def sanitize_news_text(raw: str, max_len: int = 200) -> str:
    """Strip HTML, markdown control chars, and truncate to mitigate indirect prompt injection."""
    if not raw:
        return ""
    text = html.unescape(raw)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _MARKDOWN_RE.sub("", text)
    text = text.replace("<untrusted_market_news>", "").replace("</untrusted_market_news>", "")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def is_price_stale(fetched_at: datetime | None, is_regular_market_hours: bool) -> bool:
    if fetched_at is None:
        return True
    if not is_regular_market_hours:
        return False
    settings = get_settings()
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    return (utcnow() - fetched_at) > timedelta(minutes=settings.market_data_stale_minutes)


def _compute_indicators_sync(df: pd.DataFrame) -> dict[str, Decimal | None]:
    """Compute RSI(14), ATR(14), SMA(20), SMA(50) deterministically in Python."""
    if df is None or df.empty or len(df) < 15:
        return {"rsi_14": None, "atr_14": None, "sma_20": None, "sma_50": None}

    close = df["Close"].squeeze().dropna()
    high = df["High"].squeeze().dropna()
    low = df["Low"].squeeze().dropna()

    # RSI(14)
    delta = close.diff()
    gain = delta.clip(lower=0).rolling(window=14).mean()
    loss = (-delta.clip(upper=0)).rolling(window=14).mean()
    rs = gain / loss.replace(0, pd.NA)
    rsi_series = 100 - (100 / (1 + rs))
    rsi_val = rsi_series.iloc[-1] if not rsi_series.empty and pd.notna(rsi_series.iloc[-1]) else None

    # ATR(14)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            (high - low).abs(),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_series = tr.rolling(window=14).mean()
    atr_val = atr_series.iloc[-1] if not atr_series.empty and pd.notna(atr_series.iloc[-1]) else None

    sma20 = close.rolling(window=20).mean().iloc[-1] if len(close) >= 20 else None
    sma50 = close.rolling(window=50).mean().iloc[-1] if len(close) >= 50 else None

    def _to_dec(val: Any) -> Decimal | None:
        if val is None or pd.isna(val):
            return None
        return Decimal(str(round(float(val), 6)))

    return {
        "rsi_14": _to_dec(rsi_val),
        "atr_14": _to_dec(atr_val),
        "sma_20": _to_dec(sma20),
        "sma_50": _to_dec(sma50),
    }


def _fetch_batch_sync(tickers: list[str], refresh_daily: bool = False) -> dict[str, dict[str, Any]]:
    """Synchronous yfinance fetch — ALWAYS run inside asyncio.to_thread."""
    if not tickers:
        return {}

    unique_tickers = sorted(set(tickers))
    results: dict[str, dict[str, Any]] = {}

    yf_objs = yf.Tickers(" ".join(unique_tickers))
    daily_df = None
    if refresh_daily:
        try:
            daily_df = yf.download(
                tickers=unique_tickers,
                period="3mo",
                interval="1d",
                auto_adjust=False,
                actions=True,
                group_by="ticker",
                progress=False,
                threads=False,
            )
        except Exception as exc:
            logger.warning("yfinance daily OHLCV batch download failed: %s", exc)

    for sym in unique_tickers:
        try:
            tk = yf_objs.tickers.get(sym)
            if tk is None:
                logger.warning("yfinance returned no ticker object for %s", sym)
                continue
            # fast_info first: tk.info hits Yahoo's quoteSummary endpoint,
            # which is crumb-gated and frequently 401/429s from server IPs.
            # The old order (info first, one big try) meant an info failure
            # discarded the ticker entirely even though fast_info/history
            # would have yielded a price — the cache then held only FX
            # pairs and every agent cycle saw empty MARKET SNAPSHOTS.
            fast = None
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    fast = getattr(tk, "fast_info", None)
            except Exception as exc:
                logger.warning("yfinance fast_info failed for %s: %s", sym, exc)
            info: dict[str, Any] = {}
            try:
                info = getattr(tk, "info", {}) or {}
            except Exception as exc:
                logger.warning("yfinance info failed for %s (continuing): %s", sym, exc)

            raw_price = getattr(fast, "last_price", None) if fast is not None else None
            if raw_price is None:
                raw_price = info.get("regularMarketPrice") or info.get("currentPrice")
            raw_prev = getattr(fast, "previous_close", None) if fast is not None else None
            if raw_prev is None:
                raw_prev = info.get("regularMarketPreviousClose") or info.get("previousClose")
            if raw_price is None:
                # Last resort: recent daily bars (also the source of the
                # indicators below, so this endpoint is known-good).
                try:
                    hist = tk.history(period="5d", interval="1d", auto_adjust=False)
                    closes = hist["Close"].dropna() if hist is not None and not hist.empty else None
                    if closes is not None and len(closes) > 0:
                        raw_price = float(closes.iloc[-1])
                        if raw_prev is None and len(closes) > 1:
                            raw_prev = float(closes.iloc[-2])
                except Exception as exc:
                    logger.warning("yfinance history fallback failed for %s: %s", sym, exc)
            if raw_price is None:
                logger.warning("yfinance returned no price for %s", sym)
                continue

            raw_currency = (getattr(fast, "currency", None) if fast else None) or info.get("currency") or "USD"
            market_state = str(info.get("marketState") or "").upper()
            is_regular = market_state == "REGULAR"

            price_dec = Decimal(str(raw_price))
            prev_dec = Decimal(str(raw_prev)) if raw_prev is not None else None
            price_dec, norm_cur, prev_dec = normalize_currency_and_price(price_dec, raw_currency, prev_dec)

            indicators: dict[str, Decimal | None] = {}
            if refresh_daily and daily_df is not None and not daily_df.empty:
                sub_df = (
                    daily_df[sym]
                    if isinstance(daily_df.columns, pd.MultiIndex) and sym in daily_df.columns.get_level_values(0)
                    else daily_df
                )
                raw_ind = _compute_indicators_sync(sub_df)
                if raw_currency in ("GBp", "GBX", "GBx"):
                    for k in ("atr_14", "sma_20", "sma_50"):
                        if raw_ind.get(k) is not None:
                            raw_ind[k] = (raw_ind[k] / Decimal("100")).quantize(Decimal("0.000001"))  # type: ignore[operator]
                indicators = raw_ind

            # Sanitized Yahoo Finance news
            sanitized_news: list[dict[str, str]] = []
            try:
                raw_news = getattr(tk, "news", None) or []
                for item in raw_news[:5]:
                    content = item.get("content") if isinstance(item, dict) else None
                    title = (content.get("title") if isinstance(content, dict) else None) or item.get("title", "")
                    if title:
                        sanitized_news.append({"source": "yfinance", "title": sanitize_news_text(str(title))})
            except Exception:
                pass

            raw_volume = getattr(fast, "last_volume", None) if fast is not None else None
            if raw_volume is None:
                raw_volume = info.get("regularMarketVolume") or info.get("volume")
            raw_avg_volume = info.get("averageVolume10days") or info.get("averageVolume")
            results[sym] = {
                "volume": Decimal(str(raw_volume)) if raw_volume else None,
                "avg_volume": Decimal(str(raw_avg_volume)) if raw_avg_volume else None,
                "price": price_dec,
                "prev_close": prev_dec,
                "currency": norm_cur,
                "is_regular_market_hours": is_regular,
                "indicators": indicators,
                "news": sanitized_news,
            }
        except Exception as exc:
            logger.warning("Failed processing ticker %s: %s", sym, exc)

    return results


def _fetch_rss_sync(feed_urls: list[str], max_items: int = 8) -> list[dict[str, str]]:
    """Synchronous RSS parser — ALWAYS run inside asyncio.to_thread."""
    items: list[dict[str, str]] = []
    for url in feed_urls[:5]:
        try:
            # SSRF guard: feed URLs are user-supplied, so fetch them through
            # the validator (public IPs only, every redirect re-validated,
            # body size capped) and hand feedparser bytes — never let
            # feedparser fetch an arbitrary URL itself.
            content = safe_get_sync(url, timeout=10.0, max_bytes=2_000_000)
            parsed = feedparser.parse(content)
            for entry in parsed.entries[:3]:
                title = sanitize_news_text(str(entry.get("title", "")))
                if title:
                    items.append({"source": "rss", "title": title})
                if len(items) >= max_items:
                    return items
        except Exception as exc:
            # No URL/exception text in the log line: feed URLs may carry
            # credentials/tokens and httpx errors embed the request URL.
            logger.warning("RSS feed fetch failed (%s)", type(exc).__name__)
    return items


async def fetch_rss_headlines(feed_urls: list[str]) -> list[dict[str, str]]:
    if not feed_urls:
        return []
    return await asyncio.to_thread(_fetch_rss_sync, feed_urls)


async def fetch_and_cache_batch(
    db: AsyncSession,
    tickers: list[str],
    refresh_daily: bool = False,
    probe: bool = False,
) -> dict[str, MarketCache]:
    """Non-blocking global yfinance batch fetch with backoff & DB cache upsert.

    ``probe`` is for verifying one candidate ticker before tracking it: a
    probe that finds no price must not feed the global failure backoff,
    otherwise three hallucinated symbols would block market data for all.
    """
    now = utcnow()
    backoff_until = _market_worker_state.get("backoff_until")
    if backoff_until is not None and now < backoff_until:
        logger.info("Skipping yfinance batch due to active backoff until %s", backoff_until)
        return {}

    all_symbols = sorted(set(tickers) | set(FX_PAIRS))
    try:
        data = await asyncio.to_thread(_fetch_batch_sync, all_symbols, refresh_daily)
        # FX pairs alone do not count as success: they always resolve, so
        # the old `if not data` check masked a batch where every real
        # ticker failed and the agent kept seeing empty snapshots.
        missing = [t for t in sorted(set(tickers)) if t not in data]
        if missing:
            logger.warning(
                "yfinance batch missing %d/%d requested tickers: %s",
                len(missing),
                len(set(tickers)),
                ",".join(missing),
            )
        if tickers and len(missing) == len(set(tickers)):
            raise RuntimeError(f"yfinance returned no prices for requested tickers: {','.join(missing)}")
        if not data and all_symbols:
            raise RuntimeError("Empty response from yfinance batch")
        _market_worker_state["last_successful_batch_at"] = now
        _market_worker_state["consecutive_failures"] = 0
        _market_worker_state["backoff_until"] = None
    except Exception as exc:
        if probe:
            logger.info("yfinance probe found no price for %s: %s", ",".join(tickers), exc)
            return {}
        failures = _market_worker_state["consecutive_failures"] + 1
        _market_worker_state["consecutive_failures"] = failures
        if failures >= 3:
            backoff_seconds = min(900, 60 * (2 ** (failures - 3)))
            _market_worker_state["backoff_until"] = now + timedelta(seconds=backoff_seconds)
            if failures == 3:
                try:
                    uid_res = await db.execute(
                        select(ArenaSeason.user_id)
                        .where(ArenaSeason.status == SeasonStatus.ACTIVE.value)
                        .distinct()
                    )
                    for uid in uid_res.scalars().all():
                        await send_notification(
                            db,
                            user_id=uid,
                            level="warning",
                            title="Výpadek tržních dat (yfinance)",
                            message=(
                                f"3 po sobě jdoucí chyby yfinance ({exc}). "
                                f"Aktivován exponenciální backoff ({backoff_seconds}s) a Staleness Gate."
                            ),
                        )
                    await db.commit()
                except Exception:
                    pass
        logger.error("yfinance batch failed (%d consecutive): %s", failures, exc)
        return {}

    updated: dict[str, MarketCache] = {}
    for sym, payload in data.items():
        res = await db.execute(select(MarketCache).where(MarketCache.yf_ticker == sym))
        row = res.scalar_one_or_none()
        if row is None:
            row = MarketCache(yf_ticker=sym, price=payload["price"])
            db.add(row)

        row.price = payload["price"]
        row.prev_close = payload["prev_close"]
        row.currency = payload["currency"]
        row.is_regular_market_hours = payload["is_regular_market_hours"]
        row.fetched_at = now
        if payload.get("volume") is not None:
            row.volume = payload["volume"]
        if payload.get("avg_volume") is not None:
            row.avg_volume = payload["avg_volume"]
        row.price_history_json = append_price_history(
            list(row.price_history_json or []), Decimal(payload["price"]), now
        )
        if payload["news"]:
            row.sanitized_news_json = payload["news"]
        ind = payload["indicators"]
        if ind:
            row.rsi_14 = ind.get("rsi_14")
            row.atr_14 = ind.get("atr_14")
            row.sma_20 = ind.get("sma_20")
            row.sma_50 = ind.get("sma_50")
            row.daily_ohlcv_updated_at = now
        updated[sym] = row

    await db.commit()
    return updated


async def get_fx_rate_to_czk(db: AsyncSession, currency: str) -> Decimal:
    cur = currency.upper()
    if cur == "CZK":
        return Decimal("1")
    pair = f"{cur}CZK=X"
    res = await db.execute(select(MarketCache).where(MarketCache.yf_ticker == pair))
    row = res.scalar_one_or_none()
    if row is not None and row.price > 0:
        return Decimal(row.price)
    # Conservative defaults if FX cache has not been populated yet in sandbox
    defaults = {
        "USD": Decimal("23.50"),
        "EUR": Decimal("25.20"),
        "GBP": Decimal("29.80"),
    }
    return defaults.get(cur, Decimal("23.50"))


async def collect_active_global_tickers(db: AsyncSession) -> list[str]:
    """Coalesce active tickers across users within the data-source budget.

    Priority when the budget truncates: held positions first (SL/TP and
    trailing must never lose prices, even for a blacklisted ticker), then
    tracked tickers that are not blacklisted in their arena, then active
    monitors. Blacklisted tickers are not priced for watching.
    """
    position_yf = [
        t for t in (
            await db.execute(
                select(VirtualPosition.yf_ticker)
                .where(VirtualPosition.quantity > 0)
                .distinct()
            )
        ).scalars().all() if t
    ]
    blacklisted_pairs = {
        (season_id, (yf or "").upper())
        for season_id, yf in (
            await db.execute(
                select(BlacklistInstrument.season_id, BlacklistInstrument.yf_ticker)
            )
        ).all()
    }
    tracked_yf = [
        yf for season_id, yf in (
            await db.execute(
                select(WhitelistInstrument.season_id, WhitelistInstrument.yf_ticker)
            )
        ).all()
        if yf and (season_id, yf.upper()) not in blacklisted_pairs
    ]
    monitor_yf = [
        yf for season_id, yf, condition in (
            await db.execute(
                select(Monitor.season_id, Monitor.yf_ticker, Monitor.condition)
                .where(Monitor.is_active.is_(True))
            )
        ).all()
        if yf and (
            condition in ("auto_sl", "auto_tp")
            or (season_id, yf.upper()) not in blacklisted_pairs
        )
    ]
    ordered: list[str] = []
    for group in (position_yf, tracked_yf, monitor_yf):
        for ticker in sorted(set(group)):
            if ticker not in ordered:
                ordered.append(ticker)
    settings = get_settings()
    if len(ordered) > settings.global_yfinance_max_tickers:
        logger.warning(
            "market data budget: %d tickers wanted, pricing first %d "
            "(positions first); dropped: %s",
            len(ordered), settings.global_yfinance_max_tickers,
            ",".join(ordered[settings.global_yfinance_max_tickers:]),
        )
    return ordered[: settings.global_yfinance_max_tickers]
