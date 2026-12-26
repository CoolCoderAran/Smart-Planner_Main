/* Stored-XSS sweep (tests/e2e/test_stored_xss.py): every text a student, a synced calendar or the AI can store
 * holds markup, and each page and panel that shows it is opened. The text must be printed as text: no element is
 * ever created from it and no script runs.
 *   node tests/e2e/xss.e2e.js <base-url> <email> <password> <task-id>                                        */
const { open, check, drain, settled, finish } = require("./lib");
const [base, email, password, taskId] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: the XSS sweep hung"); process.exit(2); }, 150000).unref();

(async () => {
  const { page, problems, close } = await open(base, { width: 1440, height: 900 });
  const visit = async path => { await page.goto(base + path, { waitUntil: "load" }); await settled(page); };
  /** `shown` proves the panel really displayed the planted text, so a clean result is not an empty page. */
  const inert = async (name, shown = "body") => {
    await settled(page);
    const seen = await page.evaluate(sel => {
      const roots = [...document.querySelectorAll(sel)];
      const text = roots.map(r => r.innerText + [...r.querySelectorAll("input, textarea")].map(i => i.value).join(" ") +
                                  [...r.querySelectorAll("option")].map(o => o.textContent).join(" ")).join(" ");
      return { ran: window.__xss || 0, made: document.querySelectorAll("[data-xss]").length, text: text.includes("data-xss") };
    }, shown);
    check(`${name}: the planted text is displayed`, seen.text, `nothing planted is visible in ${shown}`);
    check(`${name}: no script ran and no element was created from it`, !seen.ran && !seen.made, JSON.stringify(seen));
    const p = drain(problems);
    check(`${name}: no console errors`, p.length === 0, p.join(" | "));
  };
  try {
    await page.goto(base + "/login");
    await page.fill("#email", email);
    await page.fill("#password", password);
    await Promise.all([page.waitForURL(/\/dashboard$/, { timeout: 20000 }), page.press("#password", "Enter")]);
    await inert("dashboard");

    await visit("/planner");
    await page.click('.pl-view[data-view="active"]');
    await page.waitForSelector("#plList .pl-row", { timeout: 10000 });
    await inert("planner list", "#plList");
    await page.locator(".pl-row .pl-title").first().click();
    await page.waitForSelector("#inspector .pl-insp-title", { timeout: 10000 });
    await inert("planner inspector", "#inspector");
    await page.keyboard.press("Escape");
    await inert("planner context rail", "#plCourseChips, #plRuleChips");

    await visit("/calendar");
    for (const view of ["week", "month", "agenda", "day"]) {
      await page.click(`.cal-views [data-view="${view}"]`);
      await page.waitForSelector("#calView [data-kind]", { timeout: 10000 });
      await inert(`calendar ${view} view`, "#calView");
    }
    await inert("calendar list and alerts", "#calList, #calAlerts");
    await page.click("#inspectorToggle");
    await inert("calendar sync history", "#inspSync");
    await page.click("#inspectorToggle");
    await page.click('.cal-views [data-view="agenda"]');
    for (const kind of ["event", "task"]) {
      await page.locator(`#calView [data-kind="${kind}"]`).first().dispatchEvent("click");
      await page.waitForSelector("#eventModal:not([hidden])", { timeout: 10000 });
      await inert(`calendar ${kind} editor`, "#eventModal");
      await page.keyboard.press("Escape");
      await page.waitForSelector("#eventModal", { state: "hidden" });
    }

    await visit(`/focus?task_id=${taskId}`);
    await page.waitForFunction(() => document.querySelector("#fxTitle")?.textContent.includes("data-xss"), null, { timeout: 10000 });
    await inert("focus session");

    await visit("/analytics");
    await inert("analytics");

    await visit("/ai");
    await page.waitForFunction(() => document.querySelector("#chatMessages")?.textContent.includes("data-xss"), null, { timeout: 10000 });
    await inert("AI conversation", "#chatMessages");
    await inert("AI task and schedule proposals", "body");
    for (const tab of ["rebalance", "history"]) {
      await page.click(`.intel-tab[data-tab="${tab}"]`);
      if (tab === "rebalance") {
        const done = page.waitForResponse(r => r.url().endsWith("/api/intelligence/rebalance"));
        await page.click("#rebalanceBtn");
        await done;
      } else {
        await page.waitForSelector("#revisionList > *", { timeout: 10000 });
      }
      await inert(`AI ${tab} panel`, `.intel-panel[data-panel="${tab}"]`);
    }

    await visit("/settings");
    await inert("settings");
  } catch (err) {
    check("the sweep ran to the end", false, err.stack || err);
  } finally {
    await close("xss");
    finish();
  }
})();
