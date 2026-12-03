// The tour and Get started (app/_components/tour.tsx, welcome.tsx, ways-in.tsx,
// app/start/page.tsx), in a browser, at a wide monitor, a laptop, a small
// laptop and a phone:
//   1. signing in lands on Overview with the tour open by itself; another
//      page opened first does not open it, and Overview does, over the
//      welcome card with the three ways to use Okwan, the live one marked as
//      where the page is;
//   2. the tour takes focus, and every step's card is wholly on screen and
//      clear of the control it lights; a step about a sidebar row lights
//      that row on a wide screen and, on a phone, the menu button, and says
//      the row is behind it;
//   3. the arrow keys move between steps, Escape closes it, and closed it
//      stays closed: the welcome card is gone, and neither it nor the tour
//      comes back after a reload;
//   4. it starts again from the account menu (the phone's menu on a phone)
//      and from search, and Finish closes it;
//   5. Get started lists the three ways, starts the tour, and its questions
//      open;
// and once, at a laptop's size, the same in Test mode: switched on from Get
// started, the tour does not open by itself, the welcome card says Test mode
// is where the page is and starts the tour, which says so too, and the
// banner takes the page back to live.
// Any failure exits 1, with a screenshot in OUT.
//
//   BASE=http://localhost:3000 UI_CHECK_EMAIL=… UI_CHECK_PASSWORD=… node scripts/tour-check.mjs
import { mkdirSync } from "node:fs";
import { createRequire } from "node:module";

const { chromium } = createRequire(import.meta.url)("playwright");

const BASE = process.env.BASE ?? "http://localhost:3000";
const EMAIL = process.env.UI_CHECK_EMAIL ?? "layout@okwan.test";
const PASSWORD = process.env.UI_CHECK_PASSWORD;
const OUT = process.env.OUT ?? "tour-check";
const SHOTS = process.env.SHOTS === "1";
if (!PASSWORD) throw new Error("UI_CHECK_PASSWORD is not set");
mkdirSync(OUT, { recursive: true });

const SIZES = [[1670, 941], [1366, 768], [1024, 768], [390, 844]];
/** The steps that light a sidebar row, by the row's mark. */
const ROWS = {
  "Overview: the answer first": "nav-overview",
  "Get started: demo, sandbox or live": "nav-start",
  "Merchants: one for each business you serve": "nav-merchants",
  "Findings: what each check found": "nav-findings",
  "Open items: what still needs a person": "nav-open",
  "Integrations: the systems Okwan reads": "nav-integrations",
  "Agents: Okwan in your own tools": "nav-agents",
};

const problems = [];
const shot = (page, name) => page.screenshot({ path: `${OUT}/${name.replace(/[^a-z0-9]+/gi, "_")}.png` }).catch(() => {});
const note = async (page, where, what) => {
  problems.push(`${where}: ${what}`);
  await shot(page, `FAIL ${where}`);
};

const dialog = (page) => page.getByRole("dialog", { name: /./ }).filter({ has: page.locator("#tour-title") });

