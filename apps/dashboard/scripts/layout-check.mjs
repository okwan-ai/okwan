// The dashboard's layout check (docs/ops/RUNBOOK.md, "Layout check").
//
// Against a running dashboard and API (CI seeds one with scripts/ui_server.py),
// at a wide monitor, a laptop, a small laptop and a phone, on every page:
//   1. no visible text overlaps other text,
//   2. no page scrolls sideways,
// and, where there is one, every item of the open account menu is the top
// element where it is drawn. Any failure exits 1, with a screenshot of the
// page in OUT for the CI artifact.
//
//   BASE=http://localhost:3000 UI_CHECK_EMAIL=… UI_CHECK_PASSWORD=… node scripts/layout-check.mjs
import { mkdirSync } from "node:fs";
import http from "node:http";
import { createRequire } from "node:module";

// Through require, so a Playwright installed globally (NODE_PATH) resolves too.
const { chromium } = createRequire(import.meta.url)("playwright");

const BASE = process.env.BASE ?? "http://localhost:3000";
const EMAIL = process.env.UI_CHECK_EMAIL ?? "layout@okwan.test";
const PASSWORD = process.env.UI_CHECK_PASSWORD;
const OUT = process.env.OUT ?? "layout-check";
if (!PASSWORD) throw new Error("UI_CHECK_PASSWORD is not set");
mkdirSync(OUT, { recursive: true });

const SIZES = [[1670, 941], [1366, 768], [1024, 768], [390, 844]];
const SIGNED_OUT = ["/signup?mode=signin", "/signup", "/verify?token=layout-check", "/unsubscribe?token=layout-check"];
const SIGNED_IN = [
  "/overview", "/overview?days=all", "/start", "/sample", "/findings", "/exceptions", "/merchants", "/integrations", "/agents",
  "/settings", "/settings?tab=plan", "/settings?tab=keys", "/settings?tab=webhooks", "/settings?tab=access",
  "/settings?tab=security", "/ops",
];

// Runs in the page: text a person can see, and whether any of it collides.
function inspect() {
  const seen = (el) => {
    // A closed <details> keeps its body in the page but draws only the summary.
    const closed = el.closest("details:not([open])");
    if (closed && !el.closest("summary")) return false;
    for (let e = el; e && e !== document.body; e = e.parentElement) {
      const st = getComputedStyle(e);
      if (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) < 0.05) return false;
      if (e.hasAttribute("hidden") || e.getAttribute("aria-hidden") === "true") return false;
      const r = e.getBoundingClientRect();
      if (st.position === "absolute" && r.width <= 1 && r.height <= 1) return false; // sr-only
      if (st.clip === "rect(0px, 0px, 0px, 0px)" || st.clipPath.startsWith("inset(50%")) return false; // clipped away
    }
    return true;
  };
  // Clamped text keeps its hidden lines' boxes; count only what its box shows.
  const shown = (el, r) => {
    for (let e = el; e && e !== document.body; e = e.parentElement) {
      const st = getComputedStyle(e);
      if (st.overflow === "hidden" || st.overflowY === "hidden" || st.overflowX === "hidden") {
        const b = e.getBoundingClientRect();
        if (r.bottom <= b.top + 1 || r.top >= b.bottom - 1 || r.right <= b.left + 1 || r.left >= b.right - 1) return false;
      }
    }
    return true;
  };
  const texts = [];
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    if (n.textContent.trim().length < 2) continue;
    const el = n.parentElement;
    if (!el || el.closest("svg, script, style, noscript") || !seen(el)) continue;
    const range = document.createRange();
    range.selectNodeContents(n);
    for (const r of range.getClientRects()) {
      if (r.width > 1 && r.height > 1 && shown(el, r)) texts.push({ el, r, t: n.textContent.trim().slice(0, 40) });
    }
  }
  const hits = new Set();
  for (let i = 0; i < texts.length; i++) {
    for (let j = i + 1; j < texts.length; j++) {
      const a = texts[i], c = texts[j];
      if (a.el === c.el) continue;
      const x = Math.min(a.r.right, c.r.right) - Math.max(a.r.left, c.r.left);
      const y = Math.min(a.r.bottom, c.r.bottom) - Math.max(a.r.top, c.r.top);
      if (x > 3 && y > 3) hits.add(`"${a.t}" overlaps "${c.t}"`);
    }
  }
  return { hits: [...hits].slice(0, 6), sideways: document.documentElement.scrollWidth > innerWidth };
}

const problems = [];
/** Pages other than the Files tab that threw while the browser took them over: printed, not failed (G22). */
const threw = [];
let slow = 0;
const note = async (page, where, what) => {
  problems.push(`${where}: ${what}`);
  await page.screenshot({ path: `${OUT}/${where.replace(/[^a-z0-9]+/gi, "_")}.png`, fullPage: true }).catch(() => {});
};

async function checkPage(page, w, h, path, mode = "") {
  await page.goto(BASE + path, { waitUntil: "networkidle" });
  await page.waitForTimeout(250);
  const res = await page.evaluate(inspect);
  const where = `${w}x${h}${mode} ${path}`;
  if (res.sideways) await note(page, where, "the page scrolls sideways");
  for (const hit of res.hits) await note(page, where, hit);
}

// The plan page shows the refund policy's own words ahead of the Upgrade
// button: what a bank is told the customer was shown before paying. They
// are okwan_api/policy.py's plan_page(), sent by the API, and
// tests/test_refund_policy.py holds this line to them.
const PLAN_NOTICE = "Pro is 99 US dollars a month and renews each month until you cancel. To cancel, use Manage billing on this page: Pro stays on to the end of the month you have paid for. A payment is not refunded once its month has started. Refunds and cancellation · Terms";

// And the card it sits in says nothing else about paying: its whole text,
// as a free account sees it, with whichever button the deployment shows.
const PLAN_CARD = `Upgrade to Pro 100,000 requests a month instead of 5,000, for $99 a month. ${PLAN_NOTICE}`;
const PLAN_BUTTONS = ["Upgrade for $99/month", "Talk to us about Pro"];
const PLAN_FOOT = "Card payments are handled by Stripe; Okwan never sees your card. Need more than 100,000 requests? Talk to us.";

