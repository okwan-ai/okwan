// Test mode's sample store in the dashboard (the attacker's pass on 87d5111;
// the API half is tests/test_sandbox_sample_attacks.py).
//
// In Test mode a sandbox merchant's Shopify, PayPal and Stripe are a sample
// store's week (okwan_recon.sample), read by the API in place of the rails.
// The dashboard counts that check as ready (lib/merchants.ts, sampleRails),
// opens a Test mode merchant on Findings with Run check, and offers nothing
// to connect. What must hold: Test mode offers no real connection anywhere,
// shows nothing live, never says a rail is connected when none is, and runs
// the week only for a sandbox merchant from a page shown in Test mode; out of
// Test mode, nothing of the week shows or runs.
//
// Each check asserts the safe behaviour. Checks marked HELD passed on the
// attacked commit and stay as regression checks; the others failed there.
// Exits 1 on any FAIL.
//
// Against a running dashboard and a freshly seeded API (python scripts/ui_server.py):
//   BASE=http://127.0.0.1:3041 API=http://127.0.0.1:8041 EMAIL=sample@okwan.test PASSWORD=… \
//     node scripts/test-mode-sample-attacks.mjs

const BASE = (process.env.BASE ?? "http://127.0.0.1:3000").replace(/\/$/, "");
const API = (process.env.API ?? "http://127.0.0.1:8000").replace(/\/$/, "");
const EMAIL = process.env.EMAIL ?? "layout@okwan.test";
const PASSWORD = process.env.PASSWORD;
if (!PASSWORD) throw new Error("PASSWORD is not set");

/** The sample week's order names (okwan_recon.sample.WEEK). */
const WEEK = ["#2041", "#2042", "#2043", "#2044", "#2045", "#2046", "#2047", "#2048"];
const RAILS = ["shopify", "paypal", "stripe"];
const LABEL = { shopify: "Shopify", paypal: "PayPal", stripe: "Stripe" };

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

async function post(path, body, { shown = "live" } = {}) {
  const headers = { "Content-Type": "application/json", Cookie: cookie(), Origin: BASE };
  if (shown) headers["Okwan-Page-Mode"] = shown;
  const res = await fetch(`${BASE}${path}`, { method: "POST", headers, body: JSON.stringify(body), redirect: "manual" });
  keep(res);
  return { status: res.status, data: await res.json().catch(() => ({})) };
}

async function page(path) {
  const res = await fetch(`${BASE}${path}`, { headers: { Cookie: cookie() }, redirect: "manual" });
  keep(res);
  return { status: res.status, html: await res.text() };
}

/** The page's text, as a reader sees it: its script elements (the RSC
 *  payload) taken out by a scan, not a pattern, so no spelling of a closing
 *  tag slips through (as connect-navigation-attacks.mjs does), then its tags. */
