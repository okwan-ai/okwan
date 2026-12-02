import "server-only";

/**
 * Connect buttons for systems with no key to type (Gusto), or whose own way
 * in is an app the business approves (Shopify). The page asks
 * /api/connect/<name> (a page's own request, holding its mode and origin, so
 * no link from another site can start one), the person goes to the system to
 * approve, and comes back to /integrations/<name>/callback. Between the two,
 * a short-lived httpOnly cookie holds the state the API issued, the tenant,
 * and where to return, so a code that arrives in a browser that didn't start
 * the connection connects nothing. What happened is handed to the result page
 * the same way (DONE_COOKIE), never in its address, so no link can write it.
 */
export const OAUTH_CONNECTORS = new Set(["gusto", "shopify"]);
export const CONNECT_COOKIE = "okwan_connect";
/** What the callback found, for /integrations/<name>/done to say, once. */
export const DONE_COOKIE = "okwan_connect_done";
export const DONE_MAX_AGE = 300;

/** What a return found. `c` is the system it was for and `t` the tenant the
 *  connection was made for (empty when the return was refused before it was
 *  known): the result page says it only on that system's page, and says a
 *  connection was made only to the account it was made for. */
export type Done = { result: "connected" | "declined" | "error"; reason: string; test: string; rows: string; detail: string; back: string; c: string; t: string };

export function readDone(raw: string | undefined): Done | null {
  if (!raw) return null;
  try {
    const d = JSON.parse(raw) as Partial<Record<keyof Done, unknown>>;
    if (d.result !== "connected" && d.result !== "declined" && d.result !== "error") return null;
    const text = (v: unknown) => (typeof v === "string" ? v.slice(0, 500) : "");
    return { result: d.result, reason: text(d.reason), test: text(d.test), rows: text(d.rows), detail: text(d.detail), back: safeBack(text(d.back)), c: text(d.c), t: text(d.t) };
  } catch {
    return null;
  }
}
export const CONNECT_COOKIE_PATH = "/integrations";
/** Gusto's own code lives ten minutes; so does the API's state, for both. */
export const CONNECT_MAX_AGE = 600;

/** The state the API issued, the tenant, where to return, and the system it
 *  was started for: a return from Gusto never finishes one started for
 *  Shopify, nor the other way round (the API checks the same). */
export type Pending = { s: string; t: string; b: string; c: string };

export function readPending(raw: string | undefined): Pending | null {
  if (!raw) return null;
  try {
    const p = JSON.parse(raw) as Partial<Pending>;
    return typeof p.s === "string" && typeof p.t === "string" && typeof p.b === "string" && safeBack(p.b) === p.b &&
      typeof p.c === "string" && OAUTH_CONNECTORS.has(p.c)
      ? (p as Pending)
      : null;
  } catch {
    return null;
  }
}

/** A path inside the dashboard, or the integrations page. Never another site:
 *  printable ASCII only (a browser drops a tab or a newline, so "/\t/x" would
 *  become "//x"), one leading slash, no backslash, and it must resolve to the
 *  dashboard's own origin. */
export function safeBack(path: string | null | undefined): string {
  const fallback = "/integrations";
  if (!path || !/^\/(?![/\\])[\x21-\x7e]*$/.test(path) || path.includes("\\")) return fallback;
  try {
    return new URL(path, "https://dashboard.invalid").origin === "https://dashboard.invalid" ? path : fallback;
  } catch {
    return fallback;
  }
}

/** The dashboard's own address for a redirect, as the browser sees it. */
export function publicUrl(req: Request, path: string): URL {
  const url = new URL(req.url);
  const host = req.headers.get("x-forwarded-host") ?? req.headers.get("host") ?? url.host;
  const proto = req.headers.get("x-forwarded-proto") ?? url.protocol.replace(":", "");
  return new URL(path, `${proto}://${host}`);
}