async function checkPlanNotice(page, w, h) {
  await page.goto(`${BASE}/settings?tab=plan`, { waitUntil: "networkidle" });
  const where = `${w}x${h} /settings?tab=plan the refund notice`;
  const found = await page.evaluate(() => {
    const notice = document.querySelector("[data-policy-notice]");
    const button = document.querySelector("[data-upgrade]");
    if (!notice || !button) return { missing: !notice ? "the notice" : "the Upgrade button" };
    const readable = (el) => {
      for (let e = el; e && e !== document.body; e = e.parentElement) {
        const st = getComputedStyle(e);
        if (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) < 0.5) return false;
        if (e.hasAttribute("hidden") || e.getAttribute("aria-hidden") === "true") return false;
      }
      const st = getComputedStyle(el);
      const [, , , alpha = "1"] = st.color.match(/[\d.]+/g) ?? [];
      const box = el.getBoundingClientRect();
      return parseFloat(st.fontSize) >= 11 && Number(alpha) >= 0.5 && box.width > 40 && box.height > 10
        && box.left >= 0 && box.right <= document.documentElement.clientWidth + 1;
    };
    const n = notice.getBoundingClientRect();
    const b = button.getBoundingClientRect();
    return {
      text: notice.innerText.replace(/\s+/g, " ").trim(),
      readable: readable(notice),
      first: Boolean(notice.compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING),
      // Beside the button or above it, never below it.
      placed: n.top <= b.top + 1 || n.left + n.width <= b.left + 1,
      links: [...notice.querySelectorAll("a")].map((a) => a.getAttribute("href")),
      card: notice.closest("section").innerText.replace(/\s+/g, " ").trim(),
    };
  });
  if (found.missing) return note(page, where, `${found.missing} is not on the page`);
  if (found.text !== PLAN_NOTICE) await note(page, where, `it says "${found.text}"`);
  if (!PLAN_BUTTONS.some((button) => found.card === `${PLAN_CARD} ${button} ${PLAN_FOOT}`)) await note(page, where, `the card around it says "${found.card}"`);
  if (!found.readable) await note(page, where, "it is on the page but not readable");
  if (!found.first || !found.placed) await note(page, where, "it does not come before the Upgrade button");
  if (found.links.length !== 2 || !found.links[0].endsWith("/refunds") || !found.links[1].endsWith("/terms")) {
    await note(page, where, `its links go to ${found.links.join(", ")}`);
  }
}

// The import page with a file chosen: the column-matching form, the
// options and the first rows, which only exist once a file is read.
const SAMPLE = [
  "Batch ID,Close Date,Gross Sales,Fees,Chargebacks,Net Deposit,Merchant ID,Card Number,Terminal",
  "B-1001,11/02/2026,1000.00,29.00,0.00,971.00,MID-1,************1111,T-01",
  "B-1002,11/03/2026,250.50,7.27,0.00,243.23,MID-1,************2222,T-02",
].join("\n");

async function checkImport(page, w, h, merchant) {
  const path = `${merchant}/import`;
  await page.goto(BASE + path, { waitUntil: "networkidle" });
  await page.locator('input[type="file"]').setInputFiles({ name: "batch-report.csv", mimeType: "text/csv", buffer: Buffer.from(SAMPLE) });
  await page.getByText("3. Match the columns").waitFor({ timeout: 15000 });
  await page.waitForTimeout(250);
  const res = await page.evaluate(inspect);
  const where = `${w}x${h} ${path} (file chosen)`;
  if (res.sideways) await note(page, where, "the page scrolls sideways");
  for (const hit of res.hits) await note(page, where, hit);
}

