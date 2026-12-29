import React, { useEffect, useState } from "react";
import { AlertTriangle, Coins, Scale, ScrollText } from "lucide-react";
import { apiFetch } from "../api/client";
import { HelpTip } from "./ui";

/*
 * Cena běhů modelů + historie promptů (patch 6).
 * GET /api/seasons/{id}/economy, GET /api/seasons/{id}/prompt-history,
 * POST .../prompt-proposals/{id}/approve|reject.
 * Cena je samostatná položka a cíl sezóny, neodečítá se z hotovosti.
 * Neznámá cena se ukazuje jako neznámá, nikdy jako nula.
 */

const fmtCzk = (v: unknown) =>
  v == null || v === ""
    ? "neznámá"
    : `${Number(v).toLocaleString("cs-CZ", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      })} Kč`;

export function AgentEconomyPanel({
  seasonId,
  setStatusMsg,
}: {
  seasonId: string;
  setStatusMsg?: (m: string) => void;
}) {
  const [economy, setEconomy] = useState<any>(null);
  const [history, setHistory] = useState<any>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");

  async function load() {
    try {
      const [econ, hist] = await Promise.all([
        apiFetch<any>(`/api/seasons/${seasonId}/economy`),
        apiFetch<any>(`/api/seasons/${seasonId}/prompt-history`),
      ]);
      setEconomy(econ);
      setHistory(hist);
      setError("");
    } catch (err: any) {
      setError(err.message || "Nepodařilo se načíst cenu běhů.");
    }
  }

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seasonId]);

  async function decide(proposalId: string, action: "approve" | "reject") {
    setBusy(proposalId);
    try {
      const res = await apiFetch<any>(
        `/api/seasons/${seasonId}/prompt-proposals/${proposalId}/${action}`,
        {
          method: "POST",
          body: JSON.stringify({ assign_to_season: true }),
        }
      );
      setStatusMsg?.(
        action === "approve"
          ? `Návrh schválen, vytvořena verze promptu ${res.version_tag} a přiřazena aréně.`
          : "Návrh promptu zamítnut."
      );
      await load();
    } catch (err: any) {
      setStatusMsg?.(err.message);
    } finally {
      setBusy("");
    }
  }

  if (error) return <p className="text-xs text-rose-300">{error}</p>;
  if (!economy) return <p className="text-xs text-muted">Načítám cenu běhů…</p>;

  const costs = economy.costs || {};
  const assessment = economy.assessment || {};
  const throttled = ["throttled", "throttled_hard"].includes(assessment.level);
  const stats: Array<[string, string]> = [
    ["Známá cena běhů", fmtCzk(costs.known_cost_czk)],
    ["Volání modelů", String(costs.calls ?? 0)],
    ["Free volání (0 Kč, omezená kvóta)", String(costs.free_calls ?? 0)],
    ["Volání s neznámou cenou", String(costs.unknown_cost_calls ?? 0)],
    ["Tokeny celkem", Number(costs.total_tokens ?? 0).toLocaleString("cs-CZ")],
    ["Zisk / ztráta sezóny", fmtCzk(economy.pnl_czk)],
    ["Čistý výsledek po ceně běhů", fmtCzk(assessment.net_after_model_cost_czk)],
    [
      "Pokrytí ceny běhů",
      assessment.coverage_ratio != null
        ? `${assessment.coverage_ratio}×`
        : costs.known_cost_czk === "0.00" && !costs.unknown_cost_calls
          ? "běhy nic nestály"
          : "nelze určit",
    ],
  ];
  const pending = (history?.proposals || []).filter(
    (p: any) => p.status === "pending"
  );
  const decided = (history?.proposals || []).filter(
    (p: any) => p.status !== "pending"
  );

  return (
    <div className="space-y-6">
      <section className="ow-card space-y-3 border border-line bg-surface p-4">
        <h2 className="flex items-center gap-1.5 text-sm font-semibold">
          <Coins className="h-4 w-4" /> Cena běhů modelů a cíl sezóny
          <HelpTip text="Cena běhů je samostatná položka reportu a cíl v rámci rozpočtu sezóny: vydělat víc, než běhy stojí. Z hotovosti arény se neodečítá. Free modely stojí 0, ale mají omezené kvóty. Když cenu provider nevrací a nemáš zadaný jeho ceník v Nastavení → Model, je cena neznámá — ne nula." />
        </h2>
        {economy.daily_summary_sentence && (
          <p className="rounded-lg border border-line bg-inset px-3 py-2 text-sm">
            {economy.daily_summary_sentence}
          </p>
        )}
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {stats.map(([label, value]) => (
            <div key={label} className="rounded-xl border border-line bg-inset px-3 py-2">
              <div className="text-[11px] text-muted">{label}</div>
              <div className="font-mono-num text-sm font-bold">{value}</div>
            </div>
          ))}
        </div>
        <p className={`text-xs ${throttled ? "text-amber-300" : "text-muted"}`}>
          {assessment.reason_cs}
        </p>
        {(costs.by_provider || []).length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs font-mono-num">
              <thead className="border-b border-line text-faint">
                <tr>
                  <th className="py-2 pr-3">Provider</th>
                  <th className="py-2 pr-3">Volání</th>
                  <th className="py-2 pr-3">Známá cena</th>
                  <th className="py-2 pr-3">Free</th>
                  <th className="py-2 pr-3">Neznámá cena</th>
                  <th className="py-2">Tokeny</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line">
                {costs.by_provider.map((row: any) => (
                  <tr key={row.key}>
                    <td className="py-2 pr-3 font-semibold">{row.key}</td>
                    <td className="py-2 pr-3">{row.calls}</td>
                    <td className="py-2 pr-3">{fmtCzk(row.known_cost_czk)}</td>
                    <td className="py-2 pr-3">{row.free_calls}</td>
                    <td className="py-2 pr-3">{row.unknown_calls}</td>
                    <td className="py-2">
                      {Number(row.total_tokens).toLocaleString("cs-CZ")}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {(economy.anomalies || []).length > 0 && (
          <div className="space-y-1.5">
            <h3 className="flex items-center gap-1 text-xs font-semibold uppercase tracking-wide text-muted">
              <AlertTriangle className="h-3.5 w-3.5" /> Neobvyklé chování agenta
            </h3>
            {economy.anomalies.map((a: any) => (
              <p
                key={a.code}
                className={`rounded-lg border px-3 py-2 text-xs ${
                  a.severity === "warning"
                    ? "border-amber-500/40 text-amber-200"
                    : "border-line text-muted"
                }`}
              >
                <span className="font-semibold">{a.title_cs}:</span> {a.detail_cs}
              </p>
            ))}
          </div>
        )}
      </section>

      <section className="ow-card space-y-3 border border-line bg-surface p-4">
        <h2 className="flex items-center gap-1.5 text-sm font-semibold">
          <Scale className="h-4 w-4" /> Nestranný rádce
          <HelpTip text="Druhý názor, který si agent může dobrovolně vyvolat nejvýš jednou za běh. Vždy jiný model než agent, stejná tržní data, ale bez agentova zdůvodnění. Jen radí — neobchoduje ani nemění nastavení, rozhodnutí je na agentovi. Ignorování rady se zapisuje s důvodem. Model rádce nastavíš v Nastavení → Model → Směrování modelů (akce Nestranný rádce)." />
        </h2>
        {economy.advisor?.invoked ? (
          <div className="space-y-2 text-xs text-muted">
            <p>
              Vyvolán {economy.advisor.invoked}×, rad{" "}
              {economy.advisor.advised}, přeskočeno{" "}
              {economy.advisor.skipped} (jiný model nedostupný). Agent radu
              následoval {economy.advisor.followed}×, ignoroval{" "}
              {economy.advisor.ignored}×
              {economy.advisor.ignored_without_reason
                ? ` (z toho ${economy.advisor.ignored_without_reason}× bez důvodu)`
                : ""}
              . Cena rádce zvlášť v ceně běhu:{" "}
              {economy.advisor.cost_czk != null
                ? `${economy.advisor.cost_czk} Kč`
                : "neznámá"}
              {economy.advisor.unknown_cost_calls
                ? `, ${economy.advisor.unknown_cost_calls} volání s neznámou cenou`
                : ""}
              .
            </p>
            {(economy.advisor.records || []).slice(-5).reverse().map((r: any) => (
              <p key={r.run_id} className="rounded-lg border border-line px-3 py-2">
                {r.status === "skipped"
                  ? `Přeskočen: ${r.reason}`
                  : `${r.provider}/${r.model}: ${r.stance} (jistota ${Math.round(Number(r.confidence || 0) * 100)} %) ${r.recommendation || r.reason} — ${r.followed ? "agent následoval" : "agent ignoroval"}${r.follow_reason ? `: ${r.follow_reason}` : r.followed ? "" : " bez důvodu"}`}
              </p>
            ))}
          </div>
        ) : (
          <p className="text-xs text-muted">
            Agent si rádce zatím nevyvolal. Může, nemusí — nejvýš jednou za
            běh, vždy jiný model než agent.
          </p>
        )}
      </section>

      <section className="ow-card space-y-3 border border-line bg-surface p-4">
        <h2 className="flex items-center gap-1.5 text-sm font-semibold">
          <ScrollText className="h-4 w-4" /> Historie promptů a jejich vliv
          <HelpTip text="Každá verze promptu a její výsledky z dat: výnos a alpha tezí, úspěšnost, kalibrace jistoty, spolehlivost běhů a hard faily. Nejlepší prompt určuje kód z těchto kritérií, ne agent. Úpravu promptu agent jen navrhuje — platí až po tvém schválení." />
        </h2>
        {history?.best_prompt && (
          <p className="text-xs text-muted">
            Nejlepší prompt podle dat:{" "}
            <span className="font-mono font-semibold text-emerald-300">
              {history.best_prompt.version_tag}
            </span>{" "}
            (skóre {history.best_prompt.score},{" "}
            {history.best_prompt.live_runs} živých běhů).{" "}
            {history.best_prompt.caveat_cs}
          </p>
        )}
        {(history?.performance || []).length > 0 ? (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs font-mono-num">
              <thead className="border-b border-line text-faint">
                <tr>
                  <th className="py-2 pr-3">Verze</th>
                  <th className="py-2 pr-3">Běhy</th>
                  <th className="py-2 pr-3">Hard faily</th>
                  <th className="py-2 pr-3">Teze / provedené</th>
                  <th className="py-2 pr-3">Prům. výnos</th>
                  <th className="py-2 pr-3">Alpha</th>
                  <th className="py-2 pr-3">Úspěšnost</th>
                  <th className="py-2">Skóre</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line">
                {history.performance.map((row: any) => (
                  <tr key={row.version_tag}>
                    <td className="py-2 pr-3 font-semibold">
                      {row.version_tag}
                      {row.version_tag === history.current_version_tag
                        ? " (aktuální)"
                        : ""}
                    </td>
                    <td className="py-2 pr-3">{row.live_runs}</td>
                    <td className="py-2 pr-3">{row.hard_fails}</td>
                    <td className="py-2 pr-3">
                      {row.theses} / {row.executed}
                    </td>
                    <td className="py-2 pr-3">
                      {row.avg_return_pct != null ? `${row.avg_return_pct} %` : "—"}
                    </td>
                    <td className="py-2 pr-3">
                      {row.avg_alpha_pct != null ? `${row.avg_alpha_pct} %` : "—"}
                    </td>
                    <td className="py-2 pr-3">
                      {row.win_rate_pct != null ? `${row.win_rate_pct} %` : "—"}
                    </td>
                    <td className="py-2">{row.score}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="text-xs text-muted">
            Zatím žádný živý běh, takže vliv verzí promptu nelze hodnotit.
          </p>
        )}

        {pending.length > 0 && (
          <div className="space-y-2">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-muted">
              Návrhy úprav promptu ke schválení
            </h3>
            {pending.map((p: any) => (
              <div key={p.id} className="rounded-xl border border-amber-500/40 bg-inset px-3 py-2.5 text-xs space-y-1.5">
                <div className="font-semibold">{p.title}</div>
                <p className="text-muted">
                  Zdroj: {p.source === "final_evaluation" ? "závěrečné vyhodnocení" : "běh agenta"}
                  {p.parent_version_tag ? ` · vychází z ${p.parent_version_tag}` : ""}
                </p>
                {p.reason && <p>Důvod: {p.reason}</p>}
                {p.suggested_change && (
                  <pre className="whitespace-pre-wrap rounded bg-slate-950/60 px-2 py-1.5 text-[11px]">
                    {p.suggested_change}
                  </pre>
                )}
                {p.proposed_system_prompt && (
                  <details>
                    <summary className="cursor-pointer text-muted">
                      Navržený celý systémový prompt
                    </summary>
                    <pre className="mt-1 max-h-64 overflow-auto whitespace-pre-wrap rounded bg-slate-950/60 px-2 py-1.5 text-[11px]">
                      {p.proposed_system_prompt}
                    </pre>
                  </details>
                )}
                <div className="flex gap-2 pt-1">
                  <button
                    disabled={!!busy}
                    onClick={() => decide(p.id, "approve")}
                    className="rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 font-semibold text-emerald-300 hover:bg-emerald-500/25 disabled:opacity-50"
                  >
                    Schválit a přiřadit aréně
                  </button>
                  <button
                    disabled={!!busy}
                    onClick={() => decide(p.id, "reject")}
                    className="rounded-lg border border-line bg-chip px-3 py-1.5 hover:bg-inset disabled:opacity-50"
                  >
                    Zamítnout
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
        {decided.length > 0 && (
          <p className="text-[11px] text-faint">
            Rozhodnuté návrhy:{" "}
            {decided
              .map(
                (p: any) =>
                  `${p.title} — ${p.status === "approved" ? `schváleno (${p.resulting_version_tag})` : "zamítnuto"}`
              )
              .join("; ")}
          </p>
        )}
      </section>
    </div>
  );
}