function text(html) {
  const lower = html.toLowerCase();
  let shown = "";
  let at = 0;
  for (;;) {
    const open = lower.indexOf("<script", at);
    if (open === -1) {
      shown += html.slice(at);
      break;
    }
    shown += `${html.slice(at, open)} `;
    const close = lower.indexOf("</script", open);
    if (close === -1) break;
    const end = lower.indexOf(">", close);
    at = end === -1 ? html.length : end + 1;
  }
  return shown.replace(/<[^>]+>/g, " ").replace(/&#x27;|&apos;/g, "'").replace(/\s+/g, " ");
}

const failures = [];
function check(ok, what) {
  console.log(`${ok ? "ok  " : "FAIL"} ${what}`);
  if (!ok) failures.push(what);
}

const weekIn = (s) => WEEK.some((n) => s.includes(n));
const connectLink = (html) => /[?&;]connect=(shopify|paypal|stripe|square|clover|gusto|avalara|paystack|whatsapp|postgres)/.test(html);

const signin = await post("/api/signin", { email: EMAIL, password: PASSWORD });
if (signin.status !== 201) throw new Error(`sign-in: ${signin.status} ${JSON.stringify(signin.data)}`);
const session = jar.get("okwan_session");
const tree = await (await fetch(`${API}/v1/tenants`, { headers: { Authorization: `Bearer ${session}` } })).json();
const kofi = tree.children.find((c) => c.name === "Kofi's Store");
const accra = tree.children.find((c) => c.name === "Accra Coffee Co.");
if (!kofi || !accra) throw new Error(`seeded merchants not found: ${JSON.stringify(tree)}`);

// ── Live, before Test mode: nothing of the week ────────────────────────
const liveRun = await post(`/api/merchants/${kofi.id}/across/rails`, {}, { shown: "live" });
check(liveRun.status === 200 && !weekIn(JSON.stringify(liveRun.data)),
  `HELD: a live merchant's check reads its own rails, never the week (${liveRun.status})`);
const liveHome = await page(`/merchants/${kofi.id}`);
check(liveHome.status === 200 && !text(liveHome.html).includes("a sample store") && !weekIn(text(liveHome.html)),
  "HELD: a live merchant's page never says it reads a sample store");
const accraHome = await page(`/merchants/${accra.id}?tab=connections`);
check(accraHome.status === 200 && (connectLink(accraHome.html) || accraHome.html.includes("data-connector")),
  "HELD: out of Test mode a merchant missing rails is still offered its connections");

// ── Test mode ───────────────────────────────────────────────────────────
const on = await post("/api/mode", { mode: "test" });
if (on.status !== 200 || jar.get("okwan_mode") !== "test") throw new Error(`Test mode on: ${on.status}`);
const made = await post("/api/merchants", { name: `Sample café ${Date.now()}` }, { shown: "test" });
if (made.status !== 201 || made.data.sandbox !== true) throw new Error(`sandbox merchant: ${made.status}`);
const sb = made.data.id;

// The week runs for a sandbox merchant from a page shown in Test mode.
const ran = await post(`/api/merchants/${sb}/across/rails`, {}, { shown: "test" });
check(ran.status === 200 && ran.data.summary?.orders === 8 && weekIn(JSON.stringify(ran.data)),
  `HELD: in Test mode a sandbox merchant's check runs on the week (${ran.status})`);

// Nothing live in Test mode: a live merchant's page and run are not found.
for (const m of [kofi, accra]) {
  const p = await page(`/merchants/${m.id}`);
  check(p.status === 404 && !p.html.includes("#1002"), `HELD: in Test mode the live merchant ${m.name}'s page is not found (${p.status})`);
  const r = await post(`/api/merchants/${m.id}/across/rails`, {}, { shown: "test" });
  check(r.status === 404 && !weekIn(JSON.stringify(r.data)), `HELD: in Test mode the live merchant ${m.name}'s check does not run (${r.status})`);
}

// Nothing to connect, anywhere a merchant or a rail is shown.
const pages = [
  "/overview", "/merchants", `/merchants/${sb}`, `/merchants/${sb}?tab=findings`, `/merchants/${sb}?tab=connections`,
  `/merchants/${sb}?tab=connections&connect=stripe`, `/merchants/${sb}?tab=files`, "/integrations",
  ...RAILS.map((c) => `/integrations/${c}`),
];
for (const path of pages) {
  const p = await page(path);
  check(p.status === 200 && !connectLink(p.html) && !p.html.includes("data-connector") && !p.html.includes("Test and Save"),
    `HELD: in Test mode ${path} offers no connection (${p.status})`);
  check(!p.html.includes("Kofi") && !p.html.includes("Accra") && !p.html.includes("#1002"),
    `HELD: in Test mode ${path} shows nothing of the live account`);
}

// A rail is never said to be connected when nothing is: the sandbox holds no
// credential (the API refuses one), and the week is not a connection.
const integrations = text((await page("/integrations")).html);
for (const c of RAILS) {
  const said = new RegExp(`${LABEL[c]}[^.]{0,200}?Connected for \\d+ of \\d+ merchant`).exec(integrations);
  check(!said, `in Test mode Integrations does not say ${LABEL[c]} is connected (${said ? said[0].slice(-60) : "not said"})`);
}
const merchants = text((await page("/merchants")).html);
const connected = RAILS.filter((c) => merchants.includes(`${LABEL[c]} connected`));
check(connected.length === 0, `in Test mode Merchants does not say a sandbox merchant has a rail connected (says: ${connected.join(", ") || "none"})`);

// ── Leaving Test mode in another tab ────────────────────────────────────
const off = await post("/api/mode", { mode: "live" });
if (off.status !== 200 || jar.has("okwan_mode")) throw new Error(`Test mode off: ${off.status}`);
const stale = await post(`/api/merchants/${sb}/across/rails`, {}, { shown: "test" });
check(stale.status === 409 && !weekIn(JSON.stringify(stale.data)),
  `HELD: Run check on a page shown in Test mode, after leaving it, is refused (${stale.status})`);
const unsaid = await post(`/api/merchants/${sb}/across/rails`, {}, { shown: null });
check(unsaid.status === 409, `HELD: a run that does not say its page's mode is refused (${unsaid.status})`);
const liveSb = await post(`/api/merchants/${sb}/across/rails`, {}, { shown: "live" });
check(liveSb.status === 404 && !weekIn(JSON.stringify(liveSb.data)),
  `HELD: out of Test mode a sandbox merchant's check does not run (${liveSb.status})`);
const sbPage = await page(`/merchants/${sb}`);
check(sbPage.status === 404, `HELD: out of Test mode a sandbox merchant's page is not found (${sbPage.status})`);
for (const path of ["/overview", "/merchants", `/merchants/${kofi.id}`, "/integrations"]) {
  const p = text((await page(path)).html);
  check(!weekIn(p) && !p.includes("a sample store"), `HELD: out of Test mode ${path} shows nothing of the week`);
}

if (failures.length) {
  console.log(`\n${failures.length} check(s) failed`);
  process.exit(1);
}
console.log("\nevery check passed");
