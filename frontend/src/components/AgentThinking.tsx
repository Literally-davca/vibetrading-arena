import React, { useEffect, useMemo, useState } from "react";
import {
  AlertOctagon,
  Brain,
  Database,
  FileText,
  Gavel,
  ListChecks,
  MessageSquareText,
  PauseCircle,
  Scale,
  ScrollText,
  ShieldCheck,
  Sparkles,
  TrendingDown,
  TrendingUp,
} from "lucide-react";
import { apiFetch, MarketSnapshot, SeasonHud } from "../api/client";
import { Badge, EmptyState, JsonBlock, Section } from "./ui";

/*
 * "Myšlení agenta" — read-only inspector of agent wakeups / dry-runs.
 *
 * Data sources, in order:
 *  1. GET /api/seasons/{id}/agent-runs  (defensive: endpoint may not exist yet;
 *     a 404 is swallowed and the fallbacks below are used instead)
 *  2. The last dry-run response held in App state (POST .../dry-run already
 *     returns decision/devil_advocate/grounding/raw_outputs/prompt_preview)
 *  3. GET .../journal (journal[] + audit_log[]) and GET .../evaluations
 *     (items[]) — what the backend returns today.
 *
 * Expected agent-runs item shape (every field optional; aliases in pick()):
 * {
 *   id|run_id, created_at|started_at, trigger_reason|trigger|entry_type,
 *   dry_run, ok, deferred, status, error, provider, model_used|model,
 *   prompt_version|prompt_version_tag, summary|journal_summary,
 *   input_snapshot|input: { hud|hud_snapshot, budgets,
 *     market_snapshots|snapshots, messages|news },
 *   hud_snapshot, budgets, market_snapshots, messages,
 *   prompt_preview|prompt|context_prompt, system_prompt,
 *   raw_outputs: string[]            // one entry per model attempt, in order
 *   attempts: [{label|stage, raw|output, error, grounding_status}],
 *   grounding_status, grounding_notes,
 *   decision: {action, yf_ticker, t212_ticker, amount_czk, sell_quantity,
 *     entry_price, stop_loss, take_profit, horizon_days, confidence,
 *     bull_case[], bear_case[], invalidation_reason, journal_summary,
 *     monitors_to_upsert[], wakeups_to_schedule[]},
 *   bull_case[], bear_case[],
 *   devil_advocate: {approve_trade, critical_flaws[], verdict_summary}
 *     | devil_advocate_verdict: string,
 *   execution|execution_result: {ok, status_code, detail}, executed: bool
 * }
 * Response may be a bare array or {items|runs|entries: [...]}.
 */

type AnyObj = Record<string, any>;

interface AgentRun {
  key: string;
  source: string;
  createdAt?: string;
  trigger?: string;
  focus?: string;
  events?: AnyObj[];
  durationMs?: number;
  startedAt?: string;
  finishedAt?: string;
  dryRun?: boolean;
  ok?: boolean;
  deferred?: boolean;
  status?: string;
  error?: string;
  provider?: string;
  model?: string;
  promptVersion?: string;
  summary?: string;
  hud?: unknown;
  budgets?: unknown;
  marketSnapshots?: unknown;
  messages?: unknown;
  promptPreview?: string;
  systemPrompt?: string;
  rawOutputs?: unknown[];
  attempts?: AnyObj[];
  groundingStatus?: string;
  groundingNotes?: string;
  decision?: AnyObj;
  bullCase?: unknown[];
  bearCase?: unknown[];
  devilAdvocate?: AnyObj | string;
  advisor?: AnyObj;
  execution?: unknown;
  executed?: boolean;
}

function pick(obj: AnyObj | undefined | null, keys: string[]): any {
  if (!obj) return undefined;
  for (const k of keys) if (obj[k] !== undefined && obj[k] !== null) return obj[k];
  return undefined;
}

function asArray(v: unknown): unknown[] | undefined {
  if (Array.isArray(v)) return v;
  if (v === undefined || v === null) return undefined;
  return [v];
}