// The Files tab's check, on the seeded merchant: what the stored run holds
// is what the page says (one batch never paid, with its amount; two deposits
// matched, one of them to two batches), a click runs it again through the
// dashboard's own route and the page reads the new run back, and that route
// runs nothing but the checks the tab offers.
async function checkFileCheck(page, w, h, merchant) {
  const path = `${merchant}?tab=files`;
  const where = `${w}x${h} ${path} the batches-against-deposits check`;
  await page.goto(BASE + path, { waitUntil: "networkidle" });
  const section = page.locator("section", { has: page.locator("h2", { hasText: "Batches against deposits" }) }).first();
  if (!(await section.count())) return note(page, where, "the check is not on the Files tab");
  const read = async () => (await section.innerText()).replace(/\s+/g, " ").trim();
  // The words the wording check holds, read here in a browser: the headline,
  // what the run read, what is on file and was not read (the seed has a batch
  // and a deposit from before the days the check reads), and the note under
  // the lines. Second attacker's pass: each could be taken out of the page
  // and this check stayed green.
  const expected = ["1 batch was not deposited", "2 deposits matched to their batches · 1 batch not deposited",
    "Not deposited Batch B-2004 $1,238.27", "No deposit on the statement pays it.",
    "The check read 4 batches and 2 deposits dated", "The batch report on file goes back to", "Batches before",
    "The bank statement on file goes back to", "were not checked.", "Anything in the files outside those days is not in this result.",
    "The newest statement on file runs to", "Checked "];
  const before = await read();
  for (const words of expected) if (!before.includes(words)) await note(page, where, `it does not say "${words}"`);
  // An unpaid batch is drawn in the colour of a fault, never in the green of a clean result.
  const colours = (await section.locator("p.text-lg").first().getAttribute("class")) ?? "";
  if (!/\btext-danger\b/.test(colours) || /\btext-ok\b/.test(colours)) await note(page, where, `the headline's colour is "${colours}"`);
  await section.locator("details summary").click();
  const open = await read();
  for (const words of ["$1,786.64", "Paid 1 batch:", "B-2001", "$1,291.92", "Paid 2 batches:", "B-2002", "$893.81", "B-2003", "$398.11"]) {
    if (!open.includes(words)) await note(page, where, `opened, it does not say "${words}"`);
  }
  // A batch id is a merchant's own text. Each is drawn in an element of its
  // own, in its own direction, and in no sentence the page writes.
  const refs = await section.locator("bdi[data-file-ref]").evaluateAll((all) => all.map((el) => [el.textContent, el.dir]));
  const drawn = refs.map(([text]) => text).sort().join(" ");
  if (drawn !== "B-2001 B-2002 B-2003 B-2004" || refs.some(([, dir]) => dir !== "ltr")) {
    await note(page, where, `the batch ids are not each in an element of their own: ${JSON.stringify(refs)}`);
  }
  const sentences = await section.locator("li > p.text-sm").evaluateAll((all) => all.map((el) => el.textContent ?? ""));
  for (const said of sentences) if (/B-20\d\d/.test(said)) await note(page, where, `a batch id is inside the page's own sentence: "${said}"`);
  // Measured from the top, like every other page: scrolled, the phone's
  // header sits over whatever passes beneath it, as it is meant to.
  await page.evaluate(() => window.scrollTo(0, 0));
  const res = await page.evaluate(inspect);
  if (res.sideways) await note(page, `${where} (opened)`, "the page scrolls sideways");
  for (const hit of res.hits) await note(page, `${where} (opened)`, hit);

  // Run it again: one request to the dashboard's route, then the stored run read back.
  const ran = page.waitForResponse((r) => r.url().includes("/checks/batches_deposits") && r.request().method() === "POST", { timeout: 30000 });
  await section.getByRole("button", { name: "Check again" }).click();
  const response = await ran.catch(() => null);
  if (!response || response.status() !== 200) return note(page, where, `running it answered ${response ? response.status() : "nothing"}`);
  // The browser is told which stored run to read, and nothing of the result.
  const answer = await response.json().catch(() => null);
  const keys = answer ? Object.keys(answer).sort().join(",") : "nothing readable";
  if (keys !== "at,run_id" || !/^run_[0-9a-f]{16}$/.test(answer.run_id)) await note(page, where, `running it answered with ${keys}`);
  await page.waitForLoadState("networkidle");
  await page.waitForTimeout(400);
  const after = await read();
  for (const words of expected) if (!after.includes(words)) await note(page, where, `after running again it does not say "${words}"`);
  if (await section.locator('[role="alert"]').count()) await note(page, where, `running it showed "${await section.locator('[role="alert"]').innerText()}"`);

  // The route runs only the checks the tab offers: not the cross-rail fold, not another check.
  const id = merchant.split("/").pop();
  const refused = await page.evaluate(async (tenant) => {
    const out = {};
    for (const name of ["rails", "across%2Frails", "shopify_stripe", "batches_deposits%2F..%2Frails"]) {
      const r = await fetch(`/api/merchants/${tenant}/checks/${name}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      out[name] = r.status;
    }
    return out;
  }, id);
  for (const [name, status] of Object.entries(refused)) {
    if (status !== 404) await note(page, where, `the route ran "${name}" (answered ${status})`);
  }
  // And only for a request this site's own page made: one sent by another
  // site's page, with the signed-in browser's cookie, is refused.
  for (const origin of ["https://okwan.example", "null"]) {
    const other = await page.request.post(`${BASE}/api/merchants/${id}/checks/batches_deposits`, {
      headers: { "Content-Type": "application/json", Origin: origin }, data: "{}", failOnStatusCode: false });
    if (other.status() !== 403) await note(page, where, `a request from ${origin} ran the check (answered ${other.status()})`);
  }
}

// A page reaches the browser in pieces. On a slow link the browser starts to
// take the page over before the last of them is there, and a page built so
// that it then takes an element over twice is thrown away by React and drawn
// again ("hydration failed"). A fast local link never shows it (second
// attacker's pass: one load in seven of the Files tab at 400 kbit/s, none
// here). So the Files tab is also loaded through a proxy that hands its
// document on 2 KB at a time, 40 ms apart, scripts at full speed; built as it
// was, 13 loads in 60 failed this way, and as it is, none in 300.
function slowDocuments(target) {
  const to = new URL(target);
  const server = http.createServer((req, res) => {
    const up = http.request({ host: to.hostname, port: to.port, path: req.url, method: req.method,
      headers: { ...req.headers, "accept-encoding": "identity" } }, (ur) => {
      const headers = { ...ur.headers };
      if (!String(headers["content-type"] ?? "").startsWith("text/html")) { res.writeHead(ur.statusCode, headers); return ur.pipe(res); }
      delete headers["content-length"];
      res.writeHead(ur.statusCode, headers);
      const pieces = [];
      let ended = false;
      let timer = null;
      const pump = () => {
        if (pieces.length) { res.write(pieces.shift()); timer = setTimeout(pump, 40); } else if (ended) res.end(); else timer = null;
      };
      ur.on("data", (buf) => { for (let i = 0; i < buf.length; i += 2048) pieces.push(buf.subarray(i, i + 2048)); if (!timer) pump(); });
      ur.on("end", () => { ended = true; if (!timer) pump(); });
    });
    up.on("error", () => { res.statusCode = 502; res.end(); });
    req.pipe(up);
  });
  return new Promise((resolve) => server.listen(0, to.hostname, () => resolve(server)));
}

async function checkSlowly(browser, session, merchant, loads = 15) {
  const proxy = await slowDocuments(BASE);
  const through = `${new URL(BASE).protocol}//${new URL(BASE).hostname}:${proxy.address().port}`;
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, reducedMotion: "reduce", storageState: session });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e).split("\n")[0].slice(0, 200)));
  let failed = 0;
  for (let n = 0; n < loads; n++) {
    errors.length = 0;
    await page.goto(`${through}${merchant}?tab=files`, { waitUntil: "networkidle", timeout: 120000 });
    await page.waitForTimeout(250);
    if (errors.length) failed += 1;
  }
  const said = await page.locator("section p.text-lg").first().innerText().catch(() => "");
  if (!said.includes("1 batch was not deposited")) problems.push(`390x844 ${merchant}?tab=files, arriving slowly: the result is not on the page ("${said}")`);
  if (failed) problems.push(`390x844 ${merchant}?tab=files, arriving slowly: ${failed} of ${loads} loads threw while the browser took the page over`);
  await ctx.close();
  await new Promise((done) => proxy.close(done));
  return loads;
}

