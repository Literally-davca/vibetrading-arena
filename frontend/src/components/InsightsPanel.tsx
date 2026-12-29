import React, { useEffect, useMemo, useState } from "react";
import { BookOpen, Play, Plus, RefreshCw, Trophy } from "lucide-react";
import {
  apiFetch,
  providerLabel,
  PROVIDER_OPTIONS,
  SeasonHud,
  STRATEGY_OPTIONS,
  StrategyAttribution,
  strategyLabel,
} from "../api/client";
import { CustomSelect, DetailContent, HelpTip } from "./ui";
import { AgentDot, AgentStatusPill, agentColor, agentTint } from "./agentUi";
import { AgentEconomyPanel } from "./AgentEconomyPanel";

const RANGES = [
  ["all", "Celé období"],
  ["day", "Den"],
  ["week", "Týden"],
  ["month", "Měsíc"],
  ["quarter", "Kvartál"],
] as const;

function fmtDate(iso: string) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString("cs-CZ");
}

const fmtDay = (iso?: string | null) => {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString("cs-CZ");
};
const fmtKc = (v: string | number | null | undefined) =>
  v === null || v === undefined || v === ""
    ? "—"
    : `${Number(v).toLocaleString("cs-CZ", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} Kč`;
const agentIsActive = (a: any) =>
  a.is_active ?? ["active", "paused"].includes(a.status);

