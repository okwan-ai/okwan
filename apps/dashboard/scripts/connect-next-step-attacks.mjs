// After a connection, say what comes next (13f775d): the attacker's pass.
//
// 13f775d adds a "What's next" card to the Connect result page
// (app/integrations/[name]/done/page.tsx). It reads whose connection it was
// from the `back` path in the okwan_connect_done cookie (lib/next-step.ts,
// connectedFor), checks that merchant is a child of the signed-in tenant,
// reads its stored credential names, and links to the next step. "The
// system just connected always counts as connected": that system is the
// [name] in the page's address. The connect sheet offers "Run the check",
// and Settings gains a paragraph.
//
// Fixed (all three, one cause): the callback writes which system (`c`) and
// whose connection (`t`) into the done cookie, and the result page shows it
// only on that system's page, and says a connection was made only to the
// account signed in now, in its mode now: the tenant itself for the
// workspace's own connection, one of its merchants for a merchant's. Each
// FAILed on 13f775d; kept as a CI step with the checks that held.
//
// Each check asserts the SAFE behaviour, so it FAILs while an attack works.
// Checks marked HELD passed when this was written and stay as regression
// checks. Exits 1 on any FAIL.
//
// FINDING 1 (low). The card counts the system named in the ADDRESS as just
// connected, but the done cookie does not say which system it is about: it
// is one cookie for both Connect buttons (path /integrations, no connector
// in it). So for five minutes after a person connects Gusto for a merchant,
// a link from any site to /integrations/shopify/done (SameSite=Lax rides a
// top-level navigation) draws Shopify's result page from Gusto's cookie,
// and the new card counts Shopify as connected for that merchant when it is
// not: a merchant with Stripe alone is told "2 of 3 are connected", and one
// with PayPal and Stripe but no Shopify is told "Shopify, PayPal and Stripe
// are connected. Run the check". The title saying "Shopify is connected"
// from Gusto's cookie was already so (checked below as pre-existing, same
// root); the card turns it into a claim about the merchant's check.
//
// FINDING 2 (low). Test mode offers a connection again (the property
// connect-navigation-attacks.mjs FINDING 3 restored). The card is drawn for
// the browser's mode NOW, from a cookie written live. After the workspace's
// own live connection, switching Test mode on in another tab reloads the
// result tab (test-mode.tsx, BroadcastChannel) within the cookie's five
// minutes, and the card then lists the SANDBOX's merchants: "connect it on
// its merchant's page", with "Connect <sandbox merchant>'s store"
// (?tab=connections&connect=shopify), or "Add a merchant".
//
// FINDING 3 (low). The same cookie outlives sign-out (clearSession clears
// the session and mode only). On a shared browser, a second account signed
// in within five minutes of the first account's own connection is told
// "This connection belongs to your workspace" and offered its own merchant.
// Needs a second account: set API_LOG (below); skipped otherwise.
//
// Against the seeded API (scripts/ui_server.py) and the built dashboard:
//   UI_CHECK_EMAIL=connect@okwan.test UI_CHECK_PASSWORD=… UI_CHECK_API_PORT=8031 \
//     OKWAN_GUSTO_CLIENT_ID=stand-in OKWAN_GUSTO_CLIENT_SECRET=stand-in \
//     OKWAN_SHOPIFY_CLIENT_ID=stand-in OKWAN_SHOPIFY_CLIENT_SECRET=stand-in \
//     OKWAN_DASHBOARD_URL=http://127.0.0.1:3031 python scripts/ui_server.py > api.log 2>&1
//   OKWAN_API_URL=http://127.0.0.1:8031 npx next start -p 3031   (apps/dashboard, after npm run build)
//   BASE=http://127.0.0.1:3031 API=http://127.0.0.1:8031 EMAIL=connect@okwan.test PASSWORD=… \
//     API_LOG=api.log NODE_PATH=$(npm root -g) node scripts/connect-next-step-attacks.mjs
// API_LOG is the API's log, where its dev mailer writes a signup's
// verification link: a second account is signed up through the API's own
// /v1/signup and /v1/signup/verify with it. NODE_PATH lets the sheet's check
// load Playwright (as layout-check.mjs does); without either, those checks
// are skipped and say so.

