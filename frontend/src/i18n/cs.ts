export const cs = {
  appName: "VibeTrading Arena",
  subtitle: "Autonomní AI agenti",
  nav: {
    hud: "Přehled",
    agents: "Agenti",
    monitors: "Hlídače",
    history: "Historie",
    journal: "Deník",
    thinking: "Myšlení agenta",
    evaluations: "Vyhodnocení",
    settings: "Nastavení",
  },
  actions: {
    autopilotOn: "Autopilot ZAP",
    autopilotOff: "Autopilot VYP",
    emergencyPause: "Pozastavit",
    resumeSeason: "Obnovit sezónu",
    dryRun: "Zkušební běh",
    connectAgy: "Připojit Antigravity (agy)",
    newSeason: "Nová sezóna",
    postMortem: "Zpětné hodnocení",
    exportCsv: "Export CSV",
    exportMd: "Export Markdown",
    loginAuthentik: "Přihlásit přes Authentik",
  },
  hud: {
    dayOf: "Den",
    remaining: "Zbývá dní",
    equity: "Hodnota",
    pnl: "Zisk / ztráta",
    cashPockets: "Hotovost",
    openPositions: "Otevřené pozice",
    noPositions: "Žádné otevřené pozice — 100 % v hotovosti.",
    noSeasons: "Zatím nemáš žádnou sezónu. Založ první arénu v záložce Nastavení.",
  },
};

export type Messages = typeof cs;
