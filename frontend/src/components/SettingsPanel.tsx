import React, { useEffect, useState } from "react";
import {
  AlertTriangle,
  Ban,
  CheckCircle2,
  Eye,
  KeyRound,
  Plus,
  RefreshCw,
  Search,
  ShieldCheck,
  Trash2,
} from "lucide-react";
import { apiFetch, confirmAction, SeasonHud, STRATEGY_OPTIONS } from "../api/client";
import { ModelRoutingPanel } from "./ModelRoutingPanel";
import { AgentEconomyPanel } from "./AgentEconomyPanel";
import { CustomSelect, HelpTip } from "./ui";

const ADDED_BY_LABELS: Record<string, string> = {
  agent: "Přidal agent",
  user: "Přidal jsi ty",
  manual: "Přidal jsi ty",
  owner: "Přidal jsi ty",
  starter: "Startovní sada",
  system: "Startovní sada",
  seed: "Startovní sada",
};

function addedByLabel(value: unknown): string {
  if (typeof value !== "string" || !value) return "Původ neuveden";
  return ADDED_BY_LABELS[value.toLowerCase()] ?? value;
}

function fmtAddedAt(value: unknown): string | null {
  if (typeof value !== "string" || !value) return null;
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? value : d.toLocaleString("cs-CZ");
}

interface SettingsPanelProps {
  activeSeason: SeasonHud | null;
  quotasData: any;
  section?: string;
  search?: string;
  onDeleteSeason?: () => void;
  onSeasonCreated: (s: SeasonHud) => Promise<void>;
  onRefreshCore: () => Promise<void>;
  setStatusMsg: (msg: string) => void;
}