/** Where the open step's card and lit control are, and what it says. */
async function readStep(page) {
  return page.evaluate(() => {
    const card = document.querySelector("#tour-title")?.closest("[role=dialog]");
    const hole = document.querySelector("[data-tour-hole]");
    const box = (el) => {
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return { top: r.top, left: r.left, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
    };
    const lit = (() => {
      if (!hole) return null;
      const h = hole.getBoundingClientRect();
      const x = h.left + h.width / 2;
      const y = h.top + h.height / 2;
      // The control under the middle of the lit hole, if the hole is over one.
      for (const el of document.querySelectorAll("[data-tour]")) {
        const r = el.getBoundingClientRect();
        if (r.width && r.height && x >= r.left && x <= r.right && y >= r.top && y <= r.bottom) return el.getAttribute("data-tour");
      }
      return null;
    })();
    return {
      title: document.querySelector("#tour-title")?.textContent ?? "",
      count: card?.querySelector("p")?.textContent ?? "",
      body: document.querySelector("#tour-body")?.textContent ?? "",
      card: box(card),
      hole: box(hole),
      lit,
      focusInside: Boolean(card && card.contains(document.activeElement)),
      vw: document.documentElement.clientWidth,
      vh: window.innerHeight,
    };
  });
}

async function walk(page, w, h, label) {
  const seen = [];
  for (let n = 0; n < 20; n++) {
    await page.waitForTimeout(120);
    const s = await readStep(page);
    const where = `${w}x${h} ${label} step "${s.title}"`;
    if (SHOTS) await shot(page, `${w}x${h} ${label} ${String(n + 1).padStart(2, "0")} ${s.title}`);
    seen.push(s.title);
    if (!s.card) return note(page, where, "the card is not drawn");
    if (!s.focusInside) await note(page, where, "focus is not in the tour");
    const c = s.card;
    if (c.top < 0 || c.left < 0 || c.right > s.vw + 0.5 || c.bottom > s.vh + 0.5) {
      await note(page, where, `the card is not wholly on screen (${JSON.stringify(c)} in ${s.vw}x${s.vh})`);
    }
    if (s.hole) {
      const x = Math.min(c.right, s.hole.right) - Math.max(c.left, s.hole.left);
      const y = Math.min(c.bottom, s.hole.bottom) - Math.max(c.top, s.hole.top);
      if (x > 2 && y > 2) await note(page, where, "the card covers the control it lights");
    }
    const row = ROWS[s.title];
    if (row) {
      const want = w >= 900 ? row : "menu";
      if (s.lit !== want) await note(page, where, `it lights ${s.lit ?? "nothing"}, not ${want}`);
      const says = s.body.includes("in the menu, behind this button");
      if (says !== (w < 900)) await note(page, where, `it ${says ? "says" : "does not say"} the row is in the menu`);
    }
    if (s.title === "Lost? Ask Okwan" && s.lit !== "ask") await note(page, where, `it lights ${s.lit ?? "nothing"}, not Ask Okwan`);
    if ((s.title === "Try it safely first" || s.title === "You're in Test mode") && s.lit !== (w >= 900 ? "account" : "menu")) {
      await note(page, where, `it lights ${s.lit ?? "nothing"}, not the account menu`);
    }
    const next = dialog(page).getByRole("button", { name: /^(Show me around|Next|Finish)$/ });
    const name = (await next.textContent())?.trim();
    if (name === "Finish") return seen;
    await next.click();
  }
  await note(page, `${w}x${h} ${label}`, "the tour never reaches Finish");
  return seen;
}

/** Whether the tour is open, given the page time to open it by itself. */
async function opened(page) {
  await page.waitForLoadState("networkidle");
  await page.waitForTimeout(800);
  return (await dialog(page).count()) > 0;
}

/** Signs in through the form and lands on Overview with the tour open by
 *  itself. Its session is kept before the tour is closed, so each size
 *  below starts as a first sign-in too. */
async function signIn(browser) {
  const ctx = await browser.newContext();
  const p = await ctx.newPage();
  await p.goto(`${BASE}/signup?mode=signin`, { waitUntil: "networkidle" });
  await p.fill("input[name=email]", EMAIL);
  await p.fill("input[name=password]", PASSWORD);
  await p.locator("form button[type=submit]").click();
  await p.waitForURL(/\/overview/, { timeout: 20000 });
  if (!(await dialog(p).waitFor({ timeout: 10000 }).then(() => true, () => false))) await note(p, "sign-in", "the tour did not open by itself on the first sign-in");
  const session = await ctx.storageState();
  await ctx.close();
  return session;
}

async function checkSize(browser, session, w, h) {
  const ctx = await browser.newContext({ viewport: { width: w, height: h }, reducedMotion: "reduce", storageState: session });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => problems.push(`${w}x${h} ${page.url()}: the page threw: ${String(e).split("\n")[0].slice(0, 200)}`));
  const at = `${w}x${h}`;

  // 1. Not over another page; on Overview by itself, over the welcome card.
  await page.goto(`${BASE}/start`, { waitUntil: "networkidle" });
  if (await opened(page)) {
    await note(page, `${at} /start`, "the tour opened by itself over Get started");
    await page.keyboard.press("Escape");
    return;
  }
  await page.goto(`${BASE}/overview`, { waitUntil: "networkidle" });
  if (!(await dialog(page).waitFor({ timeout: 10000 }).then(() => true, () => false))) return note(page, `${at} /overview`, "the tour did not open by itself");
  const welcome = page.getByRole("region", { name: "Welcome to Okwan" });
  if (!(await welcome.count())) return note(page, `${at} /overview`, "no welcome card");
  if (SHOTS) await shot(page, `${at} 00 overview welcome`);
  const ways = welcome.getByRole("list", { name: "Ways to use Okwan" }).locator(":scope > li");
  if ((await ways.count()) !== 3) await note(page, `${at} /overview`, `the welcome card lists ${await ways.count()} ways, not 3`);
  const here = await welcome.locator("li", { hasText: "You're here" }).locator("h3").allTextContents();
  if (here.join() !== "Your merchants") await note(page, `${at} /overview`, `"You're here" marks ${JSON.stringify(here)}, not the live way`);

  // 2. Every step.
  const titles = await walk(page, w, h, "on the first sign-in");
  if (titles && titles[0] !== "Welcome to Okwan") await note(page, `${at} tour`, `it starts at "${titles[0]}"`);
  if (titles && titles.length !== 11) await note(page, `${at} tour`, `it has ${titles.length} steps, not 11`);

  // 3. The arrow keys, then Escape: closed, and the welcome card goes for good.
  await dialog(page).getByRole("button", { name: "Back" }).click();
  const before = (await readStep(page)).title;
  await page.keyboard.press("ArrowRight");
  const after = (await readStep(page)).title;
  await page.keyboard.press("ArrowLeft");
  const back = (await readStep(page)).title;
  if (after === before || back !== before) await note(page, `${at} tour`, `the arrow keys went "${before}" → "${after}" → "${back}"`);
  await page.keyboard.press("Escape");
  if (await dialog(page).count()) await note(page, `${at} tour`, "Escape did not close it");
  if (await welcome.count()) await note(page, `${at} /overview`, "the welcome card stayed after the tour was closed");
  await page.reload({ waitUntil: "networkidle" });
  if (await opened(page)) {
    await note(page, `${at} /overview`, "the tour opened by itself again after it was closed");
    await page.keyboard.press("Escape");
  }
  if (await welcome.count()) await note(page, `${at} /overview`, "the welcome card came back after a reload");

  // 4. Again from the account menu (the phone's menu), then from search, to Finish.
  if (w >= 900) {
    await page.locator('button[aria-haspopup="menu"]:visible').first().click();
    await page.getByRole("menuitem", { name: "Take the tour" }).click();
  } else {
    await page.getByRole("button", { name: /^Open menu/ }).click();
    await page.getByRole("button", { name: "Take the tour" }).click();
  }
  if (!(await dialog(page).waitFor({ timeout: 5000 }).then(() => true, () => false))) {
    await note(page, `${at} menu`, "Take the tour in the menu opened nothing");
  } else {
    await walk(page, w, h, "from the menu");
    await dialog(page).getByRole("button", { name: "Finish" }).click();
    if (await dialog(page).count()) await note(page, `${at} tour`, "Finish did not close it");
  }
  await page.keyboard.press("Control+k");
  await page.getByRole("combobox", { name: "Search" }).fill("tour");
  await page.keyboard.press("Enter");
  if (!(await dialog(page).waitFor({ timeout: 5000 }).then(() => true, () => false))) await note(page, `${at} search`, "Take the tour in search opened nothing");
  else await page.keyboard.press("Escape");

  // 5. Get started.
  await page.goto(`${BASE}/start`, { waitUntil: "networkidle" });
  if (SHOTS) await page.screenshot({ path: `${OUT}/${at}_start.png`, fullPage: true });
  const list = page.locator("#main").getByRole("list", { name: "Ways to use Okwan" }).locator(":scope > li");
  if ((await list.count()) !== 3) await note(page, `${at} /start`, `it lists ${await list.count()} ways, not 3`);
  for (const id of ["sample-check", "test-mode", "live"]) {
    if (!(await page.locator(`#${id}`).count())) await note(page, `${at} /start`, `no #${id} to link to`);
  }
  const q = page.locator("#main details").first();
  await q.locator("summary").click();
  if (!(await q.evaluate((d) => d.open))) await note(page, `${at} /start`, "a question does not open");
  await page.locator("#main").getByRole("button", { name: "Start the tour" }).click();
  if (!(await dialog(page).waitFor({ timeout: 5000 }).then(() => true, () => false))) await note(page, `${at} /start`, "Start the tour opened nothing");
  else await page.keyboard.press("Escape");
  await ctx.close();
}

