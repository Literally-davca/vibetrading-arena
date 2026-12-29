"""Agent strategies, sharp-move scanner, trailing stop, recommendations.

David's selection from the tweet-inspired proposals: scanner (1), strategy
agents (2), trailing take-profit (4), volatility position sizing as a
RECOMMENDATION only (5), strategy attribution (7), liquidity check as a
RECOMMENDATION only (8). No leverage, no shorting, no time stop (3) and no
loss-streak pause (6) — those were not selected.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

STRATEGIES: dict[str, dict[str, str]] = {
    "balanced": {
        "label_cs": "Vyvážená",
        "description_cs": "Dosavadní chování: nejlepší příležitost napříč sledovanými tickery.",
        "prompt_cs": (
            "STRATEGIE AGENTA: vyvážená. Hledej nejlepší příležitost napříč "
            "sledovanými tickery bez omezení na jeden typ setupu."
        ),
    },
    "dip_buy": {
        "label_cs": "Kupovat poklesy",
        "description_cs": "Nakupovat prudké poklesy kvalitních titulů, když panika přehání.",
        "prompt_cs": (
            "STRATEGIE AGENTA: kupovat poklesy (mean reversion). Primárně hledej "
            "kvalitní sledované tituly po prudkém poklesu (snapshot, RSI, vzdálenost "
            "od SMA), kde pokles vypadá jako přehnaná reakce, ne rozbitá teze. "
            "Nekupuj jen proto, že cena spadla: vyžaduj důvod, proč se má vrátit, "
            "a stop-loss pod nedávným minimem. Průrazy nahoru nech jiným agentům; "
            "BUY mimo poklesový setup jen při výjimečné příležitosti a zdůvodni ji."
        ),
    },
    "breakout": {
        "label_cs": "Následovat průrazy",
        "description_cs": "Nakupovat průrazy nad SMA/maxima s potvrzením objemu.",
        "prompt_cs": (
            "STRATEGIE AGENTA: následovat průrazy (momentum). Primárně hledej "
            "tituly prorážející nad SMA20/SMA50 nebo nedávná maxima, ideálně s "
            "rostoucím objemem (volume vs avg_volume ve snapshotu). Stop-loss pod "
            "úrovní průrazu. Nekupuj padající tituly jen proto, že jsou levné; "
            "BUY mimo průrazový setup jen při výjimečné příležitosti a zdůvodni ji."
        ),
    },
}

# Czech spellings models/users may send.
_STRATEGY_ALIASES = {
    "vyvazena": "balanced", "vyvážená": "balanced", "default": "balanced",
    "poklesy": "dip_buy", "dip": "dip_buy", "mean_reversion": "dip_buy",
    "prurazy": "breakout", "průrazy": "breakout", "momentum": "breakout",
}


def normalize_strategy(value: Any) -> str:
    v = str(value or "balanced").strip().lower()
    return _STRATEGY_ALIASES.get(v, v if v in STRATEGIES else "balanced")


def is_known_strategy(value: Any) -> bool:
    v = str(value or "").strip().lower()
    return v in STRATEGIES or v in _STRATEGY_ALIASES


def strategy_prompt_cs(strategy: Any) -> str:
    return STRATEGIES[normalize_strategy(strategy)]["prompt_cs"]


def strategy_label_cs(strategy: Any) -> str:
    return STRATEGIES[normalize_strategy(strategy)]["label_cs"]


def sharp_move_pct(history: list, current_price: Decimal, now: datetime,
                   window_minutes: int = 15) -> Decimal | None:
    """% move vs the oldest sample at/before now-window (within 2x window).

    history: [[iso_ts, price_str], ...] oldest first. Returns None when
    there is no usable baseline — the scanner then stays silent instead of
    inventing a move."""
    if current_price <= 0 or not history:
        return None
    cutoff = now - timedelta(minutes=window_minutes)
    baseline = None
    for entry in history:
        try:
            ts = datetime.fromisoformat(str(entry[0]))
            price = Decimal(str(entry[1]))
        except Exception:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if ts <= cutoff and ts >= now - timedelta(minutes=window_minutes * 2) and price > 0:
            baseline = price  # keep the newest sample still <= cutoff
    if baseline is None:
        return None
    return ((current_price / baseline - 1) * 100).quantize(Decimal("0.01"))


def append_price_history(history: list | None, price: Decimal, now: datetime,
                         keep_minutes: int = 45) -> list:
    out = []
    for entry in history or []:
        try:
            ts = datetime.fromisoformat(str(entry[0]))
        except Exception:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if ts >= now - timedelta(minutes=keep_minutes):
            out.append([ts.isoformat(), str(entry[1])])
    out.append([now.isoformat(), str(price)])
    return out[-60:]


def trailing_stop_update(*, entry_price: Decimal, highest_price: Decimal | None,
                         current_price: Decimal, current_stop: Decimal | None,
                         trailing_pct: Decimal, activation_pct: Decimal) -> Decimal | None:
    """New stop-loss when the trailing rule ratchets up, else None.

    Activates only after the position is up activation_pct from entry; the
    stop then trails trailing_pct below the highest seen price and NEVER
    moves down. Patch 9 profit protection: the stop also never sits
    below the locked-in gain for the reached profit (breakeven + FX
    fees from +3 %, +2 % locked from +6 %, +5 % from +10 %) — a wide
    trailing distance must not give a real profit back."""
    if entry_price <= 0 or current_price <= 0 or trailing_pct <= 0:
        return None
    high = max(highest_price or current_price, current_price)
    gain_pct = (high / entry_price - 1) * 100
    if gain_pct < activation_pct:
        return None
    from app.portfolio_policy import profit_lock_stop_pct

    trailing_candidate = high * (1 - trailing_pct / 100)
    lock_pct = profit_lock_stop_pct(gain_pct)
    lock_candidate = entry_price * (1 + lock_pct / 100) if lock_pct > 0 else Decimal("0")
    candidate = max(trailing_candidate, lock_candidate).quantize(Decimal("0.000001"))
    if candidate <= 0 or candidate >= current_price:
        return None
    if current_stop is not None and candidate <= Decimal(current_stop):
        return None
    return candidate


def volatility_pct(price: Decimal | None, atr_14: Decimal | None) -> Decimal | None:
    if not price or not atr_14 or Decimal(price) <= 0:
        return None
    return (Decimal(atr_14) / Decimal(price) * 100).quantize(Decimal("0.01"))


def recommended_position_czk(*, equity_czk: Decimal, max_position_pct: Decimal,
                             vol_pct: Decimal | None) -> Decimal | None:
    """RECOMMENDATION only (never a guard): calmer ticker -> larger position.

    Baseline is the season max position; scale down as ATR volatility rises
    above ~2 %/day, floor at a quarter of the baseline."""
    if equity_czk <= 0 or max_position_pct <= 0:
        return None
    baseline = equity_czk * Decimal(max_position_pct) / 100
    if vol_pct is None or vol_pct <= 0:
        return baseline.quantize(Decimal("1"))
    scale = min(Decimal("1"), Decimal("2") / Decimal(vol_pct))
    scale = max(Decimal("0.25"), scale)
    return (baseline * scale).quantize(Decimal("1"))


def liquidity_warning(volume: Decimal | None, avg_volume: Decimal | None) -> str | None:
    """RECOMMENDATION only: warn, never block. Unknown volume = no warning
    (absence of data is not evidence of illiquidity)."""
    if avg_volume is not None and Decimal(avg_volume) > 0 and Decimal(avg_volume) < 50000:
        return (f"Nízká likvidita (doporučení, ne pravidlo): průměrný denní objem "
                f"{int(Decimal(avg_volume))} ks je malý, prodej může být pomalý/drahý.")
    if (volume is not None and avg_volume is not None and Decimal(avg_volume) > 0
            and Decimal(volume) < Decimal(avg_volume) * Decimal("0.2")):
        return ("Slabý dnešní objem (doporučení, ne pravidlo): dnešní objem je pod "
                "20 % průměru, vstup/výstup může mít horší cenu.")
    return None


def strategy_attribution(journal_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate closed-trade post-mortems per strategy."""
    agg: dict[str, dict[str, Any]] = {}
    for e in journal_entries:
        snap = e.get("hud_snapshot") or {}
        strategy = normalize_strategy(snap.get("strategy"))
        try:
            ret = Decimal(str(snap.get("return_pct")))
        except Exception:
            continue
        row = agg.setdefault(strategy, {
            "strategy": strategy, "label_cs": strategy_label_cs(strategy),
            "trades": 0, "wins": 0, "losses": 0,
            "realized_return_pct_sum": Decimal("0"),
        })
        row["trades"] += 1
        row["wins" if ret > 0 else "losses"] += 1
        row["realized_return_pct_sum"] += ret
    out = []
    for row in agg.values():
        row = dict(row)
        row["realized_return_pct_sum"] = str(row["realized_return_pct_sum"].quantize(Decimal("0.01")))
        out.append(row)
    return sorted(out, key=lambda r: r["strategy"])