function normalizeRun(raw: AnyObj, source: string, fallbackKey: string): AgentRun {
  const input: AnyObj = pick(raw, ["input_snapshot", "input", "inputs"]) || {};
  const decision: AnyObj | undefined =
    raw.decision && typeof raw.decision === "object" ? raw.decision : undefined;
  const flatDecision =
    !decision && raw.action
      ? {
          action: raw.action,
          yf_ticker: raw.yf_ticker,
          t212_ticker: raw.t212_ticker,
          entry_price: raw.entry_price,
          stop_loss: raw.stop_loss,
          take_profit: raw.take_profit,
          horizon_days: raw.horizon_days,
          confidence: raw.confidence,
          invalidation_reason: raw.invalidation_reason,
        }
      : undefined;
  const attempts = asArray(raw.attempts) as AnyObj[] | undefined;
  return {
    key: String(pick(raw, ["id", "run_id", "thesis_id"]) || fallbackKey),
    source,
    createdAt: pick(raw, ["created_at", "started_at", "timestamp", "run_at_utc"]),
    trigger: pick(raw, ["trigger_reason", "trigger", "entry_type", "type"]),
    focus: pick(raw, ["focus"]) || raw.input_snapshot?.focus || undefined,
    events: asArray(raw.events) as AnyObj[] | undefined,
    durationMs: pick(raw, ["duration_ms"]),
    startedAt: pick(raw, ["started_at"]),
    finishedAt: pick(raw, ["finished_at"]),
    dryRun: pick(raw, ["dry_run", "is_dry_run"]),
    ok: raw.ok,
    deferred: raw.deferred,
    status: raw.status,
    error: raw.error || undefined,
    provider: raw.provider,
    model: pick(raw, ["model_used", "model"]),
    promptVersion: pick(raw, ["prompt_version", "prompt_version_tag"]),
    summary: pick(raw, ["summary", "journal_summary"]) || decision?.journal_summary,
    hud: pick(input, ["hud", "hud_snapshot"]) ?? pick(raw, ["hud_snapshot", "hud"]),
    budgets: input.budgets ?? raw.budgets,
    marketSnapshots:
      pick(input, ["market_snapshots", "snapshots"]) ??
      pick(raw, ["market_snapshots", "snapshots"]),
    messages: pick(input, ["messages", "news", "rss"]) ?? pick(raw, ["messages", "news"]),
    promptPreview: pick(raw, ["prompt_preview", "prompt", "context_prompt"]),
    systemPrompt: raw.system_prompt,
    rawOutputs: asArray(pick(raw, ["raw_outputs", "raw_output"])),
    attempts,
    groundingStatus: raw.grounding_status,
    groundingNotes: raw.grounding_notes || undefined,
    decision: decision || flatDecision,
    bullCase: asArray(raw.bull_case ?? decision?.bull_case),
    bearCase: asArray(raw.bear_case ?? decision?.bear_case),
    devilAdvocate: pick(raw, ["devil_advocate", "devil_advocate_verdict"]),
    advisor: raw.advisor || undefined,
    execution: pick(raw, ["execution", "execution_result"]),
    executed: raw.executed,
  };
}

function fmtTime(iso?: string): string {
  if (!iso) return "čas neuveden";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString("cs-CZ");
}

function actionBadge(run: AgentRun) {
  const action = run.decision?.action;
  if (run.status === "running")
    return (
      <Badge tone="accent">
        <span className="ow-live-dot h-2 w-2 rounded-full bg-emerald-400" /> Běží
      </Badge>
    );
  if (run.status === "interrupted") return <Badge tone="warning">Přerušeno</Badge>;
  if (run.groundingStatus === "hard_fail")
    return (
      <Badge tone="danger">
        <AlertOctagon className="h-3 w-3" /> Neprošlo kontrolou
      </Badge>
    );
  if (action === "BUY") return <Badge tone="positive">BUY</Badge>;
  if (action === "SELL") return <Badge tone="danger">SELL</Badge>;
  if (action === "HOLD")
    return (
      <Badge tone="warning">
        <PauseCircle className="h-3 w-3" /> HOLD
      </Badge>
    );
  if (run.deferred) return <Badge tone="warning">DEFER</Badge>;
  if (run.error) return <Badge tone="danger">chyba</Badge>;
  return <Badge>{run.trigger || "běh"}</Badge>;
}

function CaseList({ items, empty }: { items?: unknown[]; empty: string }) {
  if (!items || items.length === 0) return <EmptyState>{empty}</EmptyState>;
  return (
    <ul className="list-disc space-y-1.5 pl-5 text-xs leading-relaxed text-ink-2">
      {items.map((it, i) => (
        <li key={i}>{typeof it === "string" ? it : JSON.stringify(it)}</li>
      ))}
    </ul>
  );
}

const fmtSnapNum = (v: unknown, digits = 2) =>
  v === null || v === undefined || v === "" || Number.isNaN(Number(v))
    ? "—"
    : Number(v).toLocaleString("cs-CZ", {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
      });

/**
 * Market snapshots as readable cards. Liquidity / position-size hints are
 * recommendations for the agent, not hard rules — labelled as such.
 * Falls back to raw JSON for shapes we do not recognise.
 */