async function checkTestMode(browser, session) {
  const [w, h] = [1366, 768];
  const at = `${w}x${h} Test mode`;
  const ctx = await browser.newContext({ viewport: { width: w, height: h }, reducedMotion: "reduce", storageState: session });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/start`, { waitUntil: "networkidle" });
  await page.locator("#test-mode").getByRole("button", { name: "Switch to Test mode" }).click();
  const banner = page.getByRole("region", { name: "Test mode" });
  if (!(await banner.waitFor({ timeout: 20000 }).then(() => true, () => false))) return note(page, at, "Switch to Test mode on Get started did not switch");
  if (await opened(page)) {
    await note(page, at, "the tour opened by itself in Test mode");
    await page.keyboard.press("Escape");
  }
  const welcome = page.getByRole("region", { name: "Welcome to Okwan" });
  if (await welcome.waitFor({ timeout: 10000 }).then(() => true, () => false)) {
    const here = await welcome.locator("li", { hasText: "You're here" }).locator("h3").allTextContents();
    if (here.join() !== "Test mode") await note(page, at, `"You're here" marks ${JSON.stringify(here)}, not Test mode`);
    if (SHOTS) await shot(page, `${at} overview welcome`);
    await welcome.getByRole("button", { name: "Take the tour" }).click();
    const titles = await walk(page, w, h, "in Test mode");
    if (titles && !titles.includes("You're in Test mode")) await note(page, at, "the tour does not say the page is in Test mode");
    await dialog(page).getByRole("button", { name: "Finish" }).click();
  } else {
    await note(page, at, "no welcome card in Test mode");
  }
  if (!(await page.locator("aside span", { hasText: /^Test mode$/ }).first().isVisible())) await note(page, at, "the sidebar does not say Test mode");
  // Leaving loads Overview again, which the page is already on: wait for
  // the banner to go rather than for the address.
  await banner.getByRole("button", { name: "Leave Test mode" }).click();
  if (!(await banner.waitFor({ state: "detached", timeout: 20000 }).then(() => true, () => false))) {
    await note(page, at, "leaving Test mode left the banner");
  }
  await ctx.close();
}

const browser = await chromium.launch();
try {
  const session = await signIn(browser);
  for (const [w, h] of SIZES) await checkSize(browser, session, w, h);
  await checkTestMode(browser, session);
} finally {
  await browser.close();
}

if (problems.length) {
  console.error(`The tour check found ${problems.length} problem(s):`);
  for (const p of problems) console.error(`  - ${p}`);
  process.exit(1);
}
console.log(`The tour check passed at ${SIZES.length} sizes and in Test mode.`);
