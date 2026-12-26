/* The Analytics page in headless Chromium against a live Syllabix (tests/e2e/test_analytics_browser.py): both columns end at the same
 * height, whatever an account has in it, and "What's coming up" leads on: to a plan, to a focus session, to the first task.
 *   node tests/e2e/analytics.e2e.js <base-url> <password> <email of an empty account> <email of one with an essay and a worksheet> */
const { open, check, drain, settled, overflowX, finish } = require("./lib");
const [base, password, empty, busy] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: Analytics hung"); process.exit(2); }, 100000).unref();

(async () => {
  let name = "analytics_empty", close = async () => {};
  const enter = async (email, viewport) => {
    const opened = await open(base, viewport), { page } = opened;
    close = opened.close;
    await page.goto(base + "/login");
    await page.fill("#email", email);
    await page.fill("#password", password);
    await Promise.all([page.waitForURL(/\/dashboard$/, { timeout: 20000 }), page.press("#password", "Enter")]);
    const see = async () => { await page.goto(base + "/analytics"); await page.waitForFunction(() => document.querySelector("#anStepsText").textContent && document.querySelector(".an-badge")); await settled(page); };
    await see();
    return { ...opened, see };
  };
  const ends = page => page.evaluate(() => { window.scrollTo(0, document.body.scrollHeight); return [".an-center", "#anSide"].map(s => Math.round(document.querySelector(s).getBoundingClientRect().bottom)); });
  const level = async (page, what) => { const [center, side] = await ends(page); check(what, Math.abs(center - side) <= 1, center + " " + side); };
  try {
    /* ---- nothing in it yet ---- */
    let { page, problems, see } = await enter(empty, { width: 1440, height: 900 });
    check("an empty account sees how to begin", await page.isVisible("#anSteps") && !(await page.isVisible("#anWeek")) && !(await page.isVisible("#anAheadFoot")));
    await level(page, "...and no hole under the charts");
    const steps = await page.locator(".an-step").evaluateAll(all => all.map(a => a.getAttribute("href")));
    for (const href of steps) { const res = await page.goto(base + href); check("a first step leads somewhere: " + href, res.status() === 200); }
    if (steps.includes("/ai#syllabus")) {
      await page.goto(base + "/ai#syllabus"); await settled(page);
      check("...the syllabus import is open there", await page.isVisible("#syllabusFile, #syllabusFileLabel"));
    }
    drain(problems).forEach(p => check("no problems", false, p));
    await close(name);

    /* ---- two things are due ---- */
    name = "analytics_busy";
    ({ page, problems, see } = await enter(busy, { width: 1440, height: 900 }));
    const text = id => page.locator(id).innerText();
    check("it says how much work is due", (await text("#anAheadMeta")) === "Next 7 days · 2 tasks · 2 h 45 min of work", await text("#anAheadMeta"));
    check("...and that none of it is planned", (await text("#anAheadText")) === "2 h 45 min isn’t planned yet." && !(await page.isVisible("#anRescue")), await text("#anAheadText"));
    await level(page, "both columns end at the same height");
    const bars = () => page.locator(".an-day-fill").evaluateAll(all => all.filter(b => b.getBoundingClientRect().height > 1).length);
    check("no bar before there is a plan", (await bars()) === 0);
    await page.click("#anRebalance");
    await page.waitForFunction(() => /planned before/.test(document.querySelector("#anAheadText").textContent), null, { timeout: 20000 }).catch(() => null);
    check("Rebalance week plans it, right here", (await text("#anAheadText")) === "All of it is planned before it’s due." && !(await page.isVisible("#anRebalance")) && (await bars()) > 0, await text("#anAheadText"));
    check("...every task says so", (await page.locator(".an-due .an-ret-next").allInnerTexts()).every(t => /all planned$/.test(t)));
    await level(page, "...and the columns still end at the same height");
    await page.locator(".toast-action", { hasText: "Undo" }).click();
    await page.waitForFunction(() => /isn’t planned/.test(document.querySelector("#anAheadText").textContent), null, { timeout: 10000 }).catch(() => null);
    check("Undo takes the plan back", (await bars()) === 0 && await page.isVisible("#anRebalance"), await text("#anAheadText"));
    for (const [width, height] of [[1920, 950], [1181, 700], [768, 1024], [390, 760], [320, 640]]) {
      await page.setViewportSize({ width, height }); await see();
      const cut = await page.locator(".an-ahead *").evaluateAll(all => all.filter(e => e.checkVisibility() && e.scrollWidth > e.clientWidth + 1 && !["inline", "contents"].includes(getComputedStyle(e).display) && getComputedStyle(e).textOverflow !== "ellipsis").map(e => e.className));
      check(`${width} pixels: nothing is cut off or too wide`, !cut.length && (await overflowX(page)) <= 0, cut.join());
      if (width > 1180) await level(page, `${width} pixels: level`);
    }
    await page.getByRole("link", { name: "Start focus: Essay" }).click();
    await page.waitForURL(/\/focus/);
    await settled(page);
    check("the play button starts with that task", /Essay/.test(await page.locator("main").innerText()));
    drain(problems).forEach(p => check("no problems", false, p));
  } catch (err) {
    check("Analytics ran to the end", false, err.stack || err);
  } finally {
    await close(name);
    finish();
  }
})();