function MarketSnapshots({ value }: { value: unknown }) {
  const [showRaw, setShowRaw] = useState(false);
  const rows = (Array.isArray(value) ? value : []) as MarketSnapshot[];
  const recognised = rows.length > 0 && rows.every((r) => r && typeof r === "object");
  if (!recognised) return <JsonBlock value={value} maxHeight="max-h-96" />;
  return (
    <div className="space-y-2">
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        {rows.map((r, i) => {
          const ticker = r.yf_ticker || r.ticker || `#${i + 1}`;
          const price = r.price ?? r.current_price ?? r.close;
          return (
            <div key={`${ticker}-${i}`} className="rounded-xl border border-line bg-inset p-3">
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <span className="text-xs font-semibold text-ink">{String(ticker)}</span>
                <span className="font-mono-num text-xs font-bold text-ink">
                  {fmtSnapNum(price)}
                  {r.change_pct != null && (
                    <span
                      className={`ml-1.5 ${Number(r.change_pct) >= 0 ? "text-emerald-400" : "text-rose-400"}`}
                    >
                      {Number(r.change_pct) >= 0 ? "+" : ""}
                      {fmtSnapNum(r.change_pct)} %
                    </span>
                  )}
                </span>
              </div>
              <dl className="mt-1.5 grid grid-cols-2 gap-x-3 gap-y-0.5 text-[11px] text-muted">
                {r.rsi_14 != null && (
                  <div className="flex justify-between gap-2">
                    <dt>RSI</dt>
                    <dd className="font-mono-num text-ink-2">{fmtSnapNum(r.rsi_14, 1)}</dd>
                  </div>
                )}
                {r.volatility_pct != null && (
                  <div className="flex justify-between gap-2">
                    <dt>Volatilita</dt>
                    <dd className="font-mono-num text-ink-2">{fmtSnapNum(r.volatility_pct)} %</dd>
                  </div>
                )}
                {r.volume != null && (
                  <div className="flex justify-between gap-2">
                    <dt>Objem</dt>
                    <dd className="font-mono-num text-ink-2">{fmtSnapNum(r.volume, 0)}</dd>
                  </div>
                )}
                {r.avg_volume != null && (
                  <div className="flex justify-between gap-2">
                    <dt>Prům. objem</dt>
                    <dd className="font-mono-num text-ink-2">{fmtSnapNum(r.avg_volume, 0)}</dd>
                  </div>
                )}
              </dl>
              {(r.recommended_position_czk != null || r.liquidity_warning) && (
                <p className="mt-1.5 rounded-lg border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-[11px] text-amber-300">
                  Doporučení (není pravidlo):
                  {r.recommended_position_czk != null &&
                    ` velikost pozice ${fmtSnapNum(r.recommended_position_czk, 0)} Kč`}
                  {r.liquidity_warning && ` · ${r.liquidity_warning}`}
                </p>
              )}
            </div>
          );
        })}
      </div>
      <button
        type="button"
        onClick={() => setShowRaw((v) => !v)}
        className="text-[11px] font-medium text-muted hover:text-accent"
      >
        {showRaw ? "Skrýt surová data" : "Zobrazit surová data"}
      </button>
      {showRaw && <JsonBlock value={value} maxHeight="max-h-96" />}
    </div>
  );
}

