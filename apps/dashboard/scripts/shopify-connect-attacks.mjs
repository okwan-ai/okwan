// Connect Shopify (62c8f22): the attacker's pass, dashboard half. The API
// half is tests/test_shopify_connect_attacks.py.
//
// Each check asserts the SAFE behaviour, so it FAILs while an attack works.
// Exits 1 on any FAIL.
//
// FINDING 7 (low). Any site cancels the person's connection in flight, and
// the result page says what the link chose. /integrations/<name>/callback
// clears the okwan_connect cookie on every return it refuses, before it has
// found the return is for that connection: `?error=…` (which Shopify never
// sends: it does not redirect a merchant who declines) goes straight to
// "Access wasn't approved in Shopify", and a return with a state that is not
// the browser's, or for the other system, clears it too. 62c8f22 binds the
// pending connection to its system (`c`) but checks the binding only on the
// way to the API, so a link to Shopify's callback ends a Gusto connection in
// flight. The person approves in the other tab and comes back to "This
// connection wasn't started in this browser".
//
// Fixed: the return acts only on this browser's own connection, for this
// system and with its state; anything else is refused in the dashboard's own
// words and leaves the connection in flight as it was. Kept as a CI step.
//
// Against a running dashboard and a freshly seeded API with Gusto's and
// Shopify's app settings present (any value: nothing is sent to either):
//   UI_CHECK_EMAIL=x@okwan.test UI_CHECK_PASSWORD=… UI_CHECK_API_PORT=8021 \
//     OKWAN_GUSTO_CLIENT_ID=dummy OKWAN_GUSTO_CLIENT_SECRET=dummy \
//     OKWAN_SHOPIFY_CLIENT_ID=dummy OKWAN_SHOPIFY_CLIENT_SECRET=dummy \
//     OKWAN_DASHBOARD_URL=http://127.0.0.1:3021 python scripts/ui_server.py
//   OKWAN_API_URL=http://127.0.0.1:8021 npx next start -p 3021   (apps/dashboard, after npm run build)
//   BASE=http://127.0.0.1:3021 API=http://127.0.0.1:8021 EMAIL=x@okwan.test PASSWORD=… \
//     node scripts/shopify-connect-attacks.mjs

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
    const gone = attrs.some((a) => /^\s*max-age=0\s*$/i.test(a))
      || attrs.some((a) => /^\s*expires=/i.test(a) && new Date(a.split("=")[1]) < new Date());
    if (gone || value === "") jar.delete(name);
    else jar.set(name, value);
  }
}
const cookie = () => [...jar].map(([k, v]) => `${k}=${v}`).join("; ");

async function post(path, body) {
  const res = await fetch(`${BASE}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Cookie: cookie(), Origin: ORIGIN, "Okwan-Page-Mode": "live" },
    body: JSON.stringify(body), redirect: "manual",
  });
  keep(res);
  return { status: res.status, data: await res.json().catch(() => ({})) };
}

const FROM_ELSEWHERE = { "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", Referer: "https://evil.example/" };

/** A top-level navigation from another site, then the page it lands on. */
async function linkFromElsewhere(path) {
  jar.delete("okwan_connect_done");
  const res = await fetch(`${BASE}${path}`, { headers: { Cookie: cookie(), ...FROM_ELSEWHERE }, redirect: "manual" });
  keep(res);
  const done = jar.get("okwan_connect_done");
  return { status: res.status, said: done ? JSON.parse(decodeURIComponent(done)) : null };
}

const pending = () => {
  const raw = jar.get("okwan_connect");
  return raw ? JSON.parse(decodeURIComponent(raw)) : null;
};

const failures = [];
function check(ok, what) {
  console.log(`${ok ? "ok  " : "FAIL"} ${what}`);
  if (!ok) failures.push(what);
}

const signin = await post("/api/signin", { email: EMAIL, password: PASSWORD });
if (signin.status !== 201) throw new Error(`sign-in: ${signin.status} ${JSON.stringify(signin.data)}`);
const tree = await (await fetch(`${API}/v1/tenants`, { headers: { Authorization: `Bearer ${jar.get("okwan_session")}` } })).json();
const accra = tree.children.find((c) => c.name.startsWith("Accra"));
const kofi = tree.children.find((c) => c.name.startsWith("Kofi"));
if (!accra || !kofi) throw new Error("the seeded merchants are missing");

async function startShopify() {
  const r = await post("/api/connect/shopify", { tenant: accra.id, shop: "corner-cafe" });
  if (r.status !== 200 || !String(r.data.url).startsWith("https://corner-cafe.myshopify.com/admin/oauth/authorize?")) {
    throw new Error(`Connect Shopify doesn't start here (${r.status} ${JSON.stringify(r.data)}): set OKWAN_SHOPIFY_CLIENT_ID and _SECRET`);
  }
  return pending();
}

// 1. The person starts Connect Shopify and is on their store's approval
//    page. Another site links them to Shopify's return with `?error=`.
const mine = await startShopify();
const declined = await linkFromElsewhere("/integrations/shopify/callback?error=access_denied");
check(pending()?.s === mine.s,
  `a link from another site to Shopify's return leaves the person's Shopify connection in flight (okwan_connect ${pending() ? "kept" : "cleared"})`);
check(declined.said?.result !== "declined",
  `the result page does not say Shopify access wasn't approved because a link said so (it says: ${declined.said?.result})`);

// 2. A return whose state is not the browser's: not this connection's.
const again = await startShopify();
await linkFromElsewhere("/integrations/shopify/callback?code=c&shop=corner-cafe.myshopify.com&state=not-yours");
check(pending()?.s === again.s,
  `a return carrying another state leaves the person's own connection in flight (okwan_connect ${pending() ? "kept" : "cleared"})`);

// 3. The person starts Connect Gusto for Kofi's Store. A link to *Shopify's*
//    return (the other system, which 62c8f22 binds the cookie to) ends it.
const gusto = await post("/api/connect/gusto", { tenant: kofi.id });
if (gusto.status !== 200) throw new Error(`Connect Gusto doesn't start here (${gusto.status} ${JSON.stringify(gusto.data)})`);
const started = pending();
await linkFromElsewhere("/integrations/shopify/callback?code=c&state=x&shop=corner-cafe.myshopify.com");
check(pending()?.s === started.s && pending()?.c === "gusto",
  `a link to Shopify's return leaves a Gusto connection in flight (okwan_connect ${pending() ? "kept" : "cleared"})`);

if (failures.length) {
  console.log(`\n${failures.length} check(s) failed`);
  process.exit(1);
}
console.log("\nevery check passed");
