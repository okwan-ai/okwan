import { andList } from "./connector-meta";
import { FOLD_RAILS, FOLD_READS, missingFor, railLabel } from "./finding";

/** What a page says to do after a connection, and the one button for it. */
export type NextStep = { say: string; label: string; href: string };

const merchantPage = (id: string, query: string) => `/merchants/${encodeURIComponent(id)}?${query}`;

/**
 * Whose connection a Connect button made, from where it said to come back
 * (app/api/connect/[name]/route.ts): a merchant's Connections tab, or the
 * workspace's own connections in Settings. Anything else, null.
 */
export function connectedFor(back: string): { merchant: string } | "self" | null {
  if (back === "/settings#own-connections") return "self";
  const m = /^\/merchants\/([^/?#]+)\?tab=connections$/.exec(back);
  if (!m) return null;
  try {
    return { merchant: decodeURIComponent(m[1]) };
  } catch {
    return null;
  }
}

/** After a merchant connects a system (`just`, counted as connected
 *  whatever the listing says): the next one the check reads, or the check
 *  itself once all of them are connected. */
export function merchantNext(id: string, ready: string[], just: string): NextStep {
  const missing = missingFor({ ready: [...ready, just] });
  if (missing.length > 0) {
    const have = FOLD_READS.length - missing.length;
    return {
      say: `Next, connect ${andList(missing.map(railLabel))}. The check compares the store's Shopify orders with what ${andList(FOLD_RAILS.map(railLabel))} collected, so it needs all ${FOLD_READS.length}: ${have} of ${FOLD_READS.length} are connected.`,
      label: `Connect ${railLabel(missing[0])}`,
      href: merchantPage(id, `tab=connections&connect=${missing[0]}`),
    };
  }
  return {
    say: `${andList(FOLD_READS.map(railLabel))} are connected. Run the check to see which orders were paid once, charged twice or never paid. After that, Okwan checks every day and emails you what's new.`,
    label: "Run the check",
    href: merchantPage(id, "tab=findings"),
  };
}

/** After the workspace connects one of its own: checks run per merchant,
 *  so the way on is a merchant's page. */
export function workspaceNext(merchants: { id: string; name: string }[]): NextStep {
  const lead = "This connection belongs to your workspace, for your own business. Okwan's checks run for each merchant, on that merchant's own connections: to check a store's orders, connect it on its merchant's page.";
  if (merchants.length === 0) return { say: lead, label: "Add a merchant", href: "/merchants?add=1" };
  if (merchants.length === 1) {
    const [m] = merchants;
    return { say: lead, label: `Connect ${m.name}'s store`, href: merchantPage(m.id, "tab=connections&connect=shopify") };
  }
  return { say: lead, label: "Go to Merchants", href: "/merchants" };
}
