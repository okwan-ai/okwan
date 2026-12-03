"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { type ReactNode, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { switchMode } from "./test-mode";
import { buttonClass } from "./ui/button";
import { useDialog } from "./ui/dialog";
import { IconClose } from "./ui/icons";

/**
 * The tour: a minute around the dashboard, one place at a time. Each step
 * lights the control it is about (any element marked `data-tour="…"`; the
 * first one drawn on screen wins, since the sidebar and the top bar are
 * each drawn twice, for phones and wide screens) and says what it is for.
 * A step whose place is in the closed menu on a phone lights the menu
 * button instead and says so; a step with nothing on screen to light is a
 * card in the middle. Nothing here reads or changes the account: the only
 * thing kept is that this browser has seen the tour, per account.
 *
 * It opens by itself the first time an account's Overview is opened live in
 * this browser, which is where signing in lands: once, until it is finished
 * or put aside. Never in Test mode, never over another page (a link from an
 * email lands where it points), and never where the browser cannot keep
 * that it was seen, or it would open on every visit; the welcome card on
 * Overview offers it there instead.
 *
 * Started again by `startTour()` from anywhere: the welcome card on
 * Overview, Get started, the account menu, the phone menu, Ask Okwan and
 * search.
 */

const START = "okwan:tour";
const SEEN = "okwan:tour-seen";
const storageKey = (account: string) => `okwan.tour:${account}`;

export function startTour() {
  window.dispatchEvent(new Event(START));
}

function readSeen(account: string): boolean {
  try {
    return localStorage.getItem(storageKey(account)) !== null;
  } catch {
    return false;
  }
}

/** Whether this browser keeps what is put in its storage: a private window
 *  or a blocked site can refuse it, and the tour would then open by itself
 *  on every visit. */
function canRemember(): boolean {
  try {
    const probe = "okwan.tour-probe";
    localStorage.setItem(probe, "1");
    localStorage.removeItem(probe);
    return true;
  } catch {
    return false;
  }
}

/** The tour was finished or put aside: the welcome card goes, here and in
 *  any other tab of this browser. */
export function markTourSeen(account: string, how: "finished" | "skipped") {
  try {
    localStorage.setItem(storageKey(account), how);
  } catch {
    // Storage blocked: the welcome card goes for this view only.
  }
  window.dispatchEvent(new CustomEvent(SEEN, { detail: account }));
}

/** Whether this browser has seen the tour for the account; null until the
 *  page is running here, since only the browser knows. */
export function useTourSeen(account: string): boolean | null {
  const [seen, setSeen] = useState<boolean | null>(null);
  useEffect(() => {
    setSeen(readSeen(account));
    const onSeen = (e: Event) => {
      if ((e as CustomEvent<string>).detail === account) setSeen(true);
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key === storageKey(account)) setSeen(e.newValue !== null);
    };
    window.addEventListener(SEEN, onSeen);
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener(SEEN, onSeen);
      window.removeEventListener("storage", onStorage);
    };
  }, [account]);
  return seen;
}

type Step = {
  id: string;
  /** The `data-tour` mark of what this step lights; none for a card in the middle. */
  target?: string;
  /** On a phone this place is inside the menu: light the menu button. */
  inMenu?: boolean;
  title: string;
  body: ReactNode;
};

