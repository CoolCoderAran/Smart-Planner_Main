/* A new student's first visit in headless Chromium against a live Syllabix (tests/e2e/test_first_run.py):
 * sign up -> the welcome steps -> the sample semester and the tour -> every page has something to show, on a desktop and on a
 * phone -> a rescue plan -> "Clear sample data & start fresh" leaves only what the student added.
 *   node tests/e2e/first_run.e2e.js <base-url> <email> <password>                                         */
const { open, check, drain, api, overflowX, settled, finish } = require("./lib");
const [base, email, password] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: the first visit hung"); process.exit(2); }, 150000).unref();

(async () => {
  const { page, problems, close } = await open(base, { width: 1440, height: 900 });
  const clean = step => { const p = drain(problems); check(`${step}: no console errors, page errors or 5xx`, p.length === 0, p.join(" | ")); };
  const go = async path => { await page.goto(base + path); await settled(page); };
  const texts = selector => page.locator(selector).allInnerTexts();
  const some = (selector, n = 1) => page.waitForFunction(([s, n]) => document.querySelectorAll(s).length >= n, [selector, n], { timeout: 15000 });
  try {
    /* ---- the welcome steps, then the tour ---- */
    await page.goto(base + "/signup");
    await page.fill("#email", email);
    await page.fill("#password", password);
    await Promise.all([page.waitForURL(/\/dashboard$/, { timeout: 20000 }), page.press("#password", "Enter")]);
    await page.click('#onboarding [data-study-mode="balanced"]');
    await page.click('#onboarding [data-sample="semester"]');
    await Promise.all([page.waitForEvent("load"), page.click("#obFinish")]);
    await page.waitForSelector(".driver-popover");
    check("the sample semester starts the tour", /1 of 3/.test(await page.locator(".driver-popover").innerText()));
    for (const step of [2, 3]) {
      await page.click(".driver-popover-next-btn");
      await page.waitForFunction(n => document.querySelector(".driver-popover-progress-text")?.textContent === `${n} of 3`, step);
    }
    check("...which ends with a way to start fresh", await page.isVisible(".driver-popover .sp-tour-clear"));
    await page.keyboard.press("Escape");
    await page.waitForSelector(".driver-popover", { state: "detached" });
    check("a banner says that this is sample data", /sample data/i.test(await page.locator("#sampleBar").innerText()));
    clean("onboarding + tour");

    /* ---- something of the student's own, short enough to need care in the timeline ---- */
    const noon = await page.evaluate(() => { const d = new Date(Date.now() + 864e5); return new Intl.DateTimeFormat("sv-SE").format(d) + "T12:"; });
    const own = await api(page, "POST", "/api/calendar/events/add", { title: "Pick up the printouts", start_time: noon + "10", end_time: noon + "25" });
    check("the student adds an event", own.status === 201, JSON.stringify(own));

    /* ---- dashboard ---- */
    await go("/dashboard");
    const flat = [], days = await page.locator(".week-day").count();
    let blocks = 0, study = 0;
    for (let i = 0; i < days; i++) {
      await page.locator(".week-day").nth(i).click();
      const seen = await page.locator(".day-panel:not([hidden]) .tl-event").evaluateAll(all => all.map(e => {
        const box = e.getBoundingClientRect(), name = e.querySelector("strong").getBoundingClientRect();
        return { title: e.querySelector("strong").textContent, readable: name.height >= 14 && name.top >= box.top - 1 && name.bottom <= box.bottom + 1 };
      }));
      blocks += seen.length;
      study += seen.filter(e => e.title.startsWith("Study: ")).length;
      flat.push(...seen.filter(e => !e.readable).map(e => e.title));
    }
    await page.locator(".week-day").first().click();
    const first = await page.locator("#startWith").innerText();
    check("one task to start with, and why", /^Start with this\n+\S.*\n+(Was due|Due|Planned for|Needed for) .* · \d+ min\n+Start$/.test(first.trim()), first);      // (which one depends on the hour)
    check("the week is full of classes and study blocks", days === 7 && blocks >= 20 && study >= 2, `${days} days, ${blocks} events, ${study} study blocks`);
    check("every block in the timeline shows its name, however short it is", flat.length === 0, flat.join(", "));
    clean("dashboard");

    /* ---- Planner ---- */
    await go("/planner");
    await page.waitForSelector("#plRisk button", { timeout: 15000 });
    const calm = await page.locator("#plRisk").innerText();
    check("the planner says calmly that the week is full", /This week is fuller than it fits/.test(calm) && /Rescue my week/.test(calm) && !/at risk|overdue/i.test(calm), calm);
    await page.click("#plRisk summary");
    const risk = await page.locator("#plRisk").innerText();
    check("...and has the reasons for whoever asks", /\d deadlines at risk/.test(risk) && /\d bottlenecks/.test(risk) && /Research paper/.test(risk) && /Return library book: was due Yesterday/.test(risk), risk);
    await some("#plRuleChips .pl-rulerow", 3);
    check("three rules are active", (await texts("#plRuleChips .pl-rule-name")).sort().join() === "friday-evenings-off,no-late-calculus,p1-in-my-best-hours" &&
          (await page.locator('#plRuleChips .pl-switch[aria-checked="true"]').count()) === 3);
    await page.click('.pl-view[data-view="blocked"]');
    const waiting = await texts("#plList .pl-row");
    check("steps that wait for others are listed as blocked", waiting.length === 9 && waiting.some(t => /first draft/.test(t)), waiting.length);
    await page.click(".pl-rescue-btn");
    await page.waitForSelector("#plRescue .pl-plan", { timeout: 20000 });
    const plans = await texts("#plRescue .pl-plan-metrics");
    check("Rescue my week has three different answers", plans.length === 3 && new Set(plans).size === 3, plans.join(" / "));
    const applied = page.waitForResponse(r => r.url().endsWith("/api/rescue/apply"));
    await page.locator("#plRescue .pl-plan button.btn-primary").nth(1).click();
    check("one of them is applied", (await applied).status() === 200);
    await page.waitForSelector("#plRescue", { state: "hidden" });
    clean("planner");

    /* ---- Focus Mode, Analytics, Calendar ---- */
    await go("/focus");
    await some("#fxQueueList .fx-qitem");
    check("Focus Mode suggests the next study blocks", (await page.locator("#fxQueueList .fx-qlabel.is-mcts").count()) >= 1);
    await go("/analytics");
    await some("#anRetList .an-ret-row", 3);
    check("Analytics: hours, a streak and the best time of day", /[1-9]/.test(await page.locator("#kpiFocus").innerText()) &&
          /2[78] days/.test(await page.locator("#kpiStreak").innerText()) && /4–6 PM/.test(await page.locator("#anPeak").innerText()),
          (await texts("#kpiFocus, #kpiStreak, #anPeak")).join(" / "));
    const pace = (await texts("#anCal .an-cal-row")).map(t => t.replace(/\s+/g, " "));
    check("...the pace of five courses", pace.length === 5 && pace.every(t => /\d×.* est .* actual/.test(t)), pace.join(" / "));
    const week = await page.locator("#anWeek").getAttribute("aria-label");
    check("...and how long each of the last 7 days was", (await page.locator("#anWeek .an-wday").count()) === 7 && /^Focus per day: \w+day (\d+ min|\dh)/.test(week) && /a day$/.test(await page.locator("#anWeekMeta").innerText()), week);
    check("...three exams with their retention", (await texts("#anRetList .an-ret-val")).every(t => /^\d\d%$/.test(t)));
    await go("/calendar");
    check("the calendar has the week in it", (await page.locator("text=AP Chemistry (class)").count()) + (await page.locator("text=Library study block").count()) >= 2);
    clean("focus, analytics + calendar");

    /* ---- the same on a phone ---- */
    await page.setViewportSize({ width: 390, height: 844 });
    for (const path of ["/dashboard", "/planner", "/calendar", "/focus", "/analytics", "/ai"]) {
      await go(path);
      const over = await overflowX(page);
      check(`${path} fits a phone`, over <= 1, over + "px too wide");
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    clean("phone");

    /* ---- start fresh ---- */
    await go("/dashboard");
    await Promise.all([page.waitForEvent("load"), page.click("#sampleClear")]);
    await settled(page);
    check("the banner is gone", (await page.locator("#sampleBar").count()) === 0);
    check("...and so is every event but the student's own", (await page.locator(".tl-event strong").evaluateAll(all => all.map(e => e.textContent))).join() === "Pick up the printouts");
    await go("/planner");
    for (const view of ["active", "completed"]) {
      await page.click(`.pl-view[data-view="${view}"]`);
      check(`no task is left under "${view}"`, (await page.locator("#plList .pl-row").count()) === 0);
    }
    check("the empty planner has one next step", /Your plan starts with one task/.test(await page.locator("#plList .pl-empty").innerText()));
    await page.click("#plList .pl-empty button");
    check("...an example in the bar, read out but not added", /P?30 min/.test(await page.locator("#plChips").innerText()) && (await page.locator("#plInput").evaluate(i => i === document.activeElement && i.value.length > 0)));
    check("no rule and no warning either", (await page.locator("#plRuleChips .pl-rulerow").count()) === 0 && !(await page.isVisible("#plRisk")));
    await go("/analytics");
    check("...with one line and one button", (await page.locator("#anStarter p").innerText()).length < 80 && (await page.locator("#anStarter a").count()) === 1 && await page.isVisible("#anStarter"));
    check("...no bars yet", (await page.locator("#anWeek .an-wmin").allInnerTexts()).join() === "0,0,0,0,0,0,0" && (await page.locator("#anWeekMeta").innerText()) === "Nothing yet");
    check("Analytics starts at zero", !(await page.isVisible("#anRetention")) && !/[1-9]/.test(await page.locator("#kpiFocus").innerText()));
    await go("/focus");
    check("Focus Mode offers a free session or a first task", /No tasks yet\. Press Start focus/.test(await page.locator("#fxQueueList").innerText()) && (await page.locator('#fxQueueList a[href="/planner"]').count()) === 1);
    clean("start fresh");
  } catch (err) {
    check("the first visit ran to the end", false, err.stack || err);
  } finally {
    await close("first_run");
    finish();
  }
})();