import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const BASE = (process.env.BASE ?? "http://127.0.0.1:3000").replace(/\/$/, "");
const API = (process.env.API ?? "http://127.0.0.1:8000").replace(/\/$/, "");
const EMAIL = process.env.EMAIL ?? "layout@okwan.test";
const PASSWORD = process.env.PASSWORD;
const API_LOG = process.env.API_LOG;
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
const cookie = () => [...jar].map(([k, v]) => `${k}=${v}`).join("; ");

/** A page's own request to /api/, as its code sends it. */
async function post(path, body, shown = "live") {
  const res = await fetch(`${BASE}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Cookie: cookie(), Origin: ORIGIN, "Okwan-Page-Mode": shown },
    body: body === undefined ? undefined : JSON.stringify(body),
    redirect: "manual",
  });
  keep(res);
  return { status: res.status, data: await res.json().catch(() => ({})) };
}

const FROM_HERE = { "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", Referer: `${ORIGIN}/merchants` };
const FROM_ELSEWHERE = { "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", Referer: "https://evil.example/" };

/** What a person sees: the HTML without its script elements (the RSC payload). */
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
const ENTITIES = { amp: "&", quot: '"', "#x27": "'", lt: "<", gt: ">" };
const decode = (s) => s.replace(/&(amp|quot|#x27|lt|gt);/g, (_, n) => ENTITIES[n]);
function textOf(fragment) {
  let out = "";
  let inTag = false;
  for (const ch of fragment) {
    if (ch === "<") inTag = true;
    else if (ch === ">") inTag = false;
    else if (!inTag) out += ch;
  }
  return decode(out.trim());
}

/** Every link a person sees, as [text, href as the browser resolves it]. */
function links(html) {
  return [...shown(html).matchAll(/<a [^>]*href="([^"]*)"[^>]*>([\s\S]*?)<\/a>/g)]
    .map((m) => [textOf(m[2]), new URL(decode(m[1]), BASE)]);
}
const NEXT = "What's next";
/** The "What's next" card: its words and its links, or null. */
function card(html) {
  const body = decode(shown(html));
  const at = body.indexOf(NEXT);
  if (at === -1) return null;
  const rest = body.slice(at);
  const say = rest.match(/<p[^>]*>([^<]*)<\/p>/)?.[1] ?? "";
  const ls = [...rest.matchAll(/<a [^>]*href="([^"]*)"[^>]*>([^<]*)<\/a>/g)].map((m) => `${m[2]} → ${m[1]}`);
  return { say, links: ls };
}
const titleOf = (html) => textOf(shown(html).match(/<h1[^>]*>([\s\S]*?)<\/h1>/)?.[1] ?? "");

const failures = [];
function check(ok, what) {
  console.log(`${ok ? "ok  " : "FAIL"} ${what}`);
  if (!ok) failures.push(what);
}

/** The done cookie exactly as the callback writes it after the API said
 *  connected (callback/route.ts, finish): since the fix, with `c` (the
 *  system) and `t` (whose connection). */
function doneCookie(back, result = "connected", c = "shopify", t = "") {
  return encodeURIComponent(JSON.stringify({ reason: "", test: "rows", rows: "1", detail: "", result, back, c, t }));
}
/** The result page for `connector`, with whatever done cookie the jar holds. */
async function resultPage(connector, nav = FROM_HERE) {
  const res = await fetch(`${BASE}/integrations/${connector}/done`, { headers: { Cookie: cookie(), ...nav }, redirect: "manual" });
  const html = await res.text();
  return { status: res.status, html, card: card(html), title: titleOf(html), links: links(html) };
}
async function pageFor(connector, back, nav = FROM_HERE, t = "", c = connector) {
  jar.set("okwan_connect_done", doneCookie(back, "connected", c, t));
  return resultPage(connector, nav);
}
const describe = (r) => (r.card ? `"${r.card.say.slice(0, 110)}…" [${r.card.links.join("; ")}]` : "no card");

// ── signed in, live ─────────────────────────────────────────────────────
const signin = await post("/api/signin", { email: EMAIL, password: PASSWORD });
if (signin.status !== 201) throw new Error(`sign-in: ${signin.status} ${JSON.stringify(signin.data)}`);
const token = () => decodeURIComponent(jar.get("okwan_session"));
const apiAs = (tok, path, init = {}) => fetch(`${API}${path}`, {
  ...init, headers: { "Content-Type": "application/json", Authorization: `Bearer ${tok}`, ...(init.headers ?? {}) },
});
const tree = await (await apiAs(token(), "/v1/tenants")).json();
const kofi = tree.children.find((c) => c.name === "Kofi's Store");
const accra = tree.children.find((c) => c.name === "Accra Coffee Co.");
if (!kofi || !accra) throw new Error("the seeded merchants are missing");
const page = (id, q) => `/merchants/${encodeURIComponent(id)}?${q}`;
const mine = new Set(tree.children.map((c) => c.id));

// A merchant of the person's own with PayPal and Stripe stored, not Shopify
// (the person's own setup, typed in the dashboard; nothing reaches a rail).
let tema = tree.children.find((c) => c.name === "Tema Grocers");
if (!tema) {
  const made = await apiAs(token(), "/v1/tenants", { method: "POST", body: JSON.stringify({ name: "Tema Grocers" }) });
  tema = await made.json();
  for (const [connector, field] of [["paypal", "client_id"], ["paypal", "client_secret"], ["stripe", "secret_key"]]) {
    const r = await apiAs(token(), `/v1/tenants/${tema.id}/credentials`, { method: "PUT", body: JSON.stringify({ connector, field, value: "dummy" }) });
    if (r.status !== 204) throw new Error(`storing ${connector}.${field}: ${r.status}`);
  }
  mine.add(tema.id);
}

// ── FINDING 1: the system "just connected" is the address's ────────────
// The real Gusto return writes the one done cookie both result pages read.
const started = await post("/api/connect/gusto", { tenant: accra.id });
if (started.status !== 200) throw new Error(`Connect Gusto doesn't start here (${started.status}): set OKWAN_GUSTO_CLIENT_ID and _SECRET`);
const state = JSON.parse(decodeURIComponent(jar.get("okwan_connect"))).s;
jar.delete("okwan_connect_done");
const ret = await fetch(`${BASE}/integrations/gusto/callback?error=access_denied&state=${encodeURIComponent(state)}`, {
  headers: { Cookie: cookie(), ...FROM_HERE }, redirect: "manual",
});
const written = ret.headers.getSetCookie().find((c) => c.startsWith("okwan_connect_done=")) ?? "";
keep(ret);
const fields = Object.keys(JSON.parse(decodeURIComponent(jar.get("okwan_connect_done") ?? "%7B%7D")));
console.log(`     (Gusto's return wrote okwan_connect_done with ${/Path=\/integrations(;|$)/i.test(written) ? "Path=/integrations" : written}, fields ${fields.join(", ")})`);
const crossed = await resultPage("shopify", FROM_ELSEWHERE);
check(!/^Shopify/.test(crossed.title),
  `(pre-existing, same root) Shopify's result page does not report Gusto's return as Shopify's (it says "${crossed.title}")`);

// What the callback writes when Gusto connects for Accra (Stripe only), then
// a link from another site to Shopify's result page.
{
  const r = await pageFor("shopify", page(accra.id, "tab=connections"), FROM_ELSEWHERE, accra.id, "gusto");
  check(r.card === null,
    `after Gusto connects for a merchant with Stripe alone, a link to Shopify's result page does not count Shopify as connected (${describe(r)})`);
}
// …and for a merchant with PayPal and Stripe but no Shopify.
{
  const r = await pageFor("shopify", page(tema.id, "tab=connections"), FROM_ELSEWHERE, tema.id, "gusto");
  check(!(r.card && /Run the check/.test(r.card.links.join(" "))),
    `after Gusto connects for a merchant without Shopify, a link to Shopify's result page does not say all three are connected and send it to run the check (${describe(r)})`);
}

// ── HELD: what back= can name ───────────────────────────────────────────
// Each a done cookie a sibling site could toss, or a future bug could write:
// whatever it says, no link leaves the dashboard or names another merchant
// than the person's own, and a back that is not exactly one of the person's
// own merchants draws no card.
const crafted = [
  `/merchants/${kofi.id}%3Ftab%3Dfindings%26x%3D?tab=connections`,
  `/merchants/${kofi.id}%2F..%2F..%2Fsettings?tab=connections`,
  `/merchants/%2F%2Fevil.example?tab=connections`,
  `/merchants/%2F%09%2Fevil.example?tab=connections`,
  `/merchants/${kofi.id.toUpperCase()}?tab=connections`,
  `/merchants/${kofi.id}%00?tab=connections`,
  `/merchants/${kofi.id}%?tab=connections`,
  `/merchants/${kofi.id}?tab=connections&connect=x`,
  `/merchants/${kofi.id}?tab=connections#x`,
  `/merchants/${tree.self.id}?tab=connections`,
  `/settings?tab=connections#own-connections`,
  "//evil.example/merchants/x?tab=connections",
  "/\t/evil.example?tab=connections",
];
const strays = [];
for (const back of crafted) {
  const r = await pageFor("shopify", back, FROM_HERE, kofi.id);
  // The result's own links (Back and the card's), not the shell's.
  const own = r.links.filter(([t]) => t === "Back" || r.card?.links.some((l) => l.startsWith(`${t} → `)));
  const off = own.filter(([, u]) => u.origin !== ORIGIN).map(([t, u]) => `${t} → ${u.href}`);
  if (r.card || off.length) strays.push(`${back}: ${describe(r)} ${off.join(" ")}`);
}
check(strays.length === 0, `HELD: no crafted back draws a card or a link off the dashboard (${strays.join(" | ") || `${crafted.length} tried`})`);
// The person's own merchant, its id spelled with escapes: links are canonical.
{
  const spelled = kofi.id.replace(/^t/, "%74").replace(/_/, "%5F");
  const r = await pageFor("shopify", `/merchants/${spelled}?tab=connections`, FROM_HERE, kofi.id);
  const run = r.links.find(([t]) => t === "Run the check");
  check(run && run[1].origin === ORIGIN && run[1].pathname === `/merchants/${kofi.id}` && run[1].search === "?tab=findings",
    `HELD: a merchant id spelled with escapes links to that merchant's own Findings, canonically (${run?.[1].href})`);
}
// Every next-step link names one of the person's own merchants.
{
  const hrefs = [];
  for (const [connector, id] of [["shopify", kofi.id], ["shopify", accra.id], ["shopify", tema.id]]) {
    const r = await pageFor(connector, page(id, "tab=connections"), FROM_HERE, id);
    for (const [, u] of r.links) if (u.pathname.startsWith("/merchants/")) hrefs.push(decodeURIComponent(u.pathname.split("/")[2]));
  }
  const self = await pageFor("shopify", "/settings#own-connections", FROM_HERE, tree.self.id);
  for (const [, u] of self.links) if (u.pathname.startsWith("/merchants/")) hrefs.push(decodeURIComponent(u.pathname.split("/")[2]));
  const foreign = hrefs.filter((id) => !mine.has(id));
  check(foreign.length === 0, `HELD: every next-step link names one of the person's own merchants (${foreign.join(", ") || `${hrefs.length} links`})`);
}

// ── HELD: a merchant outside the account ───────────────────────────────
// The sandbox's merchant: a real tenant, kept apart from the live account by
// the same subtree guard that keeps accounts apart.
const testOn = await post("/api/mode", { mode: "test" });
if (testOn.status !== 200) throw new Error(`Test mode on: ${testOn.status}`);
const sandboxTree = await (await apiAs(token(), "/v1/tenants", { headers: { "Okwan-Mode": "test" } })).json();
let sandboxMerchant = sandboxTree.children[0];
if (!sandboxMerchant) {
  const made = await post("/api/merchants", { name: "Sandbox café" }, "test");
  if (made.status !== 201) throw new Error(`sandbox merchant: ${made.status} ${JSON.stringify(made.data)}`);
  sandboxMerchant = made.data;
}

// ── FINDING 2: Test mode offers a connection ───────────────────────────
// The workspace's own Shopify connection, live; another tab switches Test
// mode on (done just above, as that tab does); this tab reloads.
{
  const r = await pageFor("shopify", "/settings#own-connections", FROM_HERE, tree.self.id);
  const offers = r.card
    ? [r.card.say.match(/connect it on its merchant's page/)?.[0], ...r.card.links.filter((l) => !l.startsWith("Back → "))].filter(Boolean)
    : [];
  check(r.status === 200 && offers.length === 0,
    `in Test mode the result page offers nothing to connect (offers: ${offers.join("; ") || "none"})`);
  // HELD: Test mode's card shows the sandbox, never a live merchant.
  const live = [...tree.children, tema].flatMap((c) => [c.id, c.name]).filter((s) => decode(shown(r.html)).includes(s));
  check(live.length === 0, `HELD: in Test mode the result page names no live merchant (${live.join(", ") || "none"})`);
}
// HELD: a live merchant's connection, shown in Test mode, draws no card.
{
  const r = await pageFor("shopify", page(kofi.id, "tab=connections"), FROM_HERE, kofi.id);
  check(r.status === 200 && r.card === null, `HELD: in Test mode a live merchant's connection gets no next step (${describe(r)})`);
}
const testOff = await post("/api/mode", { mode: "live" }, "test");
if (testOff.status !== 200 || jar.has("okwan_mode")) throw new Error(`Test mode off: ${testOff.status}`);
{
  const r = await pageFor("shopify", page(sandboxMerchant.id, "tab=connections"), FROM_HERE, sandboxMerchant.id);
  check(r.status === 200 && r.card === null, `HELD: live, back naming the sandbox's merchant draws no card (${describe(r)})`);
}

// ── a second account (API_LOG) ─────────────────────────────────────────
let other = null;
if (API_LOG) {
  const email = `next-step-other-${Date.now()}@okwan.test`;
  const password = "other-account-pass-1";
  const s = await fetch(`${API}/v1/signup`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email, password }) });
  if (s.status !== 202) throw new Error(`signup: ${s.status}`);
  let link = null;
  for (let i = 0; i < 20 && !link; i++) {
    await new Promise((ok) => setTimeout(ok, 250));
    link = [...readFileSync(API_LOG, "utf8").matchAll(/dev mailer — verify (\S+) at (\S+)/g)].find((m) => m[1] === email)?.[2] ?? null;
  }
  if (!link) throw new Error(`no verification link for ${email} in ${API_LOG}`);
  const v = await fetch(`${API}/v1/signup/verify`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token: new URL(link).searchParams.get("token"), password }),
  });
  const verified = await v.json();
  if (v.status !== 201) throw new Error(`verify: ${v.status}`);
  const shop = await (await apiAs(verified.session, "/v1/tenants", { method: "POST", body: JSON.stringify({ name: "Other's Shop" }) })).json();
  other = { email, password, id: verified.tenant.id, merchant: shop };
}