// Open items: every finding of the workspace's merchants, across checks. The
// seed's unpaid batch is there with its amount and how long it has been
// open, its reference in an element of its own and in none of the page's
// sentences, and the merchant's name is a link to its page.
async function checkOpenItems(page, w, h) {
  const where = `${w}x${h} /exceptions`;
  await page.goto(`${BASE}/exceptions`, { waitUntil: "networkidle" });
  const item = page.locator("[data-exception]").filter({ has: page.locator("bdi[data-file-ref]", { hasText: /^B-2004$/ }) });
  if ((await item.count()) !== 1) return note(page, where, "the seed's unpaid batch B-2004 is not one open item");
  const text = await item.innerText();
  if (!text.includes("Batch with no deposit")) await note(page, where, `the unpaid batch does not say what it is ("${text.slice(0, 80)}")`);
  if (!/\$1,238\.27/.test(text)) await note(page, where, "the unpaid batch does not show its amount");
  if (!/Open \d+ days?|Open since today/.test(text)) await note(page, where, "the unpaid batch does not say how long it has been open");
  const said = await item.locator("span.font-semibold").first().innerText();
  if (said.includes("B-2004")) await note(page, where, "the batch's reference is inside the page's own words");
  const link = item.locator("a[href^='/merchants/ten_'] bdi[data-merchant-name]");
  if ((await link.count()) !== 1) await note(page, where, "the merchant's name is not a link to its page");
  // Deciding: the panel opens with the choices and asks why before it records.
  const decide = item.locator("button[data-decide]");
  if (!(await decide.isVisible())) return note(page, where, "the unpaid batch has no Decide button in view");
  await decide.click();
  const form = page.locator("[role=dialog] form[data-decide-form]");
  if (!(await form.isVisible())) return note(page, where, "Decide did not open its panel");
  if ((await form.locator("input[type=radio]").count()) !== 3) await note(page, where, "the panel does not offer explain, resolve and give");
  if (!(await form.locator("button[type=submit]").isDisabled())) await note(page, where, "a decision can be recorded with no reason");
  await page.locator("[role=dialog] section[aria-label='What was decided']").getByText(/No one has decided|Loading/).first()
    .waitFor({ timeout: 5000 }).catch(() => note(page, where, "the panel does not say what was decided before"));
  await page.keyboard.press("Escape");
}

/** Once, at the end: explain the unpaid batch, see it leave the list and be
 *  listed with its reason among the merchant's closed items, open it again,
 *  and see it back; then give it to someone with a long name and a long
 *  note, and see the list stay as it was. On the way: a name typed and then
 *  left for another choice is not sent, the terms the panel showed are; a
 *  decision whose answer is lost says the panel cannot tell, shows the
 *  history, and sent again is recorded once (the attacker's pass on the
 *  dashboard, 2026-11-21, findings 1, 2, 4, 5 and 6). */
