"use client";

import Link from "next/link";
import { type ReactNode, useState } from "react";
import { switchMode } from "./test-mode";
import { buttonClass } from "./ui/button";

/**
 * The three ways to use Okwan, side by side, so nobody has to guess which
 * one they are in: the sample check (a demo to look at), Test mode (the
 * whole product in the account's sandbox, on made-up data) and live (the
 * merchants' own systems). The one this page is shown in says so. `compact`
 * leaves out the facts, for the welcome card.
 *
 * Its words never name the sandbox's merchant, and never call anything here
 * "a sample store": out of Test mode, the pages that say that are the ones
 * reading it (scripts/test-mode-sample-attacks.mjs).
 */
export function WaysIn({ testMode, compact = false }: { testMode: boolean; compact?: boolean }) {
  const ways: Way[] = [
    {
      id: "sample-check",
      tag: "Demo",
      title: "Sample check",
      time: "1 minute",
      text: "A made-up store's week, already checked: what a finished check looks like before you set anything up.",
      facts: [
        ["Data", "Made up"],
        ["You can", "Read the result and open each order"],
        ["Live systems", "Never touched"],
      ],
      action: <Link href="/sample" className={buttonClass("secondary", "w-full")}>Open the sample check</Link>,
    },
    {
      id: "test-mode",
      tag: "Sandbox",
      title: "Test mode",
      time: "No setup",
      here: testMode,
      text: "Your own practice copy of Okwan, with made-up orders and payments already in it. Everything works as it does live.",
      facts: [
        ["Data", "Made up, in your own sandbox"],
        ["You can", "Run checks, decide open items, make test keys (okw_test_…), connect an agent"],
        ["Live systems", "Never touched"],
      ],
      action: testMode
        ? <Link href="/merchants" className={buttonClass("primary", "w-full")}>Run a check in your sandbox</Link>
        : <ModeButton on label="Switch to Test mode" busyLabel="Switching…" variant="primary" />,
    },
    {
      id: "live",
      tag: "Live",
      title: "Your merchants",
      time: "Real orders",
      here: !testMode,
      text: "Your merchants' real orders and payments. Connect each one's Shopify, PayPal and Stripe, and run its check.",
      facts: [
        ["Data", "Your merchants' own"],
        ["You can", "Everything, on real orders"],
        ["Live systems", "Read only, never changed"],
      ],
      action: testMode
        ? <ModeButton on={false} label="Leave Test mode to go live" busyLabel="Leaving…" variant="secondary" />
        : <Link href="/merchants?add=1" className={buttonClass("secondary", "w-full")}>Add a merchant</Link>,
    },
  ];
  return (
    <ul className="grid gap-4 lg:grid-cols-3" aria-label="Ways to use Okwan">
      {ways.map((w) => (
        <li
          key={w.id}
          id={compact ? undefined : w.id}
          className={`flex scroll-mt-6 flex-col rounded-[22px] border bg-surface px-5 pt-5 pb-5 shadow-float ${
            w.here ? "border-accent ring-1 ring-accent" : "border-line/80"
          }`}
        >
          <div className="flex flex-wrap items-center gap-2">
            <span className="rounded-full bg-accent-soft px-2.5 py-0.5 text-xs font-bold tracking-wide text-accent-ink uppercase">{w.tag}</span>
            <span className="text-xs text-ink-soft">{w.time}</span>
            {w.here && <span className="ml-auto rounded-full bg-ink px-2.5 py-0.5 text-xs font-semibold text-canvas">You&apos;re here</span>}
          </div>
          <h3 className="mt-3 text-[19px] leading-tight font-extrabold">{w.title}</h3>
          <p className="mt-1.5 text-[15px] leading-snug text-ink-soft">{w.text}</p>
          {!compact && (
            <dl className="mt-4 space-y-2 border-t border-line pt-3 text-sm">
              {w.facts.map(([k, v]) => (
                <div key={k} className="grid grid-cols-[6.5rem_minmax(0,1fr)] gap-2">
                  <dt className="text-ink-soft">{k}</dt>
                  <dd className="font-medium">{v}</dd>
                </div>
              ))}
            </dl>
          )}
          <div className="mt-auto pt-4">{w.action}</div>
        </li>
      ))}
    </ul>
  );
}

type Way = {
  id: string;
  tag: string;
  title: string;
  time: string;
  /** The way this page is shown in. */
  here?: boolean;
  text: string;
  facts: [string, string][];
  action: ReactNode;
};

/** Test mode on or off, then Overview, as the account menu's switch does. */
function ModeButton({ on, label, busyLabel, variant }: {
  on: boolean;
  label: string;
  busyLabel: string;
  variant: "primary" | "secondary";
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <>
      <button
        type="button"
        disabled={busy}
        onClick={async () => {
          setBusy(true);
          setError(null);
          const said = await switchMode(on);
          if (said) {
            setError(said);
            setBusy(false);
          }
        }}
        className={buttonClass(variant, "w-full")}
      >
        {busy ? busyLabel : label}
      </button>
      {error && <p role="alert" className="mt-2 text-xs text-danger">{error}</p>}
    </>
  );
}