function RunDetail({
  run,
  liveHud,
  liveBudgets,
}: {
  run: AgentRun;
  liveHud: unknown;
  liveBudgets: unknown;
}) {
  const [, setTick] = useState(0);
  const isRunning = run.status === "running";
  useEffect(() => {
    if (!isRunning) return;
    const timer = window.setInterval(() => setTick((t) => t + 1), 1000);
    return () => window.clearInterval(timer);
  }, [isRunning]);
  const elapsedSec =
    isRunning && run.startedAt
      ? Math.max(0, Math.round((Date.now() - new Date(run.startedAt).getTime()) / 1000))
      : null;
  const lastEvent = run.events && run.events.length > 0 ? run.events[run.events.length - 1] : null;
  const hardFail = run.groundingStatus === "hard_fail";
  const hold = run.decision?.action === "HOLD";
  const devil = run.devilAdvocate;
  const advisor = run.advisor;
  const hasInput = run.hud || run.budgets || run.marketSnapshots || run.messages;
  const attempts: Array<{ label: string; body: unknown; error?: string }> = [
    ...(run.rawOutputs || []).map((body, i) => ({
      label: `Pokus ${i + 1}`,
      body,
    })),
    ...(run.attempts || []).map((a, i) => ({
      label: String(a.label || a.stage || `Pokus ${(run.rawOutputs?.length || 0) + i + 1}`),
      body: pick(a, ["raw", "output", "raw_output", "response"]) ?? a,
      error: a.error,
    })),
  ];

  return (
    <div className="space-y-3">
      {/* Header / verdict strip */}
      <div
        className={`ow-card rounded-xl border p-4 ${
          hardFail
            ? "border-rose-500/50 bg-rose-500/10"
            : hold
              ? "border-amber-500/50 bg-amber-500/10"
              : "border-line bg-surface"
        }`}
      >
        <div className="flex flex-wrap items-center gap-2">
          {actionBadge(run)}
          {run.dryRun && <Badge tone="info">zkušební běh</Badge>}
          {run.groundingStatus && !hardFail && (
            <Badge tone={run.groundingStatus === "passed" ? "positive" : "warning"}>
              kontrola dat: {run.groundingStatus}
            </Badge>
          )}
          {run.executed !== undefined && (
            <Badge tone={run.executed ? "positive" : "neutral"}>
              {run.executed ? "provedeno" : "neprovedeno"}
            </Badge>
          )}
          <span className="text-xs text-muted">{fmtTime(run.createdAt)}</span>
        </div>
        {isRunning && (
          <p className="mt-2 flex items-center gap-2 text-xs font-medium text-accent" role="status">
            <span className="ow-live-dot h-2 w-2 rounded-full bg-emerald-400" />
            Běží{elapsedSec !== null ? ` ${elapsedSec} s` : ""}
            {lastEvent ? ` · poslední krok: ${String(lastEvent.event)}` : " · připravuje data"}
            {run.provider ? ` · ${run.provider}${run.model ? ` / ${run.model}` : ""}` : ""}
          </p>
        )}
        <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-1.5 text-xs sm:grid-cols-4">
          {[
            
            [
              "Spuštění",
              (
                {
                  manual_run_now: "Ručně",
                  manual_dry_run: "Zkušební běh",
                  scheduled: "Naplánovaná kontrola",
                  autopilot_bootstrap: "První spuštění",
                  monitor: "Hlídač",
                } as Record<string, string>
              )[run.trigger || ""] || run.trigger,
            ],
            ["Zaměření", run.focus],
            [
              "Délka běhu",
              run.durationMs !== undefined ? `${(run.durationMs / 1000).toFixed(1)} s` : undefined,
            ],
            ["Poskytovatel", run.provider],
            ["Model", run.model],
            ["Verze promptu", run.promptVersion],
            [
              "Stav",
              (
                {
                  running: "Běží",
                  ok: "Hotovo",
                  error: "Chyba",
                  deferred: "Odloženo",
                  hard_fail: "Neprošlo kontrolou",
                  interrupted: "Přerušeno",
                } as Record<string, string>
              )[run.status || ""] ||
                (run.ok === undefined ? undefined : run.ok ? "Hotovo" : "Neúspěch"),
            ],
          ]
            .filter(([, v]) => v)
            .map(([k, v]) => (
              <div key={k}>
                <dt className="text-faint">{k}</dt>
                <dd className="break-words font-medium text-ink">{String(v)}</dd>
              </div>
            ))}
        </dl>
        {run.summary && <p className="mt-3 text-sm leading-relaxed text-ink">{run.summary}</p>}
        {run.error && (
          <p className="mt-3 rounded-lg border border-rose-500/40 bg-surface px-3 py-2 text-xs text-rose-400">
            {run.error}
          </p>
        )}
      </div>

      <Section
        title="Průběh"
        icon={<ScrollText className="h-4 w-4 text-accent" />}
        defaultOpen
        badge={run.events?.length ? <Badge>{run.events.length} kroků</Badge> : undefined}
      >
        {run.events && run.events.length > 0 ? (
          <ol className="relative space-y-3 border-l border-line pl-5">
            {run.events.map((event, i) => {
              const status = String(event.status || "ok");
              const bad = ["error", "failed", "hard_fail"].includes(status);
              const warn = ["warning", "deferred", "rejected", "overdue", "retry"].includes(status);
              const detail =
                event.detail ||
                event.reason ||
                (event.call_kind ? `call_kind: ${event.call_kind}` : undefined);
              return (
                <li key={i} className="relative">
                  <span
                    className={`absolute -left-[1.65rem] top-1 h-2.5 w-2.5 rounded-full border-2 border-surface ${
                      bad ? "bg-rose-500" : warn ? "bg-amber-500" : "bg-accent"
                    }`}
                  />
                  <div className="flex flex-wrap items-center gap-1.5 text-xs">
                    <span className="font-semibold text-ink">{String(event.event || "EVENT")}</span>
                    <Badge tone={bad ? "danger" : warn ? "warning" : "positive"}>{status}</Badge>
                    {event.provider && <Badge>{String(event.provider)}</Badge>}
                    {event.model && <Badge>{String(event.model)}</Badge>}
                    {event.duration_ms !== undefined && (
                      <span className="text-faint">{String(event.duration_ms)} ms</span>
                    )}
                    <span className="text-faint">{fmtTime(event.at)}</span>
                  </div>
                  {detail && (
                    <p className="mt-1 whitespace-pre-wrap text-xs leading-relaxed text-ink-2">
                      {String(detail)}
                    </p>
                  )}
                  {event.focus && (
                    <p className="mt-1 text-xs leading-relaxed text-ink-2">
                      <span className="font-medium text-ink">Zaměření:</span> {String(event.focus)}
                    </p>
                  )}
                </li>
              );
            })}
          </ol>
        ) : (
          <EmptyState>
            K tomuto staršímu běhu není uložený průběh. Nové běhy ho mají včetně každého volání modelu.
          </EmptyState>
        )}
      </Section>

      <Section
        title="Vstupní data"
        icon={<Database className="h-4 w-4 text-accent" />}
        defaultOpen
        badge={!hasInput ? <Badge tone="warning">data chybí</Badge> : undefined}
      >
        {hasInput ? (
          <div className="space-y-3">
            {run.hud != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Stav portfolia</h4>
                <JsonBlock value={run.hud} />
              </div>
            )}
            {run.budgets != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Limity</h4>
                <JsonBlock value={run.budgets} />
              </div>
            )}
            {run.marketSnapshots != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Ceny akcií</h4>
                <MarketSnapshots value={run.marketSnapshots} />
              </div>
            )}
            {run.messages != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Zprávy</h4>
                <JsonBlock value={run.messages} />
              </div>
            )}
          </div>
        ) : (
          <div className="space-y-3">
            <EmptyState>
              K tomuto běhu nejsou uložená vstupní data. Níže je jen aktuální stav sezóny.
            </EmptyState>
            {liveHud != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Aktuální stav portfolia</h4>
                <JsonBlock value={liveHud} />
              </div>
            )}
            {liveBudgets != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Aktuální limity</h4>
                <JsonBlock value={liveBudgets} />
              </div>
            )}
          </div>
        )}
      </Section>

      <Section title="Zadání pro model" icon={<FileText className="h-4 w-4 text-accent" />}>
        {run.promptPreview || run.systemPrompt ? (
          <div className="space-y-3">
            {run.systemPrompt && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Systémové zadání</h4>
                <JsonBlock value={run.systemPrompt} maxHeight="max-h-64" />
              </div>
            )}
            {run.promptPreview && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Data a kontext</h4>
                <JsonBlock value={run.promptPreview} maxHeight="max-h-96" />
              </div>
            )}
          </div>
        ) : (
          <EmptyState>Zadání se k tomuto běhu neuložilo.</EmptyState>
        )}
      </Section>

      <Section
        title="Odpovědi modelu"
        icon={<Sparkles className="h-4 w-4 text-accent" />}
        defaultOpen={hardFail}
        badge={attempts.length ? <Badge>{attempts.length}×</Badge> : undefined}
      >
        {attempts.length ? (
          <ol className="relative space-y-3 border-l border-line pl-5">
            {attempts.map((a, i) => (
              <li key={i} className="relative">
                <span
                  className={`absolute -left-[1.65rem] top-1 h-2.5 w-2.5 rounded-full border-2 border-surface ${
                    hardFail && i === attempts.length - 1 ? "bg-rose-500" : "bg-accent"
                  }`}
                />
                <div className="mb-1 text-xs font-semibold text-ink">{a.label}</div>
                {a.error && <p className="mb-1 text-xs text-rose-400">{a.error}</p>}
                <JsonBlock value={a.body} maxHeight="max-h-96" />
              </li>
            ))}
          </ol>
        ) : (
          <EmptyState>
            {run.status === "running"
              ? "Model ještě neodpověděl."
              : "Odpověď modelu se k tomuto běhu neuložila."}
          </EmptyState>
        )}
      </Section>

      <Section
        title="Kontrola dat"
        icon={<ShieldCheck className="h-4 w-4 text-accent" />}
        defaultOpen={hardFail}
        badge={
          run.groundingStatus ? (
            <Badge tone={hardFail ? "danger" : run.groundingStatus === "passed" ? "positive" : "warning"}>
              {run.groundingStatus}
            </Badge>
          ) : undefined
        }
      >
        {run.groundingStatus || run.groundingNotes ? (
          <div className="space-y-2 text-xs leading-relaxed text-ink-2">
            {hardFail && (
              <p className="font-medium text-rose-400">
                Rozhodnutí neprošlo kontrolou vůči cenám a nebylo provedeno.
              </p>
            )}
            {run.groundingNotes && <p className="whitespace-pre-wrap">{run.groundingNotes}</p>}
            {!run.groundingNotes && <p>Bez poznámek.</p>}
          </div>
        ) : (
          <EmptyState>Kontrola dat u tohoto běhu neproběhla nebo se neuložila.</EmptyState>
        )}
      </Section>

      <Section title="Rozhodnutí" icon={<ListChecks className="h-4 w-4 text-accent" />} defaultOpen>
        {run.decision ? (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              {actionBadge(run)}
              {run.decision.yf_ticker && <Badge>{run.decision.yf_ticker}</Badge>}
              {run.decision.confidence !== undefined && (
                <Badge>jistota {String(run.decision.confidence)}</Badge>
              )}
              {run.decision.horizon_days !== undefined && (
                <Badge>horizont {String(run.decision.horizon_days)} d</Badge>
              )}
            </div>
            {(run.decision.rebalance || run.decision.rebalance_reason ||
              run.decision.sell_pct != null || run.decision.tranche_count > 1 ||
              (Array.isArray(run.decision.target_weights) && run.decision.target_weights.length > 0) ||
              (Array.isArray(run.decision.position_comparison) && run.decision.position_comparison.length > 0)) && (
              <div className="space-y-1 rounded-xl border border-line bg-inset px-3 py-2 text-xs leading-relaxed text-ink-2">
                <div className="font-semibold">Správa portfolia</div>
                {run.decision.rebalance && (
                  <div>
                    Rebalancování: prodat {String(run.decision.rebalance.sell_yf_ticker || run.decision.rebalance.sell_t212_ticker || "?")}
                    {run.decision.rebalance.sell_pct != null && ` (${run.decision.rebalance.sell_pct} %)`}
                    {run.decision.rebalance.sell_all && " (celou pozici)"}
                    {run.decision.yf_ticker && ` → koupit ${run.decision.yf_ticker}`}
                  </div>
                )}
                {(run.decision.rebalance_reason || run.decision.rebalance?.reason) && (
                  <div>Důvod: {String(run.decision.rebalance_reason || run.decision.rebalance.reason)}</div>
                )}
                {run.decision.sell_pct != null && <div>Částečný prodej: {String(run.decision.sell_pct)} % pozice</div>}
                {run.decision.sell_all && <div>Prodej celé pozice{run.decision.thesis_changed ? " (změna teze)" : ""}</div>}
                {run.decision.tranche_count > 1 && (
                  <div>Nákup na {String(run.decision.tranche_count)} tranše, teď první.</div>
                )}
                {Array.isArray(run.decision.position_comparison) && run.decision.position_comparison.length > 0 && (
                  <div>
                    Porovnání pozic: {run.decision.position_comparison.map((r: AnyObj) =>
                      `${r.yf_ticker || r.t212_ticker || r.note || "?"}${r.weight_pct != null ? ` ${r.weight_pct} %` : ""}${r.target_weight_pct != null ? `→${r.target_weight_pct} %` : ""}${r.verdict ? ` (${r.verdict})` : ""}`
                    ).join(" · ")}
                  </div>
                )}
                {Array.isArray(run.decision.target_weights) && run.decision.target_weights.length > 0 && (
                  <div>
                    Cílové váhy: {run.decision.target_weights.map((r: AnyObj) =>
                      `${r.yf_ticker || r.t212_ticker || "?"} ${r.target_weight_pct ?? "?"} %`
                    ).join(" · ")}
                  </div>
                )}
              </div>
            )}
            <JsonBlock value={run.decision} />
          </div>
        ) : (
          <EmptyState>
            {run.status === "running" ? "Rozhodnutí ještě není." : "Rozhodnutí se neuložilo."}
          </EmptyState>
        )}
      </Section>

      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <Section title="Pro nákup" icon={<TrendingUp className="h-4 w-4 text-positive" />} defaultOpen>
          <CaseList
            items={run.bullCase}
            empty="Žádné argumenty pro."
          />
        </Section>
        <Section title="Proti" icon={<TrendingDown className="h-4 w-4 text-danger" />} defaultOpen>
          <CaseList
            items={run.bearCase}
            empty="Žádné argumenty proti."
          />
        </Section>
      </div>

      <Section title="Ďáblův advokát" icon={<Scale className="h-4 w-4 text-accent" />}>
        {devil ? (
          typeof devil === "string" ? (
            <p className="whitespace-pre-wrap text-xs leading-relaxed text-ink-2">{devil}</p>
          ) : (
            <div className="space-y-2">
              <div className="flex flex-wrap gap-2">
                <Badge tone={devil.approve_trade ? "positive" : "danger"}>
                  {devil.approve_trade ? "schvaluje obchod" : "neschvaluje obchod"}
                </Badge>
              </div>
              {devil.verdict_summary && (
                <p className="text-xs leading-relaxed text-ink-2">{devil.verdict_summary}</p>
              )}
              <CaseList items={asArray(devil.critical_flaws)} empty="Žádné kritické vady." />
            </div>
          )
        ) : (
          <EmptyState>
            Ďáblův advokát se k tomuto běhu nevyjádřil (u HOLD se nevolá).
          </EmptyState>
        )}
      </Section>

      <Section title="Nestranný rádce" icon={<Scale className="h-4 w-4 text-accent" />}>
        {advisor ? (
          advisor.status === "skipped" ? (
            <p className="text-xs leading-relaxed text-ink-2">
              Agent rádce vyvolal, ale rada nevznikla: {advisor.reason}
              {advisor.question ? ` Otázka: ${advisor.question}` : ""}
            </p>
          ) : (
            <div className="space-y-2">
              <div className="flex flex-wrap gap-2">
                <Badge tone={advisor.stance === "agree" ? "positive" : advisor.stance === "disagree" ? "danger" : "neutral"}>
                  {advisor.stance} · jistota {Math.round(Number(advisor.confidence || 0) * 100)} %
                </Badge>
                <Badge tone={advisor.followed ? "positive" : "danger"}>
                  {advisor.followed ? "agent radu následoval" : "agent radu ignoroval"}
                </Badge>
                <span className="text-[11px] text-muted">
                  {advisor.provider}/{advisor.model} (jiný model než agent{" "}
                  {advisor.agent_provider}/{advisor.agent_model})
                </span>
              </div>
              {advisor.question && (
                <p className="text-xs text-muted">Otázka agenta: {advisor.question}</p>
              )}
              {advisor.recommendation && (
                <p className="text-xs leading-relaxed text-ink-2">{advisor.recommendation}</p>
              )}
              {advisor.reason && (
                <p className="text-xs leading-relaxed text-ink-2">
                  <span className="font-semibold">Důvod:</span> {advisor.reason}
                </p>
              )}
              <CaseList items={asArray(advisor.risks)} empty="Rádce neuvedl rizika." />
              <CaseList items={asArray(advisor.alternatives)} empty="Rádce neuvedl alternativy." />
              <p className="text-xs text-muted">
                Rozhodnutí před radou: {advisor.agent_action_before}{" "}
                {advisor.agent_ticker_before || ""} → po radě:{" "}
                {advisor.agent_action_after} {advisor.agent_ticker_after || ""}
                {advisor.follow_reason
                  ? `. ${advisor.followed ? "Důvod následování" : "Důvod ignorování"}: ${advisor.follow_reason}`
                  : advisor.followed
                    ? "."
                    : ". Ignorování bez uvedeného důvodu."}
              </p>
            </div>
          )
        ) : (
          <EmptyState>
            Agent si v tomto běhu rádce nevyvolal (může, nemusí; nejvýš
            jednou za běh, vždy jiný model, jen radí).
          </EmptyState>
        )}
      </Section>

      <Section title="Provedení" icon={<Gavel className="h-4 w-4 text-accent" />}>
        {run.execution != null ? (
          <JsonBlock value={run.execution} />
        ) : run.dryRun ? (
          <EmptyState>Zkušební běh: nic se neobchodovalo.</EmptyState>
        ) : run.executed !== undefined ? (
          <p className="text-xs text-ink-2">
            {run.executed
              ? "Rozhodnutí bylo provedeno."
              : "Rozhodnutí nebylo provedeno (držení hotovosti, zamítnutí, nebo pojistka)."}
          </p>
        ) : (
          <EmptyState>
            Provedení se k tomuto běhu neuložilo.
          </EmptyState>
        )}
      </Section>
    </div>
  );
}

