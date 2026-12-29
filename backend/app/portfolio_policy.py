"""Portfolio construction policy (patch 9): weights, rebalancing, tranches.

David's rules, in code rather than only in the prompt:

* one position is at most 60 % of the season budget (and never more
  than the season/profile cap either);
* idle cash above the 5 % reserve is wasted money — the agent should
  deploy as much as is *currently* justified into what it believes in
  most (dokup / new position / rebalance), but never buy without
  grounded data, confidence and loss-budget room;
* target weights follow confidence and risk: more confidence and less
  risk (volatility / stop distance) earns a bigger share, capped at
  60 %, scaled to the investable part (equity minus the cash reserve);
* a position may be sold partially (percent / CZK amount), sold whole
  on a thesis change, or trimmed to fund a better opportunity;
* a buy may be split into tranches instead of all at once.

Everything here is pure Decimal math so the guard, the HUD, the prompt
and the tests share exactly the same numbers.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Any, Iterable

# Hard ceiling for a single position: 60 % of the season budget.
MAX_POSITION_FRACTION = Decimal("0.60")
MAX_POSITION_PCT = Decimal("60")

_CENT = Decimal("0.01")


def _d(value: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal(default)


def max_position_czk(*, initial_budget_czk: Any, equity_czk: Any,
                     cap_pct: Any) -> Decimal:
    """Largest allowed value of one position after a buy, in CZK.

    The tightest of: 60 % of the initial budget (patch 9), the
    season/profile cap as % of current equity, and 60 % of equity
    (a shrunken equity must not leave one position dominating it).
    """
    initial = _d(initial_budget_czk)
    equity = _d(equity_czk)
    caps = [initial * MAX_POSITION_FRACTION]
    if equity > 0:
        caps.append(equity * MAX_POSITION_FRACTION)
        pct = _d(cap_pct)
        if pct > 0:
            caps.append(equity * min(pct, MAX_POSITION_PCT) / Decimal("100"))
    return max(Decimal("0"), min(caps)).quantize(_CENT, rounding=ROUND_DOWN)


def position_weight_pct(value_czk: Any, equity_czk: Any) -> Decimal:
    equity = _d(equity_czk)
    if equity <= 0:
        return Decimal("0")
    return (_d(value_czk) / equity * Decimal("100")).quantize(_CENT)


def deployable_cash_czk(free_cash_czk: Any, reserve_czk: Any) -> Decimal:
    """Cash that should be working instead of idling (above reserve)."""
    return max(Decimal("0"), _d(free_cash_czk) - _d(reserve_czk)).quantize(_CENT)


def target_weights(
    candidates: Iterable[dict[str, Any]],
    *,
    investable_pct: Any = Decimal("95"),
) -> list[dict[str, Any]]:
    """Suggested target weight per candidate from confidence and risk.

    Score = confidence^2 / (1 + risk_pct/10): conviction counts
    quadratically (most money where the agent believes most), risk
    (volatility or stop distance in %) shrinks the share. Weights are
    normalised to ``investable_pct`` of equity and capped at 60 %;
    capped excess is redistributed to the rest, and whatever cannot be
    placed under the caps stays as cash (named, not forced).
    """
    rows: list[dict[str, Any]] = []
    for cand in candidates:
        conf = _d(cand.get("confidence"), "0.5")
        conf = max(Decimal("0"), min(Decimal("1"), conf))
        risk = _d(cand.get("risk_pct") or cand.get("volatility_pct") or "5")
        risk = max(Decimal("0.5"), risk)
        score = (conf * conf) / (Decimal("1") + risk / Decimal("10"))
        rows.append({**cand, "confidence": float(conf), "risk_pct": str(risk),
                     "_score": score})
    investable = max(Decimal("0"), min(Decimal("100"), _d(investable_pct, "95")))
    remaining = investable
    uncapped = [r for r in rows if r["_score"] > 0]
    for r in rows:
        r["target_weight_pct"] = Decimal("0")
    # Water-filling with the 60 % cap.
    while uncapped and remaining > 0:
        total_score = sum((r["_score"] for r in uncapped), Decimal("0"))
        if total_score <= 0:
            break
        capped_now = []
        for r in uncapped:
            share = remaining * r["_score"] / total_score
            if r["target_weight_pct"] + share >= MAX_POSITION_PCT:
                capped_now.append(r)
        if not capped_now:
            for r in uncapped:
                r["target_weight_pct"] += remaining * r["_score"] / total_score
            remaining = Decimal("0")
            break
        for r in capped_now:
            add = MAX_POSITION_PCT - r["target_weight_pct"]
            r["target_weight_pct"] = MAX_POSITION_PCT
            remaining -= add
            uncapped.remove(r)
    for r in rows:
        r["target_weight_pct"] = str(r["target_weight_pct"].quantize(_CENT))
        r.pop("_score", None)
    rows.sort(key=lambda r: Decimal(r["target_weight_pct"]), reverse=True)
    return rows


def resolve_sell_quantity(
    *,
    held_quantity: Any,
    sell_quantity: Any = None,
    sell_pct: Any = None,
    sell_amount_czk: Any = None,
    sell_all: bool = False,
    price: Any = None,
    fx_rate: Any = None,
) -> tuple[Decimal | None, str]:
    """Quantity for a (partial) sell from whichever shape the agent used.

    Priority: sell_all / thesis change > sell_pct > sell_amount_czk >
    sell_quantity. ``sell_pct`` accepts 40, "40 %", or 0.4. Returns
    (quantity, how) or (None, named reason) — never invents a size.
    """
    held = _d(held_quantity)
    if held <= 0:
        return None, "pozice není držená, není co prodat"
    if sell_all:
        return held, "celá pozice (změna teze / sell_all)"
    if sell_pct is not None and _d(sell_pct) > 0:
        pct = _d(sell_pct)
        if pct <= 1:
            pct = pct * Decimal("100")
        pct = min(pct, Decimal("100"))
        qty = held * pct / Decimal("100")
        return qty, f"částečný prodej {pct:.0f} % pozice"
    if sell_amount_czk is not None and _d(sell_amount_czk) > 0:
        price_d, fx_d = _d(price), _d(fx_rate, "1")
        if price_d <= 0 or fx_d <= 0:
            return None, "sell_amount_czk bez aktuální ceny/FX nelze přepočítat"
        qty = min(held, _d(sell_amount_czk) / (price_d * fx_d))
        return qty, f"částečný prodej za {_d(sell_amount_czk):.0f} Kč"
    if sell_quantity is not None and _d(sell_quantity) > 0:
        return min(held, _d(sell_quantity)), "prodej zadaného množství"
    return None, "chybí sell_quantity / sell_pct / sell_amount_czk / sell_all"


def tranche_amount(amount_czk: Any, tranche_count: Any) -> tuple[Decimal, int, Decimal]:
    """(this tranche CZK, count, remaining CZK) for a split buy.

    ``amount_czk`` is the total intended position spend; with
    tranche_count > 1 only the first equal tranche executes now and
    the rest is a recorded plan for later runs (re-checked against
    fresh data each time, never auto-executed blind).
    """
    amount = _d(amount_czk)
    try:
        count = int(_d(tranche_count, "1"))
    except Exception:
        count = 1
    count = max(1, min(5, count))
    if count == 1 or amount <= 0:
        return amount, 1, Decimal("0")
    first = (amount / count).quantize(_CENT, rounding=ROUND_DOWN)
    return first, count, (amount - first).quantize(_CENT)


def profit_lock_stop_pct(gain_pct: Any) -> Decimal:
    """Minimum locked-in gain (% above entry) for a position in profit.

    Patch 9 point 5: once the gain reaches the trailing activation the
    stop must at least cover entry + FX fees both ways (breakeven),
    and bigger gains lock in a growing share instead of giving it all
    back to a wide trailing distance.
    """
    gain = _d(gain_pct)
    if gain >= Decimal("10"):
        return Decimal("5")
    if gain >= Decimal("6"):
        return Decimal("2")
    if gain >= Decimal("3"):
        return Decimal("0.3")  # breakeven + 2x 0.15 % FX fee
    return Decimal("0")


def compare_positions(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministic side-by-side comparison the agent must use pre-BUY.

    Sorted by current weight; each row keeps weight vs target, P&L and
    confidence so "sell the weaker / dokup the strongest" is a data
    decision, not a vibe.
    """
    out = []
    for r in rows:
        weight = _d(r.get("weight_pct"))
        target = _d(r.get("target_weight_pct") or r.get("suggested_target_weight_pct"))
        out.append({
            "t212_ticker": r.get("t212_ticker"),
            "yf_ticker": r.get("yf_ticker"),
            "value_czk": str(_d(r.get("value_czk")).quantize(_CENT)),
            "weight_pct": str(weight.quantize(_CENT)),
            "target_weight_pct": str(target.quantize(_CENT)) if target else None,
            "weight_gap_pct": str((target - weight).quantize(_CENT)) if target else None,
            "unrealized_pnl_pct": r.get("unrealized_pnl_pct"),
            "confidence": r.get("confidence"),
            "headroom_czk": r.get("headroom_czk"),
        })
    out.sort(key=lambda r: Decimal(r["weight_pct"]), reverse=True)
    return out
