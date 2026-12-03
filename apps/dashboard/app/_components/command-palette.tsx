"use client";

import { useRouter } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";
import { OUTCOME_LABEL, OUTCOME_MARK, type RunDigest, type SeenFinding, verdictOf } from "@/lib/finding";
import type { MerchantLink } from "./sidebar";
import { useDialog } from "./ui/dialog";
import { IconSearch } from "./ui/icons";
import { startTour } from "./tour";

/** `run`: an action done here rather than a page to open. */
type Command = { id: string; group: string; label: string; hint?: string; href: string; keywords?: string; run?: () => void };

const PAGES: Command[] = [
  { id: "p-overview", group: "Pages", label: "Overview", href: "/overview", keywords: "home dashboard verdict" },
  { id: "p-start", group: "Pages", label: "Get started", hint: "demo, sandbox, live", href: "/start", keywords: "help onboarding new tour sample demo sandbox test mode live questions faq" },
  { id: "p-sample", group: "Pages", label: "Sample check", hint: "1-minute demo", href: "/sample", keywords: "demo example try made up" },
  { id: "p-findings", group: "Pages", label: "Findings", href: "/findings", keywords: "collected twice refunds issues" },
  { id: "p-open", group: "Pages", label: "Open items", href: "/exceptions", keywords: "exceptions open aged batches deposits not deposited queue" },
  { id: "p-twice", group: "Pages", label: "Findings: collected twice", href: "/findings?outcome=collected_twice", keywords: "double refund owed" },
  { id: "p-merchants", group: "Pages", label: "Merchants", href: "/merchants", keywords: "tenants stores" },
  { id: "p-catalog", group: "Pages", label: "Integrations", href: "/integrations", keywords: "connectors catalog rest sql mcp tables routes" },
  { id: "p-keys", group: "Pages", label: "API keys", href: "/settings?tab=keys", keywords: "token secret issue revoke" },
  { id: "p-mcp", group: "Pages", label: "Agents", href: "/agents", keywords: "mcp claude agent tools setup" },
  { id: "p-prompts", group: "Pages", label: "Prompts for agents", hint: "one per verdict", href: "/agents#prompts", keywords: "prompt library questions ask collected twice sql" },
  { id: "p-clients", group: "Pages", label: "Connect Claude Code, Cursor or Claude Desktop", href: "/agents?client=claude-code", keywords: "mcp client config integrations cursor desktop code" },
  { id: "p-endpoints", group: "Pages", label: "Endpoints and tools", href: "/agents#endpoints", keywords: "mcp url header rest base sql query openapi hosted tools" },
  { id: "p-rails", group: "Pages", label: "Your workspace's own connections", href: "/settings#own-connections", keywords: "connections credentials own rails" },
  { id: "p-settings", group: "Pages", label: "Settings", href: "/settings", keywords: "workspace account" },
  { id: "p-usage", group: "Pages", label: "Plan & usage", href: "/settings?tab=plan", keywords: "billing meter requests quota" },
  { id: "p-security", group: "Pages", label: "How Okwan handles your data", href: "/settings?tab=security", keywords: "security read-only credentials vault encryption privacy" },
  { id: "a-add", group: "Actions", label: "Add a merchant", href: "/merchants?add=1", keywords: "new create" },
  { id: "a-tour", group: "Actions", label: "Take the tour", hint: "1 minute", href: "/start", keywords: "help guide walkthrough lost onboarding", run: startTour },
];

const GROUP_ORDER = ["Orders", "Pages", "Actions", "Integrations", "Merchants", "Merchant tabs"];

/** Shown only while searching: they would crowd the list otherwise. */
const SEARCH_ONLY = new Set(["Integrations", "Merchant tabs"]);

/** Opens the palette from anywhere (the sidebar's Search button). */
export function openPalette() {
  window.dispatchEvent(new Event("okwan:palette"));
}

/**
 * ⌘K / Ctrl-K (or "/" outside a field): jump to a page, a merchant, a
 * merchant's tab or an order. Verdicts and orders come from stored runs
 * the layout read; nothing here starts a run.
 * An ARIA combobox: the input owns a listbox, arrows move the active
 * option, Enter follows it, Escape closes.
 */