/** Per-strategy results; rendered only when the backend sends data. */
export function StrategyAttributionTable({
  rows,
  title = "Výsledky podle strategie",
}: {
  rows?: StrategyAttribution[] | null;
  title?: string;
}) {
  if (!rows || rows.length === 0) return null;
  return (
    <section className="ow-card space-y-3 border border-line bg-surface">
      <h2 className="flex items-center gap-1 text-sm font-semibold">
        {title}
        <HelpTip text="Uzavřené obchody seskupené podle strategie, se kterou agent obchodoval. Součet výnosů je součet procent jednotlivých obchodů, ne složené zhodnocení." />
      </h2>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs font-mono-num">
          <thead className="border-b border-line text-faint">
            <tr>
              <th className="py-2 pr-3">Strategie</th>
              <th className="py-2 pr-3">Obchodů</th>
              <th className="py-2 pr-3">Výhry / prohry</th>
              <th className="py-2">Součet výnosů</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-line">
            {rows.map((r) => (
              <tr key={r.strategy}>
                <td className="py-2 pr-3 font-semibold">{strategyLabel(r.strategy)}</td>
                <td className="py-2 pr-3">{r.trades}</td>
                <td className="py-2 pr-3">
                  {r.wins} / {r.losses}
                </td>
                <td
                  className={`py-2 ${Number(r.realized_return_pct_sum) >= 0 ? "text-emerald-400" : "text-rose-400"}`}
                >
                  {Number(r.realized_return_pct_sum) >= 0 ? "+" : ""}
                  {Number(r.realized_return_pct_sum).toLocaleString("cs-CZ", {
                    minimumFractionDigits: 2,
                    maximumFractionDigits: 2,
                  })}{" "}
                  %
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}


/** Preset options plus the user's custom providers from the API. */
function useProviderOptions() {
  const [options, setOptions] = useState(PROVIDER_OPTIONS);
  useEffect(() => {
    apiFetch<any>("/api/settings/model-routing")
      .then((data) => {
        const custom = (data.providers || [])
          .filter((p: any) => p.kind === "custom")
          .map((p: any) => ({ value: p.id, label: p.label }));
        if (custom.length) setOptions([...PROVIDER_OPTIONS, ...custom]);
      })
      .catch(() => {});
  }, []);
  return options;
}

/** Manual check now (focus optional) + equity/benchmark chart + diary. */
export function InsightsPanel({
  activeSeason,
  setStatusMsg,
  onRefreshCore,
  onRunStarted,
  onDetail,
  onSelectAgent,
  section = "overview",
}: {
  activeSeason: SeasonHud;
  setStatusMsg: (m: string) => void;
  onRefreshCore: () => Promise<void>;
  onRunStarted?: () => void;
  onDetail?: (d: DetailContent) => void;
  onSelectAgent?: (seasonId: string) => void;
  section?: "overview" | "agents" | "diary";
}) {
  const [focus, setFocus] = useState("");
  const [busy, setBusy] = useState(false);
  const [range, setRange] = useState<string>("all");
  const [history, setHistory] = useState<any>(null);
  const [diary, setDiary] = useState<any>(null);
  const [comparison, setComparison] = useState<any>(null);
  const [agentFilter, setAgentFilter] = useState<"all" | "active" | "inactive">("all");
  const [agentSort, setAgentSort] = useState<{ key: string; dir: 1 | -1 }>({
    key: "pnl_pct",
    dir: -1,
  });
  const [cloneName, setCloneName] = useState("");
  const [cloneProvider, setCloneProvider] = useState("auto");
  const [cloneModel, setCloneModel] = useState("");
  const [cloneRisk, setCloneRisk] = useState("auto");
  const [cloneStrategy, setCloneStrategy] = useState("balanced");
  const providerOptions = useProviderOptions();

  async function loadHistory(r = range) {
    try {
      setHistory(
        await apiFetch<any>(`/api/seasons/${activeSeason.season_id}/history?range=${r}`)
      );
    } catch (err: any) {
      setStatusMsg(err.message);
    }
  }
  async function loadDiary() {
    try {
      setDiary(await apiFetch<any>(`/api/seasons/${activeSeason.season_id}/diary`));
    } catch {
      /* transient */
    }
  }
  async function loadComparison() {
    try {
      setComparison(await apiFetch<any>("/api/agents/comparison"));
    } catch {
      /* transient */
    }
  }

  useEffect(() => {
    if (section === "overview") loadHistory(range);
    if (section === "diary") loadDiary();
    if (section === "agents") loadComparison();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeSeason.season_id, range, section]);

  async function handleRunNow() {
    setBusy(true);
    setStatusMsg("Spouštím kontrolu hned… průběh vidíš živě v Myšlení agenta.");
    // Switch to the live view right away; the request keeps running and
    // the live-run polling shows each step as it happens.
    onRunStarted?.();
    try {
      const res = await apiFetch<any>(`/api/seasons/${activeSeason.season_id}/run-now`, {
        method: "POST",
        body: JSON.stringify({ focus }),
      });
      setStatusMsg(
        res.ok
          ? `Kontrola hotová: ${res.decision?.action || "?"} ${res.decision?.yf_ticker || ""} (${res.provider}/${res.model_used})`
          : `Kontrola selhala: ${res.error || res.grounding_status}`
      );
      await onRefreshCore();
      await loadHistory();
      await loadDiary();
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleNarrative() {
    setBusy(true);
    try {
      const res = await apiFetch<any>(
        `/api/seasons/${activeSeason.season_id}/diary/narrative`,
        { method: "POST" }
      );
      setDiary(res);
      if (!res.narrative) {
        setStatusMsg(
          `Souhrn modelem není dostupný (${res.narrative_unavailable_reason || "bez modelu"}), ` +
            "zobrazuje se základní deník."
        );
      }
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleClone(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const created = await apiFetch<SeasonHud>(
        `/api/seasons/${activeSeason.season_id}/clone-agent`,
        {
          method: "POST",
          body: JSON.stringify({
            name: cloneName.trim() || null,
            preferred_provider: cloneProvider,
            preferred_model: cloneModel,
            risk_appetite: cloneRisk,
            strategy: cloneStrategy,
          }),
        }
      );
      setStatusMsg(
        `Konkurenční agent „${created.season_name}“ vytvořen (stejný rozpočet a sledované tickery).`
      );
      await onRefreshCore();
      await loadComparison();
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  function openAgentDetail(a: any) {
    onDetail?.({
      title: a.season_name,
      subtitle: "Konkurenční agent",
      rows: [
        ["Stav", agentIsActive(a) ? "Aktivní" : "Neaktivní (historie)"],
        ["Období", `${fmtDay(a.started_at)} – ${fmtDay(a.ends_at)}`],
        ["Hodnota", fmtKc(a.equity_czk)],
        ["Zisk / ztráta", `${fmtKc(a.pnl_czk)} (${a.pnl_pct} %)`],
        ["Běhů (živých / celkem)", `${a.runs_live ?? "—"} / ${a.runs_total ?? "—"}`],
        ["Hard failů", String(a.hard_fails ?? "—")],
        [
          "Náklady na model (známé)",
          `${fmtKc(a.model_cost_known_czk)}${
            a.model_cost_unknown_calls ? ` + ${a.model_cost_unknown_calls} volání bez ceny` : ""
          }`,
        ],
        ["Obchodů", String(a.trades)],
        ["Úspěšnost", a.win_rate_pct ? `${a.win_rate_pct} %` : "—"],
        [
          "Model",
          `${providerLabel(a.preferred_provider)}${a.preferred_model ? ` / ${a.preferred_model}` : ""}`,
        ],
        ["Strategie", strategyLabel(a.strategy)],
        ["Riziko", a.risk_appetite_label],
      ],
      body: a.strategy_attribution?.length ? (
        <StrategyAttributionTable rows={a.strategy_attribution} />
      ) : undefined,
      actionLabel: "Přepnout na tohoto agenta",
      onAction: () => onSelectAgent?.(a.season_id),
    });
  }

  const chart = useMemo(() => {
    const pts = (history?.points || []).map((p: any) => ({
      t: new Date(p.at).getTime(),
      v: Number(p.equity_czk),
    }));
    const bench = (history?.benchmark?.points || []).map((p: any) => ({
      t: new Date(p.at).getTime(),
      v: Number(p.equity_czk),
    }));
    const all = [...pts, ...bench].filter((p) => Number.isFinite(p.t) && Number.isFinite(p.v));
    if (all.length === 0) return null;
    const t0 = Math.min(...all.map((p) => p.t));
    const t1 = Math.max(...all.map((p) => p.t), t0 + 1);
    const v0 = Math.min(...all.map((p) => p.v));
    const v1 = Math.max(...all.map((p) => p.v), v0 + 1);
    const W = 720;
    const H = 220;
    const x = (t: number) => 8 + ((t - t0) / (t1 - t0)) * (W - 16);
    const y = (v: number) => H - 12 - ((v - v0) / (v1 - v0)) * (H - 24);
    const line = (arr: { t: number; v: number }[]) =>
      arr.map((p) => `${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`).join(" ");
    return { pts, bench, line, x, y, W, H, v0, v1 };
  }, [history]);

  const markerColor = (a: string) =>
    a === "BUY" ? "#34d399" : a === "SELL" ? "#fb7185" : "#94a3b8";

  // Patch 10: history of all agents — filter active/inactive, sortable.
  const allAgents: any[] = comparison?.agents || [];
  const shownAgents = allAgents
    .filter((a) =>
      agentFilter === "all" ? true : agentFilter === "active" ? agentIsActive(a) : !agentIsActive(a)
    )
    .slice()
    .sort((x, y) => {
      const vx = Number(x[agentSort.key] ?? 0);
      const vy = Number(y[agentSort.key] ?? 0);
      return (vx - vy) * agentSort.dir;
    });
  const sortHeader = (key: string, label: string) => (
    <th key={key} className="py-2 pr-3">
      <button
        type="button"
        onClick={() =>
          setAgentSort((s) =>
            s.key === key ? { key, dir: s.dir === 1 ? -1 : 1 } : { key, dir: -1 }
          )
        }
        className={`font-semibold hover:text-accent ${agentSort.key === key ? "text-accent" : ""}`}
        title={`Seřadit podle: ${label}`}
        aria-label={`Seřadit podle ${label}${agentSort.key === key ? (agentSort.dir === -1 ? ", sestupně" : ", vzestupně") : ""}`}
      >
        {label}
        {agentSort.key === key ? (agentSort.dir === -1 ? " ↓" : " ↑") : ""}
      </button>
    </th>
  );

  return (
    <div className="space-y-6 ow-fade-in">
      {section === "overview" && (
      <>
      <section className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3">
        <h2 className="text-sm font-semibold">Zkontrolovat hned</h2>
        <div className="flex flex-wrap gap-2">
          <input
            value={focus}
            onChange={(e) => setFocus(e.target.value)}
            placeholder="Zaměření kontroly (volitelné)"
            className="flex-1 min-w-56 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-200"
          />
          <button
            onClick={handleRunNow}
            disabled={busy}
            className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-2 text-xs font-medium text-emerald-300 hover:bg-emerald-500/25"
          >
            <Play className="h-3.5 w-3.5" /> Spustit kontrolu
          </button>
        </div>
        <p className="flex items-center gap-1 text-[11px] text-faint">
          Zaměření je volitelné.
          <HelpTip text="Ruční spuštění obchází interní kvótové rezervy a odklady. Reálný limit poskytovatele obejít nejde a jeho chyba se pojmenuje v průběhu běhu." />
        </p>
      </section>

      <section className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold">
            Hodnota portfolia vs. benchmark{" "}
            <span className="text-slate-400">
              ({history?.benchmark?.yf_ticker || activeSeason.target_benchmark})
            </span>
          </h2>
          <div className="flex gap-1">
            {RANGES.map(([key, label]) => (
              <button
                key={key}
                onClick={() => setRange(key)}
                className={`rounded-full px-2.5 py-1 text-[11px] border ${
                  range === key
                    ? "border-emerald-400 text-emerald-300"
                    : "border-slate-700 text-slate-400 hover:text-slate-200"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
        {chart ? (
          <svg viewBox={`0 0 ${chart.W} ${chart.H}`} className="w-full" role="img"
               aria-label="Graf hodnoty portfolia a benchmarku">
            {chart.bench.length > 1 && (
              <polyline points={chart.line(chart.bench)} fill="none" stroke="#38bdf8"
                        strokeWidth="1.5" strokeDasharray="5 4" />
            )}
            {chart.pts.length > 1 && (
              <polyline points={chart.line(chart.pts)} fill="none" stroke="#34d399" strokeWidth="2" />
            )}
            {(history?.markers || []).map((m: any, i: number) => {
              const t = new Date(m.at).getTime();
              const nearest = chart.pts.reduce(
                (best: any, p: any) =>
                  !best || Math.abs(p.t - t) < Math.abs(best.t - t) ? p : best,
                null
              );
              if (!nearest) return null;
              return (
                <circle
                  key={i}
                  cx={chart.x(t)}
                  cy={chart.y(nearest.v)}
                  r="5"
                  fill={markerColor(m.action)}
                  stroke="var(--ow-surface)"
                  className="cursor-pointer"
                  onClick={() =>
                    onDetail?.({
                      title: `${m.action} ${m.yf_ticker}`,
                      subtitle: fmtDate(m.at),
                      body: (
                        <p className="whitespace-pre-wrap text-sm leading-relaxed text-ink-2">
                          {m.reason}
                        </p>
                      ),
                    })
                  }
                >
                  <title>{`${m.action} ${m.yf_ticker} — ${fmtDate(m.at)}\n${m.reason}`}</title>
                </circle>
              );
            })}
          </svg>
        ) : (
          <p className="text-xs text-slate-400">Zatím žádná data pro graf.</p>
        )}
        <div className="flex flex-wrap gap-4 text-[11px] text-slate-400">
          <span><span className="text-emerald-400">—</span> portfolio</span>
          <span><span className="text-sky-400">- -</span> benchmark (prosté držení od začátku)</span>
          <span>● rozhodnutí (kliknutím detail)</span>
          {history?.benchmark?.available ? (
            <span>
              Benchmark: {history.benchmark.return_pct} % → {history.benchmark.value_czk} Kč
            </span>
          ) : (
            <span className="text-amber-300">
              Benchmark nedostupný: {history?.benchmark?.reason || "bez dat"}
            </span>
          )}
        </div>
        {(history?.markers || []).length > 0 && (
          <div className="max-h-40 overflow-y-auto space-y-1">
            {[...history.markers].reverse().slice(0, 20).map((m: any, i: number) => (
              <button
                key={i}
                onClick={() =>
                  onDetail?.({
                    title: `${m.action} ${m.yf_ticker}`,
                    subtitle: fmtDate(m.at),
                    body: (
                      <p className="whitespace-pre-wrap text-sm leading-relaxed text-ink-2">
                        {m.reason}
                      </p>
                    ),
                  })
                }
                className="block w-full rounded-lg px-2 py-1 text-left text-[11px] text-muted hover:bg-chip"
              >
                <span style={{ color: markerColor(m.action) }} className="font-semibold">
                  {m.action} {m.yf_ticker}
                </span>{" "}
                {fmtDate(m.at)} — {m.reason}
              </button>
            ))}
          </div>
        )}
      </section>

      <StrategyAttributionTable rows={activeSeason.strategy_attribution} />
      <AgentEconomyPanel seasonId={activeSeason.season_id} setStatusMsg={setStatusMsg} />
      </>
      )}
      {section === "diary" && (
      <section className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-sm font-semibold inline-flex items-center gap-1.5">
            <BookOpen className="h-4 w-4" /> Deník agenta {diary?.date || ""}
          </h2>
          <button
            onClick={handleNarrative}
            disabled={busy}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800"
          >
            <RefreshCw className="h-3.5 w-3.5" /> Doplnit souhrn modelem
          </button>
        </div>
        {diary?.narrative && (
          <div className="rounded-lg bg-slate-950 border border-slate-800 p-3 text-xs leading-relaxed text-slate-200 whitespace-pre-wrap">
            {diary.narrative}
            <div className="mt-2 text-[11px] text-slate-500">
              Souhrn: {diary.narrative_meta?.provider}/{diary.narrative_meta?.model_used}
            </div>
          </div>
        )}
        {diary?.daily_summary_sentence && (
          <p className="rounded-lg border border-line bg-inset px-3 py-2 text-sm text-slate-200">
            {diary.daily_summary_sentence}
          </p>
        )}
        {(diary?.anomalies || []).map((a: any) => (
          <p key={a.code} className="rounded-lg border border-amber-500/40 px-3 py-2 text-xs text-amber-200">
            <span className="font-semibold">{a.title_cs}:</span> {a.detail_cs}
          </p>
        ))}
        <pre className="whitespace-pre-wrap text-xs leading-relaxed text-slate-400">
          {diary?.deterministic || "Deník se načítá…"}
        </pre>
        {(activeSeason.post_mortem_lessons || []).length > 0 && (
          <div className="text-xs text-slate-400 space-y-1">
            <div className="font-semibold text-slate-300">Poučení z uzavřených obchodů</div>
            {[...(activeSeason.post_mortem_lessons || [])].reverse().slice(0, 5).map((l, i) => (
              <div key={i}>• {l}</div>
            ))}
          </div>
        )}
      </section>

      )}
      {section === "agents" && (
      <section id="agents-compare" className="ow-card scroll-mt-40 space-y-3 border border-line bg-surface">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="inline-flex items-center gap-1.5 text-sm font-semibold">
            <Trophy className="h-4 w-4" /> Historie a srovnání všech agentů
            <HelpTip text="Všichni agenti včetně ukončených. Barva agenta je stejná jako v horním přepínači a v historii. Kliknutím na řádek otevřeš detail, kliknutím na nadpis sloupce řadíš. Náklady jsou jen známé ceny volání modelu; volání bez ceny se počítají zvlášť v detailu." />
          </h2>
          <span className="text-xs text-muted">
            aktivních max {comparison?.max_agents ?? 3} · celkem {allAgents.length}
          </span>
          <div className="ml-auto inline-flex items-center gap-0.5 rounded-full border border-line bg-surface p-0.5" role="group" aria-label="Filtr agentů">
            {(
              [
                ["all", "Všichni"],
                ["active", "Aktivní"],
                ["inactive", "Neaktivní"],
              ] as const
            ).map(([value, label]) => (
              <button
                key={value}
                aria-pressed={agentFilter === value}
                onClick={() => setAgentFilter(value)}
                className={`rounded-full px-3 py-1.5 text-xs font-medium ${
                  agentFilter === value
                    ? "bg-accent-soft text-accent"
                    : "text-muted hover:bg-chip hover:text-ink"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
        {allAgents.length === 0 ? (
          <p className="text-xs text-muted">Zatím žádní agenti.</p>
        ) : shownAgents.length === 0 ? (
          <p className="text-xs text-muted">
            {agentFilter === "active"
              ? "Žádný aktivní agent — přepni filtr na Všichni nebo Neaktivní."
              : "Žádný neaktivní agent v historii."}
          </p>
        ) : (
          <>
          <div className="space-y-2 sm:hidden">
            {shownAgents.map((a: any) => (
              <button
                key={a.season_id}
                onClick={() => openAgentDetail(a)}
                className="block w-full rounded-xl border bg-surface px-3 py-2.5 text-left"
                style={{ borderLeftWidth: 4, borderLeftColor: agentColor(a.season_id), backgroundColor: agentTint(a.season_id) }}
              >
                <span className="flex items-center justify-between gap-2">
                  <span className="inline-flex min-w-0 items-center gap-1.5 font-semibold">
                    <AgentDot seasonId={a.season_id} size="h-2 w-2" />
                    <span className="truncate">{a.season_name}</span>
                  </span>
                  <span className={`font-mono-num text-sm font-bold ${Number(a.pnl_pct) >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                    {a.pnl_pct} %
                  </span>
                </span>
                <span className="mt-1 block">
                  <AgentStatusPill season={a} size="sm" />
                </span>
                <span className="mt-1 block whitespace-normal text-xs text-muted">
                  {fmtKc(a.equity_czk)} · PnL {fmtKc(a.pnl_czk)} · běhů {a.runs_live ?? "—"} ·
                  hard failů {a.hard_fails ?? "—"} · náklady {fmtKc(a.model_cost_known_czk)} ·{" "}
                  {providerLabel(a.preferred_provider)}
                  {a.preferred_model ? ` / ${a.preferred_model}` : ""} · {strategyLabel(a.strategy)} ·{" "}
                  {fmtDay(a.started_at)} – {fmtDay(a.ends_at)}
                </span>
              </button>
            ))}
          </div>
          <div className="hidden overflow-x-auto sm:block">
            <table className="w-full text-xs text-left font-mono-num">
              <thead className="border-b border-line text-faint">
                <tr>
                  <th className="py-2 pr-3">Agent</th>
                  <th className="py-2 pr-3">Stav</th>
                  <th className="py-2 pr-3">Model</th>
                  <th className="py-2 pr-3">Strategie</th>
                  <th className="py-2 pr-3">Období</th>
                  {sortHeader("equity_czk", "Hodnota")}
                  {sortHeader("pnl_pct", "PnL")}
                  {sortHeader("runs_live", "Běhy")}
                  {sortHeader("hard_fails", "Hard faily")}
                  {sortHeader("model_cost_known_czk", "Náklady")}
                  <th className="py-2 pr-3">Obchodů</th>
                  <th className="py-2">Úspěšnost</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line">
                {shownAgents.map((a: any) => (
                  <tr
                    key={a.season_id}
                    onClick={() => openAgentDetail(a)}
                    className="cursor-pointer hover:bg-chip/60"
                    title="Otevřít detail agenta"
                    style={{ boxShadow: `inset 3px 0 0 ${agentColor(a.season_id)}` }}
                  >
                    <td className="whitespace-nowrap py-2 pl-2 pr-3 font-semibold text-ink">
                      <span className="inline-flex items-center gap-1.5">
                        <AgentDot seasonId={a.season_id} size="h-2 w-2" />
                        {a.season_name}
                      </span>
                      <span className="block text-[11px] font-normal text-faint">
                        sezóna {a.season_number} · riziko {a.risk_appetite_label}
                      </span>
                    </td>
                    <td className="py-2 pr-3">
                      <AgentStatusPill season={a} size="sm" />
                    </td>
                    <td className="py-2 pr-3">
                      {providerLabel(a.preferred_provider)}
                      {a.preferred_model ? ` / ${a.preferred_model}` : ""}
                    </td>
                    <td className="py-2 pr-3">{strategyLabel(a.strategy)}</td>
                    <td className="whitespace-nowrap py-2 pr-3">
                      {fmtDay(a.started_at)} – {fmtDay(a.ends_at)}
                    </td>
                    <td className="py-2 pr-3">{fmtKc(a.equity_czk)}</td>
                    <td className={`py-2 pr-3 font-semibold ${Number(a.pnl_pct) >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
                      {fmtKc(a.pnl_czk)}
                      <span className="block text-[11px] font-normal">{a.pnl_pct} %</span>
                    </td>
                    <td className="py-2 pr-3">
                      {a.runs_live ?? "—"}
                      <span className="block text-[11px] text-faint">celkem {a.runs_total ?? "—"}</span>
                    </td>
                    <td className={`py-2 pr-3 ${(a.hard_fails ?? 0) > 0 ? "font-semibold text-rose-400" : ""}`}>
                      {a.hard_fails ?? "—"}
                    </td>
                    <td className="py-2 pr-3">
                      {fmtKc(a.model_cost_known_czk)}
                      {a.model_cost_unknown_calls ? (
                        <span className="block text-[11px] text-faint">
                          +{a.model_cost_unknown_calls} bez ceny
                        </span>
                      ) : null}
                    </td>
                    <td className="py-2 pr-3">{a.trades}</td>
                    <td className="py-2">{a.win_rate_pct ? `${a.win_rate_pct} %` : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          </>
        )}
        <h3 id="agents-add-heading" className="pt-2 text-sm font-semibold">Přidat konkurenčního agenta</h3>
        <form id="agents-add" onSubmit={handleClone} className="flex flex-wrap gap-2">
          <input
            value={cloneName}
            onChange={(e) => setCloneName(e.target.value)}
            placeholder="Název nového agenta (volitelné)"
            className="min-w-48 flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-200"
          />
          <CustomSelect
            ariaLabel="Poskytovatel modelu"
            value={cloneProvider}
            onChange={setCloneProvider}
            options={providerOptions}
          />
          <input
            value={cloneModel}
            onChange={(e) => setCloneModel(e.target.value)}
            placeholder="Model (volitelné)"
            className="w-44 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-200"
          />
          <CustomSelect
            ariaLabel="Rizikovost"
            value={cloneRisk}
            onChange={setCloneRisk}
            options={[
              { value: "auto", label: "Riziko: automaticky" },
              { value: "conservative", label: "Konzervativní" },
              { value: "balanced", label: "Vyvážená" },
              { value: "aggressive", label: "Agresivní" },
            ]}
          />
          <CustomSelect
            ariaLabel="Strategie agenta"
            value={cloneStrategy}
            onChange={setCloneStrategy}
            options={STRATEGY_OPTIONS.map((o) => ({
              value: o.value,
              label: `Strategie: ${o.label}`,
            }))}
          />
          <button
            disabled={busy}
            className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-2 text-xs font-medium text-emerald-300 hover:bg-emerald-500/25"
          >
            <Plus className="h-3.5 w-3.5" /> Přidat agenta
          </button>
        </form>
        <p className="text-[11px] text-slate-500">
          {STRATEGY_OPTIONS.find((o) => o.value === cloneStrategy)?.description} Nový agent
          dostane stejný rozpočet, délku, rozpočet na ztrátu i sledované tickery; liší se model,
          rizikovost a strategie.
        </p>
      </section>
      )}
      {section === "agents" && (
        <StrategyAttributionTable
          rows={activeSeason.strategy_attribution}
          title={`Výsledky podle strategie (${activeSeason.season_name})`}
        />
      )}
    </div>
  );
}

const CHANNEL_LABELS: Record<string, string> = {
  in_app: "V aplikaci",
  discord: "Discord",
  telegram: "Telegram",
  email: "E-mail",
};
const EVENT_LABELS: Record<string, string> = {
  trade: "Nákup / prodej",
  loss_budget: "Vyčerpání rozpočtu na ztrátu",
  run_failed: "Selhání běhu",
  daily_summary: "Denní souhrn jednou větou",
  anomaly: "Neobvyklé chování agenta",
  prompt_proposal: "Návrh úpravy promptu ke schválení",
};
const BENCHMARKS = ["VWCE.DE", "SXR8.DE", "EUNL.DE", "^GSPC", "^STOXX50E", "SPY", "QQQ"];

/** Notification channels/events + benchmark + agent model settings. */
export function ArenaSettingsExtras({
  activeSeason,
  setStatusMsg,
  onRefreshCore,
  section = "notifications",
  search = "",
}: {
  activeSeason: SeasonHud | null;
  setStatusMsg: (m: string) => void;
  onRefreshCore: () => Promise<void>;
  section?: string;
  search?: string;
}) {
  const q = search.trim().toLowerCase();
  const show = (key: string, keywords: string) =>
    q ? keywords.includes(q) : section === key;
  const [prefs, setPrefs] = useState<any>(null);
  const [benchmark, setBenchmark] = useState("");
  const [provider, setProvider] = useState("auto");
  const providerOptions = useProviderOptions();
  const [model, setModel] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    apiFetch<any>("/api/settings/notifications").then(setPrefs).catch(() => {});
  }, []);
  useEffect(() => {
    if (activeSeason) {
      setBenchmark(activeSeason.target_benchmark || "VWCE.DE");
      setProvider(activeSeason.preferred_provider || "auto");
      setModel(activeSeason.preferred_model || "");
    }
  }, [activeSeason?.season_id]);

  async function savePrefs(next: any) {
    setPrefs(next);
    try {
      const saved = await apiFetch<any>("/api/settings/notifications", {
        method: "PUT",
        body: JSON.stringify({ channels: next.channels, events: next.events }),
      });
      setPrefs(saved);
    } catch (err: any) {
      setStatusMsg(err.message);
    }
  }

  async function handleTest() {
    setBusy(true);
    try {
      const res = await apiFetch<any>("/api/settings/notifications/test", { method: "POST" });
      setStatusMsg(
        res.sent
          ? `Test odeslán kanály: ${res.channels.join(", ")}`
          : `Test neodeslán: ${res.reason}`
      );
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleBenchmark() {
    if (!activeSeason) return;
    setBusy(true);
    try {
      await apiFetch(`/api/seasons/${activeSeason.season_id}/benchmark`, {
        method: "PATCH",
        body: JSON.stringify({ yf_ticker: benchmark }),
      });
      await onRefreshCore();
      setStatusMsg(`Benchmark nastaven na ${benchmark}.`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleAgentSettings() {
    if (!activeSeason) return;
    setBusy(true);
    try {
      await apiFetch(`/api/seasons/${activeSeason.season_id}/agent-settings`, {
        method: "PATCH",
        body: JSON.stringify({ preferred_provider: provider, preferred_model: model }),
      });
      await onRefreshCore();
      setStatusMsg("Model agenta uložen.");
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  const toggle = (group: "channels" | "events", key: string) => {
    if (!prefs) return;
    savePrefs({ ...prefs, [group]: { ...prefs[group], [key]: !prefs[group][key] } });
  };

  return (
    <div className="space-y-6">
      {show("notifications", "upozornění notifikace discord telegram e-mail kanály události") && (
      <section className="ow-card space-y-3 border border-line bg-surface">
        <h2 className="text-sm font-semibold">Upozornění</h2>
        {prefs ? (
          <>
            <div className="flex flex-wrap gap-4 text-xs text-slate-300">
              {Object.keys(CHANNEL_LABELS).map((k) => (
                <label key={k} className="inline-flex items-center gap-1.5">
                  <input type="checkbox" checked={!!prefs.channels[k]}
                         onChange={() => toggle("channels", k)} />
                  {CHANNEL_LABELS[k]}
                </label>
              ))}
            </div>
            <div className="flex flex-wrap gap-4 text-xs text-slate-300">
              {Object.keys(EVENT_LABELS).map((k) => (
                <label key={k} className="inline-flex items-center gap-1.5">
                  <input type="checkbox" checked={!!prefs.events[k]}
                         onChange={() => toggle("events", k)} />
                  {EVENT_LABELS[k]}
                </label>
              ))}
            </div>
            {!prefs.email_available && (
              <p className="text-[11px] text-amber-300">{prefs.email_unavailable_reason}</p>
            )}
            <button onClick={handleTest} disabled={busy}
              className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800">
              Odeslat testovací upozornění
            </button>
          </>
        ) : (
          <p className="text-xs text-slate-400">Načítám nastavení upozornění…</p>
        )}
      </section>
      )}

      {activeSeason && (show("benchmark", "benchmark index etf srovnání vwce") || show("model", "model poskytovatel agy anthropic openrouter nvidia groq z.ai openai gemini mistral deepseek xai together fireworks cerebras ollama lm studio vlastní")) && (
        <section className="ow-card space-y-3 border border-line bg-surface">
          <h2 className="text-sm font-semibold">
            {show("benchmark", "benchmark index etf srovnání vwce") && !show("model", "model poskytovatel agy anthropic openrouter nvidia groq z.ai openai gemini mistral deepseek xai together fireworks cerebras ollama lm studio vlastní")
              ? "Benchmark"
              : "Model agenta"}
          </h2>
          {show("benchmark", "benchmark index etf srovnání vwce") && (
          <div className="flex flex-wrap items-center gap-2">
            <CustomSelect
              ariaLabel="Benchmark ETF"
              value={BENCHMARKS.includes(benchmark) ? benchmark : "VWCE.DE"}
              onChange={setBenchmark}
              options={BENCHMARKS.map((b) => ({ value: b, label: b }))}
            />
            <input value={benchmark} onChange={(e) => setBenchmark(e.target.value)}
              placeholder="Vlastní yf ticker"
              className="w-36 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-200" />
            <button onClick={handleBenchmark} disabled={busy}
              className="rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-2 text-xs text-emerald-300">
              Uložit benchmark
            </button>
          </div>
          )}
          {show("model", "model poskytovatel agy anthropic openrouter nvidia groq z.ai openai gemini mistral deepseek xai together fireworks cerebras ollama lm studio vlastní") && (
          <div className="flex flex-wrap items-center gap-2">
            <CustomSelect
              ariaLabel="Poskytovatel modelu"
              value={provider}
              onChange={setProvider}
              options={providerOptions}
            />
            <input value={model} onChange={(e) => setModel(e.target.value)}
              placeholder="Konkrétní model (volitelné)"
              className="w-56 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-200" />
            <button onClick={handleAgentSettings} disabled={busy}
              className="rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-2 text-xs text-emerald-300">
              Uložit model
            </button>
          </div>
          )}
        </section>
      )}
    </div>
  );
}
