export const cs = {
  appName: "VibeTrading Arena",
  subtitle: "Autonomní AI Trading Terminál",
  nav: {
    hud: "Arena HUD",
    monitors: "Hlídače & Plánovač",
    journal: "Deník & Audit",
    thinking: "Myšlení agenta",
    evaluations: "Chybovost & Evaluace",
    settings: "Nastavení & Propojení",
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
    cashPockets: "Měnové kapsy (Multi-Currency)",
    openPositions: "Otevřené pozice & 0-token SL/TP",
    noPositions: "Žádné otevřené pozice — 100 % v hotovosti.",
    noSeasons: "Zatím nemáš žádnou sezónu. Založ první arénu v záložce Nastavení.",
  },
};

export type Messages = typeof cs;