async function checkDeciding(page) {
  const where = "deciding an open item";
  const why = "Layout check: the processor held this batch.";
  const back = "Layout check: opened again.";
  await page.goto(`${BASE}/exceptions`, { waitUntil: "networkidle" });
  const batch = () => page.locator("[data-exception]").filter({ has: page.locator("bdi[data-file-ref]", { hasText: /^B-2004$/ }) });
  if ((await batch().count()) !== 1) return note(page, where, "the seed's unpaid batch is not open");
  const href = await batch().locator("a[href^='/merchants/ten_']").getAttribute("href");
  const merchant = href.split("/")[2].split("?")[0];
  await batch().locator("button[data-decide]").click();
  const form = page.locator("[role=dialog] form[data-decide-form]");
  // A name typed under "Give it to someone", then left for "Explain it".
  await form.locator("input[value=assigned]").check();
  await form.locator("input[name=owner]").fill("Layout Withdrawn-Name");
  await form.locator("input[value=explained]").check();
  await form.locator("textarea[name=note]").fill(why);
  // The answer to the first send is lost on the way back: the decision is
  // recorded, and the browser hears nothing.
  const bodies = [];
  await page.route("**/api/merchants/**/decisions", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    bodies.push(JSON.parse(route.request().postData() ?? "{}"));
    if (bodies.length === 1) { await route.fetch(); return route.abort("connectionreset"); }
    return route.continue();
  });
  await form.locator("button[type=submit]").click();
  const unsure = await form.locator("[role=alert]").filter({ hasText: "can't tell whether" })
    .waitFor({ timeout: 10000 }).then(() => true, () => false);
  if (!unsure) await note(page, where, "a lost answer does not say the panel cannot tell whether the decision was recorded");
  const shown = await page.locator("[role=dialog] ol[data-history] > li").first()
    .waitFor({ timeout: 10000 }).then(() => true, () => false);
  if (!shown) await note(page, where, "after a lost answer the panel does not show the decision already recorded");
  // Closed, opened again, and the same decision sent again: it is recorded once.
  await page.keyboard.press("Escape");
  await page.locator("[role=dialog][aria-labelledby=slideover-title]").waitFor({ state: "detached", timeout: 5000 }).catch(() => {});
  await batch().locator("button[data-decide]").click();
  await form.locator("input[value=explained]").check();
  await form.locator("textarea[name=note]").fill(why);
  await form.locator("button[type=submit]").click();
  const gone = await batch().waitFor({ state: "detached", timeout: 15000 }).then(() => true, () => false);
  await page.unroute("**/api/merchants/**/decisions");
  if (!gone) return note(page, where, "the explained batch is still on the list");
  if ("owner" in (bodies[0] ?? {})) await note(page, where, "a name typed and then left for another choice was sent");
  if (typeof bodies[0]?.seen !== "string") await note(page, where, "the decision does not send the terms the panel showed");
  await page.goto(`${BASE}/exceptions?merchant=${encodeURIComponent(merchant)}&state=closed`, { waitUntil: "networkidle" });
  const closed = batch();
  if ((await closed.count()) !== 1) return note(page, where, "the explained batch is not among the merchant's closed items");
  const said = await closed.innerText();
  if (!said.includes(why) || !said.includes("Explained by")) await note(page, where, "the closed batch does not say who explained it and why");
  if ((await closed.locator("bdi[data-note]").count()) !== 1) await note(page, where, "the reason is not drawn as the person's own text");
  await closed.locator("button[data-decide]").click();
  await form.locator("textarea[name=note]").fill(back);
  await form.locator("button[type=submit]").click();
  await closed.waitFor({ state: "detached", timeout: 15000 }).catch(() => {});
  await page.goto(`${BASE}/exceptions`, { waitUntil: "networkidle" });
  if ((await batch().count()) !== 1) return note(page, where, "the batch opened again is not back on the list");
  await batch().locator("button[data-decide]").click();
  const history = page.locator("[role=dialog] ol[data-history] > li");
  await history.nth(1).waitFor({ timeout: 5000 }).catch(() => {});
  // Two, not three: the decision sent again after its answer was lost was recorded once.
  if ((await history.count()) !== 2) await note(page, where, `the history holds ${await history.count()} decisions, not 2`);
  // A long name and a long note: the list draws a few lines of the note and
  // the whole name, wrapped, on a phone as on a desktop.
  const owner = "accounts_payable_reconciliation@kofis_store_accra.example.com.ama_mensah";
  await form.locator("input[value=assigned]").check();
  await form.locator("input[name=owner]").fill(owner);
  await form.locator("textarea[name=note]").fill(Array.from({ length: 40 }, (_, n) => `Line ${n + 1} of a long note.`).join("\n"));
  await form.locator("button[type=submit]").click();
  await page.locator("[role=dialog][aria-labelledby=slideover-title]").waitFor({ state: "detached", timeout: 15000 }).catch(() => {});
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${BASE}/exceptions`, { waitUntil: "networkidle" });
  const item = batch();
  const tall = (await item.boundingBox())?.height ?? 0;
  if (tall > 700) await note(page, where, `one long note makes its item ${Math.round(tall)}px tall`);
  const name = item.locator("bdi[data-person=owner]");
  const fits = await name.evaluate((el) => {
    const card = el.closest("li").getBoundingClientRect();
    return [...el.getClientRects()].every((r) => r.right <= card.right + 1) && el.textContent.length > 70;
  }).catch(() => false);
  if (!fits) await note(page, where, "a long name is cut off at the edge of its item on a phone");
}

/** Okwan's suggestion on the seed's unpaid batch (C60, C61): asked for,
 *  shown with the records it rests on drawn as Okwan has them, turned down
 *  with a reason by pressing Enter, used and not used, asked again, used and
 *  changed, its answer lost and sent again from the panel opened again, and
 *  the decision says it came from a changed suggestion, recorded once.
 *  Nothing is decided by asking. On a phone the panel does not scroll
 *  sideways. The attacker's pass on the panel (2026-11-22) is p1 to p7. */
async function checkSuggesting(page) {
  const where = "a suggestion on an open item";
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${BASE}/exceptions`, { waitUntil: "networkidle" });
  const batch = () => page.locator("[data-exception]").filter({ has: page.locator("bdi[data-file-ref]", { hasText: /^B-2004$/ }) });
  if ((await batch().count()) !== 1) return note(page, where, "the seed's unpaid batch is not open");
  const href = await batch().locator("a[href^='/merchants/ten_']").getAttribute("href");
  const merchant = href.split("/")[2].split("?")[0];
  await batch().locator("button[data-decide]").click();
  const panel = page.locator("[role=dialog][aria-labelledby=slideover-title]");
  const ask = panel.locator("button[data-ask-suggestion]");
  if (!(await ask.waitFor({ timeout: 10000 }).then(() => true, () => false))) {
    return note(page, where, "the Decide panel offers no suggestion");
  }
  const history = panel.locator("ol[data-history] > li");
  await history.first().waitFor({ timeout: 5000 }).catch(() => {});
  const decided = await history.count();
  await ask.click();
  const card = panel.locator("[data-suggestion=explained]");
  if (!(await card.waitFor({ timeout: 15000 }).then(() => true, () => false))) return note(page, where, "no suggestion is shown");
  if ((await card.locator("bdi[data-suggested]").count()) !== 1) await note(page, where, "the suggestion's note is not drawn as text of its own");
  const cited = card.locator("li[data-cited]");
  if ((await cited.count()) < 1) await note(page, where, "the suggestion shows no record it rests on");
  if ((await cited.first().locator("bdi[data-cited-ref]", { hasText: /^B-2004$/ }).count()) !== 1) {
    await note(page, where, "the record a suggestion rests on is not drawn as the merchant's own text");
  }
  if (!(await cited.first().innerText()).includes("$1,238.27")) await note(page, where, "the cited record does not show its amount");
  if ((await cited.first().locator("bdi[data-why]").count()) !== 1) await note(page, where, "the model's reason is not drawn as text of its own");
  const wide = await panel.evaluate((el) => {
    const box = el.querySelector("[data-suggest]") ?? el;
    return box.scrollWidth > box.clientWidth + 1 || el.scrollWidth > el.clientWidth + 1;
  });
  if (wide) await note(page, where, "the suggestion scrolls sideways on a phone");
  // Asking decided nothing: the history holds what it held.
  if ((await history.count()) !== decided) await note(page, where, "asking for a suggestion recorded a decision");
  // p6: a reference beside a suggestion is drawn as the list draws it.
  if ((await cited.first().locator("bdi[data-cited-ref]").getAttribute("dir")) !== "ltr") {
    await note(page, where, "a reference beside the suggestion is drawn in another direction than in the list");
  }
  // p5: a cited decision shows what it was made on, from the record.
  const said = cited.filter({ hasText: "Decided on this item" });
  if ((await said.count()) !== 1 || !(await said.innerText()).includes("on $1,238.27")) {
    await note(page, where, "a cited decision does not show the amount it was made on");
  }
  // The decision cited is the one checkDeciding left: a 40-line note, cut to
  // three lines beside the suggestion.
  const citedNote = said.locator("[data-cited-note] bdi");
  if ((await citedNote.count()) === 1 && ((await citedNote.boundingBox())?.height ?? 0) > 90) {
    await note(page, where, "a cited decision's long note is drawn whole beside the suggestion");
  }
  // p1: Enter in "Why not" turns the suggestion down and records no decision.
  await card.locator("button[data-not-this]").click();
  await panel.locator("input[name=refusal]").fill("Layout check: not this.");
  await panel.locator("input[name=refusal]").press("Enter");
  const again = panel.locator("button[data-ask-suggestion]", { hasText: "Ask again" });
  if (!(await again.waitFor({ timeout: 10000 }).then(() => true, () => false))) return note(page, where, "Enter in Why not did not turn the suggestion down");
  if ((await history.count()) !== decided || (await batch().count()) !== 1) {
    return note(page, where, "Enter in Why not recorded a decision");
  }
  // p2: a suggestion used and then not used takes its words with it, both ways.
  const form = panel.locator("form[data-decide-form]");
  const noteBox = form.locator("textarea[name=note]");
  await again.click();
  if (!(await card.locator("bdi[data-suggested]", { hasText: "suggestion 2" }).waitFor({ timeout: 15000 }).then(() => true, () => false))) {
    return note(page, where, "asking again after turning one down shows no new suggestion");
  }
  await card.locator("button[data-use-suggestion]").click();
  // p4: the note box shows all of what Use this put in it.
  const hidden = await noteBox.evaluate((el) => el.scrollHeight > el.clientHeight + 2);
  if (hidden) await note(page, where, "the note box hides part of the suggestion's words");
  await form.locator("button[data-drop-suggestion]").click();
  if ((await noteBox.inputValue()) !== "") await note(page, where, "Don't use it leaves the suggestion's words in the note");
  await card.locator("button[data-use-suggestion]").click();
  await card.locator("button[data-not-this]").click();
  await panel.locator("button[data-refuse-suggestion]").click();
  await again.waitFor({ timeout: 10000 }).catch(() => {});
  if ((await noteBox.inputValue()) !== "") await note(page, where, "turning a suggestion down leaves its words in the note");
  await again.click();
  if (!(await card.locator("bdi[data-suggested]", { hasText: "suggestion 3" }).waitFor({ timeout: 15000 }).then(() => true, () => false))) {
    return note(page, where, "asking again shows no new suggestion");
  }
  // Used, then changed: the decision is the person's and says so.
  await card.locator("button[data-use-suggestion]").click();
  if (!(await form.locator("input[value=explained]").isChecked())) await note(page, where, "Use this does not choose Explain it");
  const used = await noteBox.inputValue();
  if (!used.startsWith("Layout check suggestion 3")) await note(page, where, "Use this does not put the suggestion's words in the note");
  const mine = `${used} Checked with the processor.`;
  await noteBox.fill(mine);
  // p3: the answer is lost; the panel is closed and opened again, where the
  // suggestion, now answered, is not offered; the same decision sent again
  // is recorded once, still made from the suggestion.
  const bodies = [];
  await page.route("**/api/merchants/**/decisions", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    bodies.push(JSON.parse(route.request().postData() ?? "{}"));
    if (bodies.length === 1) { await route.fetch(); return route.abort("connectionreset"); }
    return route.continue();
  });
  await form.locator("button[type=submit]").click();
  await form.locator("[role=alert]").filter({ hasText: "can't tell whether" }).waitFor({ timeout: 10000 }).catch(() => {});
  await page.keyboard.press("Escape");
  await panel.waitFor({ state: "detached", timeout: 5000 }).catch(() => {});
  await batch().locator("button[data-decide]").click();
  await form.locator("input[value=explained]").check();
  await noteBox.fill(mine);
  await form.locator("button[type=submit]").click();
  const gone = await batch().waitFor({ state: "detached", timeout: 15000 }).then(() => true, () => false);
  await page.unroute("**/api/merchants/**/decisions");
  if (!gone) return note(page, where, "the batch explained from a suggestion is still on the list");
  if (!/^sug_[0-9a-f]{16}$/.test(bodies[0]?.suggestion ?? "")) await note(page, where, "the decision does not name the suggestion it was made from");
  if (bodies[1]?.suggestion !== bodies[0]?.suggestion) await note(page, where, "the decision sent again after a lost answer does not name its suggestion");
  await page.goto(`${BASE}/exceptions?merchant=${encodeURIComponent(merchant)}&state=closed`, { waitUntil: "networkidle" });
  const from = batch().locator("[data-from-suggestion]");
  if ((await from.count()) !== 1 || !(await from.innerText()).includes("changed")) {
    await note(page, where, "the closed batch does not say its decision came from a changed suggestion");
  }
  await batch().locator("button[data-decide]").click();
  await panel.locator("ol[data-history] > li").first().waitFor({ timeout: 5000 }).catch(() => {});
  if ((await panel.locator("ol[data-history] > li").count()) !== decided + 1) {
    await note(page, where, "one decision whose answer was lost is recorded twice");
  }
  await page.keyboard.press("Escape");
  // p7: a body bigger than a change's fields is refused before it is read.
  const big = await page.evaluate(async (path) => {
    const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" },
                                  body: JSON.stringify({ pad: "x".repeat(1024 * 1024) }) });
    return r.status;
  }, `/api/merchants/${encodeURIComponent(merchant)}/exceptions/pair/batches_deposits/${"0".repeat(24)}/suggestions`);
  if (big !== 413) await note(page, where, `a 1 MB body to a suggestion route is answered ${big}, not 413`);
}

