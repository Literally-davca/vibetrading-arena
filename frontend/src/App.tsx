import React, { useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  BarChart3,
  Bell,
  BookOpen,
  Bot,
  Brain,
  CheckCircle2,
  Download,
  Info,
  LogOut,
  Monitor,
  Moon,
  Pencil,
  PauseCircle,
  PlayCircle,
  Radio,
  RefreshCw,
  Settings,
  ShieldAlert,
  Sun,
  Terminal,
  Trash2,
  X,
} from "lucide-react";
import { apiFetch, confirmAction, SeasonHud } from "./api/client";
import { AgentThinking } from "./components/AgentThinking";
import { SettingsPanel } from "./components/SettingsPanel";
import { ArenaSettingsExtras, InsightsPanel } from "./components/InsightsPanel";
import { CustomSelect } from "./components/ui";
import { cs } from "./i18n/cs";

type TabKey = "hud" | "agents" | "monitors" | "journal" | "thinking" | "evaluations" | "settings";
type ThemePref = "system" | "light" | "dark";

const fmtNum = (v: string | number | null | undefined, digits = 2) =>
  v === null || v === undefined || v === ""
    ? "—"
    : Number(v).toLocaleString("cs-CZ", {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
      });

export default function App() {
  const [tab, setTabState] = useState<TabKey>(() => {
    const h = window.location.hash.replace("#", "") as TabKey;
    return ["hud", "agents", "monitors", "journal", "thinking", "evaluations", "settings"].includes(h)
      ? h
      : "hud";
  });
  const setTab = (t: TabKey) => {
    setTabState(t);
    window.history.replaceState(null, "", `#${t}`);
  };
  const [user, setUser] = useState<{ id: string; email: string; display_name: string } | null>(null);
  const [authError, setAuthError] = useState(false);
  const [seasons, setSeasons] = useState<SeasonHud[]>([]);
  const [selectedId, setSelectedId] = useState<string>("");
  const [monitorsData, setMonitorsData] = useState<any>(null);
  const [journalData, setJournalData] = useState<any>(null);
  const [evalData, setEvalData] = useState<any>(null);
  const [quotasData, setQuotasData] = useState<any>(null);
  const [notifications, setNotifications] = useState<any[]>([]);
  const [showNotifs, setShowNotifs] = useState(false);
  const [wsConnected, setWsConnected] = useState(false);
  const [dryRunResult, setDryRunResult] = useState<any>(null);
  const [replayTicker, setReplayTicker] = useState("AAPL");
  const [replayCalls, setReplayCalls] = useState(5);
  const [replayResult, setReplayResult] = useState<any>(null);
  const [filterProvider, setFilterProvider] = useState("");
  const [filterModel, setFilterModel] = useState("");
  const [filterPrompt, setFilterPrompt] = useState("");
  const [busy, setBusy] = useState(false);
  const [editingWakeup, setEditingWakeup] = useState<any>(null);
  const [wakeupFocus, setWakeupFocus] = useState("");
  const [wakeupNote, setWakeupNote] = useState("");
  const [wakeupPriority, setWakeupPriority] = useState("routine");
  const [wakeupRunAt, setWakeupRunAt] = useState("");
  const [dryRunAt, setDryRunAt] = useState<string | null>(null);
  const [toasts, setToasts] = useState<Array<{ id: number; msg: string; error: boolean }>>([]);
  const [themePref, setThemePref] = useState<ThemePref>(
    () => (localStorage.getItem("vta-theme") as ThemePref) || "system"
  );

  // Toasts stay pinned bottom-right (never off-screen) and auto-dismiss.
  function setStatusMsg(msg: string) {
    if (!msg) return;
    const id = Date.now() + Math.random();
    const error = /chyba|error|failed|http \d|defer|hard_fail/i.test(msg);
    setToasts((t) => [...t.slice(-3), { id, msg, error }]);
    window.setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), error ? 10000 : 6000);
  }

  useEffect(() => {
    localStorage.setItem("vta-theme", themePref);
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const apply = () =>
      (document.documentElement.dataset.theme =
        themePref === "system" ? (mq.matches ? "dark" : "light") : themePref);
    apply();
    mq.addEventListener("change", apply);
    return () => mq.removeEventListener("change", apply);
  }, [themePref]);

  const themeToggle = (
    <button
      onClick={() =>
        setThemePref((t) => (t === "system" ? "light" : t === "light" ? "dark" : "system"))
      }
      className="inline-flex items-center gap-1.5 rounded-full border border-line-strong bg-surface px-3 py-1.5 text-xs font-medium text-ink-2 hover:bg-chip"
      title="Motiv: systém / světlý / tmavý"
      aria-label={`Motiv: ${themePref}. Přepnout motiv`}
    >
      {themePref === "system" ? (
        <Monitor className="h-3.5 w-3.5" />
      ) : themePref === "light" ? (
        <Sun className="h-3.5 w-3.5" />
      ) : (
        <Moon className="h-3.5 w-3.5" />
      )}
      {themePref === "system" ? "Systém" : themePref === "light" ? "Světlý" : "Tmavý"}
    </button>
  );

  const toastStack = (
    <div className="pointer-events-none fixed bottom-4 right-4 z-50 flex w-[min(24rem,calc(100vw-2rem))] flex-col gap-2">
      {toasts.map((t) => (
        <div
          key={t.id}
          role={t.error ? "alert" : "status"}
          className={`ow-toast pointer-events-auto flex items-start gap-2.5 rounded-xl border bg-surface px-4 py-3 text-xs leading-relaxed text-ink ${
            t.error ? "border-rose-500/50" : "border-line"
          }`}
        >
          {t.error ? (
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-rose-400" />
          ) : /\.\.\.$|…$/.test(t.msg) ? (
            <Info className="mt-0.5 h-4 w-4 shrink-0 text-accent" />
          ) : (
            <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-400" />
          )}
          <span className="min-w-0 flex-1 break-words">{t.msg}</span>
          <button
            onClick={() => setToasts((x) => x.filter((y) => y.id !== t.id))}
            className="shrink-0 rounded-full p-0.5 text-muted hover:text-ink"
            aria-label="Zavřít oznámení"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      ))}
    </div>
  );

  const activeSeason = seasons.find((s) => s.season_id === selectedId) || seasons[0] || null;

  async function loadCore() {
    try {
      const me = await apiFetch<{ id: string; email: string; display_name: string }>("/api/auth/me");
      setUser(me);
      setAuthError(false);
      const list = await apiFetch<SeasonHud[]>("/api/seasons");
      setSeasons(list);
      if (list.length > 0 && !list.some((x) => x.season_id === selectedId)) {
        setSelectedId(list[0].season_id);
      }
      const [q, notifs] = await Promise.all([
        apiFetch<any>("/api/settings/quotas"),
        apiFetch<any[]>("/api/notifications"),
      ]);
      setQuotasData(q);
      setNotifications(notifs);
    } catch {
      setAuthError(true);
    }
  }

  async function loadSeasonDetails(seasonId: string) {
    try {
      const qs = new URLSearchParams();
      if (filterProvider) qs.set("provider", filterProvider);
      if (filterModel) qs.set("model_used", filterModel);
      if (filterPrompt) qs.set("prompt_version", filterPrompt);
      const qStr = qs.toString() ? `?${qs.toString()}` : "";
      const [m, j, e] = await Promise.all([
        apiFetch<any>(`/api/seasons/${seasonId}/monitors`),
        apiFetch<any>(`/api/seasons/${seasonId}/journal`),
        apiFetch<any>(`/api/seasons/${seasonId}/evaluations${qStr}`),
      ]);
      setMonitorsData(m);
      setJournalData(j);
      setEvalData(e);
    } catch {
      // ignore transient errors
    }
  }

  useEffect(() => {
    loadCore();
    const proto = window.location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${window.location.host}/ws/hud`);
    ws.onopen = () => {
      setWsConnected(true);
      ws.send("ping");
    };
    ws.onclose = () => setWsConnected(false);
    ws.onerror = () => setWsConnected(false);
    const timer = window.setInterval(() => {
      if (ws.readyState === WebSocket.OPEN) ws.send("ping");
    }, 30000);
    return () => {
      window.clearInterval(timer);
      ws.close();
    };
  }, []);

  useEffect(() => {
    if (activeSeason) {
      loadSeasonDetails(activeSeason.season_id);
    }
  }, [activeSeason?.season_id, tab, filterProvider, filterModel, filterPrompt]);

  async function handleToggleAutopilot() {
    if (!activeSeason) return;
    const enabling = !activeSeason.autopilot_enabled;
    if (
      enabling &&
      activeSeason.mode !== "VIRTUAL_OVERRIDE" &&
      !confirmAction(
        `Zapnout autopilota na LIVE sezóně "${activeSeason.season_name}" (${activeSeason.mode})? ` +
          `Bot bude samostatně obchodovat se skutečnými penězi (rozpočet ${activeSeason.initial_budget_czk} Kč).`
      )
    ) {
      return;
    }
    setBusy(true);
    try {
      await apiFetch(
        `/api/seasons/${activeSeason.season_id}/autopilot?enabled=${!activeSeason.autopilot_enabled}`,
        { method: "POST" }
      );
      await loadCore();
    } finally {
      setBusy(false);
    }
  }

  async function handleEmergencyPause() {
    if (!activeSeason) return;
    const nextPaused = activeSeason.status !== "paused";
    if (
      !confirmAction(
        nextPaused
          ? `Nouzově pozastavit sezónu "${activeSeason.season_name}"? Bot přestane obchodovat; SL/TP hlídače zůstanou nastavené a po obnovení se znovu aktivují.`
          : `Obnovit sezónu "${activeSeason.season_name}"? Bot znovu začne obchodovat a SL/TP hlídače se znovu aktivují.`
      )
    ) {
      return;
    }
    setBusy(true);
    try {
      await apiFetch(
        `/api/seasons/${activeSeason.season_id}/emergency-pause?paused=${nextPaused}`,
        { method: "POST" }
      );
      await loadCore();
    } finally {
      setBusy(false);
    }
  }

  async function handleDryRun() {
    if (!activeSeason) return;
    setBusy(true);
    setStatusMsg("Spouštím Dry-Run (bez exekuce)...");
    try {
      const res = await apiFetch<any>(`/api/seasons/${activeSeason.season_id}/dry-run`, {
        method: "POST",
      });
      setDryRunResult(res);
      setDryRunAt(new Date().toISOString());
      setStatusMsg(res.ok ? "Dry-Run dokončen." : `Dry-Run: ${res.error || "DEFER"}`);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleReconcile() {
    if (!activeSeason) return;
    setBusy(true);
    try {
      const res = await apiFetch<any>(`/api/seasons/${activeSeason.season_id}/reconcile`, {
        method: "POST",
      });
      setStatusMsg(
        `Rekonciliace hotova: ${res.orders.reconciled} vyplněno, ${res.orders.cancelled} zrušeno, ${res.halted_tickers.length} zastavených tickerů.`
      );
      await loadCore();
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleLogout() {
    try {
      await apiFetch("/api/auth/logout", { method: "POST" });
    } catch {
      // Even if the request fails, drop local state and show the login screen.
    }
    setUser(null);
    setSeasons([]);
    setSelectedId("");
    setAuthError(true);
  }

  async function handleDeleteSeason() {
    if (!activeSeason) return;
    if (
      !confirmAction(
        `Smazat sezónu "${activeSeason.season_name}" včetně pozic, hlídačů a deníku? Tuto akci nelze vrátit.`
      )
    ) {
      return;
    }
    setBusy(true);
    try {
      await apiFetch(`/api/seasons/${activeSeason.season_id}`, { method: "DELETE" });
      setStatusMsg(`Sezóna "${activeSeason.season_name}" smazána.`);
      await loadCore();
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleDeleteMonitor(monitor: any) {
    if (!activeSeason) return;
    if (
      !confirmAction(
        `Smazat hlídače ${monitor.yf_ticker} (${monitor.condition} @ ${monitor.threshold})?`
      )
    ) {
      return;
    }
    setBusy(true);
    try {
      await apiFetch(`/api/seasons/${activeSeason.season_id}/monitors/${monitor.id}`, {
        method: "DELETE",
      });
      await loadSeasonDetails(activeSeason.season_id);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  function startEditWakeup(wakeup: any) {
    setEditingWakeup(wakeup);
    setWakeupFocus(wakeup.focus || "");
    setWakeupNote(wakeup.context_note || "");
    setWakeupPriority(wakeup.priority || "routine");
    const d = new Date(wakeup.run_at_utc);
    const pad = (n: number) => String(n).padStart(2, "0");
    setWakeupRunAt(
      `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
    );
  }

  async function handleSaveWakeup() {
    if (!activeSeason || !editingWakeup) return;
    const runAt = new Date(wakeupRunAt);
    if (Number.isNaN(runAt.getTime()) || runAt.getTime() <= Date.now()) {
      setStatusMsg("Čas kontroly musí být v budoucnosti.");
      return;
    }
    setBusy(true);
    try {
      await apiFetch(
        `/api/seasons/${activeSeason.season_id}/wakeups/${editingWakeup.id}`,
        {
          method: "PATCH",
          body: JSON.stringify({
            focus: wakeupFocus,
            context_note: wakeupNote,
            priority: wakeupPriority,
            run_at_utc: runAt.toISOString(),
          }),
        }
      );
      setEditingWakeup(null);
      setStatusMsg("Naplánovaná kontrola upravena.");
      await loadSeasonDetails(activeSeason.season_id);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleCancelWakeup(wakeup: any) {
    if (!activeSeason) return;
    if (
      !confirmAction(
        `Zrušit naplánovanou kontrolu ${wakeup.run_at_utc.slice(0, 16)} UTC${
          wakeup.focus ? ` (${wakeup.focus})` : ""
        }? Agent si případně naplánuje jinou.`
      )
    ) {
      return;
    }
    setBusy(true);
    try {
      await apiFetch(
        `/api/seasons/${activeSeason.season_id}/wakeups/${wakeup.id}/cancel`,
        { method: "POST" }
      );
      if (editingWakeup?.id === wakeup.id) setEditingWakeup(null);
      setStatusMsg("Naplánovaná kontrola zrušena.");
      await loadSeasonDetails(activeSeason.season_id);
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  if (authError && !user) {
    return (
      <div className="flex min-h-svh items-center justify-center bg-canvas p-6 text-ink">
        <div className="ow-card w-full max-w-md space-y-5 border border-line bg-surface p-8 text-center">
          <div className="mx-auto w-12 h-12 rounded-lg bg-emerald-500/15 border border-emerald-500/30 flex items-center justify-center">
            <Bot className="w-6 h-6 text-emerald-400" />
          </div>
          <h1 className="text-2xl font-semibold tracking-tight">{cs.appName}</h1>
          <p className="text-sm text-slate-400">
            Přihlas se přes svůj Authentik účet pro přístup do izolované AI trading arény.
          </p>
          <a
            href="/api/auth/login"
            className="inline-flex items-center justify-center w-full px-4 py-2.5 rounded-lg bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold transition"
          >
            {cs.actions.loginAuthentik}
          </a>
          <div className="flex justify-center">{themeToggle}</div>
        </div>
        {toastStack}
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 flex flex-col">
      {/* Top Bar */}
      <header className="border-b border-slate-800/80 bg-slate-900/70 backdrop-blur sticky top-0 z-20">
        <div className="max-w-7xl mx-auto px-4 py-3 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <div className="w-8 h-8 rounded-lg bg-emerald-500/15 border border-emerald-500/30 flex items-center justify-center">
              <Terminal className="w-4 h-4 text-emerald-400" />
            </div>
            <div>
              <div className="font-semibold text-sm tracking-wide flex items-center gap-2">
                <span>{cs.appName}</span>
                <span
                  title={wsConnected ? "WebSocket HUD připojen" : "WebSocket offline"}
                  className={`w-2 h-2 rounded-full ${wsConnected ? "bg-emerald-400" : "bg-slate-600"}`}
                />
                {activeSeason && (
                  <span className="text-xs px-2 py-0.5 rounded bg-slate-800 text-slate-300 font-mono">
                    {activeSeason.mode}
                  </span>
                )}
              </div>
              <div className="text-xs text-slate-400">{user?.email}</div>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {seasons.length > 0 && (
              <CustomSelect
                ariaLabel="Vybrat sezónu"
                className="w-56 max-w-full"
                value={activeSeason?.season_id || ""}
                onChange={setSelectedId}
                options={seasons.map((s) => ({
                  value: s.season_id,
                  label: `#${s.season_number} ${s.season_name} (${s.duration_days}d)`,
                }))}
              />
            )}

            {themeToggle}

            <button
              onClick={() => setShowNotifs(!showNotifs)}
              className="relative p-1.5 rounded-lg bg-slate-800 border border-slate-700 text-slate-300 hover:text-white"
              title="Notifikace"
            >
              <Bell className="w-4 h-4" />
              {notifications.length > 0 && (
                <span className="absolute -top-1 -right-1 px-1 text-[10px] rounded-full bg-emerald-500 text-slate-950 font-bold">
                  {notifications.length}
                </span>
              )}
            </button>

            <button
              onClick={handleLogout}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-slate-800 border border-slate-700 text-slate-200 hover:bg-slate-700"
              title="Odhlásit se"
            >
              <LogOut className="w-3.5 h-3.5" />
              Odhlásit
            </button>

            {activeSeason && activeSeason.mode !== "VIRTUAL_OVERRIDE" && (
              <button
                onClick={handleReconcile}
                disabled={busy}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-slate-800 border border-slate-700 text-slate-200 hover:bg-slate-700"
              >
                <RefreshCw className="w-3.5 h-3.5" />
                Rekonciliace
              </button>
            )}

            {activeSeason && (
              <>
                <button
                  onClick={handleToggleAutopilot}
                  disabled={busy}
                  className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium border transition ${
                    activeSeason.autopilot_enabled
                      ? "bg-emerald-500/15 border-emerald-500/40 text-emerald-300"
                      : "bg-slate-800 border-slate-700 text-slate-400"
                  }`}
                >
                  <Bot className="w-3.5 h-3.5" />
                  {activeSeason.autopilot_enabled ? cs.actions.autopilotOn : cs.actions.autopilotOff}
                </button>

                <button
                  onClick={handleDryRun}
                  disabled={busy}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-sky-500/15 border border-sky-500/40 text-sky-300 hover:bg-sky-500/25 transition"
                >
                  <Activity className="w-3.5 h-3.5" />
                  {cs.actions.dryRun}
                </button>

                <button
                  onClick={handleEmergencyPause}
                  disabled={busy}
                  className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border transition ${
                    activeSeason.status === "paused"
                      ? "bg-amber-500/20 border-amber-500/50 text-amber-300"
                      : "bg-rose-500/15 border-rose-500/40 text-rose-300 hover:bg-rose-500/25"
                  }`}
                >
                  {activeSeason.status === "paused" ? (
                    <PlayCircle className="w-3.5 h-3.5" />
                  ) : (
                    <PauseCircle className="w-3.5 h-3.5" />
                  )}
                  {activeSeason.status === "paused" ? cs.actions.resumeSeason : cs.actions.emergencyPause}
                </button>

                <button
                  onClick={handleDeleteSeason}
                  disabled={busy}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-slate-800 border border-slate-700 text-slate-400 hover:text-rose-300 hover:border-rose-500/40 transition"
                  title="Smazat sezónu"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                  Smazat sezónu
                </button>
              </>
            )}
          </div>
        </div>

        {/* Navigation Tabs */}
        <nav className="max-w-7xl mx-auto px-4 flex gap-1 overflow-x-auto">
          {(
            [
              ["hud", cs.nav.hud, Activity],
              ["agents", cs.nav.agents, Bot],
              ["journal", cs.nav.journal, BookOpen],
              ["monitors", cs.nav.monitors, Radio],
              ["thinking", cs.nav.thinking, Brain],
              ["evaluations", cs.nav.evaluations, BarChart3],
              ["settings", cs.nav.settings, Settings],
            ] as const
          ).map(([key, label, Icon]) => (
            <button
              key={key}
              onClick={() => setTab(key)}
              className={`inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium border-b-2 transition whitespace-nowrap ${
                tab === key
                  ? "border-emerald-400 text-emerald-300"
                  : "border-transparent text-slate-400 hover:text-slate-200"
              }`}
            >
              <Icon className="w-3.5 h-3.5" />
              {label}
            </button>
          ))}
        </nav>
      </header>

      {/* Main Content */}
      <main key={tab} className="max-w-7xl w-full mx-auto px-4 py-6 flex-1 space-y-6 ow-fade-in">
        {showNotifs && (
          <div className="bg-slate-900 border border-slate-700 rounded-xl p-4 space-y-2">
            <div className="flex justify-between items-center text-xs font-semibold">
              <span>Notifikace ({notifications.length})</span>
              <button onClick={() => setShowNotifs(false)} className="text-slate-400 hover:text-white">
                Zavřít
              </button>
            </div>
            {notifications.length === 0 ? (
              <div className="text-xs text-slate-400">Žádné notifikace.</div>
            ) : (
              <div className="space-y-1.5 max-h-56 overflow-y-auto">
                {notifications.map((n) => (
                  <div key={n.id} className="bg-slate-950 border border-slate-800 rounded p-2.5 text-xs">
                    <div className="font-semibold text-slate-200">{n.title}</div>
                    <div className="text-slate-400 mt-0.5">{n.message}</div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {/* TAB 1: HUD */}
        {tab === "hud" && (
          <>
            {!activeSeason ? (
              <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-8 text-center text-slate-400 text-sm">
                {cs.hud.noSeasons}
              </div>
            ) : (
              <div className="space-y-6">
                <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
                  <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4">
                    <div className="text-xs text-slate-400">{cs.hud.dayOf}</div>
                    <div className="text-2xl font-bold font-mono-num mt-1">
                      {activeSeason.day_current} / {activeSeason.duration_days}
                    </div>
                    <div className="text-xs text-slate-500 mt-1">
                      {cs.hud.remaining}: {activeSeason.days_remaining} d
                    </div>
                  </div>

                  <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4">
                    <div className="text-xs text-slate-400">{cs.hud.equity}</div>
                    <div className="text-2xl font-bold font-mono-num mt-1">
                      {fmtNum(activeSeason.equity_czk)} Kč
                    </div>
                    <div className="text-xs text-slate-500 mt-1">
                      Start: {fmtNum(activeSeason.initial_budget_czk)} Kč
                    </div>
                  </div>

                  <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4">
                    <div className="text-xs text-slate-400">{cs.hud.pnl}</div>
                    <div
                      className={`text-2xl font-bold font-mono-num mt-1 ${
                        Number(activeSeason.pnl_czk) >= 0 ? "text-emerald-400" : "text-rose-400"
                      }`}
                    >
                      {Number(activeSeason.pnl_czk) >= 0 ? "+" : ""}
                      {activeSeason.pnl_pct} %
                    </div>
                    <div className="text-xs text-slate-500 mt-1">
                      {fmtNum(activeSeason.pnl_czk)} Kč (cíl +{fmtNum(activeSeason.target_min_return_pct)} %)
                    </div>
                    <div className="text-xs text-slate-500 mt-1">
                      Riziko: {activeSeason.risk_appetite_label} · zbývá z rozpočtu na ztrátu{" "}
                      {fmtNum(activeSeason.loss_budget_remaining_czk)} / {fmtNum(activeSeason.loss_budget_czk)} Kč
                    </div>
                  </div>

                  <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4">
                    <div className="text-xs text-slate-400">Kvóta agy (5h / týden)</div>
                    <div className="text-lg font-bold font-mono-num mt-1">
                      {quotasData?.agy_live?.available
                        ? `${quotasData.agy_live.remaining_5h_pct}% / ${quotasData.agy_live.remaining_weekly_pct}%`
                        : "OpenRouter Free"}
                    </div>
                    <div className="text-xs text-slate-500 mt-1">
                      Stav: <span className="uppercase text-slate-300">{activeSeason.status}</span>
                    </div>
                  </div>
                </div>

                {/* Multi-currency Cash Pockets */}
                <section className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4">
                  <h2 className="text-sm font-semibold mb-3">{cs.hud.cashPockets}</h2>
                  <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                    {activeSeason.cash_pockets.map((p) => (
                      <div key={p.currency} className="bg-slate-950 border border-slate-800 rounded-lg p-3">
                        <div className="text-xs text-slate-400 font-mono">{p.currency}</div>
                        <div className="text-lg font-semibold font-mono-num">{fmtNum(p.amount)}</div>
                        <div className="text-[11px] text-slate-500">Rezervováno: {fmtNum(p.reserved_amount)}</div>
                      </div>
                    ))}
                  </div>
                </section>

                {/* Open Positions */}
                <section className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4">
                  <h2 className="text-sm font-semibold mb-3">{cs.hud.openPositions}</h2>
                  {activeSeason.positions.length === 0 ? (
                    <p className="text-xs text-slate-400">{cs.hud.noPositions}</p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full text-xs text-left font-mono-num">
                        <thead className="text-slate-400 border-b border-slate-800">
                          <tr>
                            <th className="py-2 pr-3">Ticker</th>
                            <th className="py-2 pr-3">Kusy</th>
                            <th className="py-2 pr-3">Vstup</th>
                            <th className="py-2 pr-3">Aktuálně</th>
                            <th className="py-2 pr-3">SL</th>
                            <th className="py-2">TP</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-800/60">
                          {activeSeason.positions.map((pos) => (
                            <tr key={pos.t212_ticker}>
                              <td className="py-2 pr-3 font-semibold text-slate-200">{pos.yf_ticker}</td>
                              <td className="py-2 pr-3">{fmtNum(pos.quantity, 6)}</td>
                              <td className="py-2 pr-3">
                                {fmtNum(pos.avg_entry_price)} {pos.currency}
                              </td>
                              <td className="py-2 pr-3">
                                {fmtNum(pos.current_price)} {pos.currency}
                              </td>
                              <td className="py-2 pr-3 text-rose-400">{pos.stop_loss ? fmtNum(pos.stop_loss) : "-"}</td>
                              <td className="py-2 text-emerald-400">{pos.take_profit ? fmtNum(pos.take_profit) : "-"}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>

                <InsightsPanel
                  activeSeason={activeSeason}
                  setStatusMsg={setStatusMsg}
                  onRefreshCore={loadCore}
                  section="overview"
                />

                {/* Dry-Run Inspector */}
                {dryRunResult && (
                  <section className="bg-slate-900 border border-sky-500/30 rounded-xl p-4 space-y-2">
                    <div className="flex items-center justify-between">
                      <h2 className="text-sm font-semibold text-sky-300">Dry-Run Inspektor</h2>
                      <span className="flex items-center gap-2">
                        <button
                          onClick={() => setTab("thinking")}
                          className="inline-flex items-center gap-1.5 rounded-full bg-accent-soft px-3 py-1.5 text-xs font-medium text-accent"
                        >
                          <Brain className="h-3.5 w-3.5" />
                          Otevřít v Myšlení agenta
                        </button>
                        <button
                          onClick={() => setDryRunResult(null)}
                          className="text-xs text-slate-400 hover:text-slate-200"
                        >
                          Zavřít
                        </button>
                      </span>
                    </div>
                    <pre className="text-[11px] bg-slate-950 p-3 rounded-lg overflow-x-auto text-slate-300 max-h-80">
                      {JSON.stringify(dryRunResult, null, 2)}
                    </pre>
                  </section>
                )}
              </div>
            )}
          </>
        )}

        {tab === "agents" && activeSeason && (
          <InsightsPanel
            activeSeason={activeSeason}
            setStatusMsg={setStatusMsg}
            onRefreshCore={loadCore}
            section="agents"
          />
        )}

        {/* TAB 2: MONITORS & ADMISSION CONTROLLER */}
        {tab === "monitors" && monitorsData && (
          <div className="space-y-4">
            <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 grid grid-cols-1 sm:grid-cols-3 gap-4">
              <div>
                <div className="text-xs text-slate-400">Globální yfinance sloty (80 % strop)</div>
                <div className="text-xl font-bold font-mono-num">
                  {monitorsData.budgets.global_yfinance_tickers_used} /{" "}
                  {monitorsData.budgets.global_yfinance_tickers_cap}
                </div>
              </div>
              <div>
                <div className="text-xs text-slate-400">Tvoje aktivní tickery</div>
                <div className="text-xl font-bold font-mono-num">
                  {monitorsData.budgets.user_yfinance_tickers_used} /{" "}
                  {monitorsData.budgets.user_yfinance_tickers_cap}
                </div>
              </div>
              <div>
                <div className="text-xs text-slate-400">Plánovaná LLM probuzení (24h)</div>
                <div className="text-xl font-bold font-mono-num">
                  {monitorsData.budgets.user_wakeups_24h_used} / {monitorsData.budgets.user_wakeups_24h_cap}
                </div>
              </div>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 overflow-x-auto">
                <h2 className="text-sm font-semibold mb-3">Aktivní hlídače (bez tokenů)</h2>
                {(monitorsData.monitors || []).length === 0 ? (
                  <p className="text-xs text-slate-400">Žádné aktivní hlídače.</p>
                ) : (
                  <table className="w-full text-xs text-left font-mono-num">
                    <thead className="text-slate-400 border-b border-slate-800">
                      <tr>
                        <th className="py-2 pr-2">Ticker</th>
                        <th className="py-2 pr-2">Podmínka</th>
                        <th className="py-2 pr-2">Práh</th>
                        <th className="py-2 pr-2">Tier</th>
                        <th className="py-2">Expirace</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800/60">
                      {monitorsData.monitors.map((m: any) => (
                        <tr key={m.id}>
                          <td className="py-2 pr-2 font-semibold">{m.yf_ticker}</td>
                          <td className="py-2 pr-2">{m.condition}</td>
                          <td className="py-2 pr-2">{m.threshold}</td>
                          <td className="py-2 pr-2">{m.poll_tier}</td>
                          <td className="py-2 pr-2 text-slate-400">{m.expires_at.slice(0, 16)}</td>
                          <td className="py-2">
                            <button
                              onClick={() => handleDeleteMonitor(m)}
                              disabled={busy}
                              className="p-1 text-slate-500 hover:text-rose-400"
                              title="Smazat hlídače"
                            >
                              <Trash2 className="w-3.5 h-3.5" />
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>

              <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 overflow-x-auto">
                <h2 className="text-sm font-semibold mb-3">Naplánované kontroly</h2>
                {(monitorsData.wakeups || []).length === 0 ? (
                  <p className="text-xs text-slate-400">Žádná naplánovaná probuzení.</p>
                ) : (
                  <table className="w-full text-xs text-left font-mono-num">
                    <thead className="text-slate-400 border-b border-slate-800">
                      <tr>
                        <th className="py-2 pr-2">Čas (UTC)</th>
                        <th className="py-2 pr-2">Priorita</th>
                        <th className="py-2 pr-2">Stav</th>
                        <th className="py-2">Zaměření / poznámka</th>
                        <th className="py-2">Akce</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800/60">
                      {monitorsData.wakeups.map((w: any) => (
                        <tr key={w.id}>
                          <td className="py-2 pr-2">{w.run_at_utc.slice(0, 16)}</td>
                          <td className="py-2 pr-2">{w.priority}</td>
                          <td className="py-2 pr-2 text-amber-300">
                            {w.status}
                            {w.overdue_seconds > 120 && (
                              <span className="block text-rose-300">
                                catch-up +{Math.round(w.overdue_seconds / 60)} min
                              </span>
                            )}
                          </td>
                          <td className="py-2 text-slate-300">
                            {w.focus && <span className="block text-accent">{w.focus}</span>}
                            {w.context_note}
                          </td>
                          <td className="py-2 whitespace-nowrap">
                            {(w.editable ?? ["pending", "deferred"].includes(w.status)) ? (
                              <>
                                <button
                                  onClick={() => startEditWakeup(w)}
                                  disabled={busy}
                                  className="p-1 text-slate-500 hover:text-accent"
                                  title="Upravit zaměření, čas a prioritu kontroly"
                                >
                                  <Pencil className="w-3.5 h-3.5" />
                                </button>
                                <button
                                  onClick={() => handleCancelWakeup(w)}
                                  disabled={busy}
                                  className="p-1 text-slate-500 hover:text-rose-400"
                                  title="Zrušit naplánovanou kontrolu"
                                >
                                  <X className="w-3.5 h-3.5" />
                                </button>
                              </>
                            ) : (
                              <span className="text-slate-500">běží</span>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
                {editingWakeup && (
                  <div className="mt-3 space-y-2 border-t border-slate-800 pt-3">
                    <div className="text-xs font-semibold">Upravit naplánovanou kontrolu</div>
                    <label className="block text-xs text-slate-400">
                      Zaměření kontroly (focus)
                      <textarea
                        value={wakeupFocus}
                        onChange={(e) => setWakeupFocus(e.target.value)}
                        maxLength={1000}
                        rows={2}
                        className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-950 px-2 py-1.5 text-xs text-slate-200"
                        placeholder="Na co se má agent při kontrole primárně zaměřit"
                      />
                    </label>
                    <label className="block text-xs text-slate-400">
                      Poznámka
                      <input
                        value={wakeupNote}
                        onChange={(e) => setWakeupNote(e.target.value)}
                        maxLength={2000}
                        className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-950 px-2 py-1.5 text-xs text-slate-200"
                      />
                    </label>
                    <div className="flex flex-wrap items-end gap-2">
                      <label className="text-xs text-slate-400">
                        Čas kontroly (místní)
                        <input
                          type="datetime-local"
                          value={wakeupRunAt}
                          onChange={(e) => setWakeupRunAt(e.target.value)}
                          className="mt-1 block rounded-lg border border-slate-800 bg-slate-950 px-2 py-1.5 text-xs text-slate-200"
                        />
                      </label>
                      <CustomSelect
                        value={wakeupPriority}
                        onChange={setWakeupPriority}
                        ariaLabel="Priorita kontroly"
                        options={[
                          { value: "routine", label: "Běžná priorita" },
                          { value: "critical", label: "Kritická priorita" },
                        ]}
                      />
                      <button
                        onClick={handleSaveWakeup}
                        disabled={busy}
                        className="rounded-full bg-accent-soft px-3.5 py-2 text-xs font-medium text-accent disabled:opacity-50"
                      >
                        Uložit
                      </button>
                      <button
                        onClick={() => setEditingWakeup(null)}
                        disabled={busy}
                        className="rounded-full px-3.5 py-2 text-xs text-slate-400 disabled:opacity-50"
                      >
                        Zavřít
                      </button>
                    </div>
                  </div>
                )}
              </div>
            </div>
          </div>
        )}

        {/* TAB 3: JOURNAL & AUDIT */}
        {tab === "journal" && activeSeason && (
          <div className="space-y-4">
            <InsightsPanel
              activeSeason={activeSeason}
              setStatusMsg={setStatusMsg}
              onRefreshCore={loadCore}
              section="diary"
            />
            {journalData && (
            <>
            <button
              onClick={() => setTab("thinking")}
              className="inline-flex items-center gap-1.5 rounded-full bg-accent-soft px-3.5 py-2 text-xs font-medium text-accent"
            >
              <Brain className="h-3.5 w-3.5" />
              Myšlení agenta: vstupy, prompt, raw výstupy a rozhodnutí
            </button>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3">
              <h2 className="text-sm font-semibold">Záznamy běhů</h2>
              {journalData.journal.length === 0 ? (
                <p className="text-xs text-slate-400">Zatím žádné záznamy v deníku.</p>
              ) : (
                journalData.journal.map((j: any) => (
                  <div key={j.id} className="bg-slate-950 border border-slate-800 rounded-lg p-3 text-xs">
                    <div className="text-slate-400 font-mono mb-1">
                      [{j.entry_type}] {j.created_at}
                    </div>
                    <div className="text-slate-200">{j.summary}</div>
                  </div>
                ))
              )}
            </div>

            <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3">
              <h2 className="text-sm font-semibold">Audit obchodů a guardrailů</h2>
              {journalData.audit_log.length === 0 ? (
                <p className="text-xs text-slate-400">Zatím žádné záznamy v auditu.</p>
              ) : (
                journalData.audit_log.map((a: any) => (
                  <div key={a.id} className="bg-slate-950 border border-slate-800 rounded-lg p-3 text-xs">
                    <div className="flex justify-between font-mono">
                      <span className="font-semibold">
                        {a.action} {a.t212_ticker || ""}
                      </span>
                      <span
                        className={
                          a.status_code === "200" ? "text-emerald-400" : "text-amber-400"
                        }
                      >
                        {a.status_code}
                      </span>
                    </div>
                    <div className="text-slate-400 mt-1">{a.detail}</div>
                  </div>
                ))
              )}
            </div>
          </div>
            </>
            )}
          </div>
        )}

        {/* TAB: AGENT THINKING (read-only) */}
        {tab === "thinking" && (
          <AgentThinking
            activeSeason={activeSeason}
            journalData={journalData}
            evalData={evalData}
            monitorsData={monitorsData}
            dryRunResult={dryRunResult}
            dryRunAt={dryRunAt}
          />
        )}

        {/* TAB 4: EVALUATIONS & EXPORT */}
        {tab === "evaluations" && activeSeason && (
          <div className="space-y-4">
            <div className="flex flex-wrap gap-2">
              <button
                onClick={async () => {
                  const res = await apiFetch<any>(`/api/seasons/${activeSeason.season_id}/post-mortem`, {
                    method: "POST",
                  });
                  setStatusMsg(`Post-mortem vygenerováno (${res.lessons.length} bodů).`);
                }}
                className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium bg-emerald-500/15 border border-emerald-500/40 text-emerald-300"
              >
                <ShieldAlert className="w-3.5 h-3.5" />
                {cs.actions.postMortem}
              </button>
              <a
                href={`/api/seasons/${activeSeason.season_id}/export?format=csv`}
                className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium bg-slate-800 border border-slate-700 text-slate-200"
              >
                <Download className="w-3.5 h-3.5" />
                {cs.actions.exportCsv}
              </a>
              <a
                href={`/api/seasons/${activeSeason.season_id}/export?format=md`}
                className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium bg-slate-800 border border-slate-700 text-slate-200"
              >
                <Download className="w-3.5 h-3.5" />
                {cs.actions.exportMd}
              </a>
            </div>

            <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3">
              <h2 className="text-sm font-semibold">Historický replay promptu (bez rizika)</h2>
              <div className="flex flex-wrap items-end gap-3 text-xs">
                <label className="block">
                  <span className="text-slate-400">yfinance ticker</span>
                  <input
                    value={replayTicker}
                    onChange={(e) => setReplayTicker(e.target.value)}
                    className="mt-1 bg-slate-950 border border-slate-700 rounded-lg px-3 py-1.5 w-32 font-mono"
                  />
                </label>
                <label className="block">
                  <span className="text-slate-400">Max LLM volání (1–15)</span>
                  <input
                    type="number"
                    min={1}
                    max={15}
                    value={replayCalls}
                    onChange={(e) => setReplayCalls(Number(e.target.value))}
                    className="mt-1 bg-slate-950 border border-slate-700 rounded-lg px-3 py-1.5 w-28 font-mono"
                  />
                </label>
                <button
                  disabled={busy}
                  onClick={async () => {
                    setBusy(true);
                    setStatusMsg(`Spouštím Historical Replay pro ${replayTicker}...`);
                    try {
                      const res = await apiFetch<any>(`/api/seasons/${activeSeason.season_id}/replay`, {
                        method: "POST",
                        body: JSON.stringify({
                          yf_ticker: replayTicker,
                          lookback_days: 30,
                          max_llm_calls: Number(replayCalls),
                        }),
                      });
                      setReplayResult(res);
                      setStatusMsg(res.ok ? `Replay dokončen (${res.llm_calls_used} volání).` : res.error);
                    } catch (err: any) {
                      setStatusMsg(err.message);
                    } finally {
                      setBusy(false);
                    }
                  }}
                  className="px-3 py-1.5 rounded-lg bg-sky-500/20 border border-sky-500/40 text-sky-300 font-semibold"
                >
                  Spustit Replay
                </button>
              </div>
              {replayResult && (
                <pre className="text-[11px] bg-slate-950 p-3 rounded-lg overflow-x-auto text-slate-300 max-h-64">
                  {JSON.stringify(replayResult, null, 2)}
                </pre>
              )}
            </div>

            <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 overflow-x-auto space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-sm font-semibold">
                  Vyhodnocení tezí (Triple Barrier, Brier Score, Alpha, MAE, Grounding)
                </h2>
                <div className="flex flex-wrap gap-2 text-xs">
                  <CustomSelect
                    ariaLabel="Filtr providera"
                    className="w-44"
                    value={filterProvider}
                    onChange={setFilterProvider}
                    options={[
                      { value: "", label: "Všichni provideři" },
                      { value: "agy", label: "agy" },
                      { value: "anthropic", label: "anthropic" },
                      { value: "openrouter", label: "openrouter" },
                    ]}
                  />
                  <input
                    value={filterModel}
                    onChange={(e) => setFilterModel(e.target.value)}
                    placeholder="Filtr model_used..."
                    className="bg-slate-950 border border-slate-700 rounded px-2 py-1 w-36"
                  />
                  <input
                    value={filterPrompt}
                    onChange={(e) => setFilterPrompt(e.target.value)}
                    placeholder="Filtr prompt (v1)..."
                    className="bg-slate-950 border border-slate-700 rounded px-2 py-1 w-28"
                  />
                </div>
              </div>
              <table className="w-full text-xs text-left font-mono-num">
                <thead className="text-slate-400 border-b border-slate-800">
                  <tr>
                    <th className="py-2 pr-3">Ticker</th>
                    <th className="py-2 pr-3">Akce</th>
                    <th className="py-2 pr-3">Typ</th>
                    <th className="py-2 pr-3">Model</th>
                    <th className="py-2 pr-3">Grounding</th>
                    <th className="py-2 pr-3">Výsledek</th>
                    <th className="py-2 pr-3">Brier</th>
                    <th className="py-2">MAE %</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60">
                  {(evalData?.items || []).map((item: any) => (
                    <tr key={item.thesis_id}>
                      <td className="py-2 pr-3 font-semibold">{item.yf_ticker || "-"}</td>
                      <td className="py-2 pr-3">{item.action}</td>
                      <td className="py-2 pr-3">{item.executed ? "EXEC" : "PAPER"}</td>
                      <td className="py-2 pr-3 text-slate-300">{item.model_used}</td>
                      <td className="py-2 pr-3">{item.grounding_status}</td>
                      <td className="py-2 pr-3">{item.outcome}</td>
                      <td className="py-2 pr-3">{item.brier_score ?? "-"}</td>
                      <td className="py-2">{item.mae_pct ?? "-"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {/* TAB 5: SETTINGS & NEW SEASON */}
        {tab === "settings" && (
          <div className="space-y-6">
            <ArenaSettingsExtras
              activeSeason={activeSeason}
              setStatusMsg={setStatusMsg}
              onRefreshCore={loadCore}
            />
          <SettingsPanel
            activeSeason={activeSeason}
            quotasData={quotasData}
            onSeasonCreated={async (created) => {
              await loadCore();
              setSelectedId(created.season_id);
              setTab("hud");
            }}
            onRefreshCore={loadCore}
            setStatusMsg={setStatusMsg}
          />
          </div>
        )}
      </main>
      {toastStack}
    </div>
  );
}
