import React, { useEffect, useState } from "react";
import { ExternalLink, KeyRound, Plus, Route, Trash2 } from "lucide-react";
import {
  apiFetch,
  confirmAction,
  ModelAssignment,
  ModelRouting,
  providerLabel,
} from "../api/client";
import { Badge, CustomSelect, HelpTip } from "./ui";

/*
 * Nastavení → Model: poskytovatelé (přednastavení, lokální, vlastní),
 * seznam modelů z API, test připojení a směrování akcí na modely.
 *
 * Contract:
 *   GET/PUT /api/settings/model-routing
 *     { assignments, global_fallback, actions,
 *       providers: [{id, label, kind, default_model, key_url, base_url,
 *                    model, configured}] }
 *   POST /api/settings/credentials {provider, payload}
 *   POST/PUT /api/settings/model-providers/custom[/{id}]
 *   POST /api/settings/model-providers/models {provider, ...form}
 *   POST /api/settings/model-providers/test {provider, ...form}
 * Klíč se nikdy nevrací z API; prázdné pole klíče při úpravě znamená
 * „nechat uložený“ (u vlastních providerů) resp. nic neukládat.
 */

type Provider = ModelRouting["providers"][number];
type ProviderInput = { label: string; baseUrl: string; apiKey: string; model: string; priceIn: string; priceOut: string };

const ACTION_FALLBACK: ModelRouting["actions"] = [
  { id: "decision", label_cs: "Rozhodnutí agenta", recommendation_cs: "", recommended_providers: [] },
  { id: "devil_advocate", label_cs: "Devil's Advocate", recommendation_cs: "", recommended_providers: [] },
  { id: "advisor", label_cs: "Nestranný rádce", recommendation_cs: "Druhý názor na jiném modelu než agent; jen radí, rozhodnutí je na agentovi.", recommended_providers: [] },
  { id: "diary_narrative", label_cs: "Deník", recommendation_cs: "", recommended_providers: [] },
  { id: "post_mortem", label_cs: "Post-mortem", recommendation_cs: "", recommended_providers: [] },
];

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
const btnCls =
  "rounded-lg border border-slate-600 bg-slate-800 px-2 py-2 text-xs font-semibold hover:bg-slate-700 disabled:opacity-50";

