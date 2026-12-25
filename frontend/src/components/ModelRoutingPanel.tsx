import React, { useEffect, useState } from "react";
import { ExternalLink, KeyRound, Route, Trash2 } from "lucide-react";
import {
  apiFetch,
  confirmAction,
  ModelAssignment,
  ModelRouting,
  providerLabel,
} from "../api/client";
import { Badge, CustomSelect, HelpTip } from "./ui";

/*
 * Nastavení → Model: per-action model routing + API keys for the extra
 * providers (NVIDIA / Groq / z.ai).
 *
 * Contract:
 *   GET/PUT /api/settings/model-routing
 *     { assignments: {decision|devil_advocate|diary_narrative|post_mortem:
 *         {primary:{provider,model}, fallback:{provider,model}}},
 *       global_fallback: {provider, model},
 *       actions: [{id, label_cs, recommendation_cs, recommended_providers}],
 *       providers: [{id, label, default_model, key_url, configured}] }
 *   Provider values: auto/agy/anthropic/openrouter/nvidia/groq/zai.
 *   Credentials: POST /api/settings/credentials {provider, payload:{api_key, model?}}
 */

const ACTION_FALLBACK: ModelRouting["actions"] = [
  { id: "decision", label_cs: "Rozhodnutí agenta", recommendation_cs: "", recommended_providers: [] },
  { id: "devil_advocate", label_cs: "Devil's Advocate", recommendation_cs: "", recommended_providers: [] },
  { id: "diary_narrative", label_cs: "Deník", recommendation_cs: "", recommended_providers: [] },
  { id: "post_mortem", label_cs: "Post-mortem", recommendation_cs: "", recommended_providers: [] },
];

/** Key cards stay usable even if the routing endpoint is not up yet. */
const KEY_PROVIDERS_FALLBACK: ModelRouting["providers"] = [
  { id: "nvidia", label: "NVIDIA", default_model: "", key_url: "https://build.nvidia.com/", configured: false },
  { id: "groq", label: "Groq", default_model: "", key_url: "https://console.groq.com/keys", configured: false },
  { id: "zai", label: "z.ai", default_model: "", key_url: "https://z.ai/manage-apikey/apikey-list", configured: false },
];
const KEY_PROVIDER_IDS = KEY_PROVIDERS_FALLBACK.map((p) => p.id);
const ALL_PROVIDER_IDS = ["auto", "agy", "anthropic", "openrouter", "nvidia", "groq", "zai"];

// Backend shape is nested {primary, fallback}; the form edits it flat.
const flattenAssignment = (raw: any): ModelAssignment => ({
  provider: raw?.primary?.provider || raw?.provider || "auto",
  model: raw?.primary?.model || raw?.model || "",
  fallback_provider: raw?.fallback?.provider || raw?.fallback_provider || "auto",
  fallback_model: raw?.fallback?.model || raw?.fallback_model || "",
});
const nestAssignments = (flat: Record<string, ModelAssignment>) =>
  Object.fromEntries(
    Object.entries(flat).map(([id, a]) => [
      id,
      {
        primary: { provider: a.provider, model: a.model },
        fallback: { provider: a.fallback_provider, model: a.fallback_model },
      },
    ]),
  );

const emptyAssignment = (): ModelAssignment => ({
  provider: "auto",
  model: "",
  fallback_provider: "auto",
  fallback_model: "",
});

const inputCls =
  "w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-200";

