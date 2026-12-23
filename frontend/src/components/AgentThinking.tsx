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
import { apiFetch, SeasonHud } from "../api/client";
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
  if (run.groundingStatus === "hard_fail")
    return (
      <Badge tone="danger">
        <AlertOctagon className="h-3 w-3" /> hard_fail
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

function RunDetail({
  run,
  liveHud,
  liveBudgets,
}: {
  run: AgentRun;
  liveHud: unknown;
  liveBudgets: unknown;
}) {
  const hardFail = run.groundingStatus === "hard_fail";
  const hold = run.decision?.action === "HOLD";
  const devil = run.devilAdvocate;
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
          {run.dryRun && <Badge tone="info">dry-run (bez exekuce)</Badge>}
          {run.groundingStatus && !hardFail && (
            <Badge tone={run.groundingStatus === "passed" ? "positive" : "warning"}>
              grounding: {run.groundingStatus}
            </Badge>
          )}
          {run.executed !== undefined && (
            <Badge tone={run.executed ? "positive" : "neutral"}>
              {run.executed ? "provedeno" : "neprovedeno"}
            </Badge>
          )}
          <span className="text-xs text-muted">{fmtTime(run.createdAt)}</span>
        </div>
        <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-1.5 text-xs sm:grid-cols-4">
          {[
            ["Zdroj", run.source],
            ["Trigger", run.trigger],
            ["Zaměření", run.focus],
            [
              "Délka běhu",
              run.durationMs !== undefined ? `${(run.durationMs / 1000).toFixed(1)} s` : undefined,
            ],
            ["Provider", run.provider],
            ["Model", run.model],
            ["Prompt", run.promptVersion],
            ["Stav", run.status || (run.ok === undefined ? undefined : run.ok ? "ok" : "neúspěch")],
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
        title="Průběh akcí a volání modelu"
        icon={<ScrollText className="h-4 w-4 text-accent" />}
        defaultOpen
        badge={run.events?.length ? <Badge>{run.events.length} událostí</Badge> : undefined}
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
            K tomuto staršímu běhu zatím není uložená timeline událostí. Nové běhy ji mají
            včetně každého volání modelu, grounding validace a exekuce.
          </EmptyState>
        )}
      </Section>

      <Section
        title="Vstupní data"
        icon={<Database className="h-4 w-4 text-accent" />}
        defaultOpen
        badge={!hasInput ? <Badge tone="warning">snapshot chybí</Badge> : undefined}
      >
        {hasInput ? (
          <div className="space-y-3">
            {run.hud != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">HUD</h4>
                <JsonBlock value={run.hud} />
              </div>
            )}
            {run.budgets != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Budgets / kvóty</h4>
                <JsonBlock value={run.budgets} />
              </div>
            )}
            {run.marketSnapshots != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Market snapshots</h4>
                <JsonBlock value={run.marketSnapshots} maxHeight="max-h-96" />
              </div>
            )}
            {run.messages != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Zprávy / news</h4>
                <JsonBlock value={run.messages} />
              </div>
            )}
          </div>
        ) : (
          <div className="space-y-3">
            <EmptyState>
              Backend k tomuto běhu zatím nevrací vstupní snapshot (očekává se{" "}
              <code>input_snapshot</code> / <code>hud_snapshot</code>, <code>budgets</code>,{" "}
              <code>market_snapshots</code>, <code>messages</code>). Níže je jen aktuální živý
              kontext sezóny — není to snapshot z tohoto běhu.
            </EmptyState>
            {liveHud != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Aktuální HUD (živá data)</h4>
                <JsonBlock value={liveHud} />
              </div>
            )}
            {liveBudgets != null && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Aktuální budgets (živá data)</h4>
                <JsonBlock value={liveBudgets} />
              </div>
            )}
          </div>
        )}
      </Section>

      <Section title="Prompt" icon={<FileText className="h-4 w-4 text-accent" />}>
        {run.promptPreview || run.systemPrompt ? (
          <div className="space-y-3">
            {run.systemPrompt && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">System prompt</h4>
                <JsonBlock value={run.systemPrompt} maxHeight="max-h-64" />
              </div>
            )}
            {run.promptPreview && (
              <div>
                <h4 className="mb-1.5 text-xs font-semibold text-ink">Kontextový prompt (náhled)</h4>
                <JsonBlock value={run.promptPreview} maxHeight="max-h-96" />
              </div>
            )}
          </div>
        ) : (
          <EmptyState>
            Prompt se k tomuto běhu zatím nevrací (očekává se <code>prompt_preview</code>, případně{" "}
            <code>system_prompt</code>). U dry-runu ho backend vrací už teď.
          </EmptyState>
        )}
      </Section>

      <Section
        title="Raw výstupy modelu (pokusy)"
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
            Raw výstupy se k tomuto běhu zatím nevrací (očekává se <code>raw_outputs: string[]</code>{" "}
            v pořadí pokusů, případně <code>attempts[]</code>). U dry-runu je backend vrací už teď.
          </EmptyState>
        )}
      </Section>

      <Section
        title="Grounding"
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
                Grounding hard-fail: rozhodnutí neprošlo kontrolou vůči snapshotu a nebylo provedeno.
              </p>
            )}
            {run.groundingNotes && <p className="whitespace-pre-wrap">{run.groundingNotes}</p>}
            {!run.groundingNotes && <p>Bez poznámek.</p>}
          </div>
        ) : (
          <EmptyState>
            Grounding se k tomuto běhu zatím nevrací (očekává se <code>grounding_status</code> a{" "}
            <code>grounding_notes</code>).
          </EmptyState>
        )}
      </Section>

      <Section title="Rozhodnutí" icon={<ListChecks className="h-4 w-4 text-accent" />} defaultOpen>
        {run.decision ? (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              {actionBadge(run)}
              {run.decision.yf_ticker && <Badge>{run.decision.yf_ticker}</Badge>}
              {run.decision.confidence !== undefined && (
                <Badge>confidence {String(run.decision.confidence)}</Badge>
              )}
              {run.decision.horizon_days !== undefined && (
                <Badge>horizont {String(run.decision.horizon_days)} d</Badge>
              )}
            </div>
            <JsonBlock value={run.decision} />
          </div>
        ) : (
          <EmptyState>
            Strukturované rozhodnutí se k tomuto běhu zatím nevrací (očekává se{" "}
            <code>decision</code>).
          </EmptyState>
        )}
      </Section>

      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <Section title="Bull case" icon={<TrendingUp className="h-4 w-4 text-positive" />} defaultOpen>
          <CaseList
            items={run.bullCase}
            empty="Bull case se zatím nevrací (očekává se decision.bull_case / bull_case)."
          />
        </Section>
        <Section title="Bear case" icon={<TrendingDown className="h-4 w-4 text-danger" />} defaultOpen>
          <CaseList
            items={run.bearCase}
            empty="Bear case se zatím nevrací (očekává se decision.bear_case / bear_case)."
          />
        </Section>
      </div>

      <Section title="Devil's advocate" icon={<Scale className="h-4 w-4 text-accent" />}>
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
            Verdikt devil's advocate se k tomuto běhu zatím nevrací (očekává se{" "}
            <code>devil_advocate</code> / <code>devil_advocate_verdict</code>).
          </EmptyState>
        )}
      </Section>

      <Section title="Execution" icon={<Gavel className="h-4 w-4 text-accent" />}>
        {run.execution != null ? (
          <JsonBlock value={run.execution} />
        ) : run.dryRun ? (
          <EmptyState>Dry-run: nic se neprovedlo, execution je záměrně prázdná.</EmptyState>
        ) : run.executed !== undefined ? (
          <p className="text-xs text-ink-2">
            {run.executed
              ? "Teze byla provedena (detail exekuce backend zatím nevrací — očekává se execution)."
              : "Teze nebyla provedena (HOLD, zamítnutí, nebo guardrail; detail zatím chybí — očekává se execution)."}
          </p>
        ) : (
          <EmptyState>
            Výsledek exekuce se k tomuto běhu zatím nevrací (očekává se <code>execution</code>).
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

  useEffect(() => {
    setEndpointRuns(null);
    if (!activeSeason) return;
    let cancelled = false;
    apiFetch<any>(`/api/seasons/${activeSeason.season_id}/agent-runs`)
      .then((res) => {
        if (cancelled) return;
        const items: AnyObj[] = Array.isArray(res)
          ? res
          : res?.items || res?.runs || res?.entries || [];
        setEndpointRuns(items.map((r, i) => normalizeRun(r, "agent-runs API", `run-${i}`)));
      })
      .catch(() => {
        // Endpoint may not exist yet — journal/evaluations fallback below.
        if (!cancelled) setEndpointRuns([]);
      });
    return () => {
      cancelled = true;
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
      list.push(...endpointRuns);
    } else {
      for (const j of journalData?.journal || [])
        list.push(normalizeRun(j, "journal", `journal-${j.id}`));
      for (const e of evalData?.items || [])
        list.push(normalizeRun(e, "evaluations (teze)", `thesis-${e.thesis_id}`));
    }
    return list.sort((a, b) => (b.createdAt || "").localeCompare(a.createdAt || ""));
  }, [dryRunResult, dryRunAt, endpointRuns, journalData, evalData]);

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
            Jen pro čtení: vstupy, prompt, raw výstupy pokusů, grounding, rozhodnutí, bull/bear,
            devil's advocate a exekuce pro každé probuzení či dry-run.{" "}
            {endpointRuns && endpointRuns.length > 0
              ? "Data běhů jdou z agent-runs API."
              : "Agent-runs API zatím nic nevrací, takže se skládá journal + evaluations + poslední dry-run; chybějící pole jsou označená přímo v detailu."}
          </p>
        </div>
        <Badge tone="accent">
          <MessageSquareText className="h-3 w-3" /> read-only
        </Badge>
      </div>

      {runs.length === 0 ? (
        <EmptyState>
          Zatím žádný běh agenta. Spusť dry-run tlačítkem nahoře, nebo počkej na první probuzení —
          pak se tu objeví jeho vstupy, prompt i raw výstupy.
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
                    {r.dryRun && <Badge tone="info">dry-run</Badge>}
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
