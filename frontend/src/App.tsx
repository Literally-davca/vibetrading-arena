import React, { useEffect, useState } from "react";
import {
  Activity,
  Archive,
  AlertTriangle,
  BarChart3,
  Bell,
  BookOpen,
  Bot,
  Brain,
  CheckCircle2,
  Download,
  Flag,
  Info,
  LogOut,
  Monitor,
  Moon,
  Pencil,
  PauseCircle,
  PlayCircle,
  Radio,
  RefreshCw,
  Rows3,
  Search,
  Settings,
  ShieldAlert,
  Sun,
  Terminal,
  Trash2,
  X,
} from "lucide-react";
import { apiFetch, confirmAction, providerLabel, SeasonHud, strategyLabel } from "./api/client";
import {
  ActionsMenu,
  AgentDot,
  AgentStatusPill,
  agentColor,
  agentTint,
} from "./components/agentUi";
import { AgentThinking } from "./components/AgentThinking";
import { FinalEvaluationPanel } from "./components/FinalEvaluation";
import { SettingsPanel } from "./components/SettingsPanel";
import { ArenaSettingsExtras, InsightsPanel } from "./components/InsightsPanel";
import { CustomSelect, DetailContent, DetailDrawer, HelpTip, Section } from "./components/ui";
import { cs } from "./i18n/cs";

type PageKey = "hud" | "agents" | "monitors" | "history" | "settings";
type HistoryTab = "diary" | "thinking" | "evaluations";
export type SettingsSection =
  | "risk" | "model" | "notifications" | "benchmark" | "tracked" | "keys" | "prompts" | "season";
type ThemePref = "system" | "light" | "dark";
type Density = "comfortable" | "compact";

const SETTINGS_SECTIONS: Array<[SettingsSection, string]> = [
  ["risk", "Riziko"],
  ["model", "Model a kvóty"],
  ["notifications", "Upozornění"],
  ["benchmark", "Benchmark"],
  ["tracked", "Sledované tickery"],
  ["keys", "Klíče a připojení"],
  ["prompts", "Prompty"],
  ["season", "Nová sezóna"],
];

/** Patch 10: what each settings section is for, shown above the section. */
const SETTINGS_HELP: Record<SettingsSection, string> = {
  risk: "Rozpočet na ztrátu, rizikovost, skener prudkých pohybů a trailing take-profit vybraného agenta. Změny platí od další kontroly.",
  model: "Který model rozhoduje o obchodech, zálohy při výpadku a limity volání. Model v horním pruhu je ten, který agent preferuje.",
  notifications: "Kam a o čem ti aréna posílá zprávy (obchody, chyby, shrnutí).",
  benchmark: "Index, se kterým se srovnává hodnota portfolia v grafu na Přehledu.",
  tracked: "Akcie, které agent sleduje a smí kupovat. Blacklist naopak sledování i nákup blokuje; agent do něj smí jen přidávat s důvodem.",
  keys: "Připojení k poskytovatelům modelů a k Trading 212. Klíče se ukládají šifrovaně a nikdy se nezobrazují zpět.",
  prompts: "Systémový prompt, podle kterého agent uvažuje. Nová verze se ukládá vedle starých, stará se nepřepíše.",
  season: "Založení nové sezóny (nového agenta) s vlastním rozpočtem a délkou. Stávající agenti zůstávají v historii.",
};

/**
 * Patch 10 point 5: tabs grouped Přehled / Historie / Nastavení.
 * Every existing page stays reachable inside its group; hash routes
 * (#hud, #agents, #monitors, #history/…, #settings/…) are unchanged.
 */
type NavGroup = "overview" | "history" | "settings";
const PAGE_GROUP: Record<PageKey, NavGroup> = {
  hud: "overview",
  agents: "overview",
  monitors: "overview",
  history: "history",
  settings: "settings",
};
const GROUP_LABEL: Record<NavGroup, string> = {
  overview: "Přehled",
  history: "Historie",
  settings: "Nastavení",
};

function parseHash(): { page: PageKey; history: HistoryTab; settings: SettingsSection } {
  const parts = window.location.hash.replace("#", "").split("/");
  const head = parts[0];
  // Back-compat with the old flat tabs.
  if (head === "journal") return { page: "history", history: "diary", settings: "risk" };
  if (head === "thinking") return { page: "history", history: "thinking", settings: "risk" };
  if (head === "evaluations")
    return { page: "history", history: "evaluations", settings: "risk" };
  if (head === "history")
    return {
      page: "history",
      history: (["diary", "thinking", "evaluations"].includes(parts[1])
        ? parts[1]
        : "thinking") as HistoryTab,
      settings: "risk",
    };
  if (head === "settings")
    return {
      page: "settings",
      history: "thinking",
      // Back-compat: the old whitelist section is now "Sledované tickery".
      settings: (parts[1] === "whitelist"
        ? "tracked"
        : SETTINGS_SECTIONS.some(([k]) => k === parts[1])
          ? parts[1]
          : "risk") as SettingsSection,
    };
  if (head === "agents" || head === "monitors")
    return { page: head, history: "thinking", settings: "risk" };
  return { page: "hud", history: "thinking", settings: "risk" };
}

const fmtDateTime = (iso?: string | null) => {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString("cs-CZ");
};
const modeLabel = (mode: string) =>
  mode === "VIRTUAL_OVERRIDE"
    ? "Cvičný režim"
    : mode === "VIRTUAL_BUDGET_ON_LIVE"
      ? "Rozpočet na živém účtu"
      : mode === "REAL_SYNC"
        ? "Živý účet"
        : mode;
const statusLabel = (status: string) =>
  ({ active: "Aktivní", paused: "Pozastaveno", completed: "Dokončeno", kill_switched: "Zastaveno pojistkou" })[
    status
  ] || status;

const fmtNum = (v: string | number | null | undefined, digits = 2) =>
  v === null || v === undefined || v === ""
    ? "—"
    : Number(v).toLocaleString("cs-CZ", {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
      });

