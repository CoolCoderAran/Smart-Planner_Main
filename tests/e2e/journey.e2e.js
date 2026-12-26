/* The whole student journey in headless Chromium against a live Syllabix (tests/e2e/test_browser_journey.py):
 * sign up -> onboarding -> Planner NLP quick-add + /rule -> view tabs -> course filter + Lisp toggle ->
 * slide-over inspector (row click, Esc, click outside) -> hover Start focus -> Focus session + FSRS check-in
 * -> Rescue my week -> Syllabix AI and "Clear chat history" -> Analytics (heatmap, energy chart, badges), with zero
 * console errors throughout.
 *   node tests/e2e/journey.e2e.js <base-url> <email> <password>                                          */
const { open, check, drain, api, finish } = require("./lib");
const [base, email, password] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: the journey hung"); process.exit(2); }, 240000).unref();

(async () => {
  const { page, problems, close } = await open(base, { width: 1440, height: 900 });
  const clean = step => { const p = drain(problems); check(`${step}: no console errors, page errors or 5xx`, p.length === 0, p.join(" | ")); };
  const rowFor = title => page.locator(".pl-row", { hasText: title }).first();
  const quickAdd = async text => {
    await page.fill("#plInput", text);
    const done = page.waitForResponse(r => r.url().endsWith("/planner/quick-add") && r.request().method() === "POST");
    await page.press("#plInput", "Enter");
    return (await done).status();
  };
  try {
    /* ---- sign up + onboarding ---- */
    await page.goto(base + "/signup");
    await page.fill("#email", email);
    await page.fill("#password", password);
    await Promise.all([page.waitForURL(/\/dashboard$/, { timeout: 20000 }), page.press("#password", "Enter")]);
    check("sign up lands on the dashboard", page.url().endsWith("/dashboard"));
    check("the onboarding walk-in modal is shown", await page.isVisible("#onboarding"));
    await Promise.all([page.waitForEvent("load"), page.click("#obSkip")]);
    await page.waitForLoadState("networkidle");
    check("skipping onboarding leaves a clean workspace", !(await page.isVisible("#onboarding")) && !(await page.isVisible("#sampleBar")));
    clean("sign up + onboarding");

    /* ---- Planner: NLP quick-add ---- */
    await page.goto(base + "/planner");
    await page.waitForSelector("#plList");
    await page.fill("#plInput", "Calc problem set fri 5pm p1 45m");
    await page.waitForSelector("#plChips .pl-chip, #plChips [class*='chip']", { timeout: 5000 }).catch(() => null);
    const chips = await page.locator("#plChips").innerText();
    check("typing shows the parsed chips live (priority, time, duration)", /P1|p1|High/i.test(chips) && /5(:00)?\s?PM|17:00/i.test(chips) && /45/.test(chips), chips);
    let code = await (async () => {
      const done = page.waitForResponse(r => r.url().endsWith("/planner/quick-add") && r.request().method() === "POST");
      await page.press("#plInput", "Enter");
      return (await done).status();
    })();
    check("Enter saves the parsed task", code === 201, code);
    check("quick-add for a memory-style task", await quickAdd("Bio quiz flashcards tomorrow 30m p1") === 201);
    check("quick-add for an 8h crunch task", await quickAdd("Problem set A tomorrow 8h p1") === 201);
    check("quick-add for a second 8h crunch task", await quickAdd("Problem set B tomorrow 8h p1") === 201);
    await page.click('.pl-view[data-view="active"]');
    await page.waitForSelector('.pl-view[data-view="active"][aria-selected="true"]');
    for (const title of ["Calc problem set", "Bio quiz flashcards", "Problem set A", "Problem set B"]) {
      check(`"${title}" is listed with a clean title`, await rowFor(title).waitFor({ timeout: 15000 }).then(() => true, () => false));
    }

    /* ---- /rule -> a rule, saved, switched off and on in the side bar ---- */
    await page.fill("#plInput", "/rule no math after 7pm");
    await page.press("#plInput", "Enter");
    await page.waitForSelector("#plRuleBox .pl-rulecard", { timeout: 10000 });
    check("/rule turns the sentence into a rule, in words", /No math after 7 PM/.test(await page.locator("#plRuleBox").innerText()) && !/defrule/.test(await page.locator("#plRuleBox").innerText()));
    const ruleBox = (await page.locator("#plRuleBox").innerText()).split("\n").filter(Boolean);
    check("...and nothing else stands in the box", ruleBox.slice(-3).join("|") === "Show the code|Save rule|Close", ruleBox);
    await page.click("#plRuleBox .pl-code summary");
    check("...the code is there for those who want it", /defrule no-late-math/.test(await page.locator("#plRuleBox").innerText()));
    await page.click("#plRuleBox .pl-rulecard button.btn-primary");
    await page.waitForSelector("#plRuleChips .pl-rulerow", { timeout: 10000 });
    const sw = page.locator("#plRuleChips .pl-switch").first();
    check("the saved rule appears in the side bar, switched on", (await sw.getAttribute("aria-checked")) === "true" && /^No math after 7 PM/.test(await page.locator("#plRuleChips .pl-rule-name").innerText()));
    await sw.click();
    await page.waitForFunction(() => document.querySelector("#plRuleChips .pl-switch")?.getAttribute("aria-checked") === "false");
    check("its switch turns the rule off", (await page.locator("#plRuleChips .pl-switch").first().getAttribute("aria-checked")) === "false");
    await page.locator("#plRuleChips .pl-switch").first().click();
    await page.waitForFunction(() => document.querySelector("#plRuleChips .pl-switch")?.getAttribute("aria-checked") === "true");
    check("...and back on", true);
    clean("quick-add + rules");

    /* ---- view tabs ---- */
    for (const [view, label] of [["today", "Today"], ["next7", "Next 7 days"], ["blocked", "Blocked"], ["active", "All active"], ["completed", "Completed"]]) {
      await page.click(`.pl-view[data-view="${view}"]`);
      const selected = await page.getAttribute(`.pl-view[data-view="${view}"]`, "aria-selected");
      check(`the "${label}" tab switches the view`, selected === "true" && (await page.locator("#plViewTitle").innerText()).length > 0);
    }
    await page.click('.pl-view[data-view="active"]');

    /* ---- context rail: course filter ---- */
    const course = page.locator('#plCourseChips .pl-fchip[data-filter="course"]').first();
    if (await course.count()) {
      await course.click();
      check("a course chip filters the list", (await course.getAttribute("aria-pressed")) === "true");
      await course.click();
      check("...and clicking it again clears the filter", (await course.getAttribute("aria-pressed")) === "false");
    } else {
      check("the courses module lists the student's courses", false, await page.locator("#plCourseChips").innerText());
    }

    /* ---- slide-over TASK DETAILS inspector ---- */
    const ws = page.locator("#workspace");
    await rowFor("Calc problem set").locator(".pl-title").click();
    await page.waitForFunction(() => document.querySelector("#workspace").getAttribute("data-inspector") === "open");
    await page.waitForSelector("#inspector .pl-insp-title", { timeout: 10000 }).catch(() => null);
    const inspected = await page.locator("#inspector .pl-insp-title").inputValue().catch(() => "");
    check("clicking a row opens the TASK DETAILS slide-over on that task", (await ws.getAttribute("data-inspector")) === "open" &&
          inspected === "Calc problem set", inspected);
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => document.querySelector("#workspace").getAttribute("data-inspector") !== "open");
    check("Esc closes it", (await ws.getAttribute("data-inspector")) !== "open");
    await rowFor("Calc problem set").click();
    await page.waitForFunction(() => document.querySelector("#workspace").getAttribute("data-inspector") === "open");
    await page.mouse.click(720, 40);                                            // the page header, outside the drawer
    await page.waitForFunction(() => document.querySelector("#workspace").getAttribute("data-inspector") !== "open");
    check("a click outside closes it", (await ws.getAttribute("data-inspector")) !== "open");
    clean("views, filters + inspector");

    /* ---- a slow connection: Enter pressed twice, the next text typed before the first is saved ---- */
    const slowly = async (url, act, reply) => {
      let posts = 0, release;
      const held = new Promise(go => { release = go; });
      await page.route(url, async route => { posts++; await held; await (reply ? route.fulfill(reply) : route.continue()); });
      const saved = page.waitForResponse(url);
      await act();
      release();
      await saved;
      await page.unroute(url);
      return posts;
    };
    let posts = await slowly("**/planner/quick-add", async () => {
      await page.fill("#plInput", "Slow upload in 5 days 20m p3");
      await page.press("#plInput", "Enter");
      await page.press("#plInput", "Enter");
      await page.fill("#plInput", "Buy pap");
    });
    await page.waitForFunction(() => /^Added “Slow upload”/.test(document.querySelector("#plStatus").textContent));
    check("Enter pressed twice adds one task", posts === 1, posts);
    check("what was typed meanwhile is still there", (await page.inputValue("#plInput")) === "Buy pap", await page.inputValue("#plInput"));
    await page.press("#plInput", "Escape");
    await rowFor("Slow upload").locator(".pl-title").click();
    const subtask = page.getByPlaceholder("Add a subtask and press Enter"), subtasks = page.locator("#inspector .pl-subs li");
    posts = await slowly("**/planner/subtask/add", async () => {
      await subtask.fill("Find the file");
      await subtask.press("Enter");
      await subtask.press("Enter");
    });
    await subtasks.first().waitFor();
    check("...and one subtask", posts === 1 && (await subtasks.count()) === 1, posts);
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => document.querySelector("#workspace").getAttribute("data-inspector") !== "open");
    clean("slow connection");

    /* ---- several tasks at once ---- */
    check("the planner shows today's date", /^\w+day, \w+ \d{1,2}$/.test(await page.locator("#current-date").innerText()));
    check("two tasks for the batch bar", await quickAdd("Old worksheet in 5 days 20m p3") === 201 && await quickAdd("Spare reading in 5 days 20m p3") === 201);
    const bar = page.locator("#batchBar"), selected = () => page.locator("#selectedCount").innerText();
    // Rows show their tick box and "Start focus" only under the mouse. A notice that arrives late moves the rows: then point again.
    const pointAndUse = async (title, selector, action) => {
      for (const end = Date.now() + 20000; ;) {
        await rowFor(title).hover();
        try { return await rowFor(title).locator(selector)[action]({ timeout: 1000, noWaitAfter: true }); } catch (e) { if (Date.now() > end) throw e; }
      }
    };
    const tick = title => pointAndUse(title, ".pl-select", "check");
    let asked = 0;
    page.removeAllListeners("dialog");
    page.on("dialog", dialog => { asked++; return dialog.accept(); });
    const press = label => bar.getByRole("button", { name: label }).click();
    const pressAndSave = async label => check(`“${label}” is saved`, (await Promise.all([page.waitForResponse("**/planner/batch"), press(label)]))[0].status() === 200);
    const undo = async () => check("...and undone on the server", (await Promise.all([page.waitForResponse("**/planner/undo"), page.locator(".toast-action", { hasText: "Undo" }).last().click()]))[0].status() === 200);
    check("nothing selected, no batch bar", !(await bar.isVisible()));
    await tick("Old worksheet");
    check("ticking a row shows the batch bar", await bar.isVisible() && (await selected()) === "1 task selected", await selected());
    await tick("Spare reading");
    check("...which counts", (await selected()) === "2 tasks selected", await selected());
    const ticks = () => page.locator(".pl-select:checked").count(), order = await page.locator("#plSort").inputValue();
    await page.selectOption("#plSort", "due");
    check("sorting the list keeps the ticks", (await ticks()) === 2 && (await selected()) === "2 tasks selected", await ticks());
    await page.selectOption("#plSort", order);
    await page.click('.pl-view[data-view="completed"]');
    check("a view without those tasks has nothing selected", !(await bar.isVisible()));
    await page.click('.pl-view[data-view="active"]');
    check("...nor is anything selected behind their back", (await ticks()) === 0 && !(await bar.isVisible()), await ticks());
    await tick("Old worksheet");
    await tick("Spare reading");

    await page.route("**/planner/batch", route => route.fulfill({ status: 409, contentType: "application/json", body: '{"error": "Try that again."}' }));
    await press("Move to today");
    await page.locator(".toast.error").waitFor();
    check("a refusal is shown and the selection stays", (await page.locator(".toast.error").innerText()) === "Couldn’t move 2 tasks: Try that again." && (await selected()) === "2 tasks selected" &&
          !/Today/.test(await rowFor("Old worksheet").innerText()), await page.locator(".toast.error").innerText());
    await page.unroute("**/planner/batch");
    drain(problems);                                                            // the browser logs the 409 I made up

    const today = async () => /Today/.test(await rowFor("Old worksheet").innerText()) && /Today/.test(await rowFor("Spare reading").innerText());
    await pressAndSave("Move to today");
    check("“Move to today” moves both", await today());
    await undo();
    check("...and undo moves them back", !(await today()));
    await tick("Old worksheet");
    await tick("Spare reading");
    await pressAndSave("Move to today");
    await tick("Old worksheet");
    await pressAndSave("Delete");
    check("deletes only what was ticked, without a question", (await rowFor("Old worksheet").count()) === 0 && await rowFor("Spare reading").isVisible() && asked === 0, asked);
    await undo();
    check("a deleted task comes back", await rowFor("Old worksheet").isVisible() && !(await page.locator(".toast:not(.leaving)", { hasText: "Deleted" }).count()));
    await Promise.all([page.waitForResponse("**/planner/delete/*"), pointAndUse("Old worksheet", '[data-action="delete"]', "click")]);
    check("one task is deleted without a question", (await rowFor("Old worksheet").count()) === 0);
    await tick("Spare reading");
    await pressAndSave("Mark done");
    check("“Mark done” takes the task off the list", (await rowFor("Spare reading").count()) === 0);
    await undo();
    check("...and undo puts it back", await rowFor("Spare reading").isVisible());
    await Promise.all([page.waitForResponse("**/planner/toggle/*"), rowFor("Spare reading").locator(".pl-check").click()]);
    await page.reload();
    check("after a reload everything is as it was shown", (await rowFor("Old worksheet").count()) === 0 && (await rowFor("Spare reading").count()) === 0 && await rowFor("Slow upload").isVisible());
    await page.click('.pl-view[data-view="completed"]');
    check("...and into Completed", await rowFor("Spare reading").isVisible());
    await page.click('.pl-view[data-view="active"]');
    clean("several tasks at once");

    /* ---- hover Start focus -> Focus session + FSRS check-in ---- */
    await Promise.all([page.waitForURL(/\/focus\?task_id=\d+/), pointAndUse("Bio quiz flashcards", ".pl-focus", "click")]);
    check("hovering a row reveals Start focus", true);                          // while it is collapsed, a click doesn't get through
    await page.waitForFunction(() => /Bio quiz flashcards/.test(document.querySelector("#fxTitle")?.textContent || ""), null, { timeout: 10000 });
    check("Focus opens on that task", true);
    const started = page.waitForResponse(r => r.url().endsWith("/focus/start") && r.request().method() === "POST");
    await page.click("#btnPrimary");
    check("Start focus creates a session", (await started).status() === 200);
    await page.waitForSelector("#fxComplete:not([hidden])", { timeout: 5000 }).catch(() => null);
    const completed = page.waitForResponse(r => r.url().endsWith("/focus/complete") && r.request().method() === "POST");
    await page.click("#fxComplete");
    check("Complete finishes the session", (await completed).status() === 200);
    await page.waitForSelector("#fxCheckin:not([hidden])", { timeout: 10000 });
    check("the check-in asks for a 1-tap recall rating", await page.isVisible("#fxFsrs"));
    await page.click('.fx-rate[data-rating="good"]');
    await page.click('.fx-outcome[data-outcome="progress"]');
    const saved = page.waitForResponse(r => r.url().endsWith("/focus/checkin") && r.request().method() === "POST");
    await page.click("#fxCheckinSave");
    const ck = await saved;
    check("the check-in (Good + progress) is saved", ck.status() === 200, ck.status());
    await page.waitForSelector("#fxCheckin", { state: "hidden", timeout: 10000 });
    clean("focus + FSRS");

    /* ---- Rescue my week ---- */
    await page.goto(base + "/planner");
    const rescueBtn = page.locator("#plRisk button", { hasText: "Rescue my week" });
    await rescueBtn.waitFor({ timeout: 15000 });
    check("an overloaded week offers “Rescue my week”", await rescueBtn.isVisible());
    const rescue = async () => {
      await rescueBtn.click();
      await page.waitForSelector("#plRescue .pl-plan", { timeout: 20000 });
      check("three recovery plans are shown side by side", (await page.locator("#plRescue .pl-plan").count()) === 3);
      const applied = page.waitForResponse(r => r.url().endsWith("/api/rescue/apply"));
      await page.locator("#plRescue .pl-plan button.btn-primary").first().click();
      check("applying a plan succeeds", (await applied).status() === 200);
      await page.waitForSelector("#plRescue", { state: "hidden", timeout: 10000 });
    };
    await rescue();
    await page.click('.pl-view[data-view="active"]');
    const reasons = page.locator(".pl-row .pl-why");
    await reasons.first().waitFor();
    check("the planned rows say why they are there", /^Why here: \S/.test(await reasons.first().textContent()), await reasons.first().textContent());
    const undone = page.waitForResponse(/\/api\/intelligence\/revisions\/\d+\/undo$/);
    await page.locator(".toast-action", { hasText: "Undo" }).last().click();
    check("...and the rescue can be undone at once", (await undone).status() === 200 && await reasons.first().waitFor({ state: "detached" }).then(() => true));
    await rescue();
    clean("rescue");

    /* ---- the dashboard: a task ticked and one added, without loading the page again ---- */
    await page.goto(base + "/dashboard");
    await page.evaluate(() => { window.samePage = true; });
    const chore = page.locator(".task-row", { hasText: "Water the plants" }), numbers = page.locator(".metrics .metric-value").first(), count = async () => parseInt(await numbers.innerText(), 10), pending = await count();
    await page.fill("#dictInput", "Water the plants today");
    await page.press("#dictInput", "Enter");
    await chore.locator(".task-check").waitFor();
    check("dashboard: a new task is there, counted, and the bar is empty", (await count()) === pending + 1 && (await page.inputValue("#dictInput")) === "", await numbers.innerText());
    await chore.locator(".task-check").click();
    await chore.first().waitFor({ state: "detached" });
    await undo();
    await chore.locator(".task-check").waitFor();
    check("dashboard: ticked off, and back again", (await count()) === pending + 1 && await page.evaluate(() => window.samePage === true), await numbers.innerText());

    const wish = "Lab report tomorrow 5pm p1 #bio 45m", made = {};
    for (const [path, bar, line] of [["/planner", "#plInput", "#plChips"], ["/dashboard", "#dictInput", "#dictLine"]]) {
      await page.goto(base + path);
      await page.fill(bar, wish);
      const read = await page.innerText(line);
      check(`${path}: the bar says what it understands`, ["Lab report", "Tomorrow", "5:00\u00a0PM", "Bio", "45\u00a0min"].every(x => read.replace(/ /g, "\u00a0").includes(x.replace(/ /g, "\u00a0"))), read);
      const [answer] = await Promise.all([page.waitForResponse(r => r.url().endsWith("/planner/quick-add") && r.request().method() === "POST"), page.press(bar, "Enter")]);
      const { title, subject, priority, due_date, due_time, estimated_minutes, recurrence, notes } = (await answer.json()).task;
      made[path] = JSON.stringify({ title, subject, priority, due_date, due_time, estimated_minutes, recurrence, notes });
    }
    check("both bars make the same task out of the same text", made["/planner"] === made["/dashboard"] && /"Lab report","subject":"Bio".*"priority":1,.*"17:00","estimated_minutes":45/.test(made["/planner"]), JSON.stringify(made));
    await page.getByText("Added “Lab report”").waitFor();
    await page.fill("#dictInput", "/rule no art after 9pm");
    await page.press("#dictInput", "Enter");
    await page.waitForFunction(() => location.pathname === "/planner" && !location.search && document.querySelector("#plChips").textContent);
    check("a rule goes on in the Planner, where it is only waiting for Enter", (await page.inputValue("#plInput")) === "/rule no art after 9pm" && /no art after 9pm/.test(await page.innerText("#plChips")) &&
      await page.evaluate(() => document.activeElement.id === "plInput"));
    await page.goto(base + "/dashboard");
    clean("dashboard");

    /* ---- the Weekly Reset: offered once, everything in one click, and back ---- */
    const daysAgo = n => new Date(Date.now() - n * 864e5).toISOString().slice(0, 10);
    for (const [title, days] of [["Old poem", 9], ["Older poem", 11]]) await api(page, "POST", "/planner/add", { title, due_date: daysAgo(days) });
    await page.reload();
    check("the dashboard offers the weekly reset", /2 tasks from before this week are still open/.test(await page.locator("#resetCard").innerText()));
    check("...and keeps late tasks behind one line", /2 tasks from earlier are waiting/.test(await page.locator(".waiting").innerText()) && !(await page.locator(".waiting .task-row").first().isVisible()));
    await page.locator("#resetCard a").click();
    await page.locator('.rs-open li').first().waitFor();
    const reset = async act => check("...it is saved", (await Promise.all([page.waitForResponse(r => r.url().endsWith("/weekly-reset") && r.request().method() === "POST"), act()]))[0].status() === 200);
    await reset(() => page.click('[name="archive"][value="all"]'));
    await page.getByText("Nothing left over").waitFor();
    await page.locator(".toast-action", { hasText: "Undo" }).last().click();
    await page.locator('.rs-open li').nth(1).waitFor();
    check("archived in one click, and brought back in one", (await page.locator(".rs-open li:visible").count()) === 2);
    await reset(() => page.click('[name="move"][value="all"]'));
    await page.getByText("Nothing left over").waitFor();
    await Promise.all([page.waitForURL(/\/dashboard$/), page.getByRole("button", { name: "Done, on to this week" }).click()]);
    check("done: it isn't offered again", (await page.locator("#resetCard").count()) === 0 && (await page.locator(".waiting").count()) === 0);
    clean("weekly reset");

    /* ---- Feedback / Report a bug ---- */
    await page.locator("[data-feedback-open]").focus();
    await page.keyboard.press("Enter");
    check("feedback: opens by keyboard, ready to type", await page.evaluate(() => document.activeElement.id === "feedbackMessage" && document.querySelector("#feedback").matches(":modal")));
    await page.keyboard.type("The planner is n");
    check("...without setting off a shortcut of the page", await page.isVisible("#feedback") && !(await page.isVisible("#shortcuts")));
    await page.getByText("Something is broken").click();
    await Promise.all([page.waitForResponse("**/api/feedback"), page.click("#feedbackSend")]);
    await page.locator(".toast.success").waitFor();
    check("...sent, closed, thanked, and the focus is back", !(await page.isVisible("#feedback")) && await page.evaluate(() => document.activeElement.hasAttribute("data-feedback-open")));
    clean("feedback");

    /* ---- Syllabix AI: a suggestion clicked twice ---- */
    await page.goto(base + "/ai");
    posts = await slowly("**/api/ai/chat/stream", () => page.locator(".chip").first().dblclick(),
                         { contentType: "text/event-stream", body: 'event: final\ndata: {"message": "Here is your plan."}\n\n' });
    await page.getByText("Here is your plan.").first().waitFor();
    check("a suggestion clicked twice is asked once", posts === 1, posts);
    await page.waitForFunction(() => !document.querySelector("#userInput").disabled);
    check("...and then the next question can be typed", (await page.inputValue("#userInput")) === "");
    clean("AI chat");
    await page.goto(base + "/ai#history");
    await page.locator('[data-panel="history"]').getByText("Rescued").first().waitFor();
    check("“Open history” in a message leads to what can be undone", await page.locator('[data-panel="history"]').isVisible());
    clean("history");

    /* ---- Settings: "Clear chat history", while the assistant is open in another tab ---- */
    const chats = async () => (await api(page, "GET", "/api/ai/threads")).data.threads.length;
    const leftovers = () => page.evaluate(() => Object.keys(localStorage).filter(key => key.startsWith("terra_chat_history_")).length);
    const clear = async answer => { await page.click('[data-clear="chat-history"]'); await page.click(answer); };
    await api(page, "POST", "/api/ai/chat", { query: "When is my exam?" });
    const tab = await page.context().newPage();
    await tab.goto(base + "/ai");
    await tab.locator("#chatMessages").getByText("When is my exam?").waitFor();
    await page.goto(base + "/settings");
    await page.evaluate(async () => {                    // where conversations were kept before the server had them
      const { settings } = await (await fetch("/api/settings")).json();
      for (const name of [settings.username.toLowerCase(), "default"]) localStorage.setItem("terra_chat_history_" + name, "[]");
    });
    await page.click('[data-clear="chat-history"]');
    const box = await page.locator("#confirmDialog").boundingBox();
    check("Clear chat history asks first, in the middle of the page", Math.abs(box.x + box.width / 2 - 720) < 2 && Math.abs(box.y + box.height / 2 - 450) < 2, JSON.stringify(box));
    await page.click("#confirmCancel");
    check("...cancelling keeps everything", (await chats()) === 1 && (await leftovers()) === 2);
    await page.route("**/api/settings/data/chat-history", route => route.fulfill({ status: 409, contentType: "application/json", body: '{"error": "Not now."}' }), { times: 1 });
    await clear("#confirmOk");
    await page.locator(".toast.error").waitFor();
    check("...a refusal is not reported as done", (await page.locator(".toast.error").innerText()) === "Not now." && !(await page.locator(".toast.success").count()) && (await leftovers()) === 2);
    drain(problems);                                     // the refusal above
    await clear("#confirmOk");
    await page.locator(".toast.success").waitFor();
    check("...confirming deletes them on the server and what is left in the browser", (await chats()) === 0 && (await leftovers()) === 0);
    await page.goto(base + "/ai");
    const menu = page.locator("#threadSelect option"), shown = page.locator("#chatMessages .message");
    await menu.first().waitFor({ state: "attached" });
    check("...and the assistant starts empty", (await menu.allInnerTexts()).join() === "New conversation" && (await shown.count()) === 1 && /What are we planning/.test(await shown.innerText()));
    await api(page, "POST", "/api/ai/chat", { query: "Begun on the phone" });
    await tab.fill("#userInput", "What should I do first?");
    await tab.press("#userInput", "Enter");
    await tab.waitForFunction(() => /What should I do first/.test(document.querySelector("#threadSelect").selectedOptions[0].textContent));
    const bubbles = (await tab.locator("#chatMessages .msg-bubble").allInnerTexts()).join(" | ");
    check("...the open tab drops the old text and asks in a new conversation", bubbles === "What should I do first? | A fresh start." && (await chats()) === 2, bubbles);
    await tab.close();
    clean("clear chat history");

    /* ---- Analytics ---- */
    await page.goto(base + "/analytics");
    await page.waitForFunction(() => document.querySelectorAll("#anHeat rect, #anHeat [data-date]").length >= 84, null, { timeout: 15000 });
    check("the 12-week heatmap renders 84 days", (await page.locator("#anHeat rect, #anHeat [data-date]").count()) >= 84);
    check("the energy chart renders", (await page.locator("#anEnergy svg").count()) === 1);
    await page.waitForFunction(() => document.querySelectorAll("#anBadgeGroups .an-badge, #anBadgeGroups [data-badge]").length >= 12, null, { timeout: 10000 });
    check("all 12 achievement badges render", (await page.locator("#anBadgeGroups .an-badge, #anBadgeGroups [data-badge]").count()) >= 12);
    check("the focus KPI shows the finished session", /\d/.test(await page.locator("#kpiFocus").innerText()));
    clean("analytics");
  } catch (err) {
    check("journey ran to the end", false, err.stack || err);
  } finally {
    await close("journey");
    finish();
  }
})();