if (other) {
  // HELD: another account's real merchant reads exactly as one that does
  // not exist: no card, and the same page once the ids are set aside.
  const theirs = await pageFor("shopify", page(other.merchant.id, "tab=connections"), FROM_HERE, other.merchant.id);
  const none = await pageFor("shopify", page("ten_0000000000000000", "tab=connections"), FROM_HERE, "ten_0000000000000000");
  const strip = (r, id) => shown(r.html).replaceAll(id, "ID");
  check(theirs.card === null && strip(theirs, other.merchant.id) === strip(none, "ten_0000000000000000"),
    `HELD: another account's merchant draws no card and the same page as an id that does not exist (${describe(theirs)})`);
} else {
  console.log("skip another account's merchant, and FINDING 3: set API_LOG to the API's log");
}

// ── HELD: the connect sheet's "Run the check" ──────────────────────────
// Kofi's Store has every system the check reads; a save in its sheet that
// succeeds (WhatsApp: saved, not tested, nothing sent anywhere) offers Run
// the check. It must go to this merchant's own Findings and nowhere else.
let chromium = null;
try {
  ({ chromium } = createRequire(import.meta.url)("playwright"));
} catch {
  console.log("skip the connect sheet's Run the check: Playwright does not load (set NODE_PATH)");
}
if (chromium) {
  const browser = await chromium.launch();
  try {
    const ctx = await browser.newContext();
    await ctx.addCookies([{ name: "okwan_session", value: jar.get("okwan_session"), url: BASE }]);
    const tab = await ctx.newPage();
    await tab.goto(`${BASE}${page(kofi.id, "tab=connections&connect=whatsapp")}`);
    await tab.locator('input[name="access_token"]').fill("not-a-real-token");
    await tab.getByRole("button", { name: "Test and Save" }).click();
    const run = tab.getByRole("link", { name: "Run the check" });
    await run.waitFor({ timeout: 15000 });
    const href = new URL(await run.getAttribute("href"), BASE);
    check(href.origin === ORIGIN && href.pathname === `/merchants/${kofi.id}` && href.search === "?tab=findings",
      `HELD: the connect sheet's Run the check goes to the merchant's own Findings (${href.href})`);
    // The same sheet on a merchant page whose id is spelled with escapes.
    await tab.goto(`${BASE}/merchants/${kofi.id.replace(/_/, "%5F")}?tab=connections&connect=whatsapp`);
    await tab.locator('input[name="access_token"]').fill("not-a-real-token");
    await tab.getByRole("button", { name: "Test and Save" }).click();
    await run.waitFor({ timeout: 15000 });
    const spelled = new URL(await run.getAttribute("href"), BASE);
    check(spelled.origin === ORIGIN && decodeURIComponent(spelled.pathname) === `/merchants/${kofi.id}` && spelled.search === "?tab=findings",
      `HELD: from an escaped address too, Run the check names only that merchant's Findings (${spelled.href})`);
  } finally {
    await browser.close();
  }
}

