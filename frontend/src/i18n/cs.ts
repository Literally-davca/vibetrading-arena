export const cs = {
  appName: "VibeTrading Arena",
  subtitle: "Autonomní AI agenti",
  nav: {
    hud: "Přehled",
    agents: "Agenti",
    monitors: "Hlídače",
    journal: "Deník",
    thinking: "Myšlení agenta",
    evaluations: "Evaluace",
    settings: "Nastavení",
  },
  actions: {
    autopilotOn: "Autopilot ZAP",
    autopilotOff: "Autopilot VYP",
    emergencyPause: "Emergency Pause",
    resumeSeason: "Obnovit sezónu",
    dryRun: "Test Run (Dry-Run)",
    connectAgy: "Připojit Antigravity (agy)",
    newSeason: "Nová sezóna",
    postMortem: "Spustit Post-mortem",
    exportCsv: "Export CSV",
    exportMd: "Export Markdown",
    loginAuthentik: "Přihlásit přes Authentik",
  },
  hud: {
    dayOf: "Den",
    remaining: "Zbývá dní",
    equity: "Celková hodnota (CZK)",
    pnl: "P&L vs. začátek",
    cashPockets: "Hotovost podle měn",
    openPositions: "Otevřené pozice",
    noPositions: "Žádné otevřené pozice — 100 % v hotovosti.",
    noSeasons: "Zatím nemáš žádnou sezónu. Založ první arénu v záložce Nastavení.",
  },
};

export type Messages = typeof cs;
