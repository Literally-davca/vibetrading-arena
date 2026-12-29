import React, { useEffect, useState } from "react";
import { Download, Flag } from "lucide-react";
import { apiFetch } from "../api/client";

const SECTIONS: Array<[string, string]> = [
  ["what_worked", "Co se povedlo"],
  ["mistakes", "Co agent udělal špatně"],
  ["missed_opportunities", "Promarněné příležitosti / co zlepšit"],
  ["system_problems", "Systémové problémy"],
  ["prompt_recommendations", "Doporučení pro systémové prompty"],
  ["system_recommendations", "Doporučení pro systém"],
];

export function FinalEvaluationPanel({ seasonId }: { seasonId: string }) {
  const [data, setData] = useState<any>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let alive = true;
    apiFetch<any>(`/api/seasons/${seasonId}/final-evaluation`)
      .then((res) => alive && setData(res))
      .catch((err: any) => alive && setError(err.message));
    return () => {
      alive = false;
    };
  }, [seasonId]);

  if (error) return <p className="text-xs text-rose-300">{error}</p>;
  const evaluation = data?.evaluation;
  if (!evaluation) {
    return (
      <section className="ow-card border border-line bg-surface p-4">
        <h2 className="flex items-center gap-1.5 text-sm font-semibold">
          <Flag className="h-4 w-4" /> Závěrečné vyhodnocení agenta
        </h2>
        <p className="mt-1 text-xs text-muted">
          Zatím neexistuje. Vznikne při předčasném ukončení agenta tlačítkem
          na Přehledu, nebo automaticky na konci období.
        </p>
      </section>
    );
  }

  const m = evaluation.metrics || {};
  const r = evaluation.report || {};
  const runs = m.runs || {};
  const theses = m.theses || {};
  const orders = m.orders || {};
  const stats: Array<[string, string]> = [
    ["Živé běhy", String(runs.live ?? 0)],
    ["Hard faily", String(runs.hard_fail ?? 0)],
    ["Odložené běhy", String(runs.deferred ?? 0)],
    ["Teze", String(theses.total ?? 0)],
    ["TP / SL", `${theses.outcomes?.TP ?? 0} / ${theses.outcomes?.SL ?? 0}`],
    [
      "Prům. výnos tezí",
      theses.avg_return_pct != null ? `${theses.avg_return_pct} %` : "—",
    ],
    [
      "Alpha vs benchmark",
      theses.avg_alpha_pct != null ? `${theses.avg_alpha_pct} %` : "—",
    ],
    ["Objednávky", String(orders.total ?? 0)],
    [
      "Plánované kontroly",
      `${m.wakeups?.total ?? 0} (zrušeno ${m.wakeups?.cancelled ?? 0})`,
    ],
    ["FX poplatky", `${orders.fx_fees_czk ?? 0} Kč`],
    [
      "Brier (kalibrace)",
      theses.avg_brier != null
        ? `${theses.avg_brier} (${theses.brier_count ?? 0} tezí)`
        : "—",
    ],
    ["Otevřené pozice", String((m.open_positions || []).length)],
    [
      "Cena běhů modelů",
      m.model_costs ? `${m.model_costs.known_cost_czk} Kč` : "—",
    ],
    [
      "Čistý výsledek po ceně běhů",
      m.economy?.net_after_model_cost_czk != null
        ? `${m.economy.net_after_model_cost_czk} Kč`
        : "—",
    ],
    [
      "Nejlepší prompt (z dat)",
      m.best_prompt ? m.best_prompt.version_tag : "—",
    ],
  ];

  return (
    <section className="ow-card space-y-4 border border-line bg-surface p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="flex items-center gap-1.5 text-sm font-semibold">
          <Flag className="h-4 w-4" /> Závěrečné vyhodnocení agenta
        </h2>
        <span className="rounded-full border border-line bg-chip px-2 py-0.5 text-[11px] text-muted">
          {evaluation.trigger === "early" ? "předčasné ukončení" : "konec období"}
          {evaluation.created_at &&
            ` · ${new Date(evaluation.created_at).toLocaleString("cs-CZ")}`}
        </span>
        <span className="ml-auto flex gap-1.5">
          <a
            href={`/api/seasons/${seasonId}/final-evaluation/export?format=md`}
            className="inline-flex items-center gap-1 rounded-lg border border-line bg-chip px-2.5 py-1.5 text-xs"
          >
            <Download className="h-3.5 w-3.5" /> Markdown
          </a>
          <a
            href={`/api/seasons/${seasonId}/final-evaluation/export?format=json`}
            className="inline-flex items-center gap-1 rounded-lg border border-line bg-chip px-2.5 py-1.5 text-xs"
          >
            <Download className="h-3.5 w-3.5" /> JSON
          </a>
        </span>
      </div>

      {evaluation.reason && (
        <p className="text-xs text-muted">Důvod ukončení: {evaluation.reason}</p>
      )}
      <p className="text-sm">{r.summary}</p>

      <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
        {stats.map(([label, value]) => (
          <div key={label} className="rounded-xl border border-line bg-inset px-3 py-2">
            <div className="text-[11px] text-muted">{label}</div>
            <div className="font-mono-num text-sm font-bold">{value}</div>
          </div>
        ))}
      </div>

      {SECTIONS.map(([key, heading]) => (
        <div key={key}>
          <h3 className="text-xs font-semibold uppercase tracking-wide text-muted">
            {heading}
          </h3>
          {(r[key] || []).length ? (
            <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
              {(r[key] as string[]).map((item, i) => (
                <li key={i}>{item}</li>
              ))}
            </ul>
          ) : (
            <p className="mt-1 text-xs text-faint">(nic)</p>
          )}
        </div>
      ))}

      {m.best_prompt && (
        <p className="text-xs text-muted">
          Nejlepší prompt podle dat:{" "}
          <span className="font-mono font-semibold">{m.best_prompt.version_tag}</span>{" "}
          (skóre {m.best_prompt.score}). {m.best_prompt.criteria_cs}{" "}
          {m.best_prompt.caveat_cs} Doporučení úprav promptu výše jsou jen
          návrh — platí až po tvém schválení v Přehledu.
        </p>
      )}
      {m.advisor?.invoked > 0 && (
        <p className="text-xs text-muted">
          Nestranný rádce vyvolán {m.advisor.invoked}× (rad{" "}
          {m.advisor.advised}, přeskočeno {m.advisor.skipped}), agent radu
          následoval {m.advisor.followed}× a ignoroval {m.advisor.ignored}×
          {m.advisor.ignored_without_reason
            ? `, z toho ${m.advisor.ignored_without_reason}× bez důvodu`
            : ""}
          . Cena rádce zvlášť: {m.advisor.cost_czk} Kč.{" "}
          {m.advisor.verdict_cs}
        </p>
      )}
      {m.model_costs?.calls > 0 && (
        <p className="text-xs text-muted">
          Cena běhů je samostatná položka reportu a z hotovosti se
          neodečítala: {m.model_costs.known_cost_czk} Kč za{" "}
          {m.model_costs.calls} volání
          {m.model_costs.free_calls
            ? `, z toho ${m.model_costs.free_calls} free`
            : ""}
          {m.model_costs.unknown_cost_calls
            ? `, ${m.model_costs.unknown_cost_calls} s neznámou cenou`
            : ""}
          . {m.economy?.reason_cs}
        </p>
      )}
      <p className="text-[11px] text-faint">
        {evaluation.model_error
          ? `Reflexe modelu nedostupná: ${evaluation.model_error}. Report stojí na deterministických datech.`
          : `Reflexe modelu: ${evaluation.provider}/${evaluation.model_used}, čísla z reálných běhů a obchodů.`}
      </p>
    </section>
  );
}