export function CommandPalette({ merchants, connectors, verdicts, findings }: {
  merchants: MerchantLink[];
  connectors: { name: string; label: string }[];
  verdicts: Record<string, RunDigest>;
  findings: SeenFinding[];
}) {
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const [active, setActive] = useState(0);
  const panel = useDialog(open, () => setOpen(false));
  const results = verdicts;
  const seen = findings;
  const list = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const typing = e.target instanceof HTMLElement && (e.target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName));
      if ((e.key === "k" && (e.metaKey || e.ctrlKey)) || (e.key === "/" && !typing && !open)) {
        e.preventDefault();
        setOpen((v) => !v);
      }
    };
    const onOpen = () => setOpen(true);
    window.addEventListener("keydown", onKey);
    window.addEventListener("okwan:palette", onOpen);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("okwan:palette", onOpen);
    };
  }, [open]);

  useEffect(() => {
    if (open) {
      setQ("");
      setActive(0);
    }
  }, [open]);

  const commands = useMemo<Command[]>(() => [
    ...PAGES,
    ...connectors.map((c) => ({
      id: `i-${c.name}`,
      group: "Integrations",
      label: c.label,
      href: `/integrations/${encodeURIComponent(c.name)}`,
      keywords: `${c.name} connector rest sql mcp`,
    })),
    ...merchants.flatMap((m) => {
      const d = results[m.id];
      const v = verdictOf(d);
      const hint = d ? `${v.mark} ${v.label}` : undefined;
      const base = `/merchants/${encodeURIComponent(m.id)}`;
      return [
        { id: `m-${m.id}`, group: "Merchants", label: m.name, hint, href: base, keywords: m.id },
        { id: `m-${m.id}-f`, group: "Merchant tabs", label: `${m.name}: Findings`, href: `${base}?tab=findings`, keywords: `${m.id} findings result check` },
        { id: `m-${m.id}-c`, group: "Merchant tabs", label: `${m.name}: Connections`, href: `${base}?tab=connections`, keywords: `${m.id} rails credentials connect` },
        { id: `m-${m.id}-i`, group: "Merchant tabs", label: `${m.name}: Files`, href: `${base}?tab=files`, keywords: `${m.id} import upload statement batches deposits csv` },
        { id: `m-${m.id}-a`, group: "Merchant tabs", label: `${m.name}: Agent setup`, href: `/agents?merchant=${encodeURIComponent(m.id)}`, keywords: `${m.id} key mcp agent` },
        { id: `m-${m.id}-u`, group: "Merchant tabs", label: `${m.name}: Usage`, href: `/settings?tab=plan&merchant=${encodeURIComponent(m.id)}`, keywords: `${m.id} usage requests plan` },
      ];
    }),
  ], [merchants, connectors, results]);

  // Orders: open findings in the stored runs, matched on the order number.
  const orders = useMemo<Command[]>(() => {
    const term = q.trim().toLowerCase().replace(/^#/, "");
    if (!/\d/.test(term)) return [];
    return seen
      .filter((f) => f.order.toLowerCase().replace(/^#/, "").includes(term))
      .slice(0, 8)
      .map((f) => ({
        id: `o-${f.merchantId}-${f.order}`,
        group: "Orders",
        label: `${f.order} · ${f.merchantName}`,
        hint: `${OUTCOME_MARK[f.outcome] ?? ""} ${OUTCOME_LABEL[f.outcome] ?? f.outcome}${f.stake ? ` · ${f.stake}` : ""}`,
        href: `/merchants/${encodeURIComponent(f.merchantId)}?tab=findings&order=${encodeURIComponent(f.order)}`,
      }));
  }, [seen, q]);

  const shown = useMemo(() => {
    const terms = q.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const hits = commands.filter((c) => {
      const hay = `${c.label} ${c.keywords ?? ""}`.toLowerCase();
      return terms.every((t) => hay.includes(t));
    });
    // Without a query, integrations and merchant tabs would crowd the list;
    // show them on search.
    // Contiguous groups in a fixed order (merchant rows and their tabs would
    // otherwise interleave), then capped.
    const rank = (g: string) => GROUP_ORDER.indexOf(g);
    return [...orders, ...(terms.length ? hits : hits.filter((c) => !SEARCH_ONLY.has(c.group)))]
      .map((c, i) => ({ c, i }))
      .sort((a, b) => rank(a.c.group) - rank(b.c.group) || a.i - b.i)
      .map(({ c }) => c)
      .slice(0, 40);
  }, [commands, orders, q]);

  const groups = useMemo(() => {
    const out: { name: string; slug: string; items: { c: Command; i: number }[] }[] = [];
    shown.forEach((c, i) => {
      const last = out[out.length - 1];
      if (last && last.name === c.group) last.items.push({ c, i });
      else out.push({ name: c.group, slug: c.group.toLowerCase().replace(/\W+/g, "-"), items: [{ c, i }] });
    });
    return out;
  }, [shown]);

  useEffect(() => {
    list.current?.querySelector(`[data-index="${active}"]`)?.scrollIntoView({ block: "nearest" });
  }, [active]);

  if (!open) return null;

  function go(c: Command | undefined) {
    if (!c) return;
    setOpen(false);
    if (c.run) c.run();
    else router.push(c.href);
  }

  return (
    <div className="fixed inset-0 z-[60] flex items-start justify-center px-4 pt-[min(12vh,5rem)]">
      <div className="absolute inset-0 bg-night/40" onClick={() => setOpen(false)} aria-hidden />
      <div
        ref={panel}
        role="dialog"
        aria-modal="true"
        aria-label="Search pages and merchants"
        className="relative flex max-h-[min(70vh,560px)] w-full max-w-xl flex-col overflow-hidden rounded-xl border border-line bg-surface shadow-xl"
      >
        <div className="flex items-center gap-2 border-b border-line px-4 focus-within:shadow-[inset_0_-2px_0_var(--color-ink)]">
          <IconSearch className="shrink-0 text-ink-soft" />
          <input
            data-autofocus
            role="combobox"
            aria-expanded={shown.length > 0}
            aria-controls="palette-list"
            aria-activedescendant={shown[active] ? `palette-${shown[active].id}` : undefined}
            aria-autocomplete="list"
            aria-label="Search"
            value={q}
            onChange={(e) => {
              setQ(e.target.value);
              setActive(0);
            }}
            onKeyDown={(e) => {
              if (e.key === "ArrowDown") { e.preventDefault(); setActive((i) => Math.min(i + 1, shown.length - 1)); }
              else if (e.key === "ArrowUp") { e.preventDefault(); setActive((i) => Math.max(i - 1, 0)); }
              else if (e.key === "Enter") { e.preventDefault(); go(shown[active]); }
            }}
            placeholder="Search pages, merchants, orders…"
            className="min-h-13 flex-1 bg-transparent py-3 text-sm outline-none focus-visible:outline-none"
          />
          <kbd className="rounded border border-line px-1.5 font-mono text-[11px] text-ink-soft">esc</kbd>
        </div>
        {/* Options sit in labelled groups; the empty message is outside the
            listbox (a listbox may hold only options) and is announced. */}
        <div id="palette-list" ref={list} role="listbox" aria-label="Results" className="overflow-y-auto py-2" hidden={shown.length === 0}>
          {groups.map((g) => (
            <div key={g.name} role="group" aria-labelledby={`palette-g-${g.slug}`}>
              <p id={`palette-g-${g.slug}`} className="px-4 pt-2 pb-1 text-[11px] font-medium tracking-wide text-ink-soft uppercase">{g.name}</p>
              {g.items.map(({ c, i }) => (
                <div
                  key={c.id}
                  id={`palette-${c.id}`}
                  role="option"
                  aria-selected={i === active}
                  data-index={i}
                  onMouseMove={() => setActive(i)}
                  onClick={() => go(c)}
                  className={`mx-2 flex min-h-11 cursor-pointer items-center justify-between gap-3 rounded-lg px-3 text-sm ${
                    i === active ? "bg-ink/[0.06] ring-1 ring-ink ring-inset" : ""
                  }`}
                >
                  <span className="truncate">{c.label}</span>
                  {c.hint && <span className="shrink-0 text-xs text-ink-soft">{c.hint}</span>}
                </div>
              ))}
            </div>
          ))}
        </div>
        <p role="status" className={shown.length ? "sr-only" : "px-4 py-6 text-center text-sm text-ink-soft"}>
          {shown.length
            ? `${shown.length} result${shown.length === 1 ? "" : "s"}`
            : <>Nothing matches “{q}”.{/\d/.test(q) ? " Orders come from each merchant's latest check." : ""}</>}
        </p>
        <p className="border-t border-line px-4 py-2 text-[11px] text-ink-soft">
          <kbd className="font-mono">↑↓</kbd> to move · <kbd className="font-mono">↵</kbd> to open · Results come from each merchant&apos;s
          latest check; nothing here runs one.
        </p>
      </div>
    </div>
  );
}