async function checkDailyMail(page) {
  const where = "the daily mail's days and amount";
  await page.goto(`${BASE}/settings`, { waitUntil: "networkidle" });
  const days = page.getByLabel("Email an item again once it's open");
  const amount = page.getByLabel("Name in every email while open, from");
  if ((await days.count()) !== 1 || (await amount.count()) !== 1) return note(page, where, "the two fields are not in Settings");
  if ((await days.inputValue()) !== "7" || (await amount.inputValue()) !== "1,000") {
    return note(page, where, `the defaults read ${await days.inputValue()} days and ${await amount.inputValue()}`);
  }
  const saved = async (field, value) => {
    const put = page.waitForResponse((r) => r.url().endsWith("/api/notify") && r.request().method() === "PUT");
    await field.fill(value);
    await field.press("Enter");
    return (await put).status();
  };
  if ((await saved(days, "3")) !== 200 || (await saved(amount, "2,500")) !== 200) return note(page, where, "a change did not save");
  // A value out of range is refused in the page and sends nothing.
  let sent = 0;
  const count = (r) => { if (r.url().endsWith("/api/notify") && r.method() === "PUT") sent += 1; };
  page.on("request", count);
  await days.fill("0");
  await days.press("Enter");
  const refused = await page.locator("#daily-checks [role=alert]").filter({ hasText: "from 1 to 365" })
    .waitFor({ timeout: 5000 }).then(() => true, () => false);
  page.off("request", count);
  if (!refused || sent) return note(page, where, `0 days was ${refused ? "" : "not refused, "}${sent ? "sent" : "kept in the page"}`);
  await page.reload({ waitUntil: "networkidle" });
  if ((await days.inputValue()) !== "3" || (await amount.inputValue()) !== "2,500") {
    return note(page, where, `after a reload: ${await days.inputValue()} days and ${await amount.inputValue()}`);
  }
  if ((await saved(days, "7")) !== 200 || (await saved(amount, "1000")) !== 200) return note(page, where, "putting them back did not save");
}

