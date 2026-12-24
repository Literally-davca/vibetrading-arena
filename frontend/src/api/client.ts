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
  cash_pockets: Array<{ currency: string; amount: string; reserved_amount: string; free: string }>;
  positions: Array<{
    t212_ticker: string;
    yf_ticker: string;
    quantity: string;
    avg_entry_price: string;
    current_price: string;
    currency: string;
    stop_loss: string | null;
    take_profit: string | null;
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
      detail =
        typeof parsed?.detail === "string"
          ? parsed.detail
          : parsed?.detail
            ? JSON.stringify(parsed.detail)
            : parsed?.message || text;
    } catch {
      // plain-text error body, keep as is
    }
    throw new Error(detail ? `HTTP ${res.status}: ${detail}` : `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}
