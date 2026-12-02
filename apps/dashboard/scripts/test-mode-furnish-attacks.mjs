// Test mode's sample store, furnished (the attacker's pass on 5905c57; the API
// half is tests/test_sandbox_furnish_attacks.py).
//
// Switching Test mode on (POST /api/mode → POST /v1/sandbox) now makes the
// sandbox with one merchant, "Sample store", or gives it back to a sandbox
// with no merchant. A Test mode merchant keeps its real connection state
// (nothing, in a sandbox) and is marked `sample`, which only readiness
// (lib/finding.ts missingFor) reads. What must hold: the store appears only
// in Test mode and only once however often Test mode is switched on; in Test
// mode nothing says a rail is connected, nothing offers a connection and
// nothing live shows; out of Test mode nothing of the store or the week
// shows, and a live merchant missing rails is still offered them.
//
// Each check asserts the safe behaviour. Checks marked HELD passed on the
// attacked commit. Exits 1 on any FAIL.
//
// Against a running dashboard and a freshly seeded API (python scripts/ui_server.py):
//   BASE=http://127.0.0.1:3005 API=http://127.0.0.1:8005 EMAIL=furnish@okwan.test PASSWORD=… \
//     node scripts/test-mode-furnish-attacks.mjs

const BASE = (process.env.BASE ?? "http://127.0.0.1:3000").replace(/\/$/, "");
const API = (process.env.API ?? "http://127.0.0.1:8000").replace(/\/$/, "");
const EMAIL = process.env.EMAIL ?? "layout@okwan.test";
const PASSWORD = process.env.PASSWORD;
if (!PASSWORD) throw new Error("PASSWORD is not set");

/** The sample week's order names (okwan_recon.sample.WEEK). */
const WEEK = ["#2041", "#2042", "#2043", "#2044", "#2045", "#2046", "#2047", "#2048"];
const RAILS = ["shopify", "paypal", "stripe"];
const LABEL = { shopify: "Shopify", paypal: "PayPal", stripe: "Stripe" };
const STORE = "Sample store";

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
const tree = async (mode) => {
  const headers = { Authorization: `Bearer ${session}`, ...(mode === "test" ? { "Okwan-Mode": "test" } : {}) };
  const res = await fetch(`${API}/v1/tenants`, { headers });
  return { status: res.status, data: await res.json().catch(() => ({})) };
};
const live = (await tree("live")).data;
const kofi = live.children.find((c) => c.name === "Kofi's Store");
const accra = live.children.find((c) => c.name === "Accra Coffee Co.");
if (!kofi || !accra) throw new Error(`seeded merchants not found: ${JSON.stringify(live)}`);
const storesIn = (t) => (t.children ?? []).filter((c) => c.name === STORE);

// ── Live, before Test mode ──────────────────────────────────────────────
check(storesIn(live).length === 0, "HELD: the live account has no sample store");
for (const path of ["/overview", "/merchants", "/integrations"]) {
  const p = text((await page(path)).html);
  check(!p.includes(STORE) && !p.includes("a sample store"), `HELD: before Test mode ${path} shows no sample store`);
}

// ── Test mode: the sandbox is made with its sample store ───────────────
const on = await post("/api/mode", { mode: "test" });
if (on.status !== 200 || jar.get("okwan_mode") !== "test") throw new Error(`Test mode on: ${on.status}`);
const sandboxTree = (await tree("test")).data;
const stores = storesIn(sandboxTree);
check(stores.length === 1 && sandboxTree.children.length === 1 && sandboxTree.children[0].sandbox === true,
  `HELD: Test mode starts with one merchant, the sample store, in the sandbox (${JSON.stringify(sandboxTree.children)})`);
check(storesIn((await tree("live")).data).length === 0, "HELD: switching Test mode on adds nothing to the live account");
const store = stores[0];