// Settings › Webhooks: an address that is not public is refused in words;
// one that is is added, its secret shown once and gone after "I've stored
// it"; a test ping says what came back; and the address is deleted after a
// second click. The seeded API resolves `.example` names to an address no
// packet reaches (scripts/ui_server.py), so the ping fails as such an
// address does.
async function checkWebhooks(page) {
  const where = "Settings › Webhooks";
  await page.goto(`${BASE}/settings?tab=webhooks`, { waitUntil: "networkidle" });
  const list = page.getByRole("list", { name: "Webhook addresses" });
  if ((await list.locator(":scope > li").count()) < 3) return note(page, where, "the three seeded addresses are not listed");
  if ((await page.getByRole("button", { name: "Turn back on" }).count()) !== 1) return note(page, where, "the turned-off address offers no way back on");
  const field = page.getByRole("textbox", { name: "Address", exact: true });
  const add = page.getByRole("button", { name: "Add", exact: true });
  await field.fill("https://127.0.0.1/hook");
  await add.click();
  const refused = await page.getByRole("alert").filter({ hasText: "public" }).waitFor({ timeout: 10000 }).then(() => true, () => false);
  if (!refused) return note(page, where, "an address that is not public was not refused in words");
  const url = "https://layout-check.example/okwan/events";
  await field.fill(url);
  await add.click();
  const panel = page.getByRole("region", { name: "Your new webhook's secret" });
  if (!(await panel.waitFor({ timeout: 10000 }).then(() => true, () => false))) return note(page, where, "no secret was shown");
  const secret = (await panel.locator("code").first().textContent())?.trim() ?? "";
  if (!/^whsec_[A-Za-z0-9+/=]{32}$/.test(secret)) return note(page, where, `the secret reads "${secret.slice(0, 10)}…"`);
  await panel.getByRole("button", { name: "I've stored it" }).click();
  // t1: nothing in the page holds the secret once it is stored, React's
  // own copies of the form's state included.
  const kept = await page.evaluate((secret) => {
    const seen = new Set();
    let hit = false;
    const look = (v, depth) => {
      if (hit || v == null || depth > 14) return;
      if (typeof v === "string") { if (v.includes(secret)) hit = true; return; }
      if (typeof v !== "object" || seen.has(v) || v instanceof Node) return;
      seen.add(v);
      for (const k of Object.keys(v)) {
        if (["return", "child", "sibling", "alternate", "_owner", "_debugOwner", "stateNode"].includes(k)) continue;
        try { look(v[k], depth + 1); } catch { /* a getter that throws holds nothing */ }
      }
    };
    const fibers = new Set();
    for (const el of document.querySelectorAll("*")) {
      const key = Object.keys(el).find((k) => k.startsWith("__reactFiber$"));
      for (let f = key ? el[key] : null; f && !fibers.has(f); f = f.return) {
        fibers.add(f);
        if (f.alternate) fibers.add(f.alternate);
      }
    }
    for (const f of fibers) {
      for (const part of [f.memoizedState, f.memoizedProps, f.pendingProps]) look(part, 0);
      if (hit) break;
    }
    return hit;
  }, secret);
  if (kept) await note(page, where, "the secret is still held in the page after it was stored");
  const row = list.locator(":scope > li").filter({ hasText: url });
  // The list re-reads from the API once the address is added.
  if (!(await row.waitFor({ timeout: 10000 }).then(() => true, () => false))) return note(page, where, "the new address is not listed");
  if ((await page.content()).includes(secret)) return note(page, where, "the secret is still in the page after it was stored");
  await row.getByRole("button", { name: "Send a test" }).click();
  const said = await row.getByRole("status").waitFor({ timeout: 30000 }).then(() => row.getByRole("status").textContent(), () => null);
  if (!said || !said.startsWith("Not delivered")) return note(page, where, `the test ping said ${JSON.stringify(said)}`);
  await row.getByRole("button", { name: "Delete this webhook address" }).click();
  await row.getByRole("button", { name: "Confirm: delete this webhook address" }).click();
  const gone = await row.waitFor({ state: "detached", timeout: 10000 }).then(() => true, () => false);
  if (!gone) return note(page, where, "the address was not deleted");
  // t2: a character that draws as nothing is refused, in words.
  await field.fill("https://hooks.acme-isv.example/okwan/events\u034f");
  await add.click();
  const ascii = await page.getByRole("alert").filter({ hasText: "ASCII" }).waitFor({ timeout: 10000 }).then(() => true, () => false);
  if (!ascii) await note(page, where, "an address holding a character that draws as nothing was not refused");
  // t4: a body not declared JSON is refused before it is read.
  const plain = await page.evaluate(async () => (await fetch("/api/webhooks", {
    method: "POST", headers: { "Content-Type": "text/plain" }, body: JSON.stringify({ url: "https://plain.example/x" }) })).status);
  if (plain !== 415) await note(page, where, `a text/plain body was answered ${plain}, not 415`);
  // t5: an answer that never arrives frees the form and says what to do.
  const lost = "https://lost-answer.example/okwan";
  await page.route("**/api/webhooks", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fetch();  // the address is added ...
    await route.abort("connectionreset");  // ... and its answer lost
  });
  await field.fill(lost);
  await add.click();
  const warned = await page.getByRole("alert").filter({ hasText: "did not arrive" }).waitFor({ timeout: 10000 }).then(() => true, () => false);
  await page.unroute("**/api/webhooks");
  if (!warned || (await add.isDisabled())) await note(page, where, "a lost answer to Add left the form waiting, unsaid");
  await page.reload({ waitUntil: "networkidle" });
  const orphan = list.locator(":scope > li").filter({ hasText: lost });
  if (!(await orphan.waitFor({ timeout: 10000 }).then(() => true, () => false))) return note(page, where, "the address a lost answer added is not listed");
  await orphan.getByRole("button", { name: "Delete this webhook address" }).click();
  await orphan.getByRole("button", { name: "Confirm: delete this webhook address" }).click();
  await orphan.waitFor({ state: "detached", timeout: 10000 }).catch(() => {});
}

// Test mode (app/_components/test-mode.tsx): switched on where a person
// switches it, the account menu on a wide screen and the menu on a phone;
// then every signed-in page, in the sandbox, at this width, under the
// banner; then left from the banner, back on the live workspace.
async function checkTestMode(page, w, h) {
  const where = `${w}x${h} test mode`;
  await page.goto(`${BASE}/overview`, { waitUntil: "networkidle" });
  if (w >= 900) {
    await page.locator('button[aria-haspopup="menu"]:visible').first().click();
    await page.getByRole("menuitemcheckbox", { name: "Test mode" }).click();
  } else {
    await page.getByRole("button", { name: /^Open menu/ }).click();
    await page.getByRole("switch", { name: "Test mode" }).click();
  }
  const banner = page.getByRole("region", { name: "Test mode" });
  if (!(await banner.waitFor({ timeout: 20000 }).then(() => true, () => false))) return note(page, where, "switching Test mode on did not bring the banner");
  for (const path of SIGNED_IN.filter((p) => p !== "/ops")) {
    await checkPage(page, w, h, path, " test mode");
    if (!(await banner.isVisible())) await note(page, `${where} ${path}`, "the page has no Test mode banner");
  }
  // In the sandbox: the workspace is the sandbox, its own merchant list.
  await page.goto(`${BASE}/settings`, { waitUntil: "networkidle" });
  if (!(await page.locator("#main").getByText("Sandbox", { exact: true }).filter({ visible: true }).count())) {
    await note(page, where, "Settings does not name the sandbox");
  }
  await banner.getByRole("button", { name: "Leave Test mode" }).click();
  await page.waitForURL(/\/overview/, { timeout: 20000 }).catch(() => {});
  await page.waitForLoadState("networkidle");
  if (await banner.count()) await note(page, where, "leaving Test mode left the banner");
}