export function SettingsPanel({
  activeSeason,
  quotasData,
  section = "risk",
  search = "",
  onDeleteSeason,
  onSeasonCreated,
  onRefreshCore,
  setStatusMsg,
}: SettingsPanelProps) {
  const [busy, setBusy] = useState(false);
  const q = search.trim().toLowerCase();
  const show = (key: string, keywords: string) => (q ? keywords.includes(q) : section === key);

  // New season state
  const [newName, setNewName] = useState("Aréna 1000 Kč");
  const [newDuration, setNewDuration] = useState(30);
  const [newBudget, setNewBudget] = useState("1000");
  const [newMode, setNewMode] = useState("VIRTUAL_OVERRIDE");
  const [newAutopilot, setNewAutopilot] = useState(true);
  const [newLossBudget, setNewLossBudget] = useState("200");
  const [newRiskAppetite, setNewRiskAppetite] = useState("auto");
  const [newStrategy, setNewStrategy] = useState("balanced");

  // Risk settings of the active season (loss budget + risk appetite)
  const [riskLossBudget, setRiskLossBudget] = useState("");
  const [riskAppetite, setRiskAppetite] = useState("auto");
  const [scannerEnabled, setScannerEnabled] = useState(false);
  const [scannerThreshold, setScannerThreshold] = useState("3");
  const [scannerCooldown, setScannerCooldown] = useState("60");
  const [trailingEnabled, setTrailingEnabled] = useState(false);
  const [trailingPct, setTrailingPct] = useState("5");
  const [trailingActivation, setTrailingActivation] = useState("10");

  useEffect(() => {
    if (activeSeason) {
      setRiskLossBudget(activeSeason.loss_budget_czk ?? "");
      setRiskAppetite(activeSeason.risk_appetite_setting ?? "auto");
      setScannerEnabled(activeSeason.scanner_enabled ?? false);
      setScannerThreshold(String(activeSeason.scanner_threshold_pct ?? 3));
      setScannerCooldown(String(activeSeason.scanner_cooldown_minutes ?? 60));
      setTrailingEnabled(activeSeason.trailing_enabled ?? false);
      setTrailingPct(String(activeSeason.trailing_pct ?? 5));
      setTrailingActivation(String(activeSeason.trailing_activation_pct ?? 10));
    }
  }, [
    activeSeason?.season_id,
    activeSeason?.loss_budget_czk,
    activeSeason?.risk_appetite_setting,
    activeSeason?.scanner_enabled,
    activeSeason?.scanner_threshold_pct,
    activeSeason?.scanner_cooldown_minutes,
    activeSeason?.trailing_enabled,
    activeSeason?.trailing_pct,
    activeSeason?.trailing_activation_pct,
  ]);

  // Tracked tickers, blacklist & T212 catalog
  const [tracked, setTracked] = useState<any[]>([]);
  const [blacklist, setBlacklist] = useState<any[]>([]);
  const [tickersError, setTickersError] = useState<string>("");
  const [catalogQuery, setCatalogQuery] = useState("");
  const [catalogResults, setCatalogResults] = useState<any[]>([]);
  const [testPriceResult, setTestPriceResult] = useState<string>("");
  const [freeTicker, setFreeTicker] = useState("");
  const [freeReason, setFreeReason] = useState("");
  const [blacklistTicker, setBlacklistTicker] = useState("");
  const [blacklistReason, setBlacklistReason] = useState("");

  // Credentials status & form
  const [credStatus, setCredStatus] = useState<Record<string, { configured: boolean; updated_at: string | null }>>({});
  const [credProvider, setCredProvider] = useState("openrouter");
  const [credApiKey, setCredApiKey] = useState("");
  const [credSecret, setCredSecret] = useState("");
  const [credAnthropicModel, setCredAnthropicModel] = useState("claude-sonnet-4-5");
  const [credModel, setCredModel] = useState("");
  const [credChatId, setCredChatId] = useState("");

  // Quotas form
  const [floor5h, setFloor5h] = useState("40.0");
  const [floorWeekly, setFloorWeekly] = useState("30.0");
  const [cap5h, setCap5h] = useState("25.0");
  const [capWeekly, setCapWeekly] = useState("35.0");
  const [orLimit, setOrLimit] = useState(50);
  const [orReserve, setOrReserve] = useState(10);
  const [critMode, setCritMode] = useState("FALLBACK");

  // agy PTY login
  const [agyLoginState, setAgyLoginState] = useState<any>(null);
  const [agyCode, setAgyCode] = useState("");

  // Prompt versions
  const [promptVersions, setPromptVersions] = useState<any[]>([]);
  const [newPromptTag, setNewPromptTag] = useState("v2");
  const [newSysPrompt, setNewSysPrompt] = useState("");

  useEffect(() => {
    if (quotasData?.policy) {
      setFloor5h(quotasData.policy.floor_5h_pct);
      setFloorWeekly(quotasData.policy.floor_weekly_pct);
      setCap5h(quotasData.policy.bot_cap_5h_pct);
      setCapWeekly(quotasData.policy.bot_cap_weekly_pct);
      setOrLimit(quotasData.policy.openrouter_daily_limit);
      setOrReserve(quotasData.policy.openrouter_urgent_reserve);
      setCritMode(quotasData.policy.critical_fallback_mode);
    }
  }, [quotasData]);

  async function loadSettingsData() {
    try {
      const [st, cat, pvs] = await Promise.all([
        apiFetch<any>("/api/settings/credentials/status"),
        apiFetch<any[]>(`/api/t212/catalog?q=${encodeURIComponent(catalogQuery)}`),
        apiFetch<any[]>("/api/prompts"),
      ]);
      setCredStatus(st);
      setCatalogResults(cat);
      setPromptVersions(pvs);
      if (pvs.length > 0 && !newSysPrompt) {
        setNewSysPrompt(pvs[0].system_prompt);
      }
    } catch {
      // ignore
    }
    if (activeSeason) {
      await loadTickers(activeSeason.season_id);
    }
  }

  async function loadTickers(seasonId: string) {
    const [trackedRes, blacklistRes] = await Promise.allSettled([
      apiFetch<any[]>(`/api/seasons/${seasonId}/tracked`),
      apiFetch<any[]>(`/api/seasons/${seasonId}/blacklist`),
    ]);
    const errors: string[] = [];
    if (trackedRes.status === "fulfilled") {
      setTracked(Array.isArray(trackedRes.value) ? trackedRes.value : []);
    } else {
      errors.push(`Sledované tickery se nepodařilo načíst: ${trackedRes.reason?.message ?? trackedRes.reason}`);
    }
    if (blacklistRes.status === "fulfilled") {
      setBlacklist(Array.isArray(blacklistRes.value) ? blacklistRes.value : []);
    } else {
      errors.push(`Blacklist se nepodařilo načíst: ${blacklistRes.reason?.message ?? blacklistRes.reason}`);
    }
    setTickersError(errors.join(" "));
  }

  useEffect(() => {
    loadSettingsData();
  }, [activeSeason?.season_id]);

  async function handleCreateSeason(e: React.FormEvent) {
    e.preventDefault();
    if (
      newMode !== "VIRTUAL_OVERRIDE" &&
      newAutopilot &&
      !confirmAction(
        `Vytvořit LIVE sezónu "${newName}" (${newMode}) se zapnutým autopilotem? ` +
          `Bot bude samostatně obchodovat se skutečnými penězi (rozpočet ${newBudget} Kč).`
      )
    ) {
      return;
    }
    setBusy(true);
    try {
      const created = await apiFetch<SeasonHud>("/api/seasons", {
        method: "POST",
        body: JSON.stringify({
          name: newName,
          duration_days: Number(newDuration),
          initial_budget_czk: newBudget,
          mode: newMode,
          autopilot_enabled: newAutopilot,
          loss_budget_czk: newLossBudget === "" ? null : newLossBudget,
          risk_appetite: newRiskAppetite,
          strategy: newStrategy,
        }),
      });
      await onSeasonCreated(created);
      setStatusMsg(`Sezóna "${created.season_name}" (${created.duration_days} dní) vytvořena.`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveRiskSettings(e: React.FormEvent) {
    e.preventDefault();
    if (!activeSeason) return;
    setBusy(true);
    try {
      await apiFetch(`/api/seasons/${activeSeason.season_id}/risk-settings`, {
        method: "PATCH",
        body: JSON.stringify({
          loss_budget_czk: riskLossBudget === "" ? null : riskLossBudget,
          risk_appetite: riskAppetite,
          scanner_enabled: scannerEnabled,
          scanner_threshold_pct: Number(scannerThreshold),
          scanner_cooldown_minutes: Number(scannerCooldown),
          trailing_enabled: trailingEnabled,
          trailing_pct: Number(trailingPct),
          trailing_activation_pct: Number(trailingActivation),
        }),
      });
      await onRefreshCore();
      setStatusMsg("Riziko sezóny uloženo.");
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleSearchCatalog(q: string) {
    setCatalogQuery(q);
    try {
      const cat = await apiFetch<any[]>(`/api/t212/catalog?q=${encodeURIComponent(q)}`);
      setCatalogResults(cat);
    } catch {
      // ignore
    }
  }

  async function handleAddTracked(ticker: string, reason?: string) {
    if (!activeSeason) return false;
    const clean = ticker.trim().toUpperCase();
    if (!clean) {
      setStatusMsg("Zadej ticker, který chceš sledovat.");
      return false;
    }
    setBusy(true);
    try {
      // Backend verifies the ticker against the T212 catalog and a live
      // price; its Czech error detail is shown as-is.
      await apiFetch(`/api/seasons/${activeSeason.season_id}/tracked`, {
        method: "POST",
        body: JSON.stringify({
          ticker: clean,
          ...(reason?.trim() ? { reason: reason.trim() } : {}),
        }),
      });
      await loadTickers(activeSeason.season_id);
      setStatusMsg(`Ticker ${clean} přidán mezi sledované.`);
      return true;
    } catch (err: any) {
      setStatusMsg(err.message);
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function handleAddFreeTicker(e: React.FormEvent) {
    e.preventDefault();
    if (await handleAddTracked(freeTicker, freeReason)) {
      setFreeTicker("");
      setFreeReason("");
    }
  }

  async function handleAddBlacklist(e: React.FormEvent) {
    e.preventDefault();
    if (!activeSeason) return;
    const ticker = blacklistTicker.trim().toUpperCase();
    const reason = blacklistReason.trim();
    if (!ticker) {
      setStatusMsg("Zadej ticker, který chceš dát na blacklist.");
      return;
    }
    if (!reason) {
      setStatusMsg("U blacklistu je důvod povinný — napiš, proč má být ticker zakázaný.");
      return;
    }
    if (
      !confirmAction(
        `Dát ${ticker} na blacklist této arény? Agent ho nebude smět sledovat ani koupit.`
      )
    ) {
      return;
    }
    setBusy(true);
    try {
      await apiFetch(`/api/seasons/${activeSeason.season_id}/blacklist`, {
        method: "POST",
        body: JSON.stringify({ ticker, reason }),
      });
      setBlacklistTicker("");
      setBlacklistReason("");
      await loadTickers(activeSeason.season_id);
      setStatusMsg(`Ticker ${ticker} je na blacklistu — agent ho nesmí sledovat ani koupit.`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleTestYfPrice(yfTicker: string) {
    setTestPriceResult(`Testuji ${yfTicker}...`);
    try {
      const res = await apiFetch<any>(`/api/market/test-ticker?yf_ticker=${encodeURIComponent(yfTicker)}`, {
        method: "POST",
      });
      setTestPriceResult(`${res.yf_ticker}: ${res.price} ${res.currency} (RSI: ${res.rsi_14 ?? "-"})`);
    } catch (err: any) {
      setTestPriceResult(`Chyba ${yfTicker}: ${err.message}`);
    }
  }

  async function handleSaveCredential(e: React.FormEvent) {
    e.preventDefault();
    if (
      credProvider === "t212_live" &&
      !confirmAction(
        "Uložit LIVE API klíč Trading 212? S tímto klíčem může bot obchodovat se skutečnými penězi."
      )
    ) {
      return;
    }
    setBusy(true);
    try {
      let payload: Record<string, string> = { api_key: credApiKey };
      if (credProvider === "t212_demo" || credProvider === "t212_live") {
        payload = { api_key: credApiKey, api_secret: credSecret };
      } else if (credProvider === "anthropic") {
        payload = { api_key: credApiKey, model: credAnthropicModel };
      } else if (["nvidia", "groq", "zai", "openai", "gemini", "mistral", "deepseek", "xai", "together", "fireworks", "cerebras"].includes(credProvider)) {
        payload = credModel.trim()
          ? { api_key: credApiKey, model: credModel.trim() }
          : { api_key: credApiKey };
      } else if (credProvider === "discord") {
        payload = { webhook_url: credApiKey };
      } else if (credProvider === "telegram") {
        payload = { bot_token: credApiKey, chat_id: credChatId };
      }
      await apiFetch("/api/settings/credentials", {
        method: "POST",
        body: JSON.stringify({ provider: credProvider, payload }),
      });
      setCredApiKey("");
      setCredSecret("");
      setCredChatId("");
      await loadSettingsData();
      setStatusMsg(`Šifrovaný klíč pro '${credProvider}' uložen.`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleDeleteCredential(provider: string) {
    if (
      !confirmAction(
        `Smazat uložený klíč pro '${provider}'? Bot ho přestane používat, dokud nezadáš nový.`
      )
    ) {
      return;
    }
    setBusy(true);
    try {
      await apiFetch(`/api/settings/credentials/${provider}`, { method: "DELETE" });
      await loadSettingsData();
      setStatusMsg(`Klíč pro '${provider}' smazán.`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveQuotas(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      await apiFetch("/api/settings/quotas", {
        method: "PUT",
        body: JSON.stringify({
          floor_5h_pct: floor5h,
          floor_weekly_pct: floorWeekly,
          bot_cap_5h_pct: cap5h,
          bot_cap_weekly_pct: capWeekly,
          openrouter_daily_limit: Number(orLimit),
          openrouter_urgent_reserve: Number(orReserve),
          critical_fallback_mode: critMode,
        }),
      });
      await onRefreshCore();
      setStatusMsg("Kvóty Antigravity a OpenRouteru uloženy.");
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-6">
      {(show("season", "nová sezóna aréna rozpočet délka režim autopilot smazat") ||
        show("keys", "klíče api připojení anthropic openrouter nvidia groq z.ai openai gemini mistral deepseek xai together fireworks cerebras ollama lm studio vlastní provider trading 212 discord telegram secret")) && (
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        {show("season", "nová sezóna aréna rozpočet délka režim autopilot smazat") && (
        <>
        <form onSubmit={handleCreateSeason} className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
          <h2 className="text-sm font-semibold">Nová sezóna</h2>
          <div className="space-y-3 text-xs">
            <label className="block">
              <span className="text-slate-400">Název arény</span>
              <input
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2"
                required
              />
            </label>
            <div className="grid grid-cols-2 gap-3">
              <label className="block">
                <span className="text-slate-400">Délka sezóny (dní)</span>
                <input
                  type="number"
                  min={1}
                  max={365}
                  value={newDuration}
                  onChange={(e) => setNewDuration(Number(e.target.value))}
                  className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2"
                  required
                />
              </label>
              <label className="block">
                <span className="text-slate-400">Počáteční rozpočet (CZK)</span>
                <input
                  value={newBudget}
                  onChange={(e) => setNewBudget(e.target.value)}
                  className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2"
                  required
                />
              </label>
            </div>
            <label className="block">
              <span className="text-slate-400">Režim účtu</span>
              <CustomSelect
                ariaLabel="Režim účtu"
                className="mt-1 w-full"
                value={newMode}
                onChange={setNewMode}
                options={[
                  { value: "VIRTUAL_OVERRIDE", label: "Cvičný režim (bez reálných peněz)" },
                  { value: "VIRTUAL_BUDGET_ON_LIVE", label: "Rozpočet na živém účtu Trading 212" },
                  { value: "REAL_SYNC", label: "Živý účet (celý zůstatek)" },
                ]}
              />
            </label>
            <div className="grid grid-cols-2 gap-3">
              <label className="block">
                <span className="text-slate-400">Rozpočet na ztrátu za období (CZK)</span>
                <input
                  type="number"
                  min={0}
                  value={newLossBudget}
                  onChange={(e) => setNewLossBudget(e.target.value)}
                  className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2"
                />
                <span className="text-slate-500">Kolik si můžeš dovolit prodělat. Prázdné = 20 % rozpočtu.</span>
              </label>
              <label className="block">
                <span className="text-slate-400">Rizikovost (automatická / override)</span>
                <CustomSelect
                  ariaLabel="Rizikovost nové sezóny"
                  className="mt-1 w-full"
                  value={newRiskAppetite}
                  onChange={setNewRiskAppetite}
                  options={[
                    { value: "auto", label: "Automatická (podle rozpočtu na ztrátu)" },
                    { value: "conservative", label: "Konzervativní (override)" },
                    { value: "balanced", label: "Vyvážená (override)" },
                    { value: "aggressive", label: "Agresivní (override)" },
                  ]}
                />
              </label>
            </div>
            <label className="block">
              <span className="text-slate-400">Strategie agenta</span>
              <CustomSelect
                ariaLabel="Strategie agenta"
                className="mt-1 w-full"
                value={newStrategy}
                onChange={setNewStrategy}
                options={STRATEGY_OPTIONS.map((o) => ({ value: o.value, label: o.label }))}
              />
              <span className="mt-1 block text-slate-500">
                {STRATEGY_OPTIONS.find((o) => o.value === newStrategy)?.description}
              </span>
            </label>
            <label className="flex items-center gap-2 pt-1">
              <input
                type="checkbox"
                checked={newAutopilot}
                onChange={(e) => setNewAutopilot(e.target.checked)}
                className="rounded border-slate-600"
              />
              <span className="text-slate-300">Zapnout autopilota (sám startuje a navazuje sezóny)</span>
            </label>
          </div>
          <button
            type="submit"
            disabled={busy}
            className="w-full py-2 rounded-lg bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold text-xs transition"
          >
            Vytvořit a spustit sezónu
          </button>
          {activeSeason && onDeleteSeason && (
            <button
              type="button"
              onClick={onDeleteSeason}
              disabled={busy}
              className="w-full rounded-lg border border-rose-500/40 px-3 py-2 text-xs font-medium text-rose-300 hover:bg-rose-500/15"
            >
              Smazat aktuální sezónu „{activeSeason.season_name}“
            </button>
          )}
        </form>
        </>
        )}
        {show("keys", "klíče api připojení anthropic openrouter nvidia groq z.ai openai gemini mistral deepseek xai together fireworks cerebras ollama lm studio vlastní provider trading 212 discord telegram secret") && (
        <>
        <form onSubmit={handleSaveCredential} className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <KeyRound className="w-4 h-4 text-emerald-400" />
              Klíče a připojení
            </h2>
          </div>
          <div className="flex flex-wrap gap-2 text-[11px]">
            {Object.entries(credStatus).map(([prov, info]) => (
              <span
                key={prov}
                className={`px-2 py-0.5 rounded border font-mono ${
                  info.configured
                    ? "bg-emerald-500/10 border-emerald-500/40 text-emerald-300"
                    : "bg-slate-950 border-slate-800 text-slate-500"
                }`}
              >
                {prov}: {info.configured ? "OK" : "—"}
                {info.configured && (
                  <button
                    type="button"
                    onClick={() => handleDeleteCredential(prov)}
                    disabled={busy}
                    className="ml-1.5 text-slate-400 hover:text-rose-300"
                    title={`Smazat klíč pro ${prov}`}
                  >
                    <Trash2 className="w-3 h-3 inline" />
                  </button>
                )}
              </span>
            ))}
          </div>
          <div className="space-y-3 text-xs">
            <label className="block">
              <span className="text-slate-400">Služba</span>
              <CustomSelect
                ariaLabel="Provider"
                className="mt-1 w-full"
                value={credProvider}
                onChange={setCredProvider}
                options={[
                  { value: "anthropic", label: "Anthropic (Claude API klíč)" },
                  { value: "openrouter", label: "OpenRouter Free API klíč" },
                  { value: "nvidia", label: "NVIDIA API klíč" },
                  { value: "groq", label: "Groq API klíč" },
                  { value: "zai", label: "z.ai API klíč" },
                  { value: "openai", label: "OpenAI API klíč" },
                  { value: "gemini", label: "Google Gemini API klíč" },
                  { value: "mistral", label: "Mistral API klíč" },
                  { value: "deepseek", label: "DeepSeek API klíč" },
                  { value: "xai", label: "xAI API klíč" },
                  { value: "together", label: "Together AI API klíč" },
                  { value: "fireworks", label: "Fireworks AI API klíč" },
                  { value: "cerebras", label: "Cerebras API klíč" },
                  { value: "t212_demo", label: "Trading 212 Demo API klíč" },
                  { value: "t212_live", label: "Trading 212 Live API klíč" },
                  { value: "discord", label: "Discord Webhook URL" },
                  { value: "telegram", label: "Telegram Bot Token + Chat ID" },
                ]}
              />
            </label>
            <label className="block">
              <span className="text-slate-400">
                {credProvider === "t212_demo" || credProvider === "t212_live"
                  ? "API Key ID"
                  : credProvider === "discord"
                  ? "Webhook URL"
                  : credProvider === "telegram"
                  ? "Bot Token"
                  : "API klíč (uložen zašifrovaně v DB)"}
              </span>
              <input
                type={credProvider === "t212_demo" || credProvider === "t212_live" ? "text" : "password"}
                value={credApiKey}
                onChange={(e) => setCredApiKey(e.target.value)}
                className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2"
                required
              />
            </label>
            {(credProvider === "t212_demo" || credProvider === "t212_live") && (
              <label className="block">
                <span className="text-slate-400">API Secret Key (HTTP Basic Auth)</span>
                <input
                  type="password"
                  value={credSecret}
                  onChange={(e) => setCredSecret(e.target.value)}
                  className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2"
                  required
                />
              </label>
            )}
            {credProvider === "anthropic" && (
              <label className="block">
                <span className="text-slate-400">Claude model</span>
                <CustomSelect
                  ariaLabel="Claude model"
                  className="mt-1 w-full"
                  value={credAnthropicModel}
                  onChange={setCredAnthropicModel}
                  options={[
                    { value: "claude-sonnet-4-5", label: "claude-sonnet-4-5 (doporučený)" },
                    { value: "claude-haiku-4-5", label: "claude-haiku-4-5 (rychlý / levný)" },
                    { value: "claude-opus-4-5", label: "claude-opus-4-5 (nejvyšší kvalita)" },
                  ]}
                />
              </label>
            )}
            {["nvidia", "groq", "zai", "openai", "gemini", "mistral", "deepseek", "xai", "together", "fireworks", "cerebras"].includes(credProvider) && (
              <label className="block">
                <span className="text-slate-400">Model (volitelné, prázdné = výchozí)</span>
                <input
                  value={credModel}
                  onChange={(e) => setCredModel(e.target.value)}
                  className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2"
                />
              </label>
            )}
            {credProvider === "telegram" && (
              <label className="block">
                <span className="text-slate-400">Telegram Chat ID</span>
                <input
                  value={credChatId}
                  onChange={(e) => setCredChatId(e.target.value)}
                  className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2"
                  required
                />
              </label>
            )}
          </div>
          <button
            type="submit"
            disabled={busy}
            className="w-full py-2 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-600 text-xs font-semibold"
          >
            Uložit klíč
          </button>
        </form>
        </>
        )}
      </div>
      )}

      {/* 2b. Risk settings of the active season */}
      {activeSeason && show("risk", "riziko rozpočet ztráta floor rizikovost devil skener prudký pohyb trailing posuvný take-profit") && (
        <form onSubmit={handleSaveRiskSettings} className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
          <h2 className="text-sm font-semibold">
            Riziko ({activeSeason.season_name})
          </h2>
          <p className="flex items-center gap-1 text-xs text-muted">
            Kolik smí agent prodělat a jak moc má riskovat.
            <HelpTip text="Rozpočet na ztrátu je maximální povolená ztráta za celé období; ideál na konci je stejně nebo více než na začátku a hodnota nesmí klesnout pod tvrdý floor. Dokud z rozpočtu zbývá, nákupy se povolují, po vyčerpání se blokují. Rizikovost se odvozuje automaticky z rozpočtu a určuje velikost pozic a přísnost Ďáblova advokáta. Žádná povinná expozice ani deadline — v špatném období může agent držet hotovost, když to zdůvodní." />
          </p>
          <div className="text-xs text-slate-300">
            Zbývá riskovat:{" "}
            <span className={Number(activeSeason.loss_budget_remaining_czk) > 0 ? "text-emerald-300" : "text-rose-300"}>
              {activeSeason.loss_budget_remaining_czk} Kč
            </span>{" "}
            z {activeSeason.loss_budget_czk} Kč (ztráta {activeSeason.loss_budget_current_loss_czk} Kč
            + otevřené riziko {activeSeason.loss_budget_open_risk_czk} Kč)
            <br />
            Tvrdý floor: {activeSeason.loss_floor_czk} Kč · ideální cíl na konci: aspoň{" "}
            {activeSeason.target_end_equity_czk} Kč
            <br />
            Aktuální rizikovost: {activeSeason.risk_appetite_label} ({activeSeason.risk_derivation})
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
            <label className="block">
              <span className="text-slate-400">Rozpočet na ztrátu za období (CZK)</span>
              <input
                type="number"
                min={0}
                value={riskLossBudget}
                onChange={(e) => setRiskLossBudget(e.target.value)}
                className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2"
              />
            </label>
            <label className="block">
              <span className="text-slate-400">Rizikovost (automatická / override)</span>
              <CustomSelect
                ariaLabel="Rizikovost sezóny"
                className="mt-1 w-full"
                value={riskAppetite}
                onChange={setRiskAppetite}
                options={[
                  { value: "auto", label: "Automatická (podle rozpočtu na ztrátu, doporučeno)" },
                  { value: "conservative", label: "Konzervativní override (jistota ≥ 0.65, pozice do 25 %)" },
                  { value: "balanced", label: "Vyvážená override (jistota ≥ 0.50, pozice do 50 %)" },
                  { value: "aggressive", label: "Agresivní override (jistota ≥ 0.35, pozice do 60 % rozpočtu)" },
                ]}
              />
            </label>
          </div>
          <div className="grid grid-cols-1 gap-3 text-xs sm:grid-cols-2">
            <div className="space-y-2 rounded-xl border border-line bg-inset p-3">
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={scannerEnabled}
                  onChange={(e) => setScannerEnabled(e.target.checked)}
                  className="rounded border-slate-600"
                />
                <span className="font-medium text-slate-200">Skener prudkých pohybů</span>
                <HelpTip text="Když některý sledovaný ticker prudce poskočí nebo spadne o práh, agent se probudí mimo plán a podívá se na něj. Cooldown brání opakovanému buzení kvůli témuž tickeru." />
              </label>
              <div className="grid grid-cols-2 gap-2">
                <label className="block">
                  <span className="text-slate-400">Práh pohybu (%)</span>
                  <input
                    type="number"
                    min={0.1}
                    step={0.1}
                    value={scannerThreshold}
                    onChange={(e) => setScannerThreshold(e.target.value)}
                    disabled={!scannerEnabled}
                    className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2 disabled:opacity-50"
                  />
                </label>
                <label className="block">
                  <span className="text-slate-400">Cooldown (min)</span>
                  <input
                    type="number"
                    min={1}
                    step={1}
                    value={scannerCooldown}
                    onChange={(e) => setScannerCooldown(e.target.value)}
                    disabled={!scannerEnabled}
                    className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2 disabled:opacity-50"
                  />
                </label>
              </div>
            </div>
            <div className="space-y-2 rounded-xl border border-line bg-inset p-3">
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={trailingEnabled}
                  onChange={(e) => setTrailingEnabled(e.target.checked)}
                  className="rounded border-slate-600"
                />
                <span className="font-medium text-slate-200">Posuvný take-profit</span>
                <HelpTip text="Po dosažení aktivačního zisku se prodejní hranice posouvá nahoru s cenou a drží se trailing % pod maximem. Prodá se, až cena od maxima klesne o trailing %." />
              </label>
              <div className="grid grid-cols-2 gap-2">
                <label className="block">
                  <span className="text-slate-400">Trailing (%)</span>
                  <input
                    type="number"
                    min={0.1}
                    step={0.1}
                    value={trailingPct}
                    onChange={(e) => setTrailingPct(e.target.value)}
                    disabled={!trailingEnabled}
                    className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2 disabled:opacity-50"
                  />
                </label>
                <label className="block">
                  <span className="text-slate-400">Aktivace při zisku (%)</span>
                  <input
                    type="number"
                    min={0}
                    step={0.1}
                    value={trailingActivation}
                    onChange={(e) => setTrailingActivation(e.target.value)}
                    disabled={!trailingEnabled}
                    className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2 disabled:opacity-50"
                  />
                </label>
              </div>
            </div>
          </div>
          <button
            type="submit"
            disabled={busy}
            className="w-full py-2 rounded-lg bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold text-xs transition"
          >
            Uložit riziko sezóny
          </button>
        </form>
      )}

      {/* 3. Tracked tickers, blacklist & T212 catalog */}
      {activeSeason &&
        show(
          "tracked",
          "sledované tickery blacklist zakázané akcie katalog trading 212 přidat ticker whitelist povolené"
        ) && (
        <section className="ow-card space-y-5 border border-line bg-surface">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="flex items-center gap-1 text-sm font-semibold">
              <Eye className="h-4 w-4 text-emerald-400" />
              Sledované tickery ({activeSeason.season_name})
              <HelpTip text="Sledované tickery jsou ty, pro které agent stahuje ceny a uvažuje o nákupu. Nejde o povolení: co není na blacklistu, je povolené, a agent si může sledované tickery přidávat sám. Blacklist naopak sledování i nákup blokuje." />
            </h2>
            <button
              onClick={async () => {
                setBusy(true);
                try {
                  const res = await apiFetch<any>("/api/t212/catalog/sync", { method: "POST" });
                  setStatusMsg(`Katalog synchronizován (${res.instruments} instrumentů).`);
                  await loadSettingsData();
                } catch (err: any) {
                  setStatusMsg(err.message);
                } finally {
                  setBusy(false);
                }
              }}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-xs"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              Načíst katalog Trading 212
            </button>
          </div>

          {/* Rules */}
          <div className="space-y-1.5 rounded-xl border border-line bg-inset p-3 text-xs text-slate-300">
            <div className="font-semibold text-slate-200">Jak to funguje</div>
            <ul className="list-disc space-y-1 pl-4 text-slate-400">
              <li>
                <span className="text-slate-200">Co není na blacklistu, je povolené.</span>{" "}
                Agent si může sám přidat libovolný ticker z katalogu Trading 212 mezi sledované
                a pak ho sledovat i koupit; u každého je vidět, kdo ho přidal a proč.
              </li>
              <li>
                Sledované tickery jsou ty, pro které agent stahuje ceny a uvažuje o nákupu.
                Odebrání ze sledovaných není zákaz — agent si ticker může přidat znovu.
              </li>
              <li>
                <span className="text-slate-200">Blacklist blokuje sledování i nákup.</span>{" "}
                Ticker na blacklistu agent nesmí sledovat ani koupit.
              </li>
              <li>
                Agent může do blacklistu <span className="text-slate-200">jen přidávat, vždy
                s důvodem</span>; odebírat z blacklistu můžeš jen ty.
              </li>
            </ul>
          </div>

          {tickersError && (
            <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-300">
              {tickersError}
            </div>
          )}

          {testPriceResult && (
            <div className="text-xs font-mono bg-slate-950 border border-slate-800 rounded px-3 py-2 text-emerald-300">
              {testPriceResult}
            </div>
          )}

          {/* Currently tracked */}
          <div className="space-y-2">
            <div className="text-xs font-medium text-slate-300">
              Právě sledované ({tracked.length}):
            </div>
            {tracked.length === 0 ? (
              <div className="space-y-2">
                <div className="text-xs text-amber-300">
                  Agent zatím nic nesleduje, takže nemá pro co stáhnout ceny. Může si tickery
                  přidat sám, nebo mu nějaký přidej ty z katalogu či volným vstupem níže,
                  případně přidej startovní sadu.
                </div>
                <button
                  disabled={busy}
                  onClick={async () => {
                    setBusy(true);
                    try {
                      const res = await apiFetch<any>(
                        `/api/seasons/${activeSeason.season_id}/whitelist/starter`,
                        { method: "POST" }
                      );
                      await loadTickers(activeSeason.season_id);
                      setStatusMsg(
                        `Startovní sada přidána mezi sledované (${res.added.length} instrumentů, ceny pro ${res.priced.length}).`
                      );
                    } catch (err: any) {
                      setStatusMsg(err.message);
                    } finally {
                      setBusy(false);
                    }
                  }}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-emerald-500/15 border border-emerald-500/40 text-emerald-300 hover:bg-emerald-500/25 text-xs"
                >
                  <Plus className="w-3.5 h-3.5" />
                  Přidat startovní sadu
                </button>
              </div>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
                {tracked.map((w) => (
                  <div
                    key={w.id}
                    className={`bg-slate-950 border rounded-lg px-3 py-2 text-xs ${
                      w.is_ticker_halted ? "border-rose-500/50" : "border-slate-800"
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="font-mono font-semibold">
                          {w.t212_ticker} → <span className="text-emerald-400">{w.yf_ticker}</span>
                          {w.currency ? ` (${w.currency})` : ""}
                        </div>
                        {(w.display_name || w.name) && (
                          <div className="truncate text-[11px] text-slate-400">
                            {w.display_name || w.name}
                          </div>
                        )}
                      </div>
                      <span className="shrink-0 rounded border border-slate-700 bg-slate-900 px-1.5 py-0.5 text-[10px] text-slate-300">
                        {addedByLabel(w.added_by)}
                      </span>
                    </div>
                    {(w.add_reason || w.reason) && (
                      <div className="mt-1 text-[11px] text-slate-400">
                        Důvod: <span className="text-slate-300">{w.add_reason || w.reason}</span>
                      </div>
                    )}
                    {fmtAddedAt(w.created_at) && (
                      <div className="text-[11px] text-slate-500">
                        Přidáno {fmtAddedAt(w.created_at)}
                      </div>
                    )}
                    {w.is_ticker_halted && (
                      <div className="text-[11px] text-rose-400">ZASTAVENO: {w.halt_reason}</div>
                    )}
                    <div className="mt-2 flex flex-wrap items-center gap-1.5">
                      <button
                        onClick={() => handleTestYfPrice(w.yf_ticker)}
                        className="px-2 py-1 rounded bg-slate-800 hover:bg-slate-700 text-[11px]"
                      >
                        Test ceny
                      </button>
                      {w.is_ticker_halted && (
                        <button
                          onClick={async () => {
                            try {
                              await apiFetch(
                                `/api/seasons/${activeSeason.season_id}/whitelist/${w.id}/unhalt`,
                                { method: "POST" }
                              );
                              await loadTickers(activeSeason.season_id);
                              setStatusMsg(`Ticker ${w.t212_ticker} odblokován.`);
                            } catch (err: any) {
                              setStatusMsg(err.message);
                            }
                          }}
                          className="px-2 py-1 rounded bg-amber-500/20 text-amber-300 text-[11px]"
                        >
                          Odblokovat
                        </button>
                      )}
                      <button
                        onClick={() => {
                          setBlacklistTicker(w.t212_ticker);
                          setStatusMsg(
                            `Ticker ${w.t212_ticker} je předvyplněný v blacklistu níže — doplň důvod a potvrď.`
                          );
                        }}
                        className="inline-flex items-center gap-1 px-2 py-1 rounded bg-rose-500/10 border border-rose-500/30 text-rose-300 hover:bg-rose-500/20 text-[11px]"
                      >
                        <Ban className="w-3 h-3" />
                        Na blacklist
                      </button>
                      <button
                        onClick={async () => {
                          if (
                            !confirmAction(
                              `Přestat sledovat ${w.t212_ticker} v této aréně? Není to zákaz — agent si ho může přidat znovu. Pro zákaz ho dej na blacklist.`
                            )
                          ) {
                            return;
                          }
                          try {
                            await apiFetch(
                              `/api/seasons/${activeSeason.season_id}/whitelist/${w.id}`,
                              { method: "DELETE" }
                            );
                            await loadTickers(activeSeason.season_id);
                            setStatusMsg(`Ticker ${w.t212_ticker} už agent nesleduje.`);
                          } catch (err: any) {
                            setStatusMsg(err.message);
                          }
                        }}
                        className="ml-auto p-1 text-slate-500 hover:text-rose-400"
                        title={`Přestat sledovat ${w.t212_ticker}`}
                        aria-label={`Přestat sledovat ${w.t212_ticker}`}
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* Add tracked: free ticker input */}
          <form onSubmit={handleAddFreeTicker} className="space-y-2 border-t border-line pt-4">
            <div className="text-xs font-medium text-slate-300">Přidat sledovaný ticker</div>
            <div className="flex flex-wrap gap-2">
              <input
                value={freeTicker}
                onChange={(e) => setFreeTicker(e.target.value)}
                placeholder="Ticker (např. AAPL nebo AAPL_US_EQ)"
                aria-label="Ticker ke sledování"
                className="min-w-48 flex-1 bg-slate-950 border border-slate-700 rounded-lg px-3 py-2 text-xs font-mono uppercase"
              />
              <input
                value={freeReason}
                onChange={(e) => setFreeReason(e.target.value)}
                placeholder="Důvod (volitelný)"
                aria-label="Důvod přidání sledovaného tickeru"
                className="min-w-48 flex-1 bg-slate-950 border border-slate-700 rounded-lg px-3 py-2 text-xs"
              />
              <button
                type="submit"
                disabled={busy || !freeTicker.trim()}
                className="inline-flex items-center gap-1 px-3 py-2 rounded-lg bg-emerald-500/15 border border-emerald-500/40 text-emerald-300 hover:bg-emerald-500/25 text-xs disabled:opacity-50"
              >
                <Plus className="w-3.5 h-3.5" />
                Sledovat
              </button>
            </div>
            <p className="text-[11px] text-slate-500">
              Server ticker ověří v katalogu Trading 212 a zkontroluje, že pro něj existuje
              cena. Ticker na blacklistu přidat nepůjde.
            </p>
          </form>

          {/* Add tracked: search catalog */}
          <div className="space-y-2">
            <div className="relative">
              <Search className="w-3.5 h-3.5 text-slate-500 absolute left-3 top-2.5" />
              <input
                value={catalogQuery}
                onChange={(e) => handleSearchCatalog(e.target.value)}
                placeholder="Hledat v katalogu Trading 212 (např. AAPL, NVDA, VWCE, SAP)…"
                aria-label="Hledat v katalogu Trading 212"
                className="w-full bg-slate-950 border border-slate-700 rounded-lg pl-8 pr-3 py-2 text-xs"
              />
            </div>
            <div className="max-h-48 overflow-y-auto divide-y divide-slate-800/60 bg-slate-950 border border-slate-800 rounded-lg">
              {catalogResults.length === 0 ? (
                <div className="px-3 py-2 text-xs text-slate-500">
                  Katalog nic nenašel. Zkus jiný dotaz, nebo nejdřív načti katalog Trading 212.
                </div>
              ) : (
                catalogResults.map((c) => {
                  const alreadyTracked = tracked.some((w) => w.t212_ticker === c.t212_ticker);
                  const blacklisted = blacklist.some((b) => b.t212_ticker === c.t212_ticker);
                  return (
                    <div key={c.t212_ticker} className="px-3 py-2 flex items-center justify-between gap-2 text-xs">
                      <div className="min-w-0">
                        <span className="font-mono font-semibold text-slate-200">{c.t212_ticker}</span>{" "}
                        <span className="text-slate-400">({c.name})</span>
                        <span className="ml-2 text-[11px] text-emerald-400 font-mono">
                          yf: {c.suggested_yf_ticker} · {c.currency}
                        </span>
                        {blacklisted && (
                          <span className="ml-2 text-[11px] font-medium text-rose-400">
                            na blacklistu
                          </span>
                        )}
                      </div>
                      <button
                        onClick={() => handleAddTracked(c.t212_ticker)}
                        disabled={busy || alreadyTracked || blacklisted}
                        className="inline-flex shrink-0 items-center gap-1 px-2.5 py-1 rounded bg-emerald-500/15 border border-emerald-500/40 text-emerald-300 hover:bg-emerald-500/25 disabled:opacity-50"
                      >
                        <Plus className="w-3 h-3" />
                        {alreadyTracked ? "Sledováno" : "Sledovat"}
                      </button>
                    </div>
                  );
                })
              )}
            </div>
          </div>

          {/* Blacklist */}
          <div className="space-y-3 border-t border-line pt-4">
            <h3 className="flex items-center gap-1.5 text-sm font-semibold">
              <Ban className="h-4 w-4 text-rose-400" />
              Blacklist ({blacklist.length})
              <HelpTip text="Ticker na blacklistu agent nesmí sledovat ani koupit. Agent do blacklistu může jen přidávat, vždy s důvodem — odebírat z něj můžeš jen ty. Po odebrání může agent ticker znovu sledovat a koupit." />
            </h3>
            {blacklist.length === 0 ? (
              <div className="text-xs text-slate-400">
                Blacklist je prázdný — nic není zakázané a agent si může sledovat libovolný
                ticker z katalogu Trading 212.
              </div>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
                {blacklist.map((b) => (
                  <div
                    key={b.id}
                    className="rounded-lg border border-rose-500/30 bg-slate-950 px-3 py-2 text-xs"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="font-mono font-semibold text-rose-700 dark:text-rose-200">
                          {b.t212_ticker}
                          {b.yf_ticker ? (
                            <span className="text-slate-400"> → {b.yf_ticker}</span>
                          ) : null}
                        </div>
                        {b.display_name && (
                          <div className="truncate text-[11px] text-slate-400">{b.display_name}</div>
                        )}
                      </div>
                      <span className="shrink-0 rounded border border-slate-700 bg-slate-900 px-1.5 py-0.5 text-[10px] text-slate-300">
                        {addedByLabel(b.added_by)}
                      </span>
                    </div>
                    <div className="mt-1 text-[11px] text-slate-400">
                      Důvod: <span className="text-slate-200">{b.reason || "neuveden"}</span>
                    </div>
                    {fmtAddedAt(b.created_at) && (
                      <div className="text-[11px] text-slate-500">
                        Přidáno {fmtAddedAt(b.created_at)}
                      </div>
                    )}
                    <button
                      disabled={busy}
                      onClick={async () => {
                        if (
                          !confirmAction(
                            `Odebrat ${b.t212_ticker} z blacklistu? Agent ho pak bude smět znovu sledovat i koupit.`
                          )
                        ) {
                          return;
                        }
                        setBusy(true);
                        try {
                          await apiFetch(
                            `/api/seasons/${activeSeason.season_id}/blacklist/${b.id}`,
                            { method: "DELETE" }
                          );
                          await loadTickers(activeSeason.season_id);
                          setStatusMsg(
                            `Ticker ${b.t212_ticker} odebrán z blacklistu — agent ho smí znovu sledovat i koupit.`
                          );
                        } catch (err: any) {
                          setStatusMsg(err.message);
                        } finally {
                          setBusy(false);
                        }
                      }}
                      className="mt-2 inline-flex items-center gap-1 rounded border border-slate-600 bg-slate-800 px-2 py-1 text-[11px] text-slate-200 hover:bg-slate-700 disabled:opacity-50"
                    >
                      <Trash2 className="w-3 h-3" />
                      Odebrat z blacklistu
                    </button>
                  </div>
                ))}
              </div>
            )}

            <form onSubmit={handleAddBlacklist} className="space-y-2">
              <div className="text-xs font-medium text-slate-300">Zakázat ticker</div>
              <div className="flex flex-wrap gap-2">
                <input
                  value={blacklistTicker}
                  onChange={(e) => setBlacklistTicker(e.target.value)}
                  placeholder="Ticker (např. TSLA nebo TSLA_US_EQ)"
                  aria-label="Ticker na blacklist"
                  className="min-w-48 flex-1 bg-slate-950 border border-slate-700 rounded-lg px-3 py-2 text-xs font-mono uppercase"
                />
                <input
                  value={blacklistReason}
                  onChange={(e) => setBlacklistReason(e.target.value)}
                  placeholder="Důvod zákazu (povinný)"
                  aria-label="Důvod zákazu tickeru"
                  className="min-w-48 flex-[2] bg-slate-950 border border-slate-700 rounded-lg px-3 py-2 text-xs"
                />
                <button
                  type="submit"
                  disabled={busy || !blacklistTicker.trim() || !blacklistReason.trim()}
                  className="inline-flex items-center gap-1 px-3 py-2 rounded-lg bg-rose-500/15 border border-rose-500/40 text-rose-300 hover:bg-rose-500/25 text-xs disabled:opacity-50"
                >
                  <Ban className="w-3.5 h-3.5" />
                  Na blacklist
                </button>
              </div>
              <p className="text-[11px] text-slate-500">
                Důvod je povinný a zůstane u záznamu vidět — stejně jako u zákazů, které přidá
                agent. Odebrat záznam z blacklistu můžeš jen ty.
              </p>
            </form>
          </div>
        </section>
      )}

      {/* 4. Quotas & agy PTY Login */}
      {show("model", "model kvóty agy antigravity openrouter nvidia groq z.ai openai gemini mistral deepseek xai together fireworks cerebras ollama lm studio vlastní provider směrování routing klíče limity rezerva přihlášení devil deník post-mortem záloha fallback") && (
        <ModelRoutingPanel setStatusMsg={setStatusMsg} />
      )}
      {show("model", "model kvóty agy antigravity openrouter limity rezerva přihlášení") && (
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <form onSubmit={handleSaveQuotas} className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
          <h2 className="text-sm font-semibold flex items-center gap-2">
            <ShieldCheck className="w-4 h-4 text-sky-400" />
            Limity modelů
          </h2>
          <div className="grid grid-cols-2 gap-3 text-xs">
            <label className="block">
              <span className="text-slate-400">5h rezerva pro tebe (%)</span>
              <input value={floor5h} onChange={(e) => setFloor5h(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2" />
            </label>
            <label className="block">
              <span className="text-slate-400">Týdenní rezerva (%)</span>
              <input value={floorWeekly} onChange={(e) => setFloorWeekly(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2" />
            </label>
            <label className="block">
              <span className="text-slate-400">5h strop bota (%)</span>
              <input value={cap5h} onChange={(e) => setCap5h(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2" />
            </label>
            <label className="block">
              <span className="text-slate-400">Týdenní strop bota (%)</span>
              <input value={capWeekly} onChange={(e) => setCapWeekly(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2" />
            </label>
            <label className="block">
              <span className="text-slate-400">OpenRouter denní limit</span>
              <input type="number" value={orLimit} onChange={(e) => setOrLimit(Number(e.target.value))} className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2" />
            </label>
            <label className="block">
              <span className="text-slate-400">Urgentní rezerva (req/den)</span>
              <input type="number" value={orReserve} onChange={(e) => setOrReserve(Number(e.target.value))} className="mt-1 w-full bg-slate-950 border border-slate-700 rounded-lg px-3 py-2" />
            </label>
          </div>
          <label className="block text-xs">
            <span className="text-slate-400">Režim při kritickém rozhodnutí po vyčerpání agy</span>
            <CustomSelect
              ariaLabel="Režim při kritickém rozhodnutí"
              className="mt-1 w-full"
              value={critMode}
              onChange={setCritMode}
              options={[
                { value: "FALLBACK", label: "FALLBACK na openrouter/free" },
                { value: "DEFER", label: "DEFER do resetu 5h okna + notifikace" },
              ]}
            />
          </label>
          {quotasData?.model_costs && (
            <p className="text-[11px] leading-relaxed text-slate-400">
              OpenRouter dnes: {quotasData.openrouter_used_today ?? 0} / {orLimit} volání
              (free modely stojí 0 Kč, ale kvóta platí). Celkem známá cena
              všech volání: {quotasData.model_costs.known_cost_czk} Kč za{" "}
              {quotasData.model_costs.calls} volání
              {quotasData.model_costs.unknown_cost_calls
                ? `, ${quotasData.model_costs.unknown_cost_calls} s neznámou cenou`
                : ""}
              .
            </p>
          )}
          <button type="submit" disabled={busy} className="w-full py-2 rounded-lg bg-sky-500/20 border border-sky-500/40 text-sky-300 font-semibold text-xs">
            Uložit kvóty
          </button>
        </form>

        <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold">Připojit Antigravity (`agy`)</h2>
            {quotasData?.agy_live?.available ? (
              <CheckCircle2 className="w-4 h-4 text-emerald-400" />
            ) : (
              <AlertTriangle className="w-4 h-4 text-amber-400" />
            )}
          </div>
          {quotasData?.agy_live?.available && quotasData.agy_live.buckets && (
            <div className="text-xs space-y-1">
              {Object.entries<any>(quotasData.agy_live.buckets).map(([id, b]) => (
                <div key={id} className="flex justify-between font-mono">
                  <span className="text-slate-400">{id}</span>
                  <span className="text-slate-200">
                    zbývá {b.remaining_pct} %{b.reset_at ? ` · reset ${new Date(b.reset_at).toLocaleString("cs-CZ")}` : ""}
                  </span>
                </div>
              ))}
            </div>
          )}
          {quotasData?.agy_live && !quotasData.agy_live.available && quotasData.agy_live.reason && (
            <p className="text-xs text-amber-300">Kvótu agy nelze přečíst: {quotasData.agy_live.reason}</p>
          )}
          <p className="text-xs text-slate-400">
            Izolovaný profil <code className="text-slate-300">/data/agy/&lt;user_id&gt;</code> s natvrdo nastaveným{" "}
            <code className="text-slate-300">&quot;useG1Credits&quot;: false</code>.
          </p>
          <button
            onClick={async () => {
              const res = await apiFetch<any>("/api/agy/login/start", { method: "POST" });
              setAgyLoginState(res);
            }}
            className="px-4 py-2 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-600 text-xs font-medium"
          >
            Přihlásit agy
          </button>
          {agyLoginState && (
            <div className="bg-slate-950 border border-slate-800 rounded-lg p-3 space-y-2 text-xs">
              <div className="font-mono text-slate-300">Stav: {agyLoginState.status}</div>
              {agyLoginState.message && <div className="text-amber-300">{agyLoginState.message}</div>}
              {agyLoginState.detail && (
                <pre className="whitespace-pre-wrap break-words text-slate-400 font-mono">{agyLoginState.detail}</pre>
              )}
              {agyLoginState.oauth_url && (
                <a href={agyLoginState.oauth_url} target="_blank" rel="noreferrer" className="block text-emerald-400 underline break-all">
                  {agyLoginState.oauth_url}
                </a>
              )}
              {agyLoginState.status === "awaiting_code" && (
                <div className="flex gap-2 pt-2">
                  <input
                    value={agyCode}
                    onChange={(e) => setAgyCode(e.target.value)}
                    placeholder="Vlož přihlašovací kód…"
                    className="flex-1 bg-slate-900 border border-slate-700 rounded px-2.5 py-1.5"
                  />
                  <button
                    onClick={async () => {
                      const res = await apiFetch<any>("/api/agy/login/code", {
                        method: "POST",
                        body: JSON.stringify({ code: agyCode }),
                      });
                      setAgyLoginState(res);
                      setAgyCode("");
                      await onRefreshCore();
                    }}
                    className="px-3 py-1.5 rounded bg-emerald-500 text-slate-950 font-semibold"
                  >
                    Odeslat
                  </button>
                </div>
              )}
            </div>
          )}
        </div>
      </div>
      )}

      {show("model", "model kvóty cena běhů náklady tokeny") && activeSeason && (
        <AgentEconomyPanel seasonId={activeSeason.season_id} setStatusMsg={setStatusMsg} />
      )}

      {/* Prompty */}
      {show("prompts", "prompty verze systémový prompt devil") && (
      <section className="ow-card space-y-4 border border-line bg-surface">
        <h2 className="flex items-center gap-1 text-sm font-semibold">
          Verze promptů
          <HelpTip text="Systémový prompt určuje, jak agent uvažuje. Nová verze se uloží vedle starých, stará se nepřepíše." />
        </h2>
        <div className="flex flex-wrap gap-2 text-xs">
          {promptVersions.map((pv) => (
            <span key={pv.id} className="px-2.5 py-1 rounded bg-slate-950 border border-slate-700 font-mono text-emerald-300" title={pv.parent_version_tag ? `vychází z ${pv.parent_version_tag}` : undefined}>
              {pv.version_tag}
              <span className="ml-1 text-[10px] text-slate-400">
                {pv.is_system ? "systémová" : pv.source === "agent_proposal" ? "schválený návrh agenta" : "tvoje"}
              </span>
            </span>
          ))}
        </div>
        <div className="grid grid-cols-1 md:grid-cols-4 gap-3 text-xs">
          <input
            value={newPromptTag}
            onChange={(e) => setNewPromptTag(e.target.value)}
            placeholder="Tag (např. v2)"
            className="bg-slate-950 border border-slate-700 rounded-lg px-3 py-2 font-mono"
          />
          <input
            value={newSysPrompt}
            onChange={(e) => setNewSysPrompt(e.target.value)}
            placeholder="Systémový prompt..."
            className="md:col-span-2 bg-slate-950 border border-slate-700 rounded-lg px-3 py-2"
          />
          <button
            disabled={busy}
            onClick={async () => {
              const base = promptVersions[0];
              if (!base) return;
              setBusy(true);
              try {
                await apiFetch("/api/prompts", {
                  method: "POST",
                  body: JSON.stringify({
                    version_tag: newPromptTag,
                    system_prompt: newSysPrompt,
                    bootstrap_prompt: base.bootstrap_prompt,
                    devil_advocate_prompt: base.devil_advocate_prompt,
                  }),
                });
                await loadSettingsData();
                setStatusMsg(`Verze promptu '${newPromptTag}' vytvořena.`);
              } catch (err: any) {
                setStatusMsg(err.message);
              } finally {
                setBusy(false);
              }
            }}
            className="py-2 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-600 font-semibold"
          >
            Uložit novou verzi
          </button>
        </div>
      </section>
      )}
      {show("prompts", "prompty historie vliv návrhy schválení") && activeSeason && (
        <AgentEconomyPanel seasonId={activeSeason.season_id} setStatusMsg={setStatusMsg} />
      )}
    </div>
  );
}