function steps(testMode: boolean): Step[] {
  return [
    {
      id: "welcome",
      title: "Welcome to Okwan",
      body: (
        <>
          <p>
            Okwan checks that every order your merchants sold was paid exactly once, across Shopify, PayPal and
            Stripe, and finds the orders taken twice or never paid. It only reads: it never changes anything in
            those systems.
          </p>
          {testMode && <p>You&apos;re in Test mode, so everything you see here is made-up sample data.</p>}
          <p>This tour shows you around in about a minute.</p>
        </>
      ),
    },
    {
      id: "overview",
      target: "nav-overview",
      inMenu: true,
      title: "Overview: the answer first",
      body: (
        <p>
          The amount at risk across your merchants, and the orders that need a look, from each merchant&apos;s latest
          check. You land here when you sign in.
        </p>
      ),
    },
    {
      id: "start",
      target: "nav-start",
      inMenu: true,
      title: "Get started: demo, sandbox or live",
      body: (
        <p>
          The three ways to use Okwan, side by side: a one-minute sample check, Test mode, and your live merchants.
          Come back here whenever you want this tour again.
        </p>
      ),
    },
    {
      id: "merchants",
      target: "nav-merchants",
      inMenu: true,
      title: "Merchants: one for each business you serve",
      body: testMode ? (
        <p>
          In Test mode a merchant reads made-up orders and payments instead of real systems, so there is nothing to
          connect: open one and run its check.
        </p>
      ) : (
        <p>
          Add a merchant, connect its Shopify, PayPal and Stripe, then run its check. Okwan asks for read access
          only.
        </p>
      ),
    },
    {
      id: "findings",
      target: "nav-findings",
      inMenu: true,
      title: "Findings: what each check found",
      body: (
        <p>
          Every order a check flagged: collected twice, not paid, or not adding up. Open an order to see what each
          system took.
        </p>
      ),
    },
    {
      id: "open-items",
      target: "nav-open",
      inMenu: true,
      title: "Open items: what still needs a person",
      body: (
        <p>
          A finding stays open from one check to the next until someone decides what it means. Each decision is
          kept with its reason.
        </p>
      ),
    },
    {
      id: "integrations",
      target: "nav-integrations",
      inMenu: true,
      title: "Integrations: the systems Okwan reads",
      body: (
        <p>
          Every system Okwan can read, and the tables and routes each one gives you. A merchant&apos;s own
          connections are on its Connections tab.
        </p>
      ),
    },
    {
      id: "agents",
      target: "nav-agents",
      inMenu: true,
      title: "Agents: Okwan in your own tools",
      body: (
        <p>
          Connect Claude, Cursor or your own code with an API key, over MCP or REST, and ask about your
          merchants&apos; orders in plain words.
        </p>
      ),
    },
    testMode
      ? {
          id: "mode",
          target: "account",
          inMenu: true,
          title: "You're in Test mode",
          body: (
            <>
              <p>
                This is your sandbox: made-up orders and payments, test keys that start{" "}
                <code className="font-mono text-[13px]">okw_test_</code>, and nothing that reaches a live merchant or a
                payment system.
              </p>
              <p>Leave it from the yellow bar at the top of every page, or from this menu.</p>
            </>
          ),
        }
      : {
          id: "mode",
          target: "account",
          inMenu: true,
          title: "Try it safely first",
          body: (
            <>
              <p>Two ways to try Okwan before you connect anything:</p>
              <ul className="list-disc space-y-1 pl-5">
                <li><strong className="font-semibold">Sample check</strong>: a one-minute demo, a made-up week already checked.</li>
                <li>
                  <strong className="font-semibold">Test mode</strong>: your own sandbox with made-up data in it. Run checks,
                  decide items and make test keys; nothing reaches a live merchant.
                </li>
              </ul>
              <p>Test mode is switched on in this menu.</p>
            </>
          ),
        },
    {
      id: "help",
      target: "ask",
      title: "Lost? Ask Okwan",
      body: (
        <>
          <p>
            Ask about your account in plain words. The assistant reads your plan, connections, checks and keys,
            changes nothing, and passes what it can&apos;t settle to a person at Okwan.
          </p>
          <p>
            To jump to any page, merchant or order, press{" "}
            <kbd className="rounded border border-line px-1 font-mono text-[12px]">⌘K</kbd>, or{" "}
            <kbd className="rounded border border-line px-1 font-mono text-[12px]">Ctrl K</kbd> on Windows.
          </p>
        </>
      ),
    },
    {
      id: "done",
      title: "You're ready",
      body: <p>Start wherever suits you. You can take this tour again from Get started at any time.</p>,
    },
  ];
}

type Hole = { top: number; left: number; width: number; height: number };
type Place = { hole: Hole | null; viaMenu: boolean; top: number; left: number };

const GAP = 14;
const EDGE = 12;

/** The first element with this mark that is drawn on screen. */
function drawn(mark: string): HTMLElement | null {
  for (const el of document.querySelectorAll<HTMLElement>(`[data-tour="${mark}"]`)) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return el;
  }
  return null;
}

