export type Strategy = "balanced" | "dip_buy" | "breakout";

export const STRATEGY_OPTIONS: Array<{ value: Strategy; label: string; description: string }> = [
  {
    value: "balanced",
    label: "Vyvážená",
    description: "Mix trendu a hodnoty, bez vyhraněného stylu.",
  },
  {
    value: "dip_buy",
    label: "Kupovat poklesy",
    description: "Hledá kvalitní akcie po prudkém poklesu a nakupuje do slabosti.",
  },
  {
    value: "breakout",
    label: "Následovat průrazy",
    description: "Nakupuje akcie prorážející maxima s rostoucím objemem.",
  },
];

export const strategyLabel = (v?: string | null): string =>
  STRATEGY_OPTIONS.find((o) => o.value === v)?.label ?? v ?? "—";

/** preferred_provider choices (agent-level model preference). */
export const PROVIDER_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "auto", label: "Model: automaticky" },
  { value: "agy", label: "agy" },
  { value: "anthropic", label: "Anthropic" },
  { value: "openrouter", label: "OpenRouter" },
  { value: "nvidia", label: "NVIDIA" },
  { value: "groq", label: "Groq" },
  { value: "zai", label: "z.ai" },
  { value: "openai", label: "OpenAI" },
  { value: "gemini", label: "Google Gemini" },
  { value: "mistral", label: "Mistral" },
  { value: "deepseek", label: "DeepSeek" },
  { value: "xai", label: "xAI (Grok)" },
  { value: "together", label: "Together AI" },
  { value: "fireworks", label: "Fireworks AI" },
  { value: "cerebras", label: "Cerebras" },
  { value: "ollama", label: "Ollama (lokální)" },
  { value: "lmstudio", label: "LM Studio (lokální)" },
];

export const providerLabel = (v?: string | null): string =>
  PROVIDER_OPTIONS.find((o) => o.value === v)?.label.replace("Model: ", "") ?? v ?? "—";

export interface StrategyAttribution {
  strategy: string;
  trades: number;
  wins: number;
  losses: number;
  realized_return_pct_sum: number | string;
}

export interface MarketSnapshot {
  yf_ticker?: string;
  ticker?: string;
  price?: number | string;
  current_price?: number | string;
  close?: number | string;
  change_pct?: number | string;
  rsi_14?: number | string;
  volume?: number | string | null;
  avg_volume?: number | string | null;
  liquidity_warning?: string | null;
  recommended_position_czk?: number | null;
  volatility_pct?: number | string | null;
  [key: string]: unknown;
}

export type ModelRoutingActionId =
  | "decision"
  | "devil_advocate"
  | "diary_narrative"
  | "post_mortem";

export interface ModelAssignment {
  provider: string;
  model: string;
  fallback_provider: string;
  fallback_model: string;
}

export interface ModelRouting {
  assignments: Record<string, ModelAssignment>;
  global_fallback: { provider: string; model: string };
  actions: Array<{
    id: string;
    label_cs: string;
    recommendation_cs: string;
    recommended_providers: string[];
  }>;
  providers: Array<{
    id: string;
    label: string;
    kind?: string;
    default_model: string;
    key_url: string;
    base_url?: string;
    model?: string;
    price_input_per_1m_usd?: string;
    price_output_per_1m_usd?: string;
    configured: boolean;
    error?: string;
  }>;
}

export interface SeasonHud {
  season_id: string;
  season_name: string;
  season_number: number;
  mode: string;
  status: string;
  autopilot_enabled: boolean;
  duration_days: number;
  day_current: number;
  days_remaining: number;
  initial_budget_czk: string;
  equity_czk: string;
  pnl_czk: string;
  pnl_pct: string;
  target_benchmark: string;
  benchmark_ticker?: string;
  preferred_provider?: string;
  preferred_model?: string;
  strategy?: Strategy | string;
  scanner_enabled?: boolean;
  scanner_threshold_pct?: number | string;
  scanner_cooldown_minutes?: number | string;
  trailing_enabled?: boolean;
  trailing_pct?: number | string;
  trailing_activation_pct?: number | string;
  strategy_attribution?: StrategyAttribution[];
  post_mortem_lessons?: string[];
  target_min_return_pct: string;
  max_drawdown_pct: string;
  risk_appetite: string;
  risk_appetite_setting: string;
  risk_appetite_label: string;
  risk_derivation: string;
  min_buy_confidence: number;
  effective_max_position_pct: string;
  effective_max_risk_per_trade_pct: string;
  loss_budget_czk: string;
  loss_budget_used_czk: string;
  loss_budget_current_loss_czk: string;
  loss_budget_open_risk_czk: string;
  loss_budget_remaining_czk: string;
  loss_floor_czk: string;
  target_end_equity_czk: string;
  model_cost_known_czk?: string;
  model_cost_unknown_calls?: number;
  model_cost_free_calls?: number;
  net_after_model_cost_czk?: string | null;
  economy_level?: string;
  economy_reason_cs?: string;
  cash_pockets: Array<{ currency: string; amount: string; reserved_amount: string; free: string }>;
  portfolio?: {
    invested_czk: string;
    invested_pct: string;
    free_cash_czk: string;
    free_cash_pct: string;
    cash_reserve_czk: string;
    deployable_cash_czk: string;
    max_position_czk: string;
    max_position_pct_of_budget: string;
  };
  positions: Array<{
    t212_ticker: string;
    yf_ticker: string;
    quantity: string;
    avg_entry_price: string;
    current_price: string;
    currency: string;
    stop_loss: string | null;
    take_profit: string | null;
    // Optional hints (recommendations, not rules) when the backend sends them.
    liquidity_warning?: string | null;
    recommended_position_czk?: number | null;
    value_czk?: string;
    weight_pct?: string;
    weight_pct_of_budget?: string;
    suggested_target_weight_pct?: string | null;
    unrealized_pnl_pct?: string | null;
    unrealized_pnl_czk?: string;
    confidence?: number | null;
    headroom_czk?: string;
    max_position_czk?: string;
    volatility_pct?: number | string | null;
    volume?: number | string | null;
    avg_volume?: number | string | null;
  }>;
}

/** Confirmation gate for destructive / live-money actions. */
export function confirmAction(message: string): boolean {
  return window.confirm(message);
}

export async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, {
      credentials: "include",
      headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
      ...init,
    });
  } catch {
    throw new Error("Server není dostupný (síťová chyba). Zkus to prosím znovu.");
  }
  if (!res.ok) {
    // Surface FastAPI's {detail: "..."} readably instead of raw JSON.
    const text = await res.text();
    let detail = text;
    try {
      const parsed = JSON.parse(text);
      if (typeof parsed?.detail === "string") {
        detail = parsed.detail;
      } else if (Array.isArray(parsed?.detail)) {
        // FastAPI validation errors: [{loc: ["body", "price_..."], msg}]
        // — show "pole: zpráva" instead of raw JSON.
        detail = parsed.detail
          .map((item: { loc?: unknown[]; msg?: string }) => {
            const field = Array.isArray(item?.loc)
              ? String(item.loc[item.loc.length - 1] ?? "")
              : "";
            return field ? `${field}: ${item?.msg ?? ""}` : item?.msg ?? "";
          })
          .filter(Boolean)
          .join("; ");
      } else {
        detail = parsed?.message || text;
      }
    } catch {
      // plain-text error body, keep as is
    }
    throw new Error(detail ? `HTTP ${res.status}: ${detail}` : `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}