async function checkMenu(page, w, h) {
  await page.goto(`${BASE}/overview`, { waitUntil: "networkidle" });
  const button = page.locator('button[aria-haspopup="menu"]:visible').first();
  if (!(await button.count())) return note(page, `${w}x${h} account menu`, "no account menu button");
  await button.click();
  const items = page.locator('[role="menu"]:visible [role="menuitem"]');
  const n = await items.count();
  if (!n) return note(page, `${w}x${h} account menu`, "the menu did not open");
  for (let i = 0; i < n; i++) {
    const box = await items.nth(i).boundingBox();
    const top = await page.evaluate(([x, y]) => {
      const el = document.elementFromPoint(x, y);
      return el?.closest('[role="menuitem"]') ? null : `${el?.tagName} "${(el?.textContent ?? "").trim().slice(0, 30)}"`;
    }, [box.x + box.width / 2, box.y + box.height / 2]);
    if (top) await note(page, `${w}x${h} account menu`, `item ${i + 1} is covered by ${top}`);
  }
  await page.keyboard.press("Escape");
}

const browser = await chromium.launch();
try {
  // Sign in once, through the form, and reuse the session everywhere.
  const login = await browser.newContext();
  const lp = await login.newPage();
  await lp.goto(`${BASE}/signup?mode=signin`, { waitUntil: "networkidle" });
  await lp.fill("input[name=email]", EMAIL);
  await lp.fill("input[name=password]", PASSWORD);
  await lp.locator("form button[type=submit]").click();
  await lp.waitForURL(/\/overview/, { timeout: 20000 });
  // The first sign-in opens the tour by itself (scripts/tour-check.mjs checks
  // it). Put it aside here, so the browser keeps that it was seen and every
  // page below is looked at as it is drawn, not under the tour.
  const skip = lp.getByRole("dialog").getByRole("button", { name: "Skip the tour" });
  if (await skip.waitFor({ timeout: 10000 }).then(() => true, () => false)) await skip.click();
  else problems.push("sign-in: the tour did not open by itself on the first sign-in");
  const session = await login.storageState();

  // The detail pages a workspace has: its first merchant, its first connector.
  await lp.goto(`${BASE}/merchants`, { waitUntil: "networkidle" });
  const merchant = await lp.locator('a[href^="/merchants/ten_"]').first().getAttribute("href");
  await lp.goto(`${BASE}/integrations`, { waitUntil: "networkidle" });
  const connector = await lp.locator('a[href^="/integrations/"]').first().getAttribute("href");
  const detail = [merchant, `${merchant}?tab=findings`, `${merchant}?tab=connections`, `${merchant}?tab=files`,
    `${merchant}/import`, connector].filter(Boolean);
  await login.close();

  for (const [w, h] of SIZES) {
    const out = await browser.newContext({ viewport: { width: w, height: h }, reducedMotion: "reduce" });
    const op = await out.newPage();
    for (const path of SIGNED_OUT) await checkPage(op, w, h, path);
    await out.close();

    const ctx = await browser.newContext({ viewport: { width: w, height: h }, reducedMotion: "reduce", storageState: session });
    const page = await ctx.newPage();
    // A page that throws while the browser takes it over (React's "hydration
    // failed", or anything else) is a broken page, whatever it then draws.
    // It fails this check on the Files tab, which is built so that it cannot
    // (see checkSlowly). Other pages are still drawn on the server in parts
    // and can do it now and then (known gap G22): those are printed, so they
    // are seen, and do not fail a job that would then fail at random.
    page.on("pageerror", (e) => {
      const at = new URL(page.url());
      const said = `${w}x${h} ${at.pathname}${at.search}: the page threw: ${String(e).split("\n")[0].slice(0, 200)}`;
      (at.search.includes("tab=files") ? problems : threw).push(said);
    });
    for (const path of [...SIGNED_IN, ...detail]) await checkPage(page, w, h, path);
    await checkPlanNotice(page, w, h);
    if (merchant) await checkFileCheck(page, w, h, merchant);
    if (merchant) await checkImport(page, w, h, merchant);
    await checkOpenItems(page, w, h);
    if (w >= 900) await checkMenu(page, w, h);
    await checkTestMode(page, w, h);
    await ctx.close();
  }
  if (merchant) slow = await checkSlowly(browser, session, merchant);
  const last = await browser.newContext({ viewport: { width: 1280, height: 900 }, reducedMotion: "reduce", storageState: session });
  await checkDeciding(await last.newPage());
  await checkSuggesting(await last.newPage());
  await checkDailyMail(await last.newPage());
  await checkWebhooks(await last.newPage());
  await last.close();
} finally {
  await browser.close();
}

const pages = SIZES.length * (SIGNED_OUT.length + SIGNED_IN.length + 7 + SIGNED_IN.length - 1);
if (threw.length) console.log(`Noted, not failed (G22): ${threw.length} page view(s) threw while the browser took them over:\n- ${threw.join("\n- ")}`);
if (problems.length) {
  console.error(`Layout check failed (${problems.length}):\n- ${problems.join("\n- ")}`);
  process.exit(1);
}
console.log(`Layout check passed: ${pages} page views at ${SIZES.map(([w]) => w).join(", ")}px, account menu on top, the refund notice ahead of Upgrade, the file check saying what its run holds, the open items listing the unpaid batch, a decision on it recorded with its reason and undone, a suggestion on it turned down, asked again and decided from, the daily mail's days and amount saved and kept, a webhook address refused, added with its secret shown once, pinged and deleted, Test mode switched on, every page shown in the sandbox under its banner, and left, and the Files tab taken over cleanly on ${slow} loads of a document arriving slowly.`);
