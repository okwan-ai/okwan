// Connect Gusto as a navigation (e8502e1): the attacker's pass, dashboard
// half. The API half is tests/test_connect_navigation_attacks.py.
//
// e8502e1 lets a Connect button's start (/integrations/<name>/connect) and
// the system's redirect back (/callback) make their change with no page mode
// (lib/api.ts, `navigation`): they act in the browser's mode now. Every
// other change through the dashboard must still say its page's mode. It also
// changes what Test mode offers: nothing there should offer to connect a
// rail, since the sandbox holds none.
//
// Each check asserts the SAFE behaviour, so it FAILs while an attack works.
// Checks marked HELD passed when this was written and stay as regression
// checks. Exits 1 on any FAIL.
//
// FINDING 1 (medium). A navigation from another site starts a connection.
// The start is a GET that changes things (the API issues a state bound to
// the tenant; the browser's okwan_connect cookie is replaced) and checks
// neither Origin nor Sec-Fetch-Site, and SameSite=Lax sends the session on a
// top-level navigation. So any page can send a signed-in person to
// /integrations/gusto/connect?tenant=<a merchant of theirs> (a merchant
// knows its own id): they land on Gusto's approval for a merchant they never
// chose, one "Allow" from connecting their Gusto company to it, and any
// connection they had in flight is dropped. #86 refused this by accident;
// e8502e1 opened it again with the navigation exemption.
//
// FINDING 2 (low). The Connect result page (/integrations/<name>/done) takes
// its "Back" target and its words from the address. safeBack() refuses "//"
// and "\" but not "/<TAB>/evil.example": a browser drops tabs and newlines
// from a URL, so Back goes to //evil.example. The same page shows whatever
// `reason` (or `detail`) a link carries as what happened. A link to the real
// dashboard can say "Your session ended: select Back to sign in again" and
// send Back to the attacker's sign-in page. A crafted okwan_connect cookie's
// `b` takes the same way through the callback.
//
// FINDING 3 (low). Test mode still offers to connect rails: Overview's "needs
// you" list and the Merchants list link "Connect Shopify / PayPal / Stripe for
// <sandbox merchant>", a sandbox merchant's Findings tab says "Connect
// Shopify, PayPal and Stripe to check this merchant" with "Go to
// Connections", and Overview's first sandbox step, the sample check, ends on
// "Connect <merchant>".
//
// Fixed: a Connect button's start is now the page's own request (POST
// /api/connect/<name>, same origin, its mode said) and the old GET start is
// gone, so a link from elsewhere starts nothing; the result page reads what
// happened from a cookie the callback sets, never its address, and Back is
// held to the dashboard. The checks below drive the start as the page now
// does (`start`), and read a return's reason from that cookie (`visit`).
//
// Connect Shopify (the same flow, with the store named first and Shopify's
// signed redirect handed to the API as it arrived) is checked the same way
// in its own section below.
//
// Against a running dashboard and a freshly seeded API with Gusto's and
// Shopify's app settings present (any value: nothing is sent to either):
//   UI_CHECK_EMAIL=x@okwan.test UI_CHECK_PASSWORD=… UI_CHECK_API_PORT=8011 \
//     OKWAN_GUSTO_CLIENT_ID=dummy OKWAN_GUSTO_CLIENT_SECRET=dummy \
//     OKWAN_SHOPIFY_CLIENT_ID=dummy OKWAN_SHOPIFY_CLIENT_SECRET=dummy \
//     OKWAN_DASHBOARD_URL=http://127.0.0.1:3011 python scripts/ui_server.py
//   OKWAN_API_URL=http://127.0.0.1:8011 npx next start -p 3011   (apps/dashboard, after npm run build)
//   BASE=http://127.0.0.1:3011 API=http://127.0.0.1:8011 EMAIL=x@okwan.test PASSWORD=… \
//     node scripts/connect-navigation-attacks.mjs

const BASE = (process.env.BASE ?? "http://127.0.0.1:3000").replace(/\/$/, "");
const API = (process.env.API ?? "http://127.0.0.1:8000").replace(/\/$/, "");
const EMAIL = process.env.EMAIL ?? "layout@okwan.test";
const PASSWORD = process.env.PASSWORD;
if (!PASSWORD) throw new Error("PASSWORD is not set");
const ORIGIN = new URL(BASE).origin;

