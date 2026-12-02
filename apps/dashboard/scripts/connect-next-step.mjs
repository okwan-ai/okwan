// After a connection, the dashboard says what comes next (§9 2026-12-02).
// The Connect result page names the next step for whoever the connection
// was made for: a merchant still missing a system the check reads is sent
// to connect it, a merchant with all of them to run the check, and the
// workspace's own connection to its merchants, since checks run per
// merchant. A merchant outside the account, a system the check does not
// read, and a connection that failed get no next step. Settings says where
// checks run. Exits 1 on any FAIL.
//
// Against the seeded API (scripts/ui_server.py: Kofi's Store with every
// rail, Accra Coffee Co. with Stripe only) and the built dashboard, run as
// CI's "Connect buttons" step runs the other Connect scripts:
//   BASE=http://127.0.0.1:3002 API=http://127.0.0.1:8002 EMAIL=connect@okwan.test PASSWORD=… \
//     node scripts/connect-next-step.mjs

const BASE = (process.env.BASE ?? "http://127.0.0.1:3000").replace(/\/$/, "");
const API = (process.env.API ?? "http://127.0.0.1:8000").replace(/\/$/, "");
const EMAIL = process.env.EMAIL ?? "layout@okwan.test";
const PASSWORD = process.env.PASSWORD;
if (!PASSWORD) throw new Error("PASSWORD is not set");
const ORIGIN = new URL(BASE).origin;

const jar = new Map();
function keep(res) {
  for (const line of res.headers.getSetCookie()) {
    const [pair, ...attrs] = line.split(";");
    const at = pair.indexOf("=");
    const name = pair.slice(0, at).trim();
    const value = pair.slice(at + 1).trim();
    if (value === "" || attrs.some((a) => /^\s*max-age=0\s*$/i.test(a))) jar.delete(name);
    else jar.set(name, value);
  }
}
const cookie = () => [...jar].map(([k, v]) => `${k}=${v}`).join("; ");

let failed = 0;
function check(ok, what) {
  console.log(`${ok ? "ok  " : "FAIL"} ${what}`);
  if (!ok) failed++;
}

// One pass, so an escaped "&" is never read as the start of another entity.
const ENTITIES = { "&amp;": "&", "&#x27;": "'", "&quot;": '"' };
const unescape = (s) => s.replace(/&(?:amp|#x27|quot);/g, (e) => ENTITIES[e]);

/** Every link on the page as [text, href]. */
function links(html) {
  return [...html.matchAll(/<a [^>]*href="([^"]*)"[^>]*>([^<]*)<\/a>/g)].map((m) => [unescape(m[2]), unescape(m[1])]);
}

/** The result page as it would be shown after the callback wrote `done`
 *  (with `c`, the system, and `t`, whose connection, as the callback writes them). */
async function result(connector, done) {
  jar.set("okwan_connect_done", encodeURIComponent(JSON.stringify({ reason: "", test: "rows", rows: "1", detail: "", c: connector, ...done })));
  const res = await fetch(`${BASE}/integrations/${connector}/done`, { headers: { Cookie: cookie() }, redirect: "manual" });
  const html = await res.text();
  return { status: res.status, html: unescape(html), links: links(html) };
}

const res = await fetch(`${BASE}/api/signin`, {
  method: "POST",
  headers: { "Content-Type": "application/json", Origin: ORIGIN, "Okwan-Page-Mode": "live" },
  body: JSON.stringify({ email: EMAIL, password: PASSWORD }),
  redirect: "manual",
});
keep(res);
const session = jar.get("okwan_session");
if (!session) throw new Error(`sign-in failed: ${res.status}`);
const tree = await (await fetch(`${API}/v1/tenants`, { headers: { Authorization: `Bearer ${decodeURIComponent(session)}` } })).json();
const kofi = tree.children.find((c) => c.name === "Kofi's Store");
const accra = tree.children.find((c) => c.name === "Accra Coffee Co.");
if (!kofi || !accra) throw new Error(`seeded merchants not found: ${JSON.stringify(tree.children.map((c) => c.name))}`);
const page = (id, q) => `/merchants/${encodeURIComponent(id)}?${q}`;
const NEXT = /What's next/;

// A merchant with Shopify, PayPal and Stripe: run the check.
{
  const back = page(kofi.id, "tab=connections");
  const r = await result("shopify", { result: "connected", back, t: kofi.id });
  const run = r.links.find(([text]) => text === "Run the check");
  check(r.status === 200 && NEXT.test(r.html) && run?.[1] === page(kofi.id, "tab=findings"),
    `a merchant with every system the check reads is sent to run it (${run?.[1]})`);
  check(r.links.some(([text, href]) => text === "Back" && href === back), "Back still goes where the connection started");
}

// A merchant with Stripe only, that has just connected Shopify: connect
// PayPal next, and say how many are in. The system just connected counts as
// connected whatever the listing says.
{
  const r = await result("shopify", { result: "connected", back: page(accra.id, "tab=connections"), t: accra.id });
  const go = r.links.find(([text]) => text.startsWith("Connect "));
  check(go?.[0] === "Connect PayPal" && go?.[1] === page(accra.id, "tab=connections&connect=paypal"),
    `a merchant missing systems is sent to connect the next of them (${go?.[0]} → ${go?.[1]})`);
  check(/2 of 3 are connected/.test(r.html) && /Shopify orders with what PayPal and Stripe collected/.test(r.html)
    && !/connect Shopify/.test(r.html),
    "it says what the check compares and how many are connected, never the system just connected");
}

// The workspace's own connection: checks run per merchant.
{
  const r = await result("shopify", { result: "connected", back: "/settings#own-connections", t: tree.self.id });
  const go = r.links.find(([text]) => text === "Go to Merchants");
  check(NEXT.test(r.html) && go?.[1] === "/merchants" && /checks run for each merchant/.test(r.html) && /belongs to your workspace/.test(r.html),
    "the workspace's own connection points to its merchants");
}

// No next step: a merchant outside the account, a system the check does not
// read, a connection that did not happen.
{
  const r = await result("shopify", { result: "connected", back: page("ten_0000000000000000", "tab=connections"), t: "ten_0000000000000000" });
  check(r.status === 200 && !NEXT.test(r.html), "a merchant outside the account gets no next step");
}
{
  const r = await result("gusto", { result: "connected", back: page(kofi.id, "tab=connections"), t: kofi.id });
  check(r.status === 200 && !NEXT.test(r.html), "a system the check does not read (Gusto) gets no next step");
}
{
  const r = await result("shopify", { result: "error", reason: "the store refused", back: page(accra.id, "tab=connections"), t: accra.id });
  check(r.status === 200 && !NEXT.test(r.html) && r.links.some(([text]) => text === "Back"),
    "a connection that failed says only what happened, with Back");
}

// Settings says where checks run.
{
  const s = await fetch(`${BASE}/settings`, { headers: { Cookie: cookie() }, redirect: "manual" });
  const html = unescape(await s.text());
  check(s.status === 200 && /The checks on Overview and Findings run for each merchant/.test(html)
    && links(html).some(([text, href]) => text === "Merchants" && href === "/merchants"),
    "Settings' own connections say checks run per merchant and link to Merchants");
}

if (failed) {
  console.log(`\n${failed} check(s) failed`);
  process.exit(1);
}
console.log("\nevery check passed");