// ── FINDING 3: the cookie outlives the account that made it ────────────
if (other) {
  // The first account's own Shopify connection (its cookie as the callback
  // wrote it), then sign-out and the second account's sign-in, same browser.
  jar.set("okwan_connect_done", doneCookie("/settings#own-connections", "connected", "shopify", tree.self.id));
  const out = await post("/api/signout", undefined);
  if (out.status !== 200 || jar.has("okwan_session")) throw new Error(`sign-out: ${out.status}`);
  const again = await post("/api/signin", { email: other.email, password: other.password });
  if (again.status !== 201) throw new Error(`second sign-in: ${again.status}`);
  const r = await resultPage("shopify");
  check(r.status === 200 && r.card === null,
    `a second account signed in on the same browser is not told the first account's connection belongs to its workspace (${describe(r)})`);
  // HELD: nothing of the first account's reaches the second.
  const leaked = [...tree.children, tema].flatMap((c) => [c.id, c.name]).filter((s) => decode(r.html).includes(s));
  check(leaked.length === 0, `HELD: the second account's result page names none of the first account's merchants (${leaked.join(", ") || "none"})`);
  await post("/api/signout", undefined);
}

if (failures.length) {
  console.log(`\n${failures.length} check(s) failed`);
  process.exit(1);
}
console.log("\nevery check passed");