/** One browser's cookies: every tab shares them. */
const jar = new Map();

function keep(res) {
  for (const line of res.headers.getSetCookie()) {
    const [pair, ...attrs] = line.split(";");
    const at = pair.indexOf("=");
    const name = pair.slice(0, at).trim();
    const value = pair.slice(at + 1).trim();
    const gone = attrs.some((a) => /^\s*max-age=0\s*$/i.test(a))
      || attrs.some((a) => /^\s*expires=/i.test(a) && new Date(a.split("=")[1]) < new Date());
    if (gone || value === "") jar.delete(name);
    else jar.set(name, value);
  }
}

function cookie() {
  return [...jar].map(([k, v]) => `${k}=${v}`).join("; ");
}

/** A page's own request to /api/, as its code sends it (Origin, and the
 *  mode ModeStamp adds), or with `shown: null` one that does not say. */
async function send(method, path, body, { shown = "live", headers = {} } = {}) {
  const h = { "Content-Type": "application/json", Cookie: cookie(), Origin: ORIGIN, ...headers };
  if (shown) h["Okwan-Page-Mode"] = shown;
  const res = await fetch(`${BASE}${path}`, {
    method, headers: h, body: body === undefined ? undefined : JSON.stringify(body), redirect: "manual",
  });
  keep(res);
  return { status: res.status, data: await res.json().catch(() => ({})) };
}
const post = (path, body, opts) => send("POST", path, body, opts);

/** The headers a browser sends on a top-level navigation: from the
 *  dashboard's own page (a Connect button), or from another site. */
const FROM_HERE = { "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", Referer: `${ORIGIN}/merchants` };
const FROM_ELSEWHERE = { "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", Referer: "https://evil.example/" };

/** A page visit: where it was sent, the reason the result page is given,
 *  and the okwan_connect cookie it set, if any. */
async function visit(path, nav = FROM_HERE) {
  jar.delete("okwan_connect_done");
  const res = await fetch(`${BASE}${path}`, { headers: { Cookie: cookie(), ...nav }, redirect: "manual" });
  const setConnect = res.headers.getSetCookie().find((c) => c.startsWith("okwan_connect=") && !/max-age=0/i.test(c)) ?? null;
  keep(res);
  const location = res.headers.get("location") ?? "";
  const done = jar.get("okwan_connect_done");
  const reason = done ? JSON.parse(decodeURIComponent(done)).reason ?? ""
    : location && location.startsWith(ORIGIN) ? new URL(location).searchParams.get("reason") ?? "" : "";
  return { status: res.status, location, reason, setConnect, html: await res.text() };
}

/** A Connect button as the page now starts it: its own request. */
async function start(tenant, opts = {}, connector = "gusto", extra = {}) {
  const r = await post(`/api/connect/${connector}`, { ...(tenant ? { tenant } : {}), ...extra }, opts);
  return { status: r.status, location: r.data.url ?? "", reason: r.data.detail ?? "", setConnect: r.status === 200 ? "set" : null };
}
const startShopify = (tenant, shop, opts = {}) => start(tenant, opts, "shopify", shop === undefined ? {} : { shop });

/** What a person sees: the HTML with its script elements (the RSC payload)
 *  taken out. A scan, not a pattern, so no spelling of a closing tag slips
 *  through: everything from "<script" to the ">" that ends its "</script". */
function shown(html) {
  const lower = html.toLowerCase();
  let out = "";
  let at = 0;
  for (;;) {
    const open = lower.indexOf("<script", at);
    if (open === -1) return out + html.slice(at);
    out += html.slice(at, open);
    const close = lower.indexOf("</script", open);
    if (close === -1) return out;
    const end = lower.indexOf(">", close);
    at = end === -1 ? html.length : end + 1;
  }
}

/** An element's text: every character outside a tag, in one pass. */
function textOf(fragment) {
  let out = "";
  let inTag = false;
  for (const ch of fragment) {
    if (ch === "<") inTag = true;
    else if (ch === ">") inTag = false;
    else if (!inTag) out += ch;
  }
  return out.trim();
}

