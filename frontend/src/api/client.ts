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
  target_min_return_pct: string;
  max_drawdown_pct: string;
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
  const res = await fetch(path, {
    credentials: "include",
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
    ...init,
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`HTTP ${res.status}: ${text}`);
  }
  return res.json() as Promise<T>;
}