export function ModelRoutingPanel({ setStatusMsg }: { setStatusMsg: (m: string) => void }) {
  const [routing, setRouting] = useState<ModelRouting | null>(null);
  const [loadError, setLoadError] = useState("");
  const [assignments, setAssignments] = useState<Record<string, ModelAssignment>>({});
  const [globalFallback, setGlobalFallback] = useState({ provider: "auto", model: "" });
  const [inputs, setInputs] = useState<Record<string, ProviderInput>>({});
  const [models, setModels] = useState<Record<string, string[]>>({});
  const [probeMsg, setProbeMsg] = useState<Record<string, string>>({});
  const [newCustom, setNewCustom] = useState<ProviderInput>({
    label: "",
    baseUrl: "",
    apiKey: "",
    model: "",
    priceIn: "",
    priceOut: "",
  });
  const [busy, setBusy] = useState("");
  const [showAll, setShowAll] = useState(false);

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
      setInputs((prev) => {
        const merged: Record<string, ProviderInput> = {};
        for (const p of data.providers || []) {
          merged[p.id] = {
            label: prev[p.id]?.label ?? p.label,
            baseUrl: prev[p.id]?.baseUrl ?? p.base_url ?? "",
            apiKey: prev[p.id]?.apiKey ?? "",
            model: prev[p.id]?.model ?? p.model ?? "",
            priceIn: prev[p.id]?.priceIn ?? p.price_input_per_1m_usd ?? "",
            priceOut: prev[p.id]?.priceOut ?? p.price_output_per_1m_usd ?? "",
          };
        }
        return merged;
      });
    } catch (err: any) {
      setLoadError(err.message || "Nepodařilo se načíst směrování modelů.");
    }
  }

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const providers = routing?.providers || [];
  const providerById = new Map(providers.map((p) => [p.id, p]));
  const labelOf = (id: string) => providerById.get(id)?.label || providerLabel(id);
  const providerOptions = [
    { value: "auto", label: "Automaticky" },
    ...providers.map((p) => ({
      value: p.id,
      label: p.configured ? p.label : `${p.label} (nenastaveno)`,
    })),
  ];
  const modelPlaceholder = (provider: string) =>
    providerById.get(provider)?.default_model
      ? `Výchozí: ${providerById.get(provider)!.default_model}`
      : "Model (volitelné)";

  function patchAssignment(id: string, patch: Partial<ModelAssignment>) {
    setAssignments((prev) => ({ ...prev, [id]: { ...emptyAssignment(), ...prev[id], ...patch } }));
  }
  function patchInput(id: string, patch: Partial<ProviderInput>) {
    setInputs((prev) => {
      const base: ProviderInput = prev[id] || {
        label: "", baseUrl: "", apiKey: "", model: "", priceIn: "", priceOut: "",
      };
      return { ...prev, [id]: { ...base, ...patch } };
    });
  }

  async function handleSaveRouting(e: React.FormEvent) {
    e.preventDefault();
    setBusy("routing");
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
      setBusy("");
    }
  }

  function probeBody(id: string, input: ProviderInput) {
    return {
      provider: id,
      label: input.label,
      base_url: input.baseUrl,
      api_key: input.apiKey,
      model: input.model,
    };
  }

  async function handleLoadModels(id: string, input: ProviderInput) {
    setBusy(`models:${id}`);
    try {
      const res = await apiFetch<any>("/api/settings/model-providers/models", {
        method: "POST",
        body: JSON.stringify(probeBody(id, input)),
      });
      if (res.ok && res.models?.length) {
        setModels((prev) => ({ ...prev, [id]: res.models }));
        setProbeMsg((prev) => ({
          ...prev,
          [id]: `Načteno ${res.models.length} modelů, vyber z nabídky u pole Model.`,
        }));
      } else {
        setProbeMsg((prev) => ({ ...prev, [id]: res.detail || "Seznam modelů se nepodařilo načíst." }));
      }
    } catch (err: any) {
      setProbeMsg((prev) => ({ ...prev, [id]: err.message }));
    } finally {
      setBusy("");
    }
  }

  async function handleTest(id: string, input: ProviderInput) {
    setBusy(`test:${id}`);
    try {
      const res = await apiFetch<any>("/api/settings/model-providers/test", {
        method: "POST",
        body: JSON.stringify(probeBody(id, input)),
      });
      setProbeMsg((prev) => ({
        ...prev,
        [id]: res.ok
          ? `Test OK: ${res.detail}${res.duration_ms ? ` (${res.duration_ms} ms)` : ""}`
          : `Test selhal: ${res.detail}`,
      }));
    } catch (err: any) {
      setProbeMsg((prev) => ({ ...prev, [id]: `Test selhal: ${err.message}` }));
    } finally {
      setBusy("");
    }
  }

  async function handleSaveProvider(p: Provider) {
    const input = inputs[p.id] || { label: p.label, baseUrl: p.base_url || "", apiKey: "", model: "", priceIn: "", priceOut: "" };
    const pricing = {
      price_input_per_1m_usd: input.priceIn.trim() || null,
      price_output_per_1m_usd: input.priceOut.trim() || null,
    };
    setBusy(`save:${p.id}`);
    try {
      if (p.kind === "custom") {
        await apiFetch(`/api/settings/model-providers/custom/${p.id}`, {
          method: "PUT",
          body: JSON.stringify({
            label: input.label || p.label,
            base_url: input.baseUrl,
            api_key: input.apiKey,
            model: input.model,
            ...pricing,
          }),
        });
      } else if (p.kind === "local") {
        await apiFetch("/api/settings/credentials", {
          method: "POST",
          body: JSON.stringify({
            provider: p.id,
            payload: { base_url: input.baseUrl, model: input.model, api_key: input.apiKey, ...pricing },
          }),
        });
      } else if (p.id === "anthropic") {
        if (!input.apiKey.trim()) throw new Error("Zadej API klíč.");
        await apiFetch("/api/settings/credentials", {
          method: "POST",
          body: JSON.stringify({
            provider: p.id,
            payload: { api_key: input.apiKey.trim(), model: input.model.trim() || p.default_model, ...pricing },
          }),
        });
      } else if (p.id === "openrouter") {
        if (!input.apiKey.trim()) throw new Error("Zadej API klíč.");
        await apiFetch("/api/settings/credentials", {
          method: "POST",
          body: JSON.stringify({ provider: p.id, payload: { api_key: input.apiKey.trim(), ...pricing } }),
        });
      } else {
        if (!input.apiKey.trim()) throw new Error("Zadej API klíč.");
        const payload: Record<string, unknown> = { api_key: input.apiKey.trim(), ...pricing };
        if (input.model.trim()) payload.model = input.model.trim();
        await apiFetch("/api/settings/credentials", {
          method: "POST",
          body: JSON.stringify({ provider: p.id, payload }),
        });
      }
      patchInput(p.id, { apiKey: "" });
      await load();
      setStatusMsg(`Provider '${p.label}' uložen.`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy("");
    }
  }

  async function handleDeleteProvider(p: Provider) {
    const what = p.kind === "custom" ? `provider '${p.label}'` : `uložený klíč pro '${p.label}'`;
    if (!confirmAction(`Smazat ${what}?`)) return;
    setBusy(`delete:${p.id}`);
    try {
      await apiFetch(`/api/settings/credentials/${p.id}`, { method: "DELETE" });
      await load();
      setStatusMsg(`Smazáno: ${p.label}.`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy("");
    }
  }

  async function handleAddCustom() {
    setBusy("add-custom");
    try {
      const created = await apiFetch<any>("/api/settings/model-providers/custom", {
        method: "POST",
        body: JSON.stringify({
          label: newCustom.label,
          base_url: newCustom.baseUrl,
          api_key: newCustom.apiKey,
          model: newCustom.model,
          price_input_per_1m_usd: newCustom.priceIn.trim() || null,
          price_output_per_1m_usd: newCustom.priceOut.trim() || null,
        }),
      });
      setNewCustom({ label: "", baseUrl: "", apiKey: "", model: "", priceIn: "", priceOut: "" });
      await load();
      setStatusMsg(`Vlastní provider '${created.label}' přidán, teď ho můžeš vybrat u akcí.`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy("");
    }
  }

  const actions = routing?.actions?.length ? routing.actions : ACTION_FALLBACK;
  const cardProviders = providers.filter((p) => p.id !== "agy");
  const visibleCards = showAll
    ? cardProviders
    : cardProviders.filter(
        (p) => p.configured || ["nvidia", "groq", "zai", "openai", "ollama"].includes(p.id),
      );

  function providerCard(p: Provider) {
    const input = inputs[p.id] || {
      label: p.label,
      baseUrl: p.base_url || "",
      apiKey: "",
      model: p.model || "",
      priceIn: p.price_input_per_1m_usd || "",
      priceOut: p.price_output_per_1m_usd || "",
    };
    const needsKey = p.kind === "preset";
    const canSave =
      p.kind === "custom" || p.kind === "local"
        ? !!input.baseUrl.trim()
        : !!input.apiKey.trim() || p.configured;
    return (
      <div key={p.id} className="space-y-2 rounded-xl border border-line bg-inset p-3">
        <div className="flex items-center justify-between gap-2">
          <span className="text-xs font-semibold">{p.label}</span>
          <span className="flex items-center gap-1.5">
            <Badge tone={p.configured ? "positive" : "neutral"}>
              {p.configured ? "nastaveno" : "nenastaveno"}
            </Badge>
            {p.error && (
              <p className="text-sm text-red-600 dark:text-red-400">{p.error}</p>
            )}
            {p.configured && (
              <button
                type="button"
                disabled={!!busy}
                onClick={() => handleDeleteProvider(p)}
                className="text-slate-400 hover:text-rose-300"
                title={`Smazat ${p.label}`}
                aria-label={`Smazat ${p.label}`}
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
            {p.kind === "local" ? "Kde stáhnout" : "Kde vzít klíč"} <ExternalLink className="h-3 w-3" />
          </a>
        )}
        {p.kind === "custom" && (
          <input
            value={input.label}
            onChange={(e) => patchInput(p.id, { label: e.target.value })}
            placeholder="Název"
            aria-label={`Název ${p.label}`}
            className={inputCls}
          />
        )}
        {(p.kind === "custom" || p.kind === "local") && (
          <input
            value={input.baseUrl}
            onChange={(e) => patchInput(p.id, { baseUrl: e.target.value })}
            placeholder="Adresa API, např. http://localhost:11434/v1"
            aria-label={`Adresa API ${p.label}`}
            className={inputCls}
          />
        )}
        <input
          type="password"
          value={input.apiKey}
          onChange={(e) => patchInput(p.id, { apiKey: e.target.value })}
          placeholder={
            needsKey
              ? p.configured
                ? "Nový API klíč (prázdné = beze změny při testu)"
                : "API klíč"
              : "API klíč (volitelný)"
          }
          aria-label={`API klíč ${p.label}`}
          className={inputCls}
        />
        <input
          value={input.model}
          onChange={(e) => patchInput(p.id, { model: e.target.value })}
          placeholder={p.default_model ? `Model (výchozí: ${p.default_model})` : "Model"}
          aria-label={`Model ${p.label}`}
          list={`models-${p.id}`}
          className={inputCls}
        />
        <datalist id={`models-${p.id}`}>
          {(models[p.id] || []).map((m) => (
            <option key={m} value={m} />
          ))}
        </datalist>
        <div className="grid grid-cols-2 gap-2">
          <input
            value={input.priceIn}
            onChange={(e) => patchInput(p.id, { priceIn: e.target.value })}
            placeholder="Cena vstupu USD/1M tokenů"
            aria-label={`Cena vstupu ${p.label} USD za milion tokenů`}
            inputMode="decimal"
            className={inputCls}
          />
          <input
            value={input.priceOut}
            onChange={(e) => patchInput(p.id, { priceOut: e.target.value })}
            placeholder="Cena výstupu USD/1M tokenů"
            aria-label={`Cena výstupu ${p.label} USD za milion tokenů`}
            inputMode="decimal"
            className={inputCls}
          />
        </div>
        <p className="text-[11px] leading-relaxed text-muted">
          Ceník providera pro reálnou cenu běhů. Prázdné = cena neznámá
          (u free modelů a lokálních serverů je 0 automaticky, kvóty ale
          platí dál).
        </p>
        <div className="grid grid-cols-3 gap-2">
          <button
            type="button"
            disabled={!!busy}
            onClick={() => handleLoadModels(p.id, input)}
            className={btnCls}
          >
            {busy === `models:${p.id}` ? "Načítám…" : "Modely"}
          </button>
          <button
            type="button"
            disabled={!!busy}
            onClick={() => handleTest(p.id, input)}
            className={btnCls}
          >
            {busy === `test:${p.id}` ? "Testuju…" : "Test"}
          </button>
          <button
            type="button"
            disabled={!!busy || !canSave}
            onClick={() => handleSaveProvider(p)}
            className={btnCls}
          >
            Uložit
          </button>
        </div>
        {probeMsg[p.id] && <p className="text-[11px] leading-relaxed text-muted">{probeMsg[p.id]}</p>}
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <section className="ow-card space-y-4 border border-line bg-surface">
        <h2 className="flex items-center gap-2 text-sm font-semibold">
          <KeyRound className="h-4 w-4 text-emerald-400" /> Poskytovatelé modelů
          <HelpTip text="Klíče se ukládají zašifrovaně. Tlačítko Modely stáhne dostupné modely z API, Test ověří klíč, adresu a model jedním malým voláním. Lokální Ollama a LM Studio klíč nepotřebují; adresa je z pohledu serveru arény, takže localhost znamená samotný server." />
        </h2>
        {loadError ? (
          <div className="space-y-2 text-xs">
            <p className="text-amber-300">Poskytovatele se nepodařilo načíst: {loadError}</p>
            <button type="button" onClick={load} className={btnCls}>
              Zkusit znovu
            </button>
          </div>
        ) : !routing ? (
          <p className="text-xs text-muted">Načítám poskytovatele…</p>
        ) : (
          <>
            <div className="grid grid-cols-1 gap-3 lg:grid-cols-3">
              {visibleCards.map(providerCard)}
            </div>
            <button type="button" onClick={() => setShowAll((v) => !v)} className={btnCls}>
              {showAll ? "Zobrazit méně poskytovatelů" : `Zobrazit všechny poskytovatele (${cardProviders.length})`}
            </button>
            <div className="space-y-2 rounded-xl border border-dashed border-line bg-inset p-3">
              <span className="flex items-center gap-2 text-xs font-semibold">
                <Plus className="h-3.5 w-3.5 text-emerald-400" /> Vlastní OpenAI-kompatibilní provider
              </span>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <input
                  value={newCustom.label}
                  onChange={(e) => setNewCustom((v) => ({ ...v, label: e.target.value }))}
                  placeholder="Název, např. Můj server"
                  aria-label="Název vlastního providera"
                  className={inputCls}
                />
                <input
                  value={newCustom.baseUrl}
                  onChange={(e) => setNewCustom((v) => ({ ...v, baseUrl: e.target.value }))}
                  placeholder="Adresa API, např. https://api.example.com/v1"
                  aria-label="Adresa API vlastního providera"
                  className={inputCls}
                />
                <input
                  type="password"
                  value={newCustom.apiKey}
                  onChange={(e) => setNewCustom((v) => ({ ...v, apiKey: e.target.value }))}
                  placeholder="API klíč (volitelný)"
                  aria-label="API klíč vlastního providera"
                  className={inputCls}
                />
                <input
                  value={newCustom.model}
                  onChange={(e) => setNewCustom((v) => ({ ...v, model: e.target.value }))}
                  placeholder="Model"
                  aria-label="Model vlastního providera"
                  list="models-new-custom"
                  className={inputCls}
                />
                <datalist id="models-new-custom">
                  {(models["custom-00000000"] || []).map((m) => (
                    <option key={m} value={m} />
                  ))}
                </datalist>
                <input
                  value={newCustom.priceIn}
                  onChange={(e) => setNewCustom((v) => ({ ...v, priceIn: e.target.value }))}
                  placeholder="Cena vstupu USD/1M tokenů (volitelné)"
                  aria-label="Cena vstupu vlastního providera"
                  inputMode="decimal"
                  className={inputCls}
                />
                <input
                  value={newCustom.priceOut}
                  onChange={(e) => setNewCustom((v) => ({ ...v, priceOut: e.target.value }))}
                  placeholder="Cena výstupu USD/1M tokenů (volitelné)"
                  aria-label="Cena výstupu vlastního providera"
                  inputMode="decimal"
                  className={inputCls}
                />
              </div>
              <div className="grid grid-cols-3 gap-2">
                <button
                  type="button"
                  disabled={!!busy || !newCustom.baseUrl.trim()}
                  onClick={() => handleLoadModels("custom-00000000", newCustom)}
                  className={btnCls}
                >
                  Modely
                </button>
                <button
                  type="button"
                  disabled={!!busy || !newCustom.baseUrl.trim() || !newCustom.model.trim()}
                  onClick={() => handleTest("custom-00000000", newCustom)}
                  className={btnCls}
                >
                  Test
                </button>
                <button
                  type="button"
                  disabled={!!busy || !newCustom.label.trim() || !newCustom.baseUrl.trim()}
                  onClick={handleAddCustom}
                  className={btnCls}
                >
                  Přidat providera
                </button>
              </div>
              {probeMsg["custom-00000000"] && (
                <p className="text-[11px] leading-relaxed text-muted">{probeMsg["custom-00000000"]}</p>
              )}
            </div>
          </>
        )}
      </section>

      <form onSubmit={handleSaveRouting} className="ow-card space-y-4 border border-line bg-surface">
        <h2 className="flex items-center gap-2 text-sm font-semibold">
          <Route className="h-4 w-4 text-sky-400" /> Který model na co
          <HelpTip text="Každá akce může běžet na jiném modelu. Když primární poskytovatel selže, použije se záloha akce, pak globální záloha. „Automaticky“ nechává výběr na aréně." />
        </h2>
        {!routing ? (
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
                          doporučeno: {labelOf(id)}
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
                          list={`models-${cur.provider}`}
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
                          list={`models-${cur.fallback_provider}`}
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
                  list={`models-${globalFallback.provider}`}
                  className={`mt-1 ${inputCls}`}
                />
              </label>
            </div>
            <button
              type="submit"
              disabled={!!busy}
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