const merchantsHtml = (await page("/merchants")).html;
const merchants = text(merchantsHtml);
check(merchants.includes(STORE), "HELD: in Test mode Merchants lists the sample store");
check(!connectLink(merchantsHtml), "HELD: in Test mode Merchants offers no connection");
const said = RAILS.filter((c) => merchants.includes(`${LABEL[c]} connected`));
check(said.length === 0, `HELD: in Test mode Merchants says no rail of the sample store is connected (says: ${said.join(", ") || "none"})`);
check(!merchants.includes("Kofi") && !merchants.includes("Accra"), "HELD: in Test mode Merchants shows nothing live");

for (const path of [`/merchants/${store.id}`, `/merchants/${store.id}?tab=findings`, `/merchants/${store.id}?tab=connections`,
  `/merchants/${store.id}?tab=connections&connect=paypal`, `/merchants/${store.id}?tab=files`, "/overview"]) {
  const p = await page(path);
  const t = text(p.html);
  check(p.status === 200 && !connectLink(p.html) && !p.html.includes("data-connector") && !p.html.includes("Test and Save"),
    `HELD: in Test mode ${path} offers no connection (${p.status})`);
  check(!t.includes("Kofi") && !t.includes("Accra") && !p.html.includes("#1002"), `HELD: in Test mode ${path} shows nothing live`);
  check(!RAILS.some((c) => t.includes(`${LABEL[c]} connected`)), `HELD: in Test mode ${path} says no rail is connected`);
}
const storePage = text((await page(`/merchants/${store.id}`)).html);
check(storePage.includes("Shopify, PayPal and Stripe: a sample store"), "HELD: the sample store's page says it reads a sample store");
const ran = await post(`/api/merchants/${store.id}/across/rails`, {}, { shown: "test" });
check(ran.status === 200 && ran.data.summary?.orders === 8 && weekIn(JSON.stringify(ran.data)),
  `HELD: in Test mode the sample store's check runs on the week (${ran.status})`);

// ── Switching again, and twice at once: still one store ────────────────
await post("/api/mode", { mode: "live" });
const twice = await Promise.all([post("/api/mode", { mode: "test" }), post("/api/mode", { mode: "test" })]);
check(twice.every((r) => r.status === 200), `HELD: Test mode switched on twice at once (${twice.map((r) => r.status)})`);
const after = (await tree("test")).data;
check(storesIn(after).length === 1 && storesIn(after)[0].id === store.id,
  `HELD: switching Test mode on again keeps the one sample store (${JSON.stringify(after.children)})`);

// ── Out of Test mode ───────────────────────────────────────────────────
const off = await post("/api/mode", { mode: "live" });
if (off.status !== 200 || jar.has("okwan_mode")) throw new Error(`Test mode off: ${off.status}`);
check(storesIn((await tree("live")).data).length === 0, "HELD: out of Test mode the live account has no sample store");
for (const path of ["/overview", "/merchants", "/integrations", `/merchants/${kofi.id}`, `/merchants/${accra.id}`]) {
  const p = text((await page(path)).html);
  check(!p.includes(STORE) && !p.includes("a sample store") && !weekIn(p),
    `HELD: out of Test mode ${path} shows nothing of the sample store or its week`);
  check(!p.includes("in Test mode the check reads"), `HELD: out of Test mode ${path} never marks a rail as Test mode's`);
}
check((await page(`/merchants/${store.id}`)).status === 404, "HELD: out of Test mode the sample store's page is not found");
const liveRun = await post(`/api/merchants/${store.id}/across/rails`, {}, { shown: "live" });
check(liveRun.status === 404 && !weekIn(JSON.stringify(liveRun.data)), `HELD: out of Test mode the sample store's check does not run (${liveRun.status})`);
const liveMerchants = (await page("/merchants")).html;
check(connectLink(liveMerchants) && /aria-label="Connect (PayPal|Shopify) for Accra Coffee Co\."/.test(liveMerchants),
  "HELD: out of Test mode Accra, missing rails, is still offered them on Merchants");
const accraConn = await page(`/merchants/${accra.id}?tab=connections`);
check(accraConn.status === 200 && (connectLink(accraConn.html) || accraConn.html.includes("data-connector")),
  "HELD: out of Test mode Accra's connections are still offered");

if (failures.length) {
  console.log(`\n${failures.length} check(s) failed`);
  process.exit(1);
}
console.log("\nevery check passed");
