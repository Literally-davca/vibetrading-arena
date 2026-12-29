"""Season risk appetite + loss budget policy.

Two user-controlled knobs that decide how willing the arena is to buy:

* ``loss_budget_czk`` — the maximum permitted loss over the whole season.
  The ideal end state is equity >= initial capital; the budget is a hard
  floor (equity must never drop below initial - budget). While budget
  remains, the agent may (and should) take bounded risk; once realized +
  unrealized loss plus the still-open downside to stop-losses reaches the
  budget, new BUYs are blocked in code, not just discouraged in the prompt.
* ``risk_appetite`` — AUTOMATIC by default. The goal is always maximum
  profit; appetite is not a goal in itself but the mechanism that splits
  money (position sizes, per-trade risk) and sets the Devil's Advocate
  strictness. It is derived from the loss budget: a large, mostly unused
  budget means bigger positions and a softer Devil; as the budget gets
  consumed, positions shrink and the Devil gets stricter. A manual
  conservative / balanced / aggressive value is only an optional override.

Patch 9 (David): idle cash above the reserve is wasted money, so the
prompt pushes deployment into the highest-conviction grounded idea
(dokup, new position, or rebalance out of a weaker position). That is
still NOT a forced buy: no data / no confidence / no loss-budget room
means no trade, and a HOLD with deployable cash must name exactly
which condition is missing. One position is capped at 60 % of budget.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

# Default loss budget when the user never set one: 20 % of the season
# budget (200 CZK on the usual 1000 CZK season).
DEFAULT_LOSS_BUDGET_FRACTION = Decimal("0.20")

# Season-1 lesson (patch 8): two buys left 18.51 CZK of 1000 CZK in cash
# and FX fees ate a large share of the profit. A BUY must leave at
# least this fraction of the initial budget in cash (guard-enforced,
# prompt-explained), so the agent can always react / pay fees.
CASH_RESERVE_FRACTION = Decimal("0.05")
# Trading 212 FX fee on currency conversion (guard uses the same rate).
FX_FEE_RATE = Decimal("0.0015")


def tp_sl_band(days_left: int) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """(sl_min_pct, sl_max_pct, tp_min_pct, tp_max_pct) for the time left.

    Season 1 (8 planned days) set TP/SL so wide that 0 of 27 theses hit
    either barrier. Bands scale with the remaining season/horizon so a
    short season cannot park barriers it will never reach, while a long
    season is not forced into noise-tight stops.
    """
    if days_left <= 7:
        return Decimal("2"), Decimal("4"), Decimal("3"), Decimal("6")
    if days_left <= 14:
        return Decimal("3"), Decimal("5"), Decimal("5"), Decimal("9")
    if days_left <= 30:
        return Decimal("4"), Decimal("7"), Decimal("7"), Decimal("12")
    return Decimal("5"), Decimal("10"), Decimal("10"), Decimal("20")


def tp_sl_guidance_cs(days_left: int) -> str:
    sl_min, sl_max, tp_min, tp_max = tp_sl_band(days_left)
    return (
        f"TP/SL podle zbývající délky sezóny ({days_left} dní): stop-loss "
        f"{sl_min}–{sl_max} % pod vstupem, take-profit {tp_min}–{tp_max} % "
        "nad vstupem (zohledni ATR/volatilitu snapshotu uvnitř pásma). "
        "Širší bariéry kód přitáhne do pásma — v sezóně 1 (8 dní) široké "
        "TP/SL znamenaly 0 zásahů z 27 tezí."
    )

RISK_APPETITES = ("conservative", "balanced", "aggressive")
RISK_SETTINGS = ("auto",) + RISK_APPETITES

_ALIASES = {
    "auto": "auto",
    "automatic": "auto",
    "automaticka": "auto",
    "automatická": "auto",
    "automaticky": "auto",
    "conservative": "conservative",
    "konzervativni": "conservative",
    "konzervativní": "conservative",
    "low": "conservative",
    "balanced": "balanced",
    "vyvazena": "balanced",
    "vyvážená": "balanced",
    "vyvazene": "balanced",
    "medium": "balanced",
    "normal": "balanced",
    "aggressive": "aggressive",
    "agresivni": "aggressive",
    "agresivní": "aggressive",
    "high": "aggressive",
}


def normalize_risk_appetite(value: Any) -> str:
    """Map spellings to a canonical setting; unknown/None -> auto."""
    if value is None:
        return "auto"
    return _ALIASES.get(str(value).strip().lower(), "auto")


def is_known_risk_appetite(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in _ALIASES


@dataclass(frozen=True)
class RiskProfile:
    appetite: str
    label_cs: str
    min_buy_confidence: float
    # Effective caps are derived against the season's own limits below:
    # conservative tightens them, balanced keeps them, aggressive loosens
    # them up to the profile ceiling (the profile is the user's explicit
    # choice, so it wins over the season defaults it was created with).
    max_position_pct_ceiling: Decimal
    max_risk_per_trade_pct_ceiling: Decimal
    tighten_only: bool
    default_stop_loss_pct: Decimal  # distance below entry when model omits SL
    suggested_position_pct: str  # prompt guidance for sizing
    devil_strictness_cs: str
    prompt_guidance_cs: str


PROFILES: dict[str, RiskProfile] = {
    "conservative": RiskProfile(
        appetite="conservative",
        label_cs="Konzervativní",
        min_buy_confidence=0.65,
        max_position_pct_ceiling=Decimal("25"),
        max_risk_per_trade_pct_ceiling=Decimal("1.5"),
        tighten_only=True,
        default_stop_loss_pct=Decimal("5"),
        suggested_position_pct="10–25 % equity na pozici",
        devil_strictness_cs=(
            "Přísnost review: KONZERVATIVNÍ. Zamítni BUY, pokud teze nestojí na "
            "silných datech ze snapshotů, stop-loss není těsný, nebo poměr "
            "potenciálního zisku k riziku není jasně příznivý. Nejistota je "
            "důvod k zamítnutí. Tvrdý floor je počáteční kapitál minus rozpočet "
            "na ztrátu; ideál na konci období je hodnota aspoň jako na začátku."
        ),
        prompt_guidance_cs=(
            "Rizikovost je KONZERVATIVNÍ: nakupuj jen při vysoké jistotě "
            "(confidence aspoň 0.65), menší pozice (10–25 % equity), těsný "
            "stop-loss. HOLD je v pořádku, když data nejsou přesvědčivá."
        ),
    ),
    "balanced": RiskProfile(
        appetite="balanced",
        label_cs="Vyvážená",
        min_buy_confidence=0.50,
        max_position_pct_ceiling=Decimal("50"),
        max_risk_per_trade_pct_ceiling=Decimal("3"),
        tighten_only=False,
        default_stop_loss_pct=Decimal("8"),
        suggested_position_pct="25–50 % equity na pozici",
        devil_strictness_cs=(
            "Přísnost review: VYVÁŽENÁ. Zamítni BUY jen pro konkrétní "
            "materiální vadu (špatné načasování vůči indikátorům, koncentrace, "
            "chybějící/nesmyslný stop-loss, riziko nad zbývající rozpočet na "
            "ztrátu, FX poplatky převažující nad tezí). Samotná nejistota nebo "
            "to, že trh může jít dolů, není důvod k zamítnutí — rozpočet na "
            "ztrátu existuje právě proto, aby se mohlo riskovat. Tvrdý floor je "
            "počáteční kapitál minus rozpočet na ztrátu a ideál na konci období "
            "je hodnota aspoň jako na začátku — blízko flooru zamítej přísněji."
        ),
        prompt_guidance_cs=(
            "Rizikovost je VYVÁŽENÁ: BUY při confidence aspoň 0.50, pozice "
            "25–50 % equity, vždy stop-loss. Dokud zbývá rozpočet na ztrátu, "
            "neboj se nakoupit, když teze dává smysl — cílem není nikdy "
            "neprodělat, cílem je vydělat v rámci povolené ztráty."
        ),
    ),
    "aggressive": RiskProfile(
        appetite="aggressive",
        label_cs="Agresivní",
        min_buy_confidence=0.35,
        max_position_pct_ceiling=Decimal("60"),
        max_risk_per_trade_pct_ceiling=Decimal("6"),
        tighten_only=False,
        default_stop_loss_pct=Decimal("12"),
        suggested_position_pct="40–60 % equity na pozici (tvrdý limit jedné pozice 60 % rozpočtu)",
        devil_strictness_cs=(
            "Přísnost review: AGRESIVNÍ. Schval BUY, pokud nemá kritickou vadu "
            "(vymyšlená data, porušení limitů/blacklistu, chybějící stop-loss, "
            "riziko přesahující zbývající rozpočet na ztrátu). Běžné tržní "
            "riziko, volatilita ani možnost poklesu nejsou důvod k zamítnutí; "
            "uživatel výslovně povolil riskovat do výše rozpočtu na ztrátu. Tvrdý "
            "floor (počáteční kapitál minus rozpočet na ztrátu) ale nesmí být "
            "prolomen a ideál na konci je hodnota aspoň jako na začátku."
        ),
        prompt_guidance_cs=(
            "Rizikovost je AGRESIVNÍ: BUY už při confidence 0.35, pozice "
            "40–60 % equity (limit jedné pozice 60 % rozpočtu), stop-loss povinný. Uživatel chce, aby arena "
            "skutečně obchodovala — dlouhé držení hotovosti bez silného důvodu "
            "je selhání, ne opatrnost. Stále ale platí: v prokazatelně špatném "
            "období je odůvodněný HOLD legitimní, žádný nákup není povinný."
        ),
    ),
}


def profile_for(value: Any) -> RiskProfile:
    """Profile for an explicit appetite; 'auto' needs derive_risk_profile."""
    normalized = normalize_risk_appetite(value)
    return PROFILES.get(normalized, PROFILES["balanced"])


def effective_max_position_pct(season: Any, profile: RiskProfile | None = None) -> Decimal:
    # Patch 9: one position never exceeds 60 % of the budget, whatever
    # the season/profile says; the guard also caps CZK value directly.
    profile = profile or derive_risk_profile(season)[0]
    season_cap = Decimal(str(season.max_position_pct))
    if profile.tighten_only:
        cap = min(season_cap, profile.max_position_pct_ceiling)
    elif profile.appetite == "aggressive":
        cap = max(season_cap, profile.max_position_pct_ceiling)
    else:
        cap = season_cap
    return min(cap, Decimal("60"))


def effective_max_risk_per_trade_pct(season: Any, profile: RiskProfile | None = None) -> Decimal:
    profile = profile or derive_risk_profile(season)[0]
    season_cap = Decimal(str(season.max_risk_per_trade_pct))
    if profile.tighten_only:
        return min(season_cap, profile.max_risk_per_trade_pct_ceiling)
    if profile.appetite == "aggressive":
        return max(season_cap, profile.max_risk_per_trade_pct_ceiling)
    return season_cap


def effective_loss_budget_czk(season: Any) -> Decimal:
    """User-set loss budget, or the 20 %-of-budget default when unset."""
    raw = getattr(season, "loss_budget_czk", None)
    if raw is not None:
        return max(Decimal("0"), Decimal(str(raw)))
    initial = Decimal(str(season.initial_budget_czk))
    return (initial * DEFAULT_LOSS_BUDGET_FRACTION).quantize(Decimal("0.01"))


@dataclass(frozen=True)
class LossBudgetState:
    budget_czk: Decimal
    # Realized + unrealized loss so far: max(0, initial - equity). Profits
    # offset losses — the budget is about the net result of the season.
    current_loss_czk: Decimal
    # Additional downside still open: sum over positions of
    # max(0, current_price - stop_loss) * qty in CZK (full value when a
    # position has no stop-loss at all).
    open_risk_czk: Decimal
    remaining_czk: Decimal
    initial_budget_czk: Decimal = Decimal("0")

    @property
    def exhausted(self) -> bool:
        return self.remaining_czk <= 0

    def as_dict(self) -> dict[str, str]:
        return {
            "loss_budget_czk": str(self.budget_czk),
            "loss_budget_used_czk": str(self.current_loss_czk + self.open_risk_czk),
            "loss_budget_current_loss_czk": str(self.current_loss_czk),
            "loss_budget_open_risk_czk": str(self.open_risk_czk),
            "loss_budget_remaining_czk": str(self.remaining_czk),
            # Hard floor: equity must never drop below initial - budget.
            # Ideal end state: equity >= initial capital.
            "loss_floor_czk": str(self.initial_budget_czk - self.budget_czk),
            "target_end_equity_czk": str(self.initial_budget_czk),
        }


def loss_budget_state(
    *,
    budget_czk: Decimal,
    initial_budget_czk: Decimal,
    equity_czk: Decimal,
    open_risk_czk: Decimal = Decimal("0"),
) -> LossBudgetState:
    budget = max(Decimal("0"), Decimal(str(budget_czk)))
    current_loss = max(Decimal("0"), Decimal(str(initial_budget_czk)) - Decimal(str(equity_czk)))
    open_risk = max(Decimal("0"), Decimal(str(open_risk_czk)))
    remaining = budget - current_loss - open_risk
    return LossBudgetState(
        initial_budget_czk=Decimal(str(initial_budget_czk)),
        budget_czk=budget,
        current_loss_czk=current_loss.quantize(Decimal("0.01")),
        open_risk_czk=open_risk.quantize(Decimal("0.01")),
        remaining_czk=remaining.quantize(Decimal("0.01")),
    )


_TIER_ORDER = ("conservative", "balanced", "aggressive")


def derive_risk_profile(
    season: Any,
    state: LossBudgetState | None = None,
    *,
    days_remaining: int | None = None,
    duration_days: int | None = None,
) -> tuple[RiskProfile, str]:
    """Effective appetite + Czech explanation of how it was derived.

    Manual override (conservative/balanced/aggressive stored on the season)
    wins. Otherwise automatic, from the loss budget:

    * base tier from budget size vs season budget: >= 20 % aggressive,
      >= 10 % balanced, below that conservative (a tiny loss budget means
      the user cannot afford variance, whatever the goal);
    * as the budget is consumed the tier drops: under half remaining caps
      at balanced, under a quarter (or exhausted) forces conservative —
      protect what is left;
    * near the end of the season (last 30 % of the period) the tier drops
      one step: capital protection near the floor/end beats using up the
      remaining budget, because the ideal end state is equity >= initial.
    """
    setting = normalize_risk_appetite(getattr(season, "risk_appetite", None))
    if setting in PROFILES:
        return PROFILES[setting], "ruční override uživatele"

    initial = Decimal(str(season.initial_budget_czk))
    budget = effective_loss_budget_czk(season)
    budget_pct = (budget / initial * Decimal("100")) if initial > 0 else Decimal("0")
    if budget_pct >= Decimal("20"):
        tier = "aggressive"
    elif budget_pct >= Decimal("10"):
        tier = "balanced"
    else:
        tier = "conservative"
    reasons = [f"automaticky z rozpočtu na ztrátu {budget} CZK ({budget_pct:.0f} % rozpočtu sezóny)"]

    if state is not None and budget > 0:
        remaining_fraction = state.remaining_czk / budget
        if remaining_fraction <= Decimal("0.25"):
            tier = "conservative"
            reasons.append("rozpočet na ztrátu je z většiny vyčerpaný, chrání se zbytek")
        elif remaining_fraction < Decimal("0.5") and _TIER_ORDER.index(tier) > 1:
            tier = "balanced"
            reasons.append("rozpočet na ztrátu je z více než poloviny vyčerpaný")
    # Near the end of the season capital protection wins over using up the
    # remaining loss budget: the ideal end state is equity >= initial
    # capital, so sizing shrinks and the Devil gets stricter instead of
    # gambling the floor away in the last stretch.
    if (
        days_remaining is not None
        and duration_days
        and duration_days > 0
        and Decimal(days_remaining) / Decimal(duration_days) <= Decimal("0.3")
        and _TIER_ORDER.index(tier) > 0
    ):
        tier = _TIER_ORDER[_TIER_ORDER.index(tier) - 1]
        reasons.append(
            "blíží se konec období, chrání se kapitál (ideál je skončit aspoň na počáteční hodnotě)"
        )
    return PROFILES[tier], "; ".join(reasons)


def trade_risk_czk(amount_czk: Decimal, price: Decimal, stop_loss: Decimal | None) -> Decimal:
    """CZK lost if the stop-loss is hit; full amount when there is no SL."""
    amount = Decimal(str(amount_czk))
    if stop_loss is None or price <= 0 or stop_loss >= price:
        return amount
    return amount * (price - Decimal(str(stop_loss))) / price


def max_amount_for_risk(
    remaining_czk: Decimal, price: Decimal, stop_loss: Decimal | None
) -> Decimal:
    """Largest BUY amount whose stop-loss risk fits the remaining budget."""
    remaining = Decimal(str(remaining_czk))
    if remaining <= 0:
        return Decimal("0")
    if stop_loss is None or price <= 0 or stop_loss >= price:
        return remaining
    risk_fraction = (price - Decimal(str(stop_loss))) / price
    if risk_fraction <= 0:
        return remaining
    return remaining / risk_fraction


def default_stop_loss(price: Decimal, appetite: Any) -> Decimal:
    profile = profile_for(appetite)
    return (Decimal(str(price)) * (Decimal("1") - profile.default_stop_loss_pct / Decimal("100"))).quantize(
        Decimal("0.000001")
    )


def risk_context_cs(season: Any, state: LossBudgetState | None, derivation: str | None = None) -> str:
    """Prompt block appended to every run (also with custom prompts)."""
    profile, derived = derive_risk_profile(season, state)
    derivation = derivation or derived
    lines = [
        "=== RIZIKO A ROZPOČET NA ZTRÁTU (nastavení uživatele) ===",
        "Cíl je vždy co největší výdělek a úplný ideál na konci období je mít "
        "stejně nebo více peněz než na začátku. Povolená ztráta je jen do zadané "
        "hodnoty rozpočtu na ztrátu — pod tvrdý floor (počáteční kapitál minus "
        "rozpočet na ztrátu) hodnota nesmí klesnout. Rizikovost se nastavuje automaticky "
        "podle rozpočtu na ztrátu — určuje rozdělení peněz (velikost pozic) a "
        "úroveň přísnosti Ďáblova advokáta, není to cíl sama o sobě.",
        f"Aktuální rizikovost: {profile.label_cs} ({profile.appetite}; {derivation}), "
        f"minimální confidence pro BUY {profile.min_buy_confidence:.2f}, "
        f"doporučená velikost pozice {profile.suggested_position_pct}.",
        profile.prompt_guidance_cs,
    ]
    if state is not None:
        lines.append(
            f"Rozpočet na ztrátu za celé období: {state.budget_czk} CZK. "
            f"Aktuální ztráta (realizovaná + nerealizovaná): {state.current_loss_czk} CZK, "
            f"otevřené riziko do stop-lossů: {state.open_risk_czk} CZK, "
            f"zbývá riskovat: {state.remaining_czk} CZK. "
            f"Tvrdý floor hodnoty: {state.initial_budget_czk - state.budget_czk} CZK, "
            f"ideální cíl na konci období: aspoň {state.initial_budget_czk} CZK."
        )
        if state.exhausted:
            lines.append(
                "Rozpočet na ztrátu je VYČERPANÝ: nové BUY jsou v kódu blokované. "
                "Soustřeď se na správu otevřených pozic (SELL/HOLD, SL/TP), ne na nákupy."
            )
        else:
            lines.append(
                "Dokud zbývá rozpočet na ztrátu, je riskování v jeho rámci povolené a "
                "žádoucí — nemusíš čekat na jistotu, stačí rozumná teze, stop-loss a "
                "riziko obchodu (vzdálenost ke stop-lossu × částka) uvnitř zbývajícího rozpočtu."
            )
    lines.append(
        "POHANĚČ INVESTOVÁNÍ: neinvestované peníze nad hotovostní rezervu jsou "
        "vyhozené oknem — hotovost sama nevydělá další peníze. Investuj co nejvíc "
        "prostředků, pokud je to v danou dobu vhodné: dokup pozici, které nejvíc "
        "věříš, otevři další pozici (počet akcií není omezený), nebo rebalancuj "
        "z slabší pozice do silnější (částečný i celý prodej). Nejvíc prostředků "
        "patří tomu, čemu nejvíc věříš, jedna pozice max 60 % rozpočtu. Není to "
        "nucený nákup bez dat: Grounding Gate, minimální jistota, ztrátový "
        "rozpočet, blacklist a rezerva 5 % platí dál a v prokazatelně špatném "
        "období je HOLD legitimní — pak ale v journal_summary konkrétně pojmenuj, "
        "která podmínka chybí (data/jistota/rozpočet) a co by se muselo změnit, "
        "ne obecnou opatrnost. Před každým nákupem porovnej pozice mezi sebou "
        "(váhy, cílové váhy, P&L, jistota) a porovnání zapiš."
    )
    return "\n".join(lines)
