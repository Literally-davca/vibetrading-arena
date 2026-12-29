import React, { useEffect, useRef, useState } from "react";
import { ChevronDown, MoreHorizontal } from "lucide-react";

/**
 * Patch 10 agent identity: every agent (season) owns one stable color,
 * derived deterministically from its id so the top switcher cards, the
 * status strip, history and the comparison all show the same color for
 * the same agent without any backend field.
 */
const AGENT_PALETTE = [
  "#1a73e8", // blue (OW primary family)
  "#00897b", // teal
  "#e8710a", // orange
  "#7b1fa2", // purple
  "#c2185b", // pink
  "#2e7d32", // green
  "#5d4037", // brown
  "#455a64", // slate blue-grey
];

export function agentColor(seasonId: string): string {
  let hash = 0;
  for (let i = 0; i < seasonId.length; i++) {
    hash = (hash * 31 + seasonId.charCodeAt(i)) >>> 0;
  }
  return AGENT_PALETTE[hash % AGENT_PALETTE.length];
}

/** Soft tint of the agent color for card/strip backgrounds (hex alpha). */
export const agentTint = (seasonId: string) => `${agentColor(seasonId)}14`;

export function AgentDot({
  seasonId,
  size = "h-2.5 w-2.5",
  title,
}: {
  seasonId: string;
  size?: string;
  title?: string;
}) {
  return (
    <span
      title={title}
      aria-hidden
      className={`inline-block shrink-0 rounded-full ${size}`}
      style={{ backgroundColor: agentColor(seasonId) }}
    />
  );
}

export type AgentState = "running" | "active" | "idle" | "paused" | "completed" | "kill_switched";

export function agentState(season: {
  status: string;
  autopilot_enabled?: boolean;
}, isRunningNow = false): AgentState {
  if (isRunningNow) return "running";
  if (season.status === "paused") return "paused";
  if (season.status === "completed") return "completed";
  if (season.status === "kill_switched") return "kill_switched";
  return season.autopilot_enabled ? "active" : "idle";
}

const STATE_META: Record<AgentState, { label: string; classes: string; dot: string }> = {
  running: {
    label: "Právě běží",
    classes: "border-emerald-500/50 bg-emerald-500/15 text-emerald-400",
    dot: "bg-emerald-400 ow-live-dot",
  },
  active: {
    label: "Běží (autopilot)",
    classes: "border-emerald-500/40 bg-emerald-500/15 text-emerald-400",
    dot: "bg-emerald-400",
  },
  idle: {
    label: "Aktivní, autopilot vypnutý",
    classes: "border-line-strong bg-chip text-ink-2",
    dot: "bg-faint",
  },
  paused: {
    label: "Pozastavený",
    classes: "border-amber-500/50 bg-amber-500/20 text-amber-400",
    dot: "bg-amber-400",
  },
  completed: {
    label: "Ukončený",
    classes: "border-line-strong bg-chip text-muted",
    dot: "bg-faint",
  },
  kill_switched: {
    label: "Zastavený pojistkou",
    classes: "border-rose-500/50 bg-rose-500/15 text-rose-400",
    dot: "bg-rose-400",
  },
};

/** Big, unmissable agent-state pill (patch 10 point 4). */
export function AgentStatusPill({
  season,
  isRunningNow = false,
  size = "lg",
}: {
  season: { status: string; autopilot_enabled?: boolean };
  isRunningNow?: boolean;
  size?: "lg" | "sm";
}) {
  const meta = STATE_META[agentState(season, isRunningNow)];
  return (
    <span
      className={`inline-flex items-center gap-2 whitespace-nowrap rounded-full border font-semibold ${meta.classes} ${
        size === "lg" ? "px-3.5 py-1.5 text-sm" : "px-2.5 py-1 text-[11px]"
      }`}
    >
      <span className={`h-2.5 w-2.5 shrink-0 rounded-full ${meta.dot}`} aria-hidden />
      {meta.label}
    </span>
  );
}

export interface MenuAction {
  label: string;
  icon?: React.ReactNode;
  onClick?: () => void;
  href?: string;
  danger?: boolean;
  disabled?: boolean;
  title?: string;
}

/**
 * "Další akce" overflow menu (patch 10 point 6: one primary action per
 * page, the rest lives here). Custom dropdown with an opaque surface —
 * never transparent over page content.
 */
export function ActionsMenu({
  label = "Další akce",
  actions,
}: {
  label?: string;
  actions: MenuAction[];
}) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDoc = (e: MouseEvent) => {
      if (!rootRef.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDoc);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDoc);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  if (actions.length === 0) return null;
  const itemClasses = (a: MenuAction) =>
    `flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-left text-xs font-medium hover:bg-chip disabled:opacity-50 ${
      a.danger ? "text-rose-400" : "text-ink-2"
    }`;

  return (
    <div ref={rootRef} className="relative">
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        className="inline-flex items-center gap-1.5 rounded-full border border-line bg-surface px-3.5 py-2 text-xs font-medium text-ink-2 hover:bg-chip"
      >
        <MoreHorizontal className="h-3.5 w-3.5" />
        {label}
        <ChevronDown
          className={`h-3.5 w-3.5 text-muted transition-transform duration-150 ${open ? "rotate-180" : ""}`}
        />
      </button>
      {open && (
        <div
          role="menu"
          className="ow-pop absolute right-0 top-full z-40 mt-1.5 w-64 border border-line bg-surface p-1"
        >
          {actions.map((a) =>
            a.href ? (
              <a
                key={a.label}
                role="menuitem"
                href={a.href}
                title={a.title}
                onClick={() => setOpen(false)}
                className={itemClasses(a)}
              >
                {a.icon}
                <span className="min-w-0 flex-1 truncate">{a.label}</span>
              </a>
            ) : (
              <button
                key={a.label}
                type="button"
                role="menuitem"
                disabled={a.disabled}
                title={a.title}
                onClick={() => {
                  setOpen(false);
                  a.onClick?.();
                }}
                className={itemClasses(a)}
              >
                {a.icon}
                <span className="min-w-0 flex-1 truncate">{a.label}</span>
              </button>
            )
          )}
        </div>
      )}
    </div>
  );
}
