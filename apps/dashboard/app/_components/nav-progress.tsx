"use client";

import { usePathname, useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";

/** How long a bar may wait for a page that never arrives (a link that
 *  leads back to the page it is on, a navigation cancelled by another). */
const GIVE_UP_MS = 20_000;

/**
 * A thin bar along the top of the window from the moment a link inside
 * the dashboard is clicked until the next page is on screen. Every page is
 * rendered on the server from the API's reads, so a click waits for them;
 * without a sign, the click looked unheard (§9 2026-12-02).
 *
 * It only shows that a navigation is under way. How a page is served is
 * unchanged: a redirect is still a redirect and a missing page still a
 * 404, which a loading screen around every page would not keep.
 */
export function NavProgress() {
  const path = usePathname();
  const params = useSearchParams();
  const url = `${path}?${params.toString()}`;
  const [state, setState] = useState<"idle" | "going" | "done">("idle");

  useEffect(() => {
    function clicked(e: MouseEvent) {
      // Next's Link stops the browser's own navigation and makes its own:
      // that is the click this bar is for. A plain link the browser follows
      // shows the browser's own progress.
      if (!e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const link = e.target instanceof Element ? e.target.closest("a[href]") : null;
      if (!(link instanceof HTMLAnchorElement) || (link.target && link.target !== "_self")) return;
      const to = new URL(link.href, window.location.href);
      if (to.origin !== window.location.origin || to.pathname.startsWith("/api/")) return;
      if (to.pathname === window.location.pathname && to.search === window.location.search) return;
      setState("going");
    }
    document.addEventListener("click", clicked);
    return () => document.removeEventListener("click", clicked);
  }, []);

  // The next page is on screen: finish the bar, then take it away.
  useEffect(() => {
    setState((s) => (s === "going" ? "done" : s));
  }, [url]);

  useEffect(() => {
    if (state === "idle") return;
    const root = document.documentElement;
    if (state === "going") root.setAttribute("data-navigating", "");
    else root.removeAttribute("data-navigating");
    const t = window.setTimeout(() => setState("idle"), state === "done" ? 300 : GIVE_UP_MS);
    return () => window.clearTimeout(t);
  }, [state]);

  useEffect(() => () => document.documentElement.removeAttribute("data-navigating"), []);

  if (state === "idle") return null;
  return <div aria-hidden className="nav-progress" data-state={state} />;
}