export function AgentThinking({
  activeSeason,
  journalData,
  evalData,
  monitorsData,
  dryRunResult,
  dryRunAt,
}: {
  activeSeason: SeasonHud | null;
  journalData: any;
  evalData: any;
  monitorsData: any;
  dryRunResult: any;
  dryRunAt: string | null;
}) {
  const [endpointRuns, setEndpointRuns] = useState<AgentRun[] | null>(null);
  const [selectedKey, setSelectedKey] = useState<string>("");
  const [liveRun, setLiveRun] = useState<AgentRun | null>(null);

  useEffect(() => {
    setEndpointRuns(null);
    setLiveRun(null);
    if (!activeSeason) return;
    let cancelled = false;
    const loadFull = () =>
      apiFetch<any>(`/api/seasons/${activeSeason.season_id}/agent-runs?limit=30`)
        .then((res) => {
          if (cancelled) return;
          const items: AnyObj[] = Array.isArray(res)
            ? res
            : res?.items || res?.runs || res?.entries || [];
          setEndpointRuns(items.map((r, i) => normalizeRun(r, "běhy agenta", `run-${i}`)));
        })
        .catch(() => {
          if (!cancelled) setEndpointRuns([]);
        });
    loadFull();
    // Realtime: while a check runs, poll the lightweight live endpoint and
    // merge its timeline into the list; refetch the full trace on finish.
    let wasRunning = false;
    const tick = async () => {
      try {
        const res = await apiFetch<any>(
          `/api/seasons/${activeSeason.season_id}/agent-runs/live`
        );
        if (cancelled) return;
        const run = res?.run ? normalizeRun(res.run, "živý běh", res.run.id) : null;
        setLiveRun(run);
        const running = !!res?.run?.is_running;
        if (running) setSelectedKey(res.run.id);
        if (wasRunning && !running) loadFull();
        wasRunning = running;
      } catch {
        /* transient */
      }
    };
    tick();
    const timer = window.setInterval(tick, 2500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [activeSeason?.season_id]);

  const runs = useMemo<AgentRun[]>(() => {
    const list: AgentRun[] = [];
    if (dryRunResult) {
      list.push(
        normalizeRun(
          { ...dryRunResult, created_at: dryRunAt || undefined, trigger_reason: "manual_dry_run" },
          "poslední dry-run",
          "dry-run-latest"
        )
      );
    }
    if (endpointRuns && endpointRuns.length > 0) {
      list.push(
        ...endpointRuns.map((r) =>
          liveRun && r.key === liveRun.key
            ? {
                ...r,
                status: liveRun.status,
                events: liveRun.events,
                provider: liveRun.provider || r.provider,
                model: liveRun.model || r.model,
                summary: liveRun.status === "running" ? r.summary : liveRun.summary || r.summary,
                decision: liveRun.decision || r.decision,
                error: liveRun.error || r.error,
                startedAt: liveRun.startedAt || r.startedAt,
              }
            : r
        )
      );
      if (liveRun && !endpointRuns.some((r) => r.key === liveRun.key)) list.unshift(liveRun);
    } else if (liveRun) {
      list.push(liveRun);
    } else {
      for (const j of journalData?.journal || [])
        list.push(normalizeRun(j, "journal", `journal-${j.id}`));
      for (const e of evalData?.items || [])
        list.push(normalizeRun(e, "evaluations (teze)", `thesis-${e.thesis_id}`));
    }
    return list.sort((a, b) => (b.createdAt || "").localeCompare(a.createdAt || ""));
  }, [dryRunResult, dryRunAt, endpointRuns, liveRun, journalData, evalData]);

  const selected = runs.find((r) => r.key === selectedKey) || runs[0];

  if (!activeSeason) {
    return <EmptyState>Nejdřív vyber nebo založ sezónu.</EmptyState>;
  }

  return (
    <div className="space-y-4">
      <div className="ow-card flex flex-wrap items-start gap-3 border border-line bg-surface p-4">
        <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-accent-soft">
          <Brain className="h-5 w-5 text-accent" />
        </div>
        <div className="min-w-0 flex-1">
          <h2 className="text-base font-medium text-ink">Myšlení agenta</h2>
          <p className="mt-0.5 text-xs leading-relaxed text-muted">
            Jen pro čtení. Běžící kontrola se tu ukazuje živě, krok za krokem.
          </p>
        </div>
        <Badge tone="accent">
          <MessageSquareText className="h-3 w-3" /> jen čtení
        </Badge>
      </div>

      {runs.length === 0 ? (
        <EmptyState>
          Zatím žádný běh agenta. Spusť kontrolu na Přehledu, nebo počkej na naplánovanou.
        </EmptyState>
      ) : (
        <div className="grid grid-cols-1 items-start gap-4 lg:grid-cols-[20rem_minmax(0,1fr)]">
          <ol className="ow-card max-h-[70svh] space-y-1 overflow-y-auto border border-line bg-surface p-2">
            {runs.map((r) => (
              <li key={r.key}>
                <button
                  type="button"
                  onClick={() => setSelectedKey(r.key)}
                  aria-current={selected?.key === r.key}
                  className={`w-full rounded-xl px-3 py-2.5 text-left ${
                    selected?.key === r.key ? "bg-accent-soft" : "hover:bg-chip"
                  }`}
                >
                  <span className="flex flex-wrap items-center gap-1.5">
                    {actionBadge(r)}
                    {r.dryRun && <Badge tone="info">zkušební</Badge>}
                    <span className="text-[11px] text-faint">{fmtTime(r.createdAt)}</span>
                  </span>
                  <span className="mt-1 line-clamp-2 block whitespace-normal text-xs leading-relaxed text-ink-2">
                    {r.summary || r.decision?.journal_summary || r.trigger || r.source}
                  </span>
                  {r.focus && (
                    <span className="mt-1 line-clamp-2 block whitespace-normal text-[11px] leading-relaxed text-accent">
                      Zaměření: {r.focus}
                    </span>
                  )}
                  <span className="mt-0.5 block text-[11px] text-faint">
                    {[r.provider, r.model, r.source].filter(Boolean).join(" · ")}
                  </span>
                </button>
              </li>
            ))}
          </ol>
          {selected && (
            <RunDetail
              key={selected.key}
              run={selected}
              liveHud={activeSeason}
              liveBudgets={monitorsData?.budgets}
            />
          )}
        </div>
      )}
    </div>
  );
}