export default function App() {
  const [route, setRouteState] = useState(parseHash);
  const page = route.page;
  const historyTab = route.history;
  const settingsSection = route.settings;
  const setRoute = (next: Partial<typeof route>) => {
    const merged = { ...route, ...next };
    setRouteState(merged);
    const hash =
      merged.page === "history"
        ? `#history/${merged.history}`
        : merged.page === "settings"
          ? `#settings/${merged.settings}`
          : `#${merged.page}`;
    window.history.replaceState(null, "", hash);
  };
  const setTab = (t: PageKey) => setRoute({ page: t });
  const [detail, setDetail] = useState<DetailContent | null>(null);
  const [liveRun, setLiveRun] = useState<any>(null);
  const [settingsSearch, setSettingsSearch] = useState("");
  const [density, setDensity] = useState<Density>(
    () => (localStorage.getItem("vta-density") as Density) || "comfortable"
  );
  useEffect(() => {
    localStorage.setItem("vta-density", density);
    document.documentElement.dataset.density = density;
  }, [density]);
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
      <span className="hidden sm:inline">
        {themePref === "system" ? "Systém" : themePref === "light" ? "Světlý" : "Tmavý"}
      </span>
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
  }, [activeSeason?.season_id, page, filterProvider, filterModel, filterPrompt]);

  // Realtime: poll the lightweight live-run endpoint so the status strip
  // and Myšlení agenta show a running check without manual refresh.
  useEffect(() => {
    if (!activeSeason) {
      setLiveRun(null);
      return;
    }
    let cancelled = false;
    let wasRunning = false;
    const tick = async () => {
      try {
        const res = await apiFetch<any>(
          `/api/seasons/${activeSeason.season_id}/agent-runs/live`
        );
        if (cancelled) return;
        const run = res?.run || null;
        setLiveRun(run);
        if (wasRunning && run && !run.is_running) {
          setStatusMsg(
            run.ok
              ? `Kontrola hotová: ${run.decision?.action || run.status} ${run.decision?.yf_ticker || ""}`
              : `Kontrola skončila: ${run.error || run.status}`
          );
          loadCore();
          loadSeasonDetails(activeSeason.season_id);
        }
        wasRunning = !!run?.is_running;
      } catch {
        /* transient */
      }
    };
    tick();
    const timer = window.setInterval(tick, 3000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeSeason?.season_id]);

  useEffect(() => {
    if (!user) return;
    const timer = window.setInterval(() => {
      apiFetch<any[]>("/api/notifications").then(setNotifications).catch(() => {});
    }, 30000);
    return () => window.clearInterval(timer);
  }, [user?.id]);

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

  async function handleFinishEarly() {
    if (!activeSeason) return;
    if (
      !confirmAction(
        `Předčasně ukončit agenta v sezóně "${activeSeason.season_name}"? ` +
          `Agent přestane obchodovat a vytvoří závěrečné vyhodnocení svých akcí, ` +
          `chyb, systémových problémů a doporučení pro prompty a systém. ` +
          `Otevřené pozice a hotovost zůstanou beze změny, ukončení nejde vrátit.`
      )
    ) {
      return;
    }
    setBusy(true);
    setStatusMsg("Ukončuju agenta a vytvářím závěrečné vyhodnocení…");
    try {
      const res = await apiFetch<any>(
        `/api/seasons/${activeSeason.season_id}/finish`,
        { method: "POST", body: JSON.stringify({ confirm: true }) }
      );
      setStatusMsg(
        res.evaluation?.model_error
          ? `Agent ukončen. Vyhodnocení uloženo bez reflexe modelu: ${res.evaluation.model_error}`
          : "Agent ukončen. Závěrečné vyhodnocení najdeš v Historie → Vyhodnocení."
      );
      await loadCore();
      setRoute({ page: "history", history: "evaluations" });
    } catch (err: any) {
      setStatusMsg(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleDryRun() {
    if (!activeSeason) return;
    setBusy(true);
    setStatusMsg("Spouštím zkušební běh (bez obchodu)… průběh vidíš v Myšlení agenta.");
    setRoute({ page: "history", history: "thinking" });
    try {
      const res = await apiFetch<any>(`/api/seasons/${activeSeason.season_id}/dry-run`, {
        method: "POST",
      });
      setDryRunResult(res);
      setDryRunAt(new Date().toISOString());
      setStatusMsg(res.ok ? "Zkušební běh dokončen." : `Zkušební běh: ${res.error || "odloženo"}`);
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
        `Srovnání objednávek hotovo: ${res.orders.reconciled} vyplněno, ${res.orders.cancelled} zrušeno, ${res.halted_tickers.length} zastavených tickerů.`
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

  const monitorConditionLabel = (c: string) =>
    ({
      price_above: "Cena nad prahem → probudit agenta",
      price_below: "Cena pod prahem → probudit agenta",
      auto_sl: "Stop-loss → prodat sám",
      auto_tp: "Take-profit → prodat sám",
    })[c] || c;
  const wakeupStatusLabel = (status: string) =>
    ({
      pending: "Čeká",
      deferred: "Odloženo (kvóta)",
      running: "Běží",
      executed: "Hotovo",
      cancelled: "Zrušeno",
      superseded: "Nahrazeno novější",
    })[status] || status;

  function openMonitorDetail(m: any) {
    setDetail({
      title: m.yf_ticker,
      subtitle: monitorConditionLabel(m.condition),
      rows: [
        ["Práh", String(m.threshold)],
        ["Platí do", fmtDateTime(m.expires_at)],
        ["Kontrola", "každou minutu, bez volání modelu"],
      ],
      body: (
        <p className="text-xs leading-relaxed text-muted">
          {m.condition.startsWith("auto_")
            ? "Při dosažení ceny hlídač prodá celou pozici sám a zapíše zpětné hodnocení."
            : "Při překročení prahu hlídač vytvoří okamžitou kontrolu a napíše modelu zaměření na tento ticker."}
        </p>
      ),
      actionLabel: "Smazat hlídače",
      onAction: () => {
        setDetail(null);
        handleDeleteMonitor(m);
      },
    });
  }

  function openWakeupDetail(w: any) {
    setDetail({
      title: "Naplánovaná kontrola",
      subtitle: fmtDateTime(w.run_at_utc),
      rows: [
        ["Stav", wakeupStatusLabel(w.status)],
        ["Priorita", w.priority === "critical" ? "Kritická" : "Běžná"],
        ["Zaměření", w.focus || "—"],
        ["Poznámka", w.context_note || "—"],
      ],
    });
  }

  function openEvaluationDetail(item: any) {
    setDetail({
      title: `${item.action} ${item.yf_ticker || ""}`.trim(),
      subtitle: fmtDateTime(item.created_at),
      rows: [
        ["Výsledek", item.outcome || "—"],
        ["Provedeno", item.executed ? "Ano" : "Ne, jen na papíře"],
        ["Model", item.model_used || "—"],
        ["Poskytovatel", item.provider || "—"],
        ["Jistota modelu", item.confidence ?? "—"],
        ["Kontrola dat", item.grounding_status || "—"],
        ["Výnos", item.realized_return_pct != null ? `${item.realized_return_pct} %` : "—"],
        ["Brier (kalibrace)", item.brier_score ?? "—"],
        ["Nejhorší propad", item.mae_pct != null ? `${item.mae_pct} %` : "—"],
      ],
      body: (
        <div className="space-y-3 text-xs leading-relaxed text-ink-2">
          {(item.bull_case || []).length > 0 && (
            <div>
              <div className="font-semibold text-ink">Pro nákup</div>
              <ul className="list-disc pl-5">
                {item.bull_case.map((b: string, i: number) => (
                  <li key={i}>{b}</li>
                ))}
              </ul>
            </div>
          )}
          {(item.bear_case || []).length > 0 && (
            <div>
              <div className="font-semibold text-ink">Proti</div>
              <ul className="list-disc pl-5">
                {item.bear_case.map((b: string, i: number) => (
                  <li key={i}>{b}</li>
                ))}
              </ul>
            </div>
          )}
          {item.devil_advocate_verdict && <p>Ďáblův advokát: {item.devil_advocate_verdict}</p>}
        </div>
      ),
    });
  }

  function openPositionDetail(pos: SeasonHud["positions"][number]) {
    const change =
      Number(pos.avg_entry_price) > 0
        ? ((Number(pos.current_price) - Number(pos.avg_entry_price)) /
            Number(pos.avg_entry_price)) *
          100
        : null;
    setDetail({
      title: pos.yf_ticker,
      subtitle: "Otevřená pozice",
      rows: [
        ["Kusy", fmtNum(pos.quantity, 6)],
        ["Vstupní cena", `${fmtNum(pos.avg_entry_price)} ${pos.currency}`],
        ["Aktuální cena", `${fmtNum(pos.current_price)} ${pos.currency}`],
        [
          "Změna od vstupu",
          change === null ? "—" : `${change >= 0 ? "+" : ""}${change.toFixed(2)} %`,
        ],
        ["Stop-loss", pos.stop_loss ? `${fmtNum(pos.stop_loss)} ${pos.currency}` : "nenastaven"],
        [
          "Take-profit",
          pos.take_profit ? `${fmtNum(pos.take_profit)} ${pos.currency}` : "nenastaven",
        ],
        ...(pos.recommended_position_czk != null
          ? [
              [
                "Doporučená velikost (doporučení)",
                `${fmtNum(pos.recommended_position_czk)} Kč`,
              ] as [string, string],
            ]
          : []),
        ...(pos.liquidity_warning
          ? [["Likvidita (doporučení)", pos.liquidity_warning] as [string, string]]
          : []),
        ...(pos.volatility_pct != null
          ? [["Volatilita", `${fmtNum(pos.volatility_pct)} %`] as [string, string]]
          : []),
      ],
      body: (
        <p className="text-xs leading-relaxed text-muted">
          Stop-loss a take-profit hlídá automatický hlídač každou minutu a při dosažení ceny
          prodá celou pozici bez volání modelu.
        </p>
      ),
    });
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

  const unreadCount = notifications.filter((n) => !n.is_read).length;
  const nextWakeup = (monitorsData?.wakeups || [])
    .filter((w: any) => ["pending", "deferred"].includes(w.status))
    .sort((a: any, b: any) => String(a.run_at_utc).localeCompare(String(b.run_at_utc)))[0];
  const agentRunning = !!liveRun?.is_running;
  const lossRemaining = Number(activeSeason?.loss_budget_remaining_czk || 0);
  const lossTotal = Number(activeSeason?.loss_budget_czk || 0);
  const lossPct = lossTotal > 0 ? Math.max(0, Math.min(100, (lossRemaining / lossTotal) * 100)) : 0;

  const navItem = (
    key: PageKey,
    label: string,
    Icon: any,
    badge?: React.ReactNode
  ) => (
    <button
      key={key}
      onClick={() => setTab(key)}
      aria-current={page === key ? "page" : undefined}
      className={`flex w-full items-center gap-2.5 rounded-full px-3.5 py-2 text-sm font-medium ${
        page === key ? "bg-accent-soft text-accent" : "text-ink-2 hover:bg-chip"
      }`}
    >
      <Icon className="h-4 w-4 shrink-0" />
      <span className="min-w-0 flex-1 truncate text-left">{label}</span>
      {badge}
    </button>
  );
  const groupHeading = (group: NavGroup) => (
    <div
      key={`group-${group}`}
      className={`px-3.5 pb-1 pt-4 text-[11px] font-semibold uppercase tracking-wide ${
        PAGE_GROUP[page] === group ? "text-accent" : "text-faint"
      }`}
    >
      {GROUP_LABEL[group]}
    </div>
  );
  const subItem = (label: string, active: boolean, onClick: () => void) => (
    <button
      key={label}
      onClick={onClick}
      aria-current={active ? "page" : undefined}
      className={`flex w-full items-center gap-2 rounded-full py-1.5 pl-11 pr-3 text-[13px] ${
        active ? "font-semibold text-accent" : "text-muted hover:bg-chip hover:text-ink"
      }`}
    >
      <span className="truncate text-left">{label}</span>
    </button>
  );
  const scrollToId = (id: string) =>
    window.setTimeout(
      () => document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" }),
      60
    );

  return (
    <div className="min-h-svh bg-canvas text-ink">
      {/* Left navigation (desktop) */}
      <aside className="fixed inset-y-0 left-0 z-30 hidden w-60 flex-col border-r border-line bg-surface px-3 py-4 lg:flex">
        <div className="flex items-center gap-2.5 px-2 pb-4">
          <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-accent-soft">
            <Bot className="h-5 w-5 text-accent" />
          </div>
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold">{cs.appName}</div>
            <div className="truncate text-[11px] text-faint">{user?.email}</div>
          </div>
          <span
            title={wsConnected ? "Spojení živé" : "Spojení offline"}
            className={`ml-auto h-2 w-2 shrink-0 rounded-full ${wsConnected ? "bg-emerald-400" : "bg-chip-hover"}`}
          />
        </div>
        <nav className="flex-1 space-y-0.5 overflow-y-auto" aria-label="Hlavní navigace">
          {groupHeading("overview")}
          {navItem("hud", cs.nav.hud, Activity)}
          {navItem("agents", "Agenti a srovnání", Bot)}
          {page === "agents" && (
            <>
              {subItem("Historie a srovnání", false, () => scrollToId("agents-compare"))}
              {subItem("Přidat agenta", false, () => scrollToId("agents-add"))}
            </>
          )}
          {navItem("monitors", cs.nav.monitors, Radio)}
          {page === "monitors" && (
            <>
              {subItem("Cenové a SL/TP hlídače", false, () => scrollToId("monitors-list"))}
              {subItem("Naplánované kontroly", false, () => scrollToId("monitors-wakeups"))}
            </>
          )}
          {groupHeading("history")}
          {navItem(
            "history",
            cs.nav.history,
            Archive,
            agentRunning ? (
              <span className="inline-flex items-center gap-1 text-[11px] font-semibold text-accent">
                <span className="ow-live-dot h-2 w-2 rounded-full bg-emerald-400" />
                běží
              </span>
            ) : undefined
          )}
          {page === "history" && (
            <>
              {subItem(cs.nav.journal, historyTab === "diary", () =>
                setRoute({ page: "history", history: "diary" })
              )}
              {subItem(cs.nav.thinking, historyTab === "thinking", () =>
                setRoute({ page: "history", history: "thinking" })
              )}
              {subItem(cs.nav.evaluations, historyTab === "evaluations", () =>
                setRoute({ page: "history", history: "evaluations" })
              )}
            </>
          )}
          {groupHeading("settings")}
          {navItem("settings", cs.nav.settings, Settings)}
          {page === "settings" &&
            SETTINGS_SECTIONS.map(([key, label]) =>
              subItem(label, settingsSection === key && !settingsSearch, () => {
                setSettingsSearch("");
                setRoute({ page: "settings", settings: key });
              })
            )}
        </nav>
        <div className="space-y-2 border-t border-line pt-3">
          {themeToggle}
          <button
            onClick={() => setDensity((d) => (d === "comfortable" ? "compact" : "comfortable"))}
            className="inline-flex items-center gap-1.5 rounded-full border border-line-strong bg-surface px-3 py-1.5 text-xs font-medium text-ink-2 hover:bg-chip"
            title="Hustota zobrazení"
          >
            <Rows3 className="h-3.5 w-3.5" />
            {density === "comfortable" ? "Pohodlné" : "Kompaktní"}
          </button>
          <button
            onClick={handleLogout}
            className="inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium text-muted hover:bg-chip hover:text-ink"
          >
            <LogOut className="h-3.5 w-3.5" /> Odhlásit
          </button>
        </div>
      </aside>

      <div className="lg:pl-60">
        {/* Top bar: agent switcher + notifications */}
        <header className="sticky top-0 z-20 border-b border-line bg-surface/90 backdrop-blur">
          <div className="mx-auto flex max-w-6xl flex-wrap items-center gap-2 px-4 py-2.5">
            <div className="flex items-center gap-2 lg:hidden">
              <Bot className="h-5 w-5 text-accent" />
              <span className="text-sm font-semibold">{cs.appName}</span>
            </div>
            {seasons.length > 0 && (
              <div className="flex min-w-0 flex-1 items-stretch gap-2 overflow-x-auto pb-0.5" role="tablist" aria-label="Přepínač agentů">
                {seasons.map((season) => {
                  const selected = activeSeason?.season_id === season.season_id;
                  const color = agentColor(season.season_id);
                  return (
                    <button
                      key={season.season_id}
                      role="tab"
                      aria-selected={selected}
                      onClick={() => setSelectedId(season.season_id)}
                      className="w-52 shrink-0 rounded-xl border bg-surface px-3 py-2 text-left hover:bg-chip"
                      style={{
                        borderColor: selected ? color : undefined,
                        borderLeftWidth: 4,
                        borderLeftColor: color,
                        backgroundColor: selected ? agentTint(season.season_id) : undefined,
                        boxShadow: selected ? `0 0 0 1px ${color}` : undefined,
                      }}
                      title={`${season.season_name} · sezóna ${season.season_number} · ${modeLabel(season.mode)} · ${statusLabel(season.status)}`}
                    >
                      <span className="flex items-center gap-1.5">
                        <AgentDot seasonId={season.season_id} />
                        <span className="min-w-0 flex-1 truncate text-xs font-semibold text-ink">
                          {season.season_name}
                        </span>
                        <span
                          className={`font-mono-num text-xs font-bold ${Number(season.pnl_pct) >= 0 ? "text-emerald-400" : "text-rose-400"}`}
                        >
                          {Number(season.pnl_pct) >= 0 ? "+" : ""}
                          {season.pnl_pct} %
                        </span>
                      </span>
                      <span className="mt-0.5 block truncate text-[11px] text-muted">
                        Sezóna {season.season_number} · {statusLabel(season.status)} ·{" "}
                        {providerLabel(season.preferred_provider)}
                        {season.preferred_model ? ` / ${season.preferred_model}` : ""}
                      </span>
                    </button>
                  );
                })}
                <button
                  onClick={() => setTab("agents")}
                  className="shrink-0 self-center rounded-full px-2.5 py-1.5 text-xs font-medium text-muted hover:bg-chip hover:text-ink"
                >
                  Srovnání všech
                </button>
              </div>
            )}
            <div className="relative ml-auto flex items-center gap-1.5">
              <button
                onClick={() => setDensity((d) => (d === "comfortable" ? "compact" : "comfortable"))}
                className="rounded-full p-2 text-muted hover:bg-chip hover:text-ink lg:hidden"
                title={`Hustota: ${density === "comfortable" ? "pohodlná" : "kompaktní"}`}
                aria-label="Přepnout hustotu zobrazení"
              >
                <Rows3 className="h-4 w-4" />
              </button>
              <span className="lg:hidden">{themeToggle}</span>
              <button
                onClick={() => setShowNotifs((v) => !v)}
                className="relative rounded-full p-2 text-muted hover:bg-chip hover:text-ink"
                title="Upozornění"
                aria-label={`Upozornění${unreadCount ? `, ${unreadCount} nepřečtených` : ""}`}
                aria-expanded={showNotifs}
              >
                <Bell className="h-4.5 w-4.5" />
                {unreadCount > 0 && (
                  <span className="absolute -right-0.5 -top-0.5 rounded-full bg-rose-500 px-1 text-[10px] font-bold text-white">
                    {unreadCount}
                  </span>
                )}
              </button>
              {showNotifs && (
                <div className="ow-pop absolute right-0 top-full z-40 mt-2 w-[min(24rem,calc(100vw-2rem))] border border-line bg-surface p-3">
                  <div className="flex items-center justify-between gap-2 pb-2">
                    <span className="text-sm font-semibold">Upozornění</span>
                    {unreadCount > 0 && (
                      <button
                        onClick={async () => {
                          try {
                            await apiFetch("/api/notifications/read-all", { method: "POST" });
                            setNotifications((list) => list.map((n) => ({ ...n, is_read: true })));
                          } catch (err: any) {
                            setStatusMsg(err.message);
                          }
                        }}
                        className="text-xs font-medium text-accent hover:underline"
                      >
                        Označit přečtené
                      </button>
                    )}
                  </div>
                  {notifications.length === 0 ? (
                    <p className="text-xs text-muted">Žádná upozornění.</p>
                  ) : (
                    <div className="max-h-80 space-y-1 overflow-y-auto">
                      {notifications.map((n) => (
                        <button
                          key={n.id}
                          onClick={() =>
                            setDetail({
                              title: n.title,
                              subtitle: fmtDateTime(n.created_at),
                              body: (
                                <p className="whitespace-pre-wrap text-sm leading-relaxed text-ink-2">
                                  {n.message}
                                </p>
                              ),
                            })
                          }
                          className={`block w-full rounded-xl px-3 py-2 text-left hover:bg-chip ${
                            n.is_read ? "opacity-70" : "bg-accent-soft/60"
                          }`}
                        >
                          <span className="flex items-center gap-1.5 text-xs font-semibold text-ink">
                            {!n.is_read && <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" />}
                            <span className="min-w-0 flex-1 truncate">{n.title}</span>
                            <span className="shrink-0 text-[11px] font-normal text-faint">
                              {fmtDateTime(n.created_at)}
                            </span>
                          </span>
                          <span className="mt-0.5 line-clamp-2 block whitespace-normal text-xs text-muted">
                            {n.message}
                          </span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          </div>

          {/* Permanent status strip (patch 10): current agent, season,
              state, model and budget are visible on every page. */}
          {activeSeason && (
            <div
              className="border-t border-line"
              style={{ backgroundColor: agentTint(activeSeason.season_id) }}
            >
              <div className="mx-auto grid max-w-6xl grid-cols-2 gap-x-4 gap-y-2 px-4 py-2.5 sm:grid-cols-3 xl:grid-cols-6">
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5 text-[11px] text-faint">
                    <AgentDot seasonId={activeSeason.season_id} size="h-2 w-2" />
                    Aktuální agent · sezóna {activeSeason.season_number}
                  </div>
                  <div className="truncate text-base font-bold" title={activeSeason.season_name}>
                    {activeSeason.season_name}
                  </div>
                  <div className="mt-1">
                    <AgentStatusPill season={activeSeason} isRunningNow={agentRunning} />
                  </div>
                  <div className="mt-1 text-[11px] text-muted">
                    Den {activeSeason.day_current}/{activeSeason.duration_days} ·{" "}
                    {modeLabel(activeSeason.mode)}
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-faint">{cs.hud.equity}</div>
                  <div className="font-mono-num text-base font-bold">
                    {fmtNum(activeSeason.equity_czk)} Kč
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-faint">{cs.hud.pnl}</div>
                  <div
                    className={`font-mono-num text-base font-bold ${
                      Number(activeSeason.pnl_czk) >= 0 ? "text-emerald-400" : "text-rose-400"
                    }`}
                  >
                    {Number(activeSeason.pnl_czk) >= 0 ? "+" : ""}
                    {fmtNum(activeSeason.pnl_czk)} Kč ({activeSeason.pnl_pct} %)
                  </div>
                </div>
                <div className="min-w-0">
                  <div className="text-[11px] text-faint">Model</div>
                  <div
                    className="truncate text-base font-bold"
                    title={`${providerLabel(activeSeason.preferred_provider)}${activeSeason.preferred_model ? ` / ${activeSeason.preferred_model}` : ""}`}
                  >
                    {providerLabel(activeSeason.preferred_provider)}
                    {activeSeason.preferred_model ? ` / ${activeSeason.preferred_model}` : ""}
                  </div>
                  <div className="truncate text-[11px] text-muted">
                    Strategie {strategyLabel(activeSeason.strategy)} · riziko{" "}
                    {activeSeason.risk_appetite_label}
                  </div>
                </div>
                <div>
                  <div className="flex items-center gap-1 text-[11px] text-faint">
                    Rozpočet (start {fmtNum(activeSeason.initial_budget_czk, 0)} Kč) · na ztrátu zbývá
                    <HelpTip text="Kolik ještě smí agent prodělat, než se nové nákupy zablokují. Tvrdý floor je počáteční kapitál minus rozpočet na ztrátu." />
                  </div>
                  <div className="font-mono-num text-base font-bold">
                    {fmtNum(activeSeason.loss_budget_remaining_czk)} Kč
                    <span className="text-xs font-normal text-faint">
                      {" "}
                      / {fmtNum(activeSeason.loss_budget_czk)}
                    </span>
                  </div>
                  <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-chip">
                    <div
                      className={`h-full rounded-full ${lossPct > 25 ? "bg-emerald-400" : "bg-rose-400"}`}
                      style={{ width: `${lossPct}%` }}
                    />
                  </div>
                </div>
                <div className="min-w-0">
                  <div className="text-[11px] text-faint">Další kontrola</div>
                  <div className="truncate text-base font-bold">
                    {agentRunning
                      ? "Právě běží"
                      : nextWakeup
                        ? fmtDateTime(nextWakeup.run_at_utc)
                        : "Nenaplánovaná"}
                  </div>
                  {nextWakeup?.focus && !agentRunning && (
                    <div className="truncate text-[11px] text-muted" title={nextWakeup.focus}>
                      {nextWakeup.focus}
                    </div>
                  )}
                </div>
              </div>
            </div>
          )}
        </header>

      {/* Main Content */}
      <main key={`${page}-${historyTab}-${settingsSection}`} className="mx-auto w-full max-w-6xl space-y-6 px-4 py-5 pb-24 ow-fade-in lg:pb-8">
        {/* Breadcrumb (patch 10 point 3): where am I, in whose history. */}
        <nav aria-label="Drobečková navigace" className="flex flex-wrap items-center gap-1.5 text-xs text-muted">
          <button onClick={() => setTab("hud")} className="rounded-full px-1.5 py-0.5 font-medium hover:bg-chip hover:text-ink">
            {cs.appName}
          </button>
          <span aria-hidden className="text-faint">›</span>
          <span className="px-1.5 py-0.5">{GROUP_LABEL[PAGE_GROUP[page]]}</span>
          <span aria-hidden className="text-faint">›</span>
          <span aria-current="page" className="px-1.5 py-0.5 font-semibold text-ink">
            {page === "hud"
              ? cs.nav.hud
              : page === "agents"
                ? "Agenti a srovnání"
                : page === "monitors"
                  ? cs.nav.monitors
                  : page === "history"
                    ? historyTab === "diary"
                      ? cs.nav.journal
                      : historyTab === "thinking"
                        ? cs.nav.thinking
                        : cs.nav.evaluations
                    : SETTINGS_SECTIONS.find(([k]) => k === settingsSection)?.[1] || cs.nav.settings}
          </span>
          {activeSeason && (
            <span
              className="ml-1 inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 font-medium text-ink-2"
              style={{
                borderColor: agentColor(activeSeason.season_id),
                backgroundColor: agentTint(activeSeason.season_id),
              }}
            >
              <AgentDot seasonId={activeSeason.season_id} size="h-2 w-2" />
              {activeSeason.season_name}
            </span>
          )}
        </nav>
        {/* Mobile: pages inside the current group (desktop has the rail). */}
        <div className="flex flex-wrap gap-1.5 lg:hidden" role="tablist" aria-label="Stránky skupiny">
          {PAGE_GROUP[page] === "overview" &&
            (
              [
                ["hud", cs.nav.hud],
                ["agents", "Agenti a srovnání"],
                ["monitors", cs.nav.monitors],
              ] as Array<[PageKey, string]>
            ).map(([key, label]) => (
              <button
                key={key}
                role="tab"
                aria-selected={page === key}
                onClick={() => setTab(key)}
                className={`rounded-full border px-3 py-1.5 text-xs font-medium ${
                  page === key
                    ? "border-line bg-accent-soft text-accent"
                    : "border-line bg-surface text-ink-2 hover:bg-chip"
                }`}
              >
                {label}
              </button>
            ))}
        </div>
        {/* TAB 1: HUD */}
        {page === "hud" && (
          <>
            {!activeSeason ? (
              <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-8 text-center text-slate-400 text-sm">
                {cs.hud.noSeasons}
              </div>
            ) : (
              <div className="space-y-6">
                {/* Actions (numbers live in the status strip) */}
                <div className="flex flex-wrap items-center gap-2">
                  {/* Patch 10 point 6: one primary action, rest in a menu. */}
                  <button
                    onClick={handleToggleAutopilot}
                    disabled={busy}
                    className="inline-flex items-center gap-1.5 rounded-full bg-accent px-4 py-2 text-xs font-semibold text-on-accent hover:opacity-90"
                  >
                    <Bot className="h-3.5 w-3.5" />
                    {activeSeason.autopilot_enabled
                      ? "Autopilot běží — vypnout"
                      : "Zapnout autopilota"}
                  </button>
                  <ActionsMenu
                    actions={[
                      {
                        label:
                          activeSeason.status === "paused"
                            ? cs.actions.resumeSeason
                            : cs.actions.emergencyPause,
                        icon:
                          activeSeason.status === "paused" ? (
                            <PlayCircle className="h-3.5 w-3.5" />
                          ) : (
                            <PauseCircle className="h-3.5 w-3.5" />
                          ),
                        onClick: handleEmergencyPause,
                        disabled: busy,
                        danger: activeSeason.status !== "paused",
                      },
                      {
                        label: cs.actions.dryRun,
                        icon: <Activity className="h-3.5 w-3.5" />,
                        onClick: handleDryRun,
                        disabled: busy,
                        title: "Zkušební běh bez obchodu, průběh v Myšlení agenta",
                      },
                      ...(activeSeason.mode !== "VIRTUAL_OVERRIDE"
                        ? [
                            {
                              label: "Srovnat objednávky",
                              icon: <RefreshCw className="h-3.5 w-3.5" />,
                              onClick: handleReconcile,
                              disabled: busy,
                              title: "Srovnat objednávky s Trading 212",
                            },
                          ]
                        : []),
                      ...(activeSeason.status !== "completed"
                        ? [
                            {
                              label: "Ukončit agenta",
                              icon: <Flag className="h-3.5 w-3.5" />,
                              onClick: handleFinishEarly,
                              disabled: busy,
                              danger: true,
                              title: "Ukončit agenta a vytvořit závěrečné vyhodnocení",
                            },
                          ]
                        : []),
                    ]}
                  />
                  <span className="ml-auto text-xs text-faint">
                    Den {activeSeason.day_current}/{activeSeason.duration_days} · zbývá{" "}
                    {activeSeason.days_remaining} dní · start {fmtNum(activeSeason.initial_budget_czk)} Kč
                    {quotasData?.agy_live?.available &&
                      ` · agy zbývá ${quotasData.agy_live.remaining_5h_pct} % / ${quotasData.agy_live.remaining_weekly_pct} %`}
                  </span>
                </div>

                {/* Open Positions */}
                <section className="ow-card border border-line bg-surface">
                  <h2 className="mb-3 text-sm font-semibold">{cs.hud.openPositions}</h2>
                  {activeSeason.portfolio && (
                    <div className="mb-3 grid grid-cols-2 gap-x-4 gap-y-2 rounded-xl border border-line bg-inset px-3 py-2.5 text-xs sm:grid-cols-4">
                      <span>
                        <span className="block text-[11px] text-faint">Investováno</span>
                        <span className="font-mono-num font-bold">
                          {fmtNum(activeSeason.portfolio.invested_czk)} Kč ({activeSeason.portfolio.invested_pct} %)
                        </span>
                      </span>
                      <span>
                        <span className="block text-[11px] text-faint">Volná hotovost</span>
                        <span className="font-mono-num font-bold">
                          {fmtNum(activeSeason.portfolio.free_cash_czk)} Kč ({activeSeason.portfolio.free_cash_pct} %)
                        </span>
                      </span>
                      <span>
                        <span className="block text-[11px] text-faint">K nasazení nad rezervu {fmtNum(activeSeason.portfolio.cash_reserve_czk)} Kč</span>
                        <span className={`font-mono-num font-bold ${Number(activeSeason.portfolio.deployable_cash_czk) > 0 ? "text-amber-300" : ""}`}>
                          {fmtNum(activeSeason.portfolio.deployable_cash_czk)} Kč
                        </span>
                      </span>
                      <span>
                        <span className="block text-[11px] text-faint">Limit jedné pozice</span>
                        <span className="font-mono-num font-bold">
                          {fmtNum(activeSeason.portfolio.max_position_czk)} Kč (60 % rozpočtu)
                        </span>
                      </span>
                    </div>
                  )}
                  {activeSeason.positions.length === 0 ? (
                    <p className="text-xs text-muted">{cs.hud.noPositions}</p>
                  ) : (
                    <>
                      <div className="space-y-2 sm:hidden">
                        {activeSeason.positions.map((pos) => (
                          <button
                            key={pos.t212_ticker}
                            onClick={() => openPositionDetail(pos)}
                            className="block w-full rounded-xl border border-line bg-inset px-3 py-2.5 text-left"
                          >
                            <span className="flex items-baseline justify-between gap-2">
                              <span className="font-semibold">{pos.yf_ticker}</span>
                              <span className="font-mono-num text-sm font-bold">
                                {fmtNum(pos.current_price)} {pos.currency}
                              </span>
                            </span>
                            <span className="mt-0.5 block whitespace-normal text-xs text-muted">
                              {fmtNum(pos.quantity, 6)} ks · vstup {fmtNum(pos.avg_entry_price)}{" "}
                              {pos.currency}
                              {pos.stop_loss && ` · SL ${fmtNum(pos.stop_loss)}`}
                              {pos.take_profit && ` · TP ${fmtNum(pos.take_profit)}`}
                              {pos.weight_pct != null &&
                                ` · váha ${fmtNum(pos.weight_pct)} % (${fmtNum(pos.value_czk)} Kč)`}
                              {pos.suggested_target_weight_pct != null &&
                                ` · cíl ${fmtNum(pos.suggested_target_weight_pct)} %`}
                              {pos.unrealized_pnl_pct != null &&
                                ` · P&L ${Number(pos.unrealized_pnl_pct) >= 0 ? "+" : ""}${fmtNum(pos.unrealized_pnl_pct)} %`}
                            </span>
                            {(pos.recommended_position_czk != null || pos.liquidity_warning) && (
                              <span className="mt-0.5 block whitespace-normal text-[11px] text-amber-300">
                                Doporučení:
                                {pos.recommended_position_czk != null &&
                                  ` velikost pozice ${fmtNum(pos.recommended_position_czk)} Kč`}
                                {pos.liquidity_warning && ` · ${pos.liquidity_warning}`}
                              </span>
                            )}
                          </button>
                        ))}
                      </div>
                      <div className="hidden overflow-x-auto sm:block">
                        <table className="w-full text-left text-xs font-mono-num">
                          <thead className="border-b border-line text-faint">
                            <tr>
                              <th className="py-2 pr-3">Akcie</th>
                              <th className="py-2 pr-3">Kusy</th>
                              <th className="py-2 pr-3">Vstup</th>
                              <th className="py-2 pr-3">Aktuálně</th>
                              <th className="py-2 pr-3">Váha / cíl</th>
                              <th className="py-2 pr-3">Hodnota / P&L</th>
                              <th className="py-2 pr-3">Stop-loss</th>
                              <th className="py-2">Take-profit</th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-line">
                            {activeSeason.positions.map((pos) => (
                              <tr
                                key={pos.t212_ticker}
                                onClick={() => openPositionDetail(pos)}
                                className="cursor-pointer hover:bg-chip/60"
                                title="Otevřít detail pozice"
                              >
                                <td className="py-2 pr-3 font-semibold">
                                  {pos.yf_ticker}
                                  {(pos.recommended_position_czk != null ||
                                    pos.liquidity_warning) && (
                                    <span className="block text-[11px] font-normal text-amber-300">
                                      Doporučení:
                                      {pos.recommended_position_czk != null &&
                                        ` velikost ${fmtNum(pos.recommended_position_czk)} Kč`}
                                      {pos.liquidity_warning && ` · ${pos.liquidity_warning}`}
                                    </span>
                                  )}
                                </td>
                                <td className="py-2 pr-3">{fmtNum(pos.quantity, 6)}</td>
                                <td className="py-2 pr-3">
                                  {fmtNum(pos.avg_entry_price)} {pos.currency}
                                </td>
                                <td className="py-2 pr-3">
                                  {fmtNum(pos.current_price)} {pos.currency}
                                </td>
                                <td className="py-2 pr-3">
                                  {pos.weight_pct != null ? `${fmtNum(pos.weight_pct)} %` : "—"}
                                  {pos.suggested_target_weight_pct != null &&
                                    ` / ${fmtNum(pos.suggested_target_weight_pct)} %`}
                                  {pos.confidence != null &&
                                    ` · jistota ${Math.round(pos.confidence * 100)} %`}
                                </td>
                                <td className="py-2 pr-3">
                                  {pos.value_czk != null ? `${fmtNum(pos.value_czk)} Kč` : "—"}
                                  {pos.unrealized_pnl_pct != null && (
                                    <span className={Number(pos.unrealized_pnl_pct) >= 0 ? " text-emerald-400" : " text-rose-400"}>
                                      {` ${Number(pos.unrealized_pnl_pct) >= 0 ? "+" : ""}${fmtNum(pos.unrealized_pnl_pct)} %`}
                                    </span>
                                  )}
                                </td>
                                <td className="py-2 pr-3 text-rose-400">
                                  {pos.stop_loss ? fmtNum(pos.stop_loss) : "—"}
                                </td>
                                <td className="py-2 text-emerald-400">
                                  {pos.take_profit ? fmtNum(pos.take_profit) : "—"}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </>
                  )}
                  <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 border-t border-line pt-3 text-xs text-muted">
                    <span className="font-medium text-ink-2">{cs.hud.cashPockets}:</span>
                    {activeSeason.cash_pockets.map((pocket) => (
                      <span key={pocket.currency} className="font-mono-num">
                        {pocket.currency} {fmtNum(pocket.amount)}
                        {Number(pocket.reserved_amount) > 0 &&
                          ` (rezervováno ${fmtNum(pocket.reserved_amount)})`}
                      </span>
                    ))}
                  </div>
                </section>

                <InsightsPanel
                  activeSeason={activeSeason}
                  setStatusMsg={setStatusMsg}
                  onRefreshCore={loadCore}
                  onRunStarted={() => setRoute({ page: "history", history: "thinking" })}
                  onDetail={setDetail}
                  section="overview"
                />

                {/* Dry-Run Inspector */}
                {dryRunResult && (
                  <section className="bg-slate-900 border border-sky-500/30 rounded-xl p-4 space-y-2">
                    <div className="flex items-center justify-between">
                      <h2 className="text-sm font-semibold text-sky-300">Dry-Run Inspektor</h2>
                      <span className="flex items-center gap-2">
                        <button
                          onClick={() => setRoute({ page: "history", history: "thinking" })}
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

        {page === "agents" && activeSeason && (
          <InsightsPanel
            activeSeason={activeSeason}
            setStatusMsg={setStatusMsg}
            onRefreshCore={loadCore}
            onDetail={setDetail}
            onSelectAgent={(id) => {
              setSelectedId(id);
              setDetail(null);
              setTab("hud");
            }}
            section="agents"
          />
        )}

        {/* Hlídače + naplánované kontroly */}
        {page === "monitors" && monitorsData && (
          <div className="space-y-4">
            <div className="ow-card grid grid-cols-3 gap-4 border border-line bg-surface">
              {[
                ["Sledované akcie (všichni)", monitorsData.budgets.global_yfinance_tickers_used, monitorsData.budgets.global_yfinance_tickers_cap],
                ["Tvoje sledované akcie", monitorsData.budgets.user_yfinance_tickers_used, monitorsData.budgets.user_yfinance_tickers_cap],
                ["Kontroly za 24 h", monitorsData.budgets.user_wakeups_24h_used, monitorsData.budgets.user_wakeups_24h_cap],
              ].map(([label, used, cap]: any) => (
                <div key={label}>
                  <div className="flex items-center gap-1 text-[11px] text-faint">
                    {label}
                    <HelpTip text="Limity chrání stahování cen a kvóty modelů. Když se limit naplní, další kontroly se odloží a důvod je vidět v Myšlení agenta." />
                  </div>
                  <div className="font-mono-num text-xl font-bold">
                    {used} <span className="text-sm font-normal text-faint">/ {cap}</span>
                  </div>
                </div>
              ))}
            </div>

            <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
              <div id="monitors-list" className="ow-card scroll-mt-40 border border-line bg-surface">
                <h2 className="mb-1 flex items-center gap-1 text-sm font-semibold">
                  Aktivní hlídače
                  <HelpTip text="Cenový hlídač jen probudí agenta a napíše mu zaměření kontroly. SL/TP hlídač prodá celou pozici sám, bez modelu. Kontrola běží každou minutu." />
                </h2>
                {(monitorsData.monitors || []).length === 0 ? (
                  <p className="text-xs text-muted">Žádné aktivní hlídače.</p>
                ) : (
                  <>
                    <div className="space-y-2 sm:hidden">
                      {monitorsData.monitors.map((m: any) => (
                        <button
                          key={m.id}
                          onClick={() => openMonitorDetail(m)}
                          className="block w-full rounded-xl border border-line bg-inset px-3 py-2.5 text-left"
                        >
                          <span className="flex items-baseline justify-between gap-2">
                            <span className="font-semibold">{m.yf_ticker}</span>
                            <span className="font-mono-num text-sm font-bold">{m.threshold}</span>
                          </span>
                          <span className="mt-0.5 block whitespace-normal text-xs text-muted">
                            {monitorConditionLabel(m.condition)} · do {fmtDateTime(m.expires_at)}
                          </span>
                        </button>
                      ))}
                    </div>
                    <div className="hidden overflow-x-auto sm:block">
                      <table className="w-full text-left text-xs font-mono-num">
                        <thead className="border-b border-line text-faint">
                          <tr>
                            <th className="py-2 pr-2">Akcie</th>
                            <th className="py-2 pr-2">Podmínka</th>
                            <th className="py-2 pr-2">Práh</th>
                            <th className="py-2 pr-2">Platí do</th>
                            <th className="py-2" />
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-line">
                          {monitorsData.monitors.map((m: any) => (
                            <tr
                              key={m.id}
                              onClick={() => openMonitorDetail(m)}
                              className="cursor-pointer hover:bg-chip/60"
                              title="Otevřít detail hlídače"
                            >
                              <td className="py-2 pr-2 font-semibold">{m.yf_ticker}</td>
                              <td className="py-2 pr-2">{monitorConditionLabel(m.condition)}</td>
                              <td className="py-2 pr-2">{m.threshold}</td>
                              <td className="py-2 pr-2 text-muted">{fmtDateTime(m.expires_at)}</td>
                              <td className="py-2">
                                <button
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    handleDeleteMonitor(m);
                                  }}
                                  disabled={busy}
                                  className="p-1 text-faint hover:text-rose-400"
                                  title="Smazat hlídače"
                                  aria-label={`Smazat hlídače ${m.yf_ticker}`}
                                >
                                  <Trash2 className="h-3.5 w-3.5" />
                                </button>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </>
                )}
              </div>

              <div id="monitors-wakeups" className="ow-card scroll-mt-40 border border-line bg-surface">
                <h2 className="mb-3 text-sm font-semibold">Naplánované kontroly</h2>
                {(monitorsData.wakeups || []).length === 0 ? (
                  <p className="text-xs text-muted">Žádné naplánované kontroly.</p>
                ) : (
                  <>
                    <div className="space-y-2 sm:hidden">
                      {monitorsData.wakeups.map((w: any) => (
                        <div key={w.id} className="rounded-xl border border-line bg-inset px-3 py-2.5">
                          <button
                            onClick={() => openWakeupDetail(w)}
                            className="block w-full text-left"
                          >
                            <span className="flex items-baseline justify-between gap-2">
                              <span className="font-semibold">{fmtDateTime(w.run_at_utc)}</span>
                              <span className="text-xs text-amber-300">{wakeupStatusLabel(w.status)}</span>
                            </span>
                            {w.focus && (
                              <span className="mt-0.5 block whitespace-normal text-xs text-accent">
                                {w.focus}
                              </span>
                            )}
                          </button>
                          {(w.editable ?? ["pending", "deferred"].includes(w.status)) && (
                            <span className="mt-1.5 flex gap-2">
                              <button
                                onClick={() => startEditWakeup(w)}
                                disabled={busy}
                                className="rounded-full bg-chip px-3 py-1 text-xs font-medium"
                              >
                                Upravit
                              </button>
                              <button
                                onClick={() => handleCancelWakeup(w)}
                                disabled={busy}
                                className="rounded-full bg-chip px-3 py-1 text-xs font-medium text-rose-400"
                              >
                                Zrušit
                              </button>
                            </span>
                          )}
                        </div>
                      ))}
                    </div>
                    <div className="hidden overflow-x-auto sm:block">
                      <table className="w-full text-left text-xs">
                        <thead className="border-b border-line text-faint">
                          <tr>
                            <th className="py-2 pr-2">Čas</th>
                            <th className="py-2 pr-2">Stav</th>
                            <th className="py-2 pr-2">Zaměření</th>
                            <th className="py-2">Akce</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-line">
                          {monitorsData.wakeups.map((w: any) => (
                            <tr
                              key={w.id}
                              onClick={() => openWakeupDetail(w)}
                              className="cursor-pointer hover:bg-chip/60"
                              title="Otevřít detail kontroly"
                            >
                              <td className="py-2 pr-2 font-mono-num">{fmtDateTime(w.run_at_utc)}</td>
                              <td className="py-2 pr-2 text-amber-300">
                                {wakeupStatusLabel(w.status)}
                                {w.priority === "critical" && (
                                  <span className="block text-[11px] text-rose-300">kritická</span>
                                )}
                                {w.overdue_seconds > 120 && (
                                  <span className="block text-[11px] text-rose-300">
                                    po výpadku +{Math.round(w.overdue_seconds / 60)} min
                                  </span>
                                )}
                              </td>
                              <td className="py-2 pr-2">
                                {w.focus && <span className="block text-accent">{w.focus}</span>}
                                <span className="text-muted">{w.context_note}</span>
                              </td>
                              <td className="py-2 whitespace-nowrap">
                                {(w.editable ?? ["pending", "deferred"].includes(w.status)) ? (
                                  <>
                                    <button
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        startEditWakeup(w);
                                      }}
                                      disabled={busy}
                                      className="p-1 text-faint hover:text-accent"
                                      title="Upravit zaměření, čas a prioritu"
                                      aria-label="Upravit kontrolu"
                                    >
                                      <Pencil className="h-3.5 w-3.5" />
                                    </button>
                                    <button
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        handleCancelWakeup(w);
                                      }}
                                      disabled={busy}
                                      className="p-1 text-faint hover:text-rose-400"
                                      title="Zrušit kontrolu"
                                      aria-label="Zrušit kontrolu"
                                    >
                                      <X className="h-3.5 w-3.5" />
                                    </button>
                                  </>
                                ) : (
                                  <span className="text-faint">běží</span>
                                )}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </>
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
        {page === "history" && seasons.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5" aria-label="Historie agenta">
            <span className="text-xs font-medium text-muted">Historie agenta:</span>
            {seasons.map((season) => {
              const selected = activeSeason?.season_id === season.season_id;
              return (
                <button
                  key={season.season_id}
                  aria-pressed={selected}
                  onClick={() => setSelectedId(season.season_id)}
                  className="inline-flex items-center gap-1.5 rounded-full border bg-surface px-3 py-1.5 text-xs font-medium text-ink-2 hover:bg-chip"
                  style={{
                    borderColor: selected ? agentColor(season.season_id) : undefined,
                    backgroundColor: selected ? agentTint(season.season_id) : undefined,
                    boxShadow: selected
                      ? `0 0 0 1px ${agentColor(season.season_id)}`
                      : undefined,
                  }}
                  title={`Sezóna ${season.season_number} · ${statusLabel(season.status)}`}
                >
                  <AgentDot seasonId={season.season_id} size="h-2 w-2" />
                  {season.season_name}
                  <span className="text-faint">({statusLabel(season.status)})</span>
                </button>
              );
            })}
            <button
              onClick={() => setTab("agents")}
              className="rounded-full px-2.5 py-1.5 text-xs font-medium text-accent hover:bg-chip"
            >
              Srovnání všech agentů
            </button>
          </div>
        )}
        {page === "history" && (
          <div className="flex flex-wrap gap-1.5" role="tablist" aria-label="Historie">
            {(
              [
                ["diary", cs.nav.journal],
                ["thinking", cs.nav.thinking],
                ["evaluations", cs.nav.evaluations],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                role="tab"
                aria-selected={historyTab === key}
                onClick={() => setRoute({ page: "history", history: key })}
                className={`inline-flex items-center gap-1.5 rounded-full border px-3.5 py-1.5 text-xs font-medium ${
                  historyTab === key
                    ? "border-line bg-accent-soft text-accent"
                    : "border-line bg-surface text-ink-2 hover:bg-chip"
                }`}
              >
                {label}
                {key === "thinking" && agentRunning && (
                  <span className="ow-live-dot h-2 w-2 rounded-full bg-emerald-400" />
                )}
              </button>
            ))}
          </div>
        )}

        {page === "history" && historyTab === "diary" && activeSeason && (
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
              onClick={() => setRoute({ page: "history", history: "thinking" })}
              className="inline-flex items-center gap-1.5 rounded-full bg-accent-soft px-3.5 py-2 text-xs font-medium text-accent"
            >
              <Brain className="h-3.5 w-3.5" />
              Otevřít Myšlení agenta
            </button>
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <div className="ow-card space-y-2 border border-line bg-surface">
              <h2 className="text-sm font-semibold">Záznamy běhů</h2>
              {journalData.journal.length === 0 ? (
                <p className="text-xs text-muted">Zatím žádné záznamy.</p>
              ) : (
                journalData.journal.map((j: any) => (
                  <button
                    key={j.id}
                    onClick={() =>
                      setDetail({
                        title: "Záznam běhu",
                        subtitle: fmtDateTime(j.created_at),
                        body: (
                          <p className="whitespace-pre-wrap text-sm leading-relaxed text-ink-2">
                            {j.summary}
                          </p>
                        ),
                      })
                    }
                    className="block w-full rounded-xl border border-line bg-inset px-3 py-2.5 text-left hover:bg-chip"
                  >
                    <span className="block text-[11px] text-faint">{fmtDateTime(j.created_at)}</span>
                    <span className="mt-0.5 line-clamp-3 block whitespace-normal text-xs text-ink-2">
                      {j.summary}
                    </span>
                  </button>
                ))
              )}
            </div>

            <div className="ow-card space-y-2 border border-line bg-surface">
              <h2 className="flex items-center gap-1 text-sm font-semibold">
                Obchody a zásahy pojistek
                <HelpTip text="Každý nákup, prodej, zrušená kontrola i zásah ochranných limitů. Kliknutím otevřeš detail." />
              </h2>
              {journalData.audit_log.length === 0 ? (
                <p className="text-xs text-muted">Zatím žádné záznamy.</p>
              ) : (
                journalData.audit_log.map((a: any) => (
                  <button
                    key={a.id}
                    onClick={() =>
                      setDetail({
                        title: `${a.action} ${a.t212_ticker || ""}`.trim(),
                        subtitle: fmtDateTime(a.created_at),
                        rows: [["Výsledek", a.status_code === "200" ? "Provedeno" : a.status_code]],
                        body: (
                          <p className="whitespace-pre-wrap text-sm leading-relaxed text-ink-2">
                            {a.detail}
                          </p>
                        ),
                      })
                    }
                    className="block w-full rounded-xl border border-line bg-inset px-3 py-2.5 text-left hover:bg-chip"
                  >
                    <span className="flex items-baseline justify-between gap-2 text-xs">
                      <span className="font-semibold">
                        {a.action} {a.t212_ticker || ""}
                      </span>
                      <span className={a.status_code === "200" ? "text-emerald-400" : "text-amber-300"}>
                        {a.status_code === "200" ? "Provedeno" : a.status_code}
                      </span>
                    </span>
                    <span className="mt-0.5 line-clamp-2 block whitespace-normal text-xs text-muted">
                      {a.detail}
                    </span>
                  </button>
                ))
              )}
            </div>
          </div>
            </>
            )}
          </div>
        )}

        {/* TAB: AGENT THINKING (read-only) */}
        {page === "history" && historyTab === "thinking" && (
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
        {page === "history" && historyTab === "evaluations" && activeSeason && (
          <div className="space-y-4">
            <FinalEvaluationPanel seasonId={activeSeason.season_id} />
            <div className="flex flex-wrap items-center gap-2">
              <button
                onClick={async () => {
                  const res = await apiFetch<any>(`/api/seasons/${activeSeason.season_id}/post-mortem`, {
                    method: "POST",
                  });
                  setStatusMsg(`Zpětné hodnocení hotové (${res.lessons.length} poučení).`);
                }}
                className="inline-flex items-center gap-1.5 rounded-full bg-accent px-4 py-2 text-xs font-semibold text-on-accent hover:opacity-90"
              >
                <ShieldAlert className="w-3.5 h-3.5" />
                {cs.actions.postMortem}
              </button>
              <ActionsMenu
                label="Export"
                actions={[
                  {
                    label: cs.actions.exportCsv,
                    icon: <Download className="h-3.5 w-3.5" />,
                    href: `/api/seasons/${activeSeason.season_id}/export?format=csv`,
                  },
                  {
                    label: cs.actions.exportMd,
                    icon: <Download className="h-3.5 w-3.5" />,
                    href: `/api/seasons/${activeSeason.season_id}/export?format=md`,
                  },
                ]}
              />
            </div>

            <Section title="Zpětný test na historických datech">
              <div className="space-y-3">
              <div className="flex flex-wrap items-end gap-3 text-xs">
                <label className="block">
                  <span className="text-muted">Akcie (ticker)</span>
                  <input
                    value={replayTicker}
                    onChange={(e) => setReplayTicker(e.target.value)}
                    className="mt-1 bg-slate-950 border border-slate-700 rounded-lg px-3 py-1.5 w-32 font-mono"
                  />
                </label>
                <label className="block">
                  <span className="text-muted">Max volání modelu (1–15)</span>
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
                    setStatusMsg(`Spouštím zpětný test pro ${replayTicker}…`);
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
                      setStatusMsg(res.ok ? `Zpětný test hotový (${res.llm_calls_used} volání).` : res.error);
                    } catch (err: any) {
                      setStatusMsg(err.message);
                    } finally {
                      setBusy(false);
                    }
                  }}
                  className="px-3 py-1.5 rounded-lg bg-sky-500/20 border border-sky-500/40 text-sky-300 font-semibold"
                >
                  Spustit test
                </button>
              </div>
              {replayResult && (
                <pre className="max-h-64 overflow-x-auto rounded-lg border border-line bg-inset p-3 text-[11px] text-ink-2">
                  {JSON.stringify(replayResult, null, 2)}
                </pre>
              )}
              </div>
            </Section>

            <div className="ow-card bg-slate-900 border border-slate-800 rounded-xl p-4 overflow-x-auto space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="flex items-center gap-1 text-sm font-semibold">
                  Jak rozhodnutí dopadla
                  <HelpTip text="U každého rozhodnutí se sleduje, jestli cena dřív dosáhla cíle, stop-lossu, nebo vypršel horizont. Brier měří kalibraci jistoty modelu, MAE nejhorší propad během držení." />
                </h2>
                <div className="flex flex-wrap gap-2 text-xs">
                  <CustomSelect
                    ariaLabel="Filtr providera"
                    className="w-44"
                    value={filterProvider}
                    onChange={setFilterProvider}
                    options={[
                      { value: "", label: "Všichni poskytovatelé" },
                      { value: "agy", label: "agy" },
                      { value: "anthropic", label: "anthropic" },
                      { value: "openrouter", label: "openrouter" },
                    ]}
                  />
                  <input
                    value={filterModel}
                    onChange={(e) => setFilterModel(e.target.value)}
                    placeholder="Filtr modelu…"
                    className="bg-slate-950 border border-slate-700 rounded px-2 py-1 w-36"
                  />
                  <input
                    value={filterPrompt}
                    onChange={(e) => setFilterPrompt(e.target.value)}
                    placeholder="Verze promptu…"
                    className="bg-slate-950 border border-slate-700 rounded px-2 py-1 w-28"
                  />
                </div>
              </div>
              <div className="space-y-2 sm:hidden">
                {(evalData?.items || []).map((item: any) => (
                  <button
                    key={item.thesis_id}
                    onClick={() => openEvaluationDetail(item)}
                    className="block w-full rounded-xl border border-line bg-inset px-3 py-2.5 text-left"
                  >
                    <span className="flex items-baseline justify-between gap-2">
                      <span className="font-semibold">
                        {item.action} {item.yf_ticker || ""}
                      </span>
                      <span className="text-xs text-muted">{item.outcome}</span>
                    </span>
                    <span className="mt-0.5 block whitespace-normal text-xs text-muted">
                      {item.model_used} · {item.executed ? "provedeno" : "jen na papíře"}
                    </span>
                  </button>
                ))}
              </div>
              <div className="hidden overflow-x-auto sm:block">
              <table className="w-full text-left text-xs font-mono-num">
                <thead className="text-slate-400 border-b border-slate-800">
                  <tr>
                    <th className="py-2 pr-3">Akcie</th>
                    <th className="py-2 pr-3">Akce</th>
                    <th className="py-2 pr-3">Typ</th>
                    <th className="py-2 pr-3">Model</th>
                    <th className="py-2 pr-3">Kontrola dat</th>
                    <th className="py-2 pr-3">Výsledek</th>
                    <th className="py-2 pr-3">Brier</th>
                    <th className="py-2">MAE %</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60">
                  {(evalData?.items || []).map((item: any) => (
                    <tr
                      key={item.thesis_id}
                      onClick={() => openEvaluationDetail(item)}
                      className="cursor-pointer hover:bg-chip/60"
                      title="Otevřít detail rozhodnutí"
                    >
                      <td className="py-2 pr-3 font-semibold">{item.yf_ticker || "-"}</td>
                      <td className="py-2 pr-3">{item.action}</td>
                      <td className="py-2 pr-3">{item.executed ? "Provedeno" : "Na papíře"}</td>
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
          </div>
        )}

        {/* Nastavení */}
        {page === "settings" && (
          <div className="space-y-4">
            <div className="flex flex-wrap items-center gap-2">
              <div className="relative min-w-56 flex-1">
                <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-faint" />
                <input
                  value={settingsSearch}
                  onChange={(e) => setSettingsSearch(e.target.value)}
                  placeholder="Hledat v nastavení (riziko, klíč, sledované tickery, blacklist…)"
                  aria-label="Hledat v nastavení"
                  className="w-full rounded-full border border-line bg-surface py-2 pl-9 pr-3 text-sm text-ink"
                />
              </div>
              {settingsSearch && (
                <button
                  onClick={() => setSettingsSearch("")}
                  className="rounded-full bg-chip px-3 py-2 text-xs font-medium text-ink-2 hover:bg-chip-hover"
                >
                  Zrušit hledání
                </button>
              )}
              {/* Density toggle (persisted in localStorage, patch 10 point 7). */}
              <div
                className="inline-flex items-center gap-0.5 rounded-full border border-line bg-surface p-0.5"
                role="group"
                aria-label="Hustota zobrazení"
              >
                {(
                  [
                    ["comfortable", "Pohodlná"],
                    ["compact", "Kompaktní"],
                  ] as Array<[Density, string]>
                ).map(([value, label]) => (
                  <button
                    key={value}
                    aria-pressed={density === value}
                    onClick={() => setDensity(value)}
                    className={`inline-flex items-center gap-1 rounded-full px-3 py-1.5 text-xs font-medium ${
                      density === value
                        ? "bg-accent-soft text-accent"
                        : "text-muted hover:bg-chip hover:text-ink"
                    }`}
                  >
                    <Rows3 className="h-3.5 w-3.5" />
                    {label}
                  </button>
                ))}
              </div>
            </div>
            {settingsSearch ? (
              <p className="text-xs text-muted">
                Hledání „{settingsSearch}“ prochází všechny sekce nastavení. Když se nic
                nezobrazí, zkus kratší slovo (např. „riziko“, „klíč“, „blacklist“) nebo
                hledání zruš a vyber sekci vlevo.
              </p>
            ) : (
              <div className="ow-card border border-line bg-surface">
                <h2 className="flex items-center gap-1.5 text-sm font-semibold">
                  {SETTINGS_SECTIONS.find(([k]) => k === settingsSection)?.[1]}
                  <HelpTip text={SETTINGS_HELP[settingsSection]} />
                </h2>
                <p className="mt-1 text-xs leading-relaxed text-muted">
                  {SETTINGS_HELP[settingsSection]}
                </p>
                {activeSeason && settingsSection !== "season" && (
                  <p className="mt-1.5 inline-flex items-center gap-1.5 text-xs text-ink-2">
                    <AgentDot seasonId={activeSeason.season_id} size="h-2 w-2" />
                    Platí pro agenta {activeSeason.season_name} (sezóna{" "}
                    {activeSeason.season_number}).
                  </p>
                )}
              </div>
            )}
            <div className="flex flex-wrap gap-1.5 lg:hidden" role="tablist" aria-label="Sekce nastavení">
              {SETTINGS_SECTIONS.map(([key, label]) => (
                <button
                  key={key}
                  role="tab"
                  aria-selected={settingsSection === key && !settingsSearch}
                  onClick={() => {
                    setSettingsSearch("");
                    setRoute({ page: "settings", settings: key });
                  }}
                  className={`rounded-full border px-3 py-1.5 text-xs font-medium ${
                    settingsSection === key && !settingsSearch
                      ? "border-line bg-accent-soft text-accent"
                      : "border-line bg-surface text-ink-2 hover:bg-chip"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
            <ArenaSettingsExtras
              activeSeason={activeSeason}
              setStatusMsg={setStatusMsg}
              onRefreshCore={loadCore}
              section={settingsSection}
              search={settingsSearch}
            />
            <SettingsPanel
              activeSeason={activeSeason}
              quotasData={quotasData}
              section={settingsSection}
              search={settingsSearch}
              onDeleteSeason={activeSeason ? handleDeleteSeason : undefined}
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

      {/* Bottom navigation (mobile): the three groups; pages inside a
          group are the chips under the breadcrumb / history tabs /
          settings section chips, so nothing is lost. */}
      <nav
        className="fixed inset-x-0 bottom-0 z-30 grid grid-cols-3 border-t border-line bg-surface/95 pb-[env(safe-area-inset-bottom)] backdrop-blur lg:hidden"
        aria-label="Hlavní navigace"
      >
        {(
          [
            ["overview", "hud", GROUP_LABEL.overview, Activity],
            ["history", "history", GROUP_LABEL.history, Archive],
            ["settings", "settings", GROUP_LABEL.settings, Settings],
          ] as Array<[NavGroup, PageKey, string, any]>
        ).map(([group, key, label, Icon]) => (
          <button
            key={group}
            onClick={() => setTab(key)}
            aria-current={PAGE_GROUP[page] === group ? "page" : undefined}
            className={`relative flex flex-col items-center gap-0.5 py-2 text-[11px] font-medium ${
              PAGE_GROUP[page] === group ? "text-accent" : "text-muted"
            }`}
          >
            <Icon className="h-5 w-5" />
            {label}
            {group === "history" && agentRunning && (
              <span className="ow-live-dot absolute right-[22%] top-1.5 h-2 w-2 rounded-full bg-emerald-400" />
            )}
          </button>
        ))}
      </nav>
      </div>
      <DetailDrawer detail={detail} onClose={() => setDetail(null)} />
      {toastStack}
    </div>
  );
}