export function Tour({ account, testMode }: { account: string; testMode: boolean }) {
  const [open, setOpen] = useState(false);
  const [at, setAt] = useState(0);
  const [place, setPlace] = useState<Place | null>(null);
  const [busy, setBusy] = useState(false);
  const card = useRef<HTMLDivElement | null>(null);
  const all = useMemo(() => steps(testMode), [testMode]);
  const step = all[Math.min(at, all.length - 1)];
  const last = at >= all.length - 1;

  const finish = useCallback((how: "finished" | "skipped") => {
    setOpen(false);
    setPlace(null);
    markTourSeen(account, how);
  }, [account]);
  const panel = useDialog(open, () => finish("skipped"));

  useEffect(() => {
    const onStart = () => {
      setAt(0);
      setPlace(null);
      setOpen(true);
    };
    window.addEventListener(START, onStart);
    return () => window.removeEventListener(START, onStart);
  }, []);

  // First sign-in: Overview, live, not seen here, and the browser can keep
  // that it was. Offered once per page load; closing it in any way marks it
  // seen, so it does not come back.
  const path = usePathname();
  const seen = useTourSeen(account);
  const offered = useRef(false);
  useEffect(() => {
    if (offered.current || testMode || seen !== false || path !== "/overview" || !canRemember()) return;
    offered.current = true;
    startTour();
  }, [testMode, seen, path]);

  const measure = useCallback(() => {
    const box = card.current;
    if (!box) return;
    const vw = document.documentElement.clientWidth;
    const vh = window.innerHeight;
    const w = box.offsetWidth;
    const h = box.offsetHeight;
    const centre = { top: Math.max(EDGE, (vh - h) / 2), left: Math.max(EDGE, (vw - w) / 2) };
    let el = step.target ? drawn(step.target) : null;
    let viaMenu = false;
    if (!el && step.target && step.inMenu) {
      el = drawn("menu");
      viaMenu = el !== null;
    }
    if (!el) {
      setPlace({ hole: null, viaMenu: false, ...centre });
      return;
    }
    const r = el.getBoundingClientRect();
    const pad = 6;
    const hole = { top: r.top - pad, left: r.left - pad, width: r.width + pad * 2, height: r.height + pad * 2 };
    const clampX = (x: number) => Math.min(Math.max(x, EDGE), vw - EDGE - w);
    const clampY = (y: number) => Math.min(Math.max(y, EDGE), vh - EDGE - h);
    const fits = (p: { top: number; left: number }) =>
      p.top >= EDGE && p.left >= EDGE && p.top + h <= vh - EDGE && p.left + w <= vw - EDGE;
    const midY = clampY(hole.top + hole.height / 2 - h / 2);
    const midX = clampX(hole.left + hole.width / 2 - w / 2);
    // Beside the lit control if there is room, then below, to its left, above.
    const spot = [
      { top: midY, left: hole.left + hole.width + GAP },
      { top: hole.top + hole.height + GAP, left: midX },
      { top: midY, left: hole.left - GAP - w },
      { top: hole.top - GAP - h, left: midX },
    ].find(fits) ?? { top: clampY(hole.top + hole.height + GAP), left: midX };
    setPlace({ hole, viaMenu, ...spot });
  }, [step]);

  // Each step: bring its control into view, then place the card beside it,
  // before the browser paints.
  useLayoutEffect(() => {
    if (!open) return;
    const el = step.target ? drawn(step.target) ?? (step.inMenu ? drawn("menu") : null) : null;
    el?.scrollIntoView({ block: "nearest", inline: "nearest" });
    measure();
  }, [open, at, step, measure]);

  // And again whenever the window changes under it.
  useEffect(() => {
    if (!open) return;
    let frame = 0;
    const again = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(measure);
    };
    window.addEventListener("resize", again);
    window.addEventListener("scroll", again, true);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener("resize", again);
      window.removeEventListener("scroll", again, true);
    };
  }, [open, measure]);

  // The arrow keys move through the steps. Search (⌘K, "/") waits until the
  // tour is closed: it would open beneath it.
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if ((e.key === "k" && (e.metaKey || e.ctrlKey)) || e.key === "/") {
        e.preventDefault();
        e.stopPropagation();
        return;
      }
      if (e.altKey || e.ctrlKey || e.metaKey) return;
      if (e.key === "ArrowRight" && !last) { e.preventDefault(); setAt((n) => n + 1); }
      else if (e.key === "ArrowLeft" && at > 0) { e.preventDefault(); setAt((n) => n - 1); }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, at, last]);

  if (!open) return null;

  const hole = place?.hole ?? null;
  return (
    <div className="fixed inset-0 z-[65]" data-tour-open={step.id}>
      {/* Catches clicks, so the page behind waits until the tour is closed. */}
      <div aria-hidden className={`absolute inset-0 ${hole ? "" : "bg-night/55"}`} />
      {hole && (
        <div
          aria-hidden
          data-tour-hole
          className="pointer-events-none absolute rounded-2xl ring-2 ring-white motion-safe:transition-all motion-safe:duration-200"
          style={{ ...hole, boxShadow: "0 0 0 9999px rgba(28, 19, 86, 0.55)" }}
        />
      )}
      <div
        ref={(el) => {
          card.current = el;
          panel.current = el;
        }}
        role="dialog"
        aria-modal="true"
        aria-labelledby="tour-title"
        aria-describedby="tour-body"
        className="absolute w-[min(380px,calc(100vw-24px))] rounded-[22px] border border-white/90 bg-white p-5 shadow-float"
        // Unplaced for the moment before its first measure: see-through, not
        // hidden, so the button it opens on can still take focus.
        style={place ? { top: place.top, left: place.left } : { top: 0, left: 0, opacity: 0, pointerEvents: "none" }}
      >
        <div className="flex items-center justify-between gap-3">
          <p className="text-[13px] font-semibold text-accent">Step {at + 1} of {all.length}</p>
          <button
            type="button"
            onClick={() => finish("skipped")}
            aria-label="Close the tour"
            className="-mr-2 -mt-2 inline-flex min-h-11 min-w-11 items-center justify-center rounded-xl text-ink-soft hover:bg-accent-soft hover:text-accent"
          >
            <IconClose />
          </button>
        </div>
        <h2 id="tour-title" className="mt-1 text-[20px] leading-tight font-extrabold tracking-[-0.01em]">{step.title}</h2>
        <div id="tour-body" className="mt-2 space-y-2 text-[15px] leading-snug text-ink-soft">
          {step.body}
          {place?.viaMenu && <p className="text-ink">On a phone it&apos;s in the menu, behind this button.</p>}
        </div>
        {step.id === "done" && (
          <div className="mt-4 grid gap-2">
            <Link href="/sample" onClick={() => finish("finished")} className={buttonClass("secondary", "justify-start")}>
              See the sample check <span className="ml-auto text-xs font-normal text-ink-soft">1 minute</span>
            </Link>
            {testMode ? (
              <Link href="/merchants" onClick={() => finish("finished")} className={buttonClass("secondary", "justify-start")}>
                Run a check in your sandbox
              </Link>
            ) : (
              <button
                type="button"
                disabled={busy}
                onClick={async () => {
                  setBusy(true);
                  markTourSeen(account, "finished");
                  if (await switchMode(true)) setBusy(false);
                }}
                className={buttonClass("secondary", "justify-start")}
              >
                {busy ? "Switching…" : "Try Test mode"} <span className="ml-auto text-xs font-normal text-ink-soft">no setup</span>
              </button>
            )}
            {!testMode && (
              <Link href="/merchants?add=1" onClick={() => finish("finished")} className={buttonClass("secondary", "justify-start")}>
                Add your first merchant
              </Link>
            )}
          </div>
        )}
        <div aria-hidden className="mt-4 flex gap-1.5">
          {all.map((s, i) => (
            <span key={s.id} className={`h-1.5 flex-1 rounded-full ${i <= at ? "bg-accent" : "bg-line"}`} />
          ))}
        </div>
        <p className="sr-only" aria-live="polite">{`Step ${at + 1} of ${all.length}: ${step.title}`}</p>
        <div className="mt-4 flex items-center justify-between gap-2">
          {at > 0 ? (
            <button type="button" onClick={() => setAt((n) => n - 1)} className={buttonClass("ghost")}>Back</button>
          ) : (
            <button type="button" onClick={() => finish("skipped")} className={buttonClass("ghost")}>Skip the tour</button>
          )}
          <button
            type="button"
            data-autofocus
            onClick={() => (last ? finish("finished") : setAt((n) => n + 1))}
            className={buttonClass("primary", "min-w-28")}
          >
            {last ? "Finish" : at === 0 ? "Show me around" : "Next"}
          </button>
        </div>
      </div>
    </div>
  );
}