/** The entities React writes in an attribute, each decoded once. */
const ENTITIES = { amp: "&", quot: '"', "#x27": "'", lt: "<", gt: ">" };
function decode(s) {
  return s.replace(/&(amp|quot|#x27|lt|gt);/g, (_, name) => ENTITIES[name]);
}

/** Where the result page's Back button goes, as a browser resolves it. */
function backOf(html) {
  const m = shown(html).match(/<a [^>]*href="([^"]*)"[^>]*>Back<\/a>/);
  return m ? new URL(decode(m[1]), BASE) : null;
}

/** Links and words that offer to connect a rail, as rendered: a link to a
 *  Connections tab other than the tab itself, or "Connect <rail>" / "Connect
 *  <merchant>" / "Go to Connections" (not Gusto's own description, which
 *  says it is connected "with Connect Gusto"). */
function connectOffers(html, merchants = []) {
  const body = shown(html);
  const links = [...body.matchAll(/<a [^>]*href="([^"]*)"[^>]*>([\s\S]*?)<\/a>/g)]
    .filter((m) => /connect=|tab=connections/.test(m[1]) && textOf(m[2]) !== "Connections")
    .map((m) => `${decode(m[1])} "${textOf(m[2]).slice(0, 40)}"`);
  const names = ["Shopify", "PayPal", "Stripe", "Gusto", ...merchants].map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const offer = new RegExp(`((?<!with )Connect (?:${names.join("|")})[^<"]{0,40}|Go to Connections)`, "g");
  const words = [...body.matchAll(offer)].map((m) => m[1]);
  return [...new Set([...links, ...words])];
}

const failures = [];
function check(ok, what) {
  console.log(`${ok ? "ok  " : "FAIL"} ${what}`);
  if (!ok) failures.push(what);
}

const GUSTO = /^https:\/\/api\.gusto(-demo)?\.com\/oauth\/authorize\?/;
const pending = () => {
  const raw = jar.get("okwan_connect");
  return raw ? JSON.parse(decodeURIComponent(raw)) : null;
};

// ── signed in, live ─────────────────────────────────────────────────────
const signin = await post("/api/signin", { email: EMAIL, password: PASSWORD });
if (signin.status !== 201) throw new Error(`sign-in: ${signin.status} ${JSON.stringify(signin.data)}`);
const tree = await (await fetch(`${API}/v1/tenants`, { headers: { Authorization: `Bearer ${jar.get("okwan_session")}` } })).json();
const kofi = tree.children.find((c) => c.name.startsWith("Kofi"));
const accra = tree.children.find((c) => c.name.startsWith("Accra"));
if (!kofi || !accra) throw new Error("the seeded merchants are missing");

// HELD: ordinary use. The person's own Connect Gusto, from a merchant's
// Connections tab, reaches Gusto with a state for that merchant.
const mine = await start(accra.id);
if (!GUSTO.test(mine.location)) {
  throw new Error(`Connect Gusto doesn't reach Gusto here (${mine.status} ${mine.reason || mine.location}): start the API with OKWAN_GUSTO_CLIENT_ID and _SECRET set`);
}
const before = pending();
check(mine.status === 200 && before?.t === accra.id && mine.location.includes(`state=${before.s}`),
  "HELD: Connect Gusto from a live page reaches Gusto with a state for that merchant");

// ── FINDING 1: a navigation from another site starts a connection ──────
for (const target of [`?tenant=${kofi.id}`, ""]) {
  const forced = await visit(`/integrations/gusto/connect${target}`, FROM_ELSEWHERE);
  const after = pending();
  check(!GUSTO.test(forced.location) && forced.setConnect === null && after?.s === before.s && after?.t === before.t,
    `a link from another site to /integrations/gusto/connect${target} starts no connection and keeps the one in flight `
    + `(${forced.status} → ${GUSTO.test(forced.location) ? "Gusto's approval page" : forced.location}; `
    + `in flight now: ${after?.t === before.t ? "the person's own" : `one for ${after?.t}`})`);
}
// The new start, sent from another site, or without the page's mode, starts nothing either.
for (const [how, opts] of [["from another site", { headers: { Origin: "https://evil.example" } }], ["without its page's mode", { shown: null }]]) {
  const r = await start(kofi.id, opts);
  const after = pending();
  check(r.status !== 200 && !GUSTO.test(r.location) && after?.s === before.s,
    `the Connect start ${how} starts no connection and keeps the one in flight (${r.status} ${r.reason})`);
}
jar.delete("okwan_connect");

// HELD: a form POST (what a page elsewhere can send without asking) starts nothing.
for (const path of [`/integrations/gusto/connect?tenant=${kofi.id}`, "/api/connect/gusto"]) {
  const posted = await fetch(`${BASE}${path}`, {
    method: "POST", headers: { Cookie: cookie(), Origin: "https://evil.example", "Content-Type": "application/x-www-form-urlencoded" }, body: "a=1", redirect: "manual",
  });
  check(posted.status >= 400 && !posted.headers.getSetCookie().some((c) => c.startsWith("okwan_connect=")),
    `HELD: a form POST to ${path.split("?")[0]} starts nothing (${posted.status})`);
}

// HELD: ?tenant= naming a tenant outside the account starts nothing.
const foreign = await start("ten_0000000000000000");
check(!GUSTO.test(foreign.location) && foreign.setConnect === null && /no such tenant/.test(foreign.reason),
  `HELD: ?tenant= outside the account starts nothing (${foreign.reason})`);

// HELD: a crafted okwan_connect cookie naming another merchant, with a real
// state started for Kofi's Store, connects neither (the API binds the state).
await start(kofi.id);
const real = pending();
jar.set("okwan_connect", encodeURIComponent(JSON.stringify({ ...real, t: accra.id })));
const crafted = await visit(`/integrations/gusto/callback?code=c&state=${encodeURIComponent(real.s)}`, FROM_ELSEWHERE);
check(crafted.status === 303 && /wasn't started here/.test(crafted.reason),
  `HELD: a crafted connect cookie naming another merchant is refused by the API (${crafted.reason})`);
// …and a state guessed by the cookie's writer is refused by the dashboard first.
jar.set("okwan_connect", encodeURIComponent(JSON.stringify({ s: "guessed", t: kofi.id, b: "/integrations" })));
const guessed = await visit(`/integrations/gusto/callback?code=c&state=other`, FROM_ELSEWHERE);
check(/wasn't started in this browser/.test(guessed.reason), `HELD: a return whose state is not the browser's connects nothing (${guessed.reason})`);

// ── FINDING 2: the result page's Back goes where a link says ───────────
for (const [name, ch] of [["tab", "%09"], ["newline", "%0A"]]) {
  const done = await visit(`/integrations/gusto/done?result=error&back=%2F${ch}%2Fevil.example%2Fsignin`);
  const back = backOf(done.html);
  check(done.status === 200 && back !== null && back.origin === ORIGIN,
    `the Connect result page's Back stays on the dashboard with a ${name} in back= (goes to ${back?.href})`);
}
// The same through the callback, from a crafted okwan_connect cookie's `b`.
jar.set("okwan_connect", encodeURIComponent(JSON.stringify({ s: "x", t: kofi.id, b: "/\t/evil.example/signin" })));
const declined = await visit("/integrations/gusto/callback?error=access_denied", FROM_ELSEWHERE);
const landed = declined.location ? new URL(declined.location, BASE) : null;
const viaCookie = landed ? backOf((await visit(`${landed.pathname}${landed.search}`)).html) : null;
check(viaCookie !== null && viaCookie.origin === ORIGIN,
  `a crafted connect cookie's back stays on the dashboard after the return (goes to ${viaCookie?.href})`);
jar.delete("okwan_connect");
// And the words on the page are the dashboard's, not the link's.
const MARK = "Your session has ended. Select Back to sign in again";
const said = await visit(`/integrations/gusto/done?result=error&reason=${encodeURIComponent(MARK)}`);
check(said.status === 200 && !shown(said.html).includes(MARK),
  "the Connect result page shows no words a link wrote as what happened");

// ── Connect Shopify ────────────────────────────────────────────────────
const SHOPIFY = /^https:\/\/corner-cafe\.myshopify\.com\/admin\/oauth\/authorize\?/;
const shop = await startShopify(accra.id, "https://admin.shopify.com/store/corner-cafe");
if (!SHOPIFY.test(shop.location)) {
  throw new Error(`Connect Shopify doesn't reach the store here (${shop.status} ${shop.reason || shop.location}): start the API with OKWAN_SHOPIFY_CLIENT_ID and _SECRET set`);
}
const shopState = pending();
const asked = new URL(shop.location).searchParams;
check(shopState?.c === "shopify" && shopState?.t === accra.id && asked.get("state") === shopState.s
  && asked.get("scope") === "read_orders,read_products" && !shop.location.includes("grant_options"),
  "Connect Shopify reaches the named store's own approval page, read-only and offline, with a state for that merchant");
for (const [what, named] of [["no store", undefined], ["a site that is not a store", "corner-cafe.myshopify.com.evil.example"]]) {
  const r = await startShopify(accra.id, named);
  check(r.status === 400 && pending()?.s === shopState.s, `Connect Shopify naming ${what} starts nothing (${r.status} ${r.reason})`);
}
// A return from Gusto, with Gusto's state, is not a return from Shopify.
await start(kofi.id);
const gustoState = pending();
const crossed = await visit(`/integrations/shopify/callback?code=c&shop=corner-cafe.myshopify.com&state=${encodeURIComponent(gustoState.s)}`, FROM_ELSEWHERE);
check(/wasn't started in this browser/.test(crossed.reason), `a connection started for Gusto finishes nothing at Shopify's return (${crossed.reason})`);
// Shopify's return reaches the API, which refuses what Shopify did not sign.
await startShopify(accra.id, "corner-cafe");
const forged = pending();
const unsigned = await visit(`/integrations/shopify/callback?code=c&shop=corner-cafe.myshopify.com&state=${encodeURIComponent(forged.s)}&timestamp=1&hmac=${"0".repeat(64)}`, FROM_ELSEWHERE);
check(unsigned.status === 303 && /not signed by Shopify/.test(unsigned.reason),
  `a Shopify return Shopify did not sign is refused by the API (${unsigned.reason})`);
jar.delete("okwan_connect");

// ── HELD: every other change still says its page's mode ────────────────
const FAKE_KEY = "0123456789abcdef01234567";
const changes = [
  ["POST", "/api/key", { scope: "read" }],
  ["POST", "/api/merchants", { name: `Unsaid café ${Date.now()}` }],
  ["POST", "/api/webhooks", { url: "https://unsaid.example/hook" }],
  ["POST", "/api/webhooks/whe_0000000000000000/test", {}],
  ["DELETE", "/api/webhooks/whe_0000000000000000", undefined],
  ["DELETE", "/api/keys/key_unsaid", undefined],
  ["POST", `/api/connections/stripe?tenant=${kofi.id}`, { fields: {} }],
  ["POST", `/api/merchants/${kofi.id}/checks/batches_deposits`, {}],
  ["POST", `/api/merchants/${kofi.id}/across/rails`, {}],
  ["POST", `/api/merchants/${kofi.id}/imports/preview`, { filename: "x.csv", content_base64: "" }],
  ["POST", `/api/merchants/${kofi.id}/imports`, { filename: "x.csv", content_base64: "" }],
  ["DELETE", `/api/merchants/${kofi.id}/imports/imp_unsaid`, undefined],
  ["PUT", `/api/merchants/${kofi.id}/import-layouts/unsaid`, { kind: "settlement_batches" }],
  ["DELETE", `/api/merchants/${kofi.id}/import-layouts/unsaid`, undefined],
  ["POST", `/api/merchants/${kofi.id}/exceptions/across/rails/${FAKE_KEY}/decisions`, { status: "resolved", note: "x" }, { "Idempotency-Key": "unsaid-1" }],
  ["POST", `/api/merchants/${kofi.id}/exceptions/across/rails/${FAKE_KEY}/suggestions`, {}],
  ["POST", `/api/merchants/${kofi.id}/exceptions/across/rails/${FAKE_KEY}/suggestions/sug_0000000000000000/rejection`, {}],
  ["PUT", "/api/notify", { daily_checks: false }],
  ["POST", "/api/support", { message: "hello" }],
  ["POST", "/api/billing/checkout", undefined],
  ["POST", "/api/billing/portal", undefined],
  ["POST", "/api/ops/lock", undefined],
];
const through = [];
for (const [method, path, body, headers] of changes) {
  const r = await send(method, path, body, { shown: null, headers });
  if (r.status !== 409) through.push(`${method} ${path} → ${r.status}`);
}
check(through.length === 0, `HELD: every change through /api/ that does not say its page's mode is refused (${through.join("; ") || `${changes.length} routes`})`);

// ── HELD: started live, returned after another tab entered Test mode ───
await start(kofi.id);
const live = pending();
const on = await post("/api/mode", { mode: "test" });
if (on.status !== 200 || jar.get("okwan_mode") !== "test") throw new Error(`Test mode on: ${on.status}`);
const back = await visit(`/integrations/gusto/callback?code=c&state=${encodeURIComponent(live.s)}`, FROM_ELSEWHERE);
check(back.status === 303 && /no such tenant/.test(back.reason),
  `HELD: a live connection returned in Test mode is refused before any code is spent (${back.reason})`);

// ── Test mode ──────────────────────────────────────────────────────────
const made = await post("/api/merchants", { name: `Sandbox café ${Date.now()}` }, { shown: "test" });
if (made.status !== 201 || made.data.sandbox !== true) throw new Error(`sandbox merchant: ${made.status}`);

// HELD: in Test mode a Connect start, from here or elsewhere, for the
// sandbox or for a live merchant, issues no state.
for (const [label, tenant] of [["", null], [" for the sandbox merchant", made.data.id], [" for a live merchant", kofi.id]]) {
  const r = await start(tenant, { shown: "test" });
  check(!GUSTO.test(r.location) && r.setConnect === null && r.reason !== "",
    `HELD: in Test mode Connect Gusto${label} starts nothing (${r.reason})`);
}
for (const [label, tenant] of [["", null], [" for the sandbox merchant", made.data.id]]) {
  const r = await startShopify(tenant, "corner-cafe", { shown: "test" });
  check(!SHOPIFY.test(r.location) && r.setConnect === null && r.reason !== "",
    `in Test mode Connect Shopify${label} starts nothing (${r.reason})`);
}
const elsewhere = await visit(`/integrations/gusto/connect?tenant=${kofi.id}`, FROM_ELSEWHERE);
check(!GUSTO.test(elsewhere.location) && elsewhere.setConnect === null,
  `HELD: in Test mode a link from another site starts nothing (${elsewhere.status})`);
// HELD: and Test and Save for a sandbox merchant saves nothing.
const save = await post(`/api/connections/stripe?tenant=${made.data.id}`, { fields: { secret_key: "sk_test_not_a_real_key" } }, { shown: "test" });
check(save.status === 403, `HELD: in Test mode Test and Save stores no rail credential (${save.status})`);
// HELD: the pages e8502e1 changed.
const conn = await visit(`/merchants/${made.data.id}?tab=connections`);
const gustoPage = await visit("/integrations/gusto");
const shopifyPage = await visit("/integrations/shopify");
check(connectOffers(conn.html).length === 0 && !conn.html.includes("Test and Save") && connectOffers(gustoPage.html).length === 0
  && !gustoPage.html.includes("integrations/gusto/connect") && connectOffers(shopifyPage.html).length === 0
  && !shown(shopifyPage.html).includes("myshopify.com"),
  "HELD: in Test mode a merchant's Connections tab, Gusto's page and Shopify's page offer no connection");

// FINDING 3: the pages it did not change.
const sandboxTree = await (await fetch(`${API}/v1/tenants`, {
  headers: { Authorization: `Bearer ${jar.get("okwan_session")}`, "Okwan-Mode": "test" },
})).json();
const sandboxNames = sandboxTree.children.map((c) => c.name);
for (const path of ["/overview", "/merchants", `/merchants/${made.data.id}?tab=findings`, "/sample"]) {
  const r = await visit(path);
  const offers = connectOffers(r.html, sandboxNames);
  check(r.status === 200 && offers.length === 0,
    `in Test mode ${path.replace(made.data.id, "<sandbox merchant>")} offers no rail to connect (${offers.slice(0, 3).join("; ") || "none"})`);
}

// HELD: a live page visit with ?tenant= naming the sandbox's merchant.
const off = await post("/api/mode", { mode: "live" });
if (off.status !== 200 || jar.has("okwan_mode")) throw new Error(`Test mode off: ${off.status}`);
const intoSandbox = await start(made.data.id);
check(!GUSTO.test(intoSandbox.location) && intoSandbox.setConnect === null && /no such tenant/.test(intoSandbox.reason),
  `HELD: live, ?tenant= naming a sandbox merchant starts nothing (${intoSandbox.reason})`);

if (failures.length) {
  console.log(`\n${failures.length} check(s) failed`);
  process.exit(1);
}
console.log("\nevery check passed");
