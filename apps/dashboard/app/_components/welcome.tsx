"use client";

import { markTourSeen, startTour, useTourSeen } from "./tour";
import { WaysIn } from "./ways-in";
import { buttonClass } from "./ui/button";

/**
 * Overview's first block until this browser has taken the tour or put it
 * aside: what Okwan is, the tour, and the three ways to use it. Drawn once
 * the page runs here, since only the browser knows whether it was seen.
 */
export function Welcome({ account, testMode }: { account: string; testMode: boolean }) {
  const seen = useTourSeen(account);
  if (seen !== false) return null;
  return (
    <section aria-labelledby="welcome-title" className="mb-10 rounded-[28px] border border-white/90 bg-white/70 px-5 py-6 shadow-float sm:px-7">
      <div className="flex flex-wrap items-start justify-between gap-x-6 gap-y-4">
        <div className="min-w-0 max-w-2xl">
          <h2 id="welcome-title" className="text-[24px] leading-tight font-extrabold tracking-[-0.015em] sm:text-[28px]">
            Welcome to Okwan
          </h2>
          <p className="mt-2 text-[16px] leading-snug text-ink-soft">
            Okwan checks that every order was paid exactly once across Shopify, PayPal and Stripe, and only ever reads.
            New here? The tour shows you around in a minute, or start with one of these.
          </p>
        </div>
        <div className="flex flex-wrap gap-2 max-sm:w-full">
          <button type="button" onClick={startTour} className={buttonClass("primary", "max-sm:flex-1")}>Take the tour</button>
          <button type="button" onClick={() => markTourSeen(account, "skipped")} className={buttonClass("ghost", "max-sm:flex-1")}>
            Not now
          </button>
        </div>
      </div>
      <div className="mt-6">
        <WaysIn testMode={testMode} compact />
      </div>
    </section>
  );
}

/** A button that starts the tour, for pages drawn on the server. */
export function TourButton({ label = "Take the tour", variant = "primary" }: { label?: string; variant?: "primary" | "secondary" }) {
  return (
    <button type="button" onClick={startTour} className={buttonClass(variant)}>
      {label}
    </button>
  );
}