export function ModelRoutingPanel({ setStatusMsg }: { setStatusMsg: (m: string) => void }) {
  const [routing, setRouting] = useState<ModelRouting | null>(null);
  const [loadError, setLoadError] = useState("");
  const [assignments, setAssignments] = useState<Record<string, ModelAssignment>>({});
  const [globalFallback, setGlobalFallback] = useState({ provider: "auto", model: "" });
  const [credStatus, setCredStatus] = useState<
    Record<string, { configured: boolean; updated_at: string | null }>
  >({});
  const [keyInputs, setKeyInputs] = useState<Record<string, { apiKey: string; model: string }>>({});
  const [busy, setBusy] = useState(false);

  async function load() {
    try {
      const data = await apiFetch<ModelRouting>("/api/settings/model-routing");
      setRouting(data);
      setLoadError("");
      const next: Record<string, ModelAssignment> = {};
      for (const a of data.actions?.length ? data.actions : ACTION_FALLBACK) {
        next[a.id] = flattenAssignment(data.assignments?.[a.id]);
      }
      setAssignments(next);
      setGlobalFallback({
        provider: data.global_fallback?.provider || "auto",
        model: data.global_fallback?.model || "",
      });
    } catch (err: any) {
      setLoadError(err.message || "Nepodařilo se načíst směrování modelů.");
    }
    try {
      setCredStatus(await apiFetch("/api/settings/credentials/status"));
    } catch {
      /* status badges are best-effort */
    }
  }

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const providers = routing?.providers?.length ? routing.providers : KEY_PROVIDERS_FALLBACK;
  const providerById = new Map(providers.map((p) => [p.id, p]));
  const providerOptions = ALL_PROVIDER_IDS.map((id) => {
    const p = providerById.get(id);
    const label = id === "auto" ? "Automaticky" : p?.label || providerLabel(id);
    const configured = p ? p.configured : credStatus[id]?.configured;
    return {
      value: id,
      label: id !== "auto" && configured === false ? `${label} (bez klíče)` : label,
    };
  });
  const modelPlaceholder = (provider: string) =>
    providerById.get(provider)?.default_model
      ? `Výchozí: ${providerById.get(provider)!.default_model}`
      : "Model (volitelné)";

  function patchAssignment(id: string, patch: Partial<ModelAssignment>) {
    setAssignments((prev) => ({ ...prev, [id]: { ...emptyAssignment(), ...prev[id], ...patch } }));
  }

  async function handleSaveRouting(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const saved = await apiFetch<ModelRouting>("/api/settings/model-routing", {
        method: "PUT",
        body: JSON.stringify({ assignments: nestAssignments(assignments), global_fallback: globalFallback }),
      });
      if (saved?.assignments) {
        setRouting(saved);
        const next: Record<string, ModelAssignment> = {};
        for (const a of saved.actions?.length ? saved.actions : ACTION_FALLBACK) {
          next[a.id] = flattenAssignment(saved.assignments[a.id]);
        }
        setAssignments(next);
        setGlobalFallback({
          provider: saved.global_fallback?.provider || "auto",
          model: saved.global_fallback?.model || "",
        });
      }
      setStatusMsg("Směrování modelů uloženo.");
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveKey(provider: string) {
    const input = keyInputs[provider];
    if (!input?.apiKey.trim()) return;
    setBusy(true);
    try {
      const payload: Record<string, string> = { api_key: input.apiKey.trim() };
      if (input.model.trim()) payload.model = input.model.trim();
      await apiFetch("/api/settings/credentials", {
        method: "POST",
        body: JSON.stringify({ provider, payload }),
      });
      setKeyInputs((prev) => ({ ...prev, [provider]: { apiKey: "", model: input.model } }));
      await load();
      setStatusMsg(`Šifrovaný klíč pro '${providerLabel(provider)}' uložen.`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleDeleteKey(provider: string) {
    if (!confirmAction(`Smazat uložený klíč pro '${providerLabel(provider)}'?`)) return;
    setBusy(true);
    try {
      await apiFetch(`/api/settings/credentials/${provider}`, { method: "DELETE" });
      await load();
      setStatusMsg(`Klíč pro '${providerLabel(provider)}' smazán.`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  const actions = routing?.actions?.length ? routing.actions : ACTION_FALLBACK;
  const keyProviders = KEY_PROVIDER_IDS.map(
    (id) => providerById.get(id) || KEY_PROVIDERS_FALLBACK.find((p) => p.id === id)!
  );

  return (
    <div className="space-y-6">
      {/* API keys for the extra providers */}
      <section className="ow-card space-y-4 border border-line bg-surface">
        <h2 className="flex items-center gap-2 text-sm font-semibold">
          <KeyRound className="h-4 w-4 text-emerald-400" /> Klíče NVIDIA / Groq / z.ai
          <HelpTip text="Klíč se uloží zašifrovaně. Model je volitelný — prázdný znamená výchozí model poskytovatele." />
        </h2>
        <div className="grid grid-cols-1 gap-3 lg:grid-cols-3">
          {keyProviders.map((p) => {
            const configured = credStatus[p.id]?.configured ?? p.configured;
            const input = keyInputs[p.id] || { apiKey: "", model: "" };
            return (
              <div key={p.id} className="space-y-2 rounded-xl border border-line bg-inset p-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold">{p.label}</span>
                  <span className="flex items-center gap-1.5">
                    <Badge tone={configured ? "positive" : "neutral"}>
                      {configured ? "klíč uložen" : "bez klíče"}
                    </Badge>
                    {configured && (
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => handleDeleteKey(p.id)}
                        className="text-slate-400 hover:text-rose-300"
                        title={`Smazat klíč pro ${p.label}`}
                        aria-label={`Smazat klíč pro ${p.label}`}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </span>
                </div>
                {p.key_url && (
                  <a
                    href={p.key_url}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1 text-[11px] text-emerald-400 underline"
                  >
                    Kde vzít klíč <ExternalLink className="h-3 w-3" />
                  </a>
                )}
                <input
                  type="password"
                  value={input.apiKey}
                  onChange={(e) =>
                    setKeyInputs((prev) => ({ ...prev, [p.id]: { ...input, apiKey: e.target.value } }))
                  }
                  placeholder="API klíč"
                  aria-label={`API klíč ${p.label}`}
                  className={inputCls}
                />
                <input
                  value={input.model}
                  onChange={(e) =>
                    setKeyInputs((prev) => ({ ...prev, [p.id]: { ...input, model: e.target.value } }))
                  }
                  placeholder={p.default_model ? `Model (výchozí: ${p.default_model})` : "Model (volitelné)"}
                  aria-label={`Model ${p.label}`}
                  className={inputCls}
                />
                <button
                  type="button"
                  disabled={busy || !input.apiKey.trim()}
                  onClick={() => handleSaveKey(p.id)}
                  className="w-full rounded-lg border border-slate-600 bg-slate-800 py-2 text-xs font-semibold hover:bg-slate-700 disabled:opacity-50"
                >
                  Uložit klíč
                </button>
              </div>
            );
          })}
        </div>
      </section>

      {/* Per-action routing */}
      <form onSubmit={handleSaveRouting} className="ow-card space-y-4 border border-line bg-surface">
        <h2 className="flex items-center gap-2 text-sm font-semibold">
          <Route className="h-4 w-4 text-sky-400" /> Který model na co
          <HelpTip text="Každá akce může běžet na jiném modelu. Když primární poskytovatel selže, použije se záloha akce, pak globální záloha. „Automaticky“ nechává výběr na aréně." />
        </h2>
        {loadError ? (
          <div className="space-y-2 text-xs">
            <p className="text-amber-300">Směrování se nepodařilo načíst: {loadError}</p>
            <button
              type="button"
              onClick={load}
              className="rounded-lg border border-slate-700 px-3 py-1.5 text-slate-300 hover:bg-slate-800"
            >
              Zkusit znovu
            </button>
          </div>
        ) : !routing ? (
          <p className="text-xs text-muted">Načítám směrování modelů…</p>
        ) : (
          <>
            <div className="space-y-3">
              {actions.map((a) => {
                const cur = assignments[a.id] || emptyAssignment();
                return (
                  <div key={a.id} className="space-y-2 rounded-xl border border-line bg-inset p-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-xs font-semibold">{a.label_cs}</span>
                      {(a.recommended_providers || []).map((id) => (
                        <Badge key={id} tone="accent">
                          doporučeno: {providerLabel(id)}
                        </Badge>
                      ))}
                    </div>
                    {a.recommendation_cs && (
                      <p className="text-[11px] leading-relaxed text-muted">{a.recommendation_cs}</p>
                    )}
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-4">
                      <label className="block text-xs">
                        <span className="text-slate-400">Primární</span>
                        <CustomSelect
                          ariaLabel={`${a.label_cs}: primární poskytovatel`}
                          className="mt-1 w-full"
                          value={cur.provider}
                          onChange={(v) => patchAssignment(a.id, { provider: v })}
                          options={providerOptions}
                        />
                      </label>
                      <label className="block text-xs">
                        <span className="text-slate-400">Model</span>
                        <input
                          value={cur.model}
                          onChange={(e) => patchAssignment(a.id, { model: e.target.value })}
                          placeholder={modelPlaceholder(cur.provider)}
                          aria-label={`${a.label_cs}: primární model`}
                          className={`mt-1 ${inputCls}`}
                        />
                      </label>
                      <label className="block text-xs">
                        <span className="text-slate-400">Záloha</span>
                        <CustomSelect
                          ariaLabel={`${a.label_cs}: záložní poskytovatel`}
                          className="mt-1 w-full"
                          value={cur.fallback_provider}
                          onChange={(v) => patchAssignment(a.id, { fallback_provider: v })}
                          options={providerOptions}
                        />
                      </label>
                      <label className="block text-xs">
                        <span className="text-slate-400">Model zálohy</span>
                        <input
                          value={cur.fallback_model}
                          onChange={(e) => patchAssignment(a.id, { fallback_model: e.target.value })}
                          placeholder={modelPlaceholder(cur.fallback_provider)}
                          aria-label={`${a.label_cs}: model zálohy`}
                          className={`mt-1 ${inputCls}`}
                        />
                      </label>
                    </div>
                  </div>
                );
              })}
            </div>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <label className="block text-xs">
                <span className="text-slate-400">Globální záloha (když selže vše ostatní)</span>
                <CustomSelect
                  ariaLabel="Globální záložní poskytovatel"
                  className="mt-1 w-full"
                  value={globalFallback.provider}
                  onChange={(v) => setGlobalFallback((g) => ({ ...g, provider: v }))}
                  options={providerOptions}
                />
              </label>
              <label className="block text-xs">
                <span className="text-slate-400">Model globální zálohy</span>
                <input
                  value={globalFallback.model}
                  onChange={(e) => setGlobalFallback((g) => ({ ...g, model: e.target.value }))}
                  placeholder={modelPlaceholder(globalFallback.provider)}
                  aria-label="Model globální zálohy"
                  className={`mt-1 ${inputCls}`}
                />
              </label>
            </div>
            <button
              type="submit"
              disabled={busy}
              className="w-full rounded-lg bg-emerald-500 py-2 text-xs font-semibold text-slate-950 transition hover:bg-emerald-400 disabled:opacity-50"
            >
              Uložit směrování modelů
            </button>
          </>
        )}
      </form>
    </div>
  );
}
