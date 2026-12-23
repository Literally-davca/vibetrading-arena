import React, { useEffect, useId, useRef, useState } from "react";
import { Check, ChevronDown, ChevronRight } from "lucide-react";

/** OW-style custom dropdown replacing native <select> (keyboard + aria). */
export function CustomSelect({
  value,
  onChange,
  options,
  className = "",
  ariaLabel,
}: {
  value: string;
  onChange: (value: string) => void;
  options: Array<{ value: string; label: string }>;
  className?: string;
  ariaLabel?: string;
}) {
  const [open, setOpen] = useState(false);
  const [highlight, setHighlight] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);
  const listId = useId();
  const selected = options.find((o) => o.value === value) || options[0];

  useEffect(() => {
    if (!open) return;
    setHighlight(Math.max(0, options.findIndex((o) => o.value === value)));
    const onDoc = (e: MouseEvent) => {
      if (!rootRef.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onDoc);
    return () => document.removeEventListener("mousedown", onDoc);
  }, [open, options, value]);

  function pick(v: string) {
    onChange(v);
    setOpen(false);
  }

  function onKeyDown(e: React.KeyboardEvent) {
    if (e.key === "Escape") setOpen(false);
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!open) setOpen(true);
      else
        setHighlight((h) =>
          Math.min(options.length - 1, Math.max(0, h + (e.key === "ArrowDown" ? 1 : -1)))
        );
    }
    if ((e.key === "Enter" || e.key === " ") && open) {
      e.preventDefault();
      if (options[highlight]) pick(options[highlight].value);
    }
  }

  return (
    <div ref={rootRef} className={`relative ${className}`}>
      <button
        type="button"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={listId}
        aria-label={ariaLabel}
        onClick={() => setOpen((o) => !o)}
        onKeyDown={onKeyDown}
        className="flex w-full items-center justify-between gap-2 rounded-full border border-line-strong bg-surface px-3.5 py-2 text-left text-xs text-ink hover:bg-chip"
      >
        <span className="truncate">{selected?.label ?? value}</span>
        <ChevronDown
          className={`h-3.5 w-3.5 shrink-0 text-muted transition-transform duration-150 ${open ? "rotate-180" : ""}`}
        />
      </button>
      {open && (
        <ul
          id={listId}
          role="listbox"
          className="ow-pop absolute left-0 right-0 top-full z-40 mt-1.5 max-h-64 overflow-y-auto border border-line bg-surface p-1"
        >
          {options.map((o, i) => (
            <li key={o.value} role="option" aria-selected={o.value === value}>
              <button
                type="button"
                onMouseEnter={() => setHighlight(i)}
                onClick={() => pick(o.value)}
                className={`flex w-full items-center justify-between gap-2 rounded-lg px-3 py-2 text-left text-xs ${
                  i === highlight ? "bg-accent-soft text-ink" : "text-ink-2"
                }`}
              >
                <span className="truncate">{o.label}</span>
                {o.value === value && <Check className="h-3.5 w-3.5 shrink-0 text-accent" />}
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function Badge({
  tone = "neutral",
  children,
  title,
}: {
  tone?: "neutral" | "positive" | "danger" | "warning" | "info" | "accent";
  children: React.ReactNode;
  title?: string;
}) {
  const tones: Record<string, string> = {
    neutral: "bg-chip text-muted border-line",
    positive: "bg-emerald-500/15 text-emerald-400 border-emerald-500/40",
    danger: "bg-rose-500/15 text-rose-400 border-rose-500/40",
    warning: "bg-amber-500/20 text-amber-400 border-amber-500/50",
    info: "bg-sky-500/15 text-sky-400 border-sky-500/40",
    accent: "bg-accent-soft text-accent border-line",
  };
  return (
    <span
      title={title}
      className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium ${tones[tone]}`}
    >
      {children}
    </span>
  );
}

/** Collapsible section (custom, not native <details>, for OW motion/look). */
export function Section({
  title,
  icon,
  defaultOpen = false,
  badge,
  children,
}: {
  title: string;
  icon?: React.ReactNode;
  defaultOpen?: boolean;
  badge?: React.ReactNode;
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <section className="overflow-hidden rounded-xl border border-line bg-surface">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        className="flex w-full items-center gap-2 px-4 py-3 text-left text-sm font-medium text-ink hover:bg-chip/60"
      >
        <ChevronRight
          className={`h-4 w-4 shrink-0 text-muted transition-transform duration-150 ${open ? "rotate-90" : ""}`}
        />
        {icon}
        <span className="min-w-0 flex-1 truncate">{title}</span>
        {badge}
      </button>
      {open && <div className="ow-fade-in border-t border-line px-4 py-3">{children}</div>}
    </section>
  );
}

export function EmptyState({ children }: { children: React.ReactNode }) {
  return (
    <p className="rounded-lg border border-dashed border-line-strong bg-inset px-3 py-2.5 text-xs text-muted">
      {children}
    </p>
  );
}

/** Readable JSON / raw text block; pretty-prints when the value parses. */
export function JsonBlock({ value, maxHeight = "max-h-80" }: { value: unknown; maxHeight?: string }) {
  let text: string;
  if (typeof value === "string") {
    try {
      text = JSON.stringify(JSON.parse(value), null, 2);
    } catch {
      text = value;
    }
  } else {
    text = JSON.stringify(value, null, 2) ?? String(value);
  }
  return (
    <pre
      className={`${maxHeight} overflow-auto whitespace-pre-wrap break-words rounded-lg border border-line bg-inset p-3 font-mono text-[11px] leading-relaxed text-ink-2`}
    >
      {text}
    </pre>
  );
}
