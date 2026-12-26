/* Every key page for a student on a phone, on a tablet, at a keyboard and in every theme (tests/e2e/test_a11y.py), in
 * headless Chromium against a live Syllabix with a sample semester. The checks inside the page are in audit.js.
 *   node tests/e2e/a11y.e2e.js viewports|themes|touch|keyboard <base-url> <student's email> <new student's email> <email of
 *   a student who has picked a low day> <password> */
const { open, check, drain, settled, finish } = require("./lib");
const audit = require("./audit");
const [mode, base, student, newcomer, tired, password] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: the accessibility checks hung"); process.exit(2); }, 300000).unref();         // the themes take a minute on GitHub

const THEMES = ["obsidian", "modern", "glass", "midnight"];
const PHONE = { width: 375, height: 812 }, TABLET = { width: 768, height: 1024 }, DESKTOP = { width: 1440, height: 900 }, LAPTOP = { width: 1366, height: 640 };      // what a small one has left inside the browser
const calm = "*, *::before, *::after { transition: none !important; animation: none !important; scroll-behavior: auto !important; }";        // judge what stays, not a frame on the way
const steps = n => async p => { await p.click('[data-study-mode="balanced"]'); if (n > 2) await p.click('[data-sample="none"]'); };
const view = name => p => p.click(`.pl-view[data-view="${name}"]`);
/* Until everything has arrived. What the rules say is on some task in "All active" at any hour; "Today" may be empty late in the evening. */
const planner = async (p, name = "active") => { await view("active")(p); await p.waitForSelector("#plRisk button"); await p.waitForSelector("#plRuleChips .pl-rulerow", { state: "attached" }); await p.waitForSelector("#plList .pl-rulechip"); await view(name)(p); };
/* page -> [who, address, what to do there] */
const PAGES = {
  "login": ["", "/login"], "forgot password": ["", "/forgot-password"], "sign up": ["", "/signup"],
  "welcome 1": [newcomer, "/dashboard"], "welcome 2": [newcomer, "/dashboard", steps(2)], "welcome 3": [newcomer, "/dashboard", steps(3)],
  "dashboard": [student, "/dashboard"], "dashboard, the panel": [student, "/dashboard", p => p.click("#energyNudge")],
  "dashboard, a task in the bar": [student, "/dashboard", p => p.fill("#dictInput", "Lab report tomorrow 5pm p1 #bio 45m")],
  "dashboard, a message below the bar": [student, "/dashboard", p => p.evaluate(() => {
    document.querySelector("#dictHint").hidden = true;
    document.querySelector("#dictTranscript").textContent = "Microphone access is blocked. Allow it in your browser’s site settings.";
    document.querySelector("#dictation").classList.add("is-warn");
  })],
  "dashboard, a low day": [tired, "/dashboard"], "dashboard, the panel on a low day": [tired, "/dashboard", p => p.click("#energyNudge")],
  "planner": [student, "/planner", p => planner(p)], "planner, next 7 days": [student, "/planner", p => planner(p, "next7")],
  "planner, a task": [student, "/planner", async p => { await planner(p); await p.locator(".pl-title").first().click(); await p.waitForSelector("#plInspMemory, #plInspRules"); }],
  "planner, two ticked": [student, "/planner", async p => { await planner(p); await p.evaluate(() => document.querySelectorAll(".pl-select").forEach((box, i) => i < 2 && box.click())); }],
  "planner, rescue plans and messages": [student, "/planner", async p => {
    await planner(p);
    await p.click(".pl-rescue-btn");
    await p.waitForSelector(".pl-plan .why");
    await p.evaluate(() => { SPToast.show("Deleted “Essay”.", { undo() {}, seconds: 999 }); SPToast.error("Couldn’t add “Lab report”: Not now.", { label: "Try again", run() {}, seconds: 999 }); });
  }],
  "planner, from earlier": [student, "/planner", async p => { await planner(p, "today"); await p.click(".pl-look"); await p.click("#plRisk summary"); await p.waitForSelector('.pl-group[data-group="waiting"] .pl-row'); }],
  "weekly reset": [student, "/weekly-reset", p => p.waitForSelector(".rs-open li")],
  "feedback": [student, "/weekly-reset", p => p.evaluate(() => { document.querySelector("[data-feedback-open]").click(); document.querySelector("#feedbackForm").requestSubmit(); })],
  "planner, export": [student, "/planner", async p => { await planner(p); await p.click("#plExport summary"); }],
  "calendar": [student, "/calendar"], "syllabix ai": [student, "/ai"],
  "calendar day, every kind of event": [student, "/calendar", p => everyKind(p, "day")], "calendar, every kind of event": [student, "/calendar", p => everyKind(p, "week")], "calendar month, every kind of event": [student, "/calendar", p => everyKind(p, "month")],
  "focus": [student, "/focus", p => p.waitForSelector("#fxQueueList .fx-qitem")],
  "focus, check-in": [student, "/focus", p => p.evaluate(() => openCheckin(1, { title: "Final exam", subject: "Calculus BC" }, 25))],
  "analytics": [student, "/analytics", async p => { await p.waitForSelector("#anCal .an-cal-row"); await p.waitForSelector("#anBadgeGroups *"); }],
  "settings": [student, "/settings"], "docs": [student, "/docs"], "shortcuts": [student, "/docs", p => p.click("[data-shortcuts-open]")],
};
/* What is on the calendar depends on the day. So: everything it can show, today and on the day before. (Only tasks can be done.) */
async function everyKind(page, view) {
  const feed = await page.evaluate(() => {
    const today = SPCal.dayStartMs(SPCal.keyOf(Date.now())), out = [], kinds = [...[true, false].flatMap(done => [["task", true, "local", done], ["task", false, "local", done]]),
      ["calendar", true, "local", false], ...["google", "microsoft", "apple", "ics", "detached", "local"].map(p => ["calendar", false, p, false])];
    for (const day of [0, -1]) for (const [entity_type, is_sample, provider, completed] of kinds) {
      const start = today + day * 864e5 + (out.length % 22 + 1) * 36e5;
      const why = [["late", "triangle-alert"], ["rule", "shield-check"], ["memory", "brain"], ["peak", "flame"]][out.length % 4];
      out.push({ id: out.length + 1, entity_type, is_sample, provider, completed, why: entity_type === "task" ? null : { kind: why[0], icon: why[1], text: "In your best focus hours · 3 days before it’s due", facts: ["…"] }, title: `${provider} ${entity_type}${is_sample ? ", sample" : ""}${completed ? ", done" : ""}`,
        start_time: new Date(start).toISOString(), end_time: new Date(start + 3e6).toISOString(),
        due_date: SPCal.keyOf(start), due_time: new Date((start - SPCal.dayStartMs(SPCal.keyOf(start)) + 3e6)).toISOString().slice(11, 16) });
    }
    return out;
  });
  const answer = r => r.fulfill({ json: { feed } });
  await page.route("**/api/calendar/feed*", answer);
  await page.evaluate(v => { SPCal.state.view = v; SPCal.go(0); }, view);
  await page.waitForFunction(() => [...document.querySelectorAll(".is-today .is-done")].some(el => /local task, sample, done/.test(el.textContent)));
  await page.unroute("**/api/calendar/feed*", answer);
}
const CORE = ["login", "forgot password", "welcome 1", "welcome 2", "welcome 3", "dashboard", "dashboard, a task in the bar", "dashboard, a message below the bar", "dashboard, the panel", "dashboard, a low day", "dashboard, the panel on a low day", "planner", "planner, next 7 days", "planner, a task", "planner, two ticked", "planner, rescue plans and messages", "planner, from earlier", "planner, export", "weekly reset", "feedback", "focus", "focus, check-in", "analytics", "calendar", "syllabix ai", "docs", "shortcuts"];

/* A signed-in browser of one size for each kind of visitor, and a way to bring its page into one of the states above. */
async function visitor(viewport, isMobile) {
  const tabs = {};
  const tab = async who => {
    if (tabs[who]) return tabs[who];
    const t = tabs[who] = await open(base, viewport, { isMobile });
    await t.page.addInitScript(audit);
    if (who) {
      await t.page.goto(base + "/login");
      await t.page.fill("#email", who);
      await t.page.fill("#password", password);
      await Promise.all([t.page.waitForURL(/\/dashboard$/, { timeout: 20000 }), t.page.press("#password", "Enter")]);
    }
    return t;
  };
  const visit = async name => {
    const [who, path, prepare] = PAGES[name], { page } = await tab(who);
    await page.goto(base + path);
    await page.addStyleTag({ content: calm });
    await settled(page);
    if (prepare) await prepare(page);
    await settled(page);
    return page;
  };
  const close = async label => { for (const [who, t] of Object.entries(tabs)) { const p = drain(t.problems); check(`${label}: a clean console for ${who ? who.split("-")[0] : "a visitor"}`, p.length === 0, p.join(" | ")); await t.close(`a11y-${mode}-${label}`); } };
  return { visit, close };
}
const none = (name, list) => check(name, list.length === 0, list.slice(0, 5).join(" | ") + (list.length > 5 ? ` … ${list.length} in all` : ""));

/* ---- nothing sticks out, is cut off or lies under something, at any size ---- */
async function viewports() {
  await Promise.all([["phone", PHONE, true], ["tablet", TABLET, true], ["desktop", DESKTOP, false], ["laptop", LAPTOP, false]].map(async ([size, viewport, isMobile]) => {
    const { visit, close } = await visitor(viewport, isMobile);
    for (const name of CORE) {
      const page = await visit(name);
      let found = await page.evaluate(() => AUDIT.layout());
      if (/^planner, (a task|export|rescue)/.test(name)) found = found.filter(f => !/lies under/.test(f));         // the drawer, the menu and the messages are meant to lie on top
      none(`${size}: ${name} fits`, found);
    }
    if (size === "laptop") for (const [name, list, least] of [["planner", ".pl-rail", 200], ["calendar", ".cal-list", 100], ["analytics", ".an-courses", 50]]) {
      const { room, over } = await (await visit(name)).evaluate(list => {
        const parts = [...document.querySelector("#rail").children].map(e => e.getBoundingClientRect()), inner = document.querySelector(list);
        return { room: inner.clientHeight, over: parts.slice(1).filter((r, i) => r.top < parts[i].bottom - 1).length };
      }, list);
      check(`laptop: what ${name} has in the side bar gets some room`, room >= least && !over, `${room}px, ${over} parts overlap`);
    }
    if (size === "desktop") {
      const page = await visit("settings");
      for (const width of [1180, 1100, 1024, 980]) {
        await page.setViewportSize({ width, height: 768 });
        await settled(page);
        none(`${width} pixels wide: the settings have room for their words, beside the control or above it`, await page.locator(".s-row").evaluateAll(rows => rows.flatMap(row => {
          const [text, control] = [".s-row-text", ".s-row-control"].map(part => row.querySelector(part).getBoundingClientRect());
          return text.width >= 250 && (text.right <= control.left + 1 || text.bottom <= control.top + 1) ? [] : [`${row.dataset.row}: ${Math.round(text.width)}px`];
        })));
      }
      await page.setViewportSize(viewport);
    }
    if (size === "phone") {
      const [left, right] = await (await visit("calendar")).evaluate(() => { const r = document.querySelector(".wk-col.is-today").getBoundingClientRect(); return [r.left, r.right]; });
      check("phone: the calendar's week opens where today can be seen", left >= 0 && right <= viewport.width, `${left} to ${right}`);
    }
    await close(size);
  }));
}

/* ---- readable text and a visible focus in all four themes ---- */
async function themes() {
  await Promise.all([0, 1].map(async half => {
    const { visit, close } = await visitor(DESKTOP, false);
    let stops = 0;
    for (const name of Object.keys(PAGES).filter((_, i) => i % 2 === half)) {
      const page = await visit(name);
      for (const theme of THEMES) {
        await page.evaluate(t => document.documentElement.setAttribute("data-theme", t), theme);
        none(`${theme}: ${name} is readable`, await page.evaluate(() => AUDIT.contrast()));
        const bad = [];
        await page.evaluate(() => AUDIT.rest());
        for (let i = 0; i < 30; i++) {
          await page.keyboard.press("Tab");
          const problem = await page.evaluate(() => AUDIT.focus());
          if (problem === null) break;
          stops++;
          if (problem) bad.push(problem);
        }
        none(`${theme}: ${name} shows where the focus is`, bad);
      }
    }
    check(`Tab went through the pages (${half + 1})`, stops > 400, stops);
    await close(`themes ${half + 1}`);
  }));
}

/* ---- a finger: nothing waits for a mouse to hover ---- */
async function touch() {
  await Promise.all([["phone", PHONE], ["tablet", TABLET]].map(async ([size, viewport]) => {
    const { visit, close } = await visitor(viewport, true);
    for (const name of [...CORE, "settings"]) none(`${size}: every control of ${name} can be seen and hit`, await (await visit(name)).evaluate(() => AUDIT.touch()));

    const shape = async (name, selector) => { const b = await (await visit(name)).locator(selector).first().boundingBox(); return Math.abs(b.width - b.height) < 1; };
    check(`${size}: icons keep their shape beside a long text`, await shape("welcome 1", ".ob-icon") && await shape("syllabix ai", ".terra-avatar"));
    let page = await visit("planner");
    check(`${size}: this browser can't hover`, await page.evaluate(() => matchMedia("(hover: none)").matches));
    const row = page.locator(".pl-row").nth(1), title = await row.locator(".pl-title").innerText();
    check(`${size}: one round check per task, no second box beside it`, !(await row.locator(".pl-tick").isVisible()) && await row.locator(".pl-check").isVisible());
    await page.locator("#plSelect").tap();
    await row.locator(".pl-tick").tap();
    check(`${size}: a tap ticks a task for the batch bar, and nothing else`, await page.isVisible("#batchBar") && (await page.locator("#selectedCount").innerText()) === "1 task selected" &&
          (await page.getAttribute("#workspace", "data-inspector")) === "closed");
    const bar = await page.locator("#batchBar").boundingBox();
    check(`${size}: ...which leaves most of the screen to the list`, bar.height < 110 && bar.y >= 0 && bar.y + bar.height <= viewport.height, JSON.stringify(bar));
    await page.locator("#batchCancel").tap();
    check(`${size}: ...and “Cancel” takes it back`, !(await page.isVisible("#batchBar")) && !(await row.locator(".pl-tick").isVisible()));
    const risk = await page.locator("#plRisk").evaluate(e => ({ text: e.querySelector(".pl-risk-main").getBoundingClientRect().width / e.clientWidth, button: e.querySelector("button").getBoundingClientRect().height }));
    check(`${size}: the risk notice uses the width it has`, risk.text > 0.6 && risk.button >= 28, JSON.stringify(risk));
    const full = font => page.locator(".pl-row").evaluateAll((rows, font) => rows.filter(r => { const t = r.querySelector(".pl-title"); t.style.fontFamily = font; const fits = t.scrollWidth <= t.clientWidth + 1 && t.scrollHeight <= t.clientHeight + 3; t.style.fontFamily = ""; return fits; }).length / rows.length, font);
    if (size === "phone") for (const [font, name] of [["", ""], ["DejaVu Sans", ", nor in a wide font (ours didn't load)"]]) { const share = await full(font); check(`phone: task titles are not cut off${name}`, share > 0.95, share); }
    await row.locator(".pl-title").tap();
    await page.waitForSelector("#inspector .pl-delete");
    check(`${size}: a tap on the title opens the task, which can be deleted there`, (await page.locator("#inspector .pl-insp-title").inputValue()) === title && await page.isVisible("#inspector .pl-delete"));
    await page.locator("#inspectorClose").tap();
    await Promise.all([page.waitForURL(/\/focus\?task_id=\d+/), row.locator(".pl-focus").tap()]);
    check(`${size}: Start focus is one tap away`, true);

    page = await visit("analytics");
    await page.locator("#railOpen").tap();
    check(`${size}: the menu opens...`, await page.isVisible(".rail-nav"));
    await page.getByRole("button", { name: "Close navigation" }).tap();
    check(`${size}: ...and closes with a button of its own`, !(await page.isVisible(".rail-nav")));
    await close(size);
  }));
}

/* ---- a keyboard and a screen reader ---- */
async function keyboard() {
  const wide = await visitor(DESKTOP, false), narrow = await visitor(TABLET, false);
  const now = page => page.evaluate(() => { const a = document.activeElement; return a.id || a.className || a.tagName; });
  const inside = (page, selector) => page.evaluate(s => !!document.activeElement.closest(s), selector);

  await Promise.all([(async () => {
    for (const name of Object.keys(PAGES)) {
      const page = await wide.visit(name), session = await page.context().newCDPSession(page);
      const { nodes } = await session.send("Accessibility.getFullAXTree"), nameless = [];
      for (const n of nodes) {
        if (n.ignored || !/^(button|link|textbox|searchbox|combobox|checkbox|radio|tab|switch|menu|menuitem|menuitemradio|slider|spinbutton|dialog|img|image|tablist|radiogroup)$/.test(n.role.value) || (n.name.value || "").trim()) continue;
        const { object } = await session.send("DOM.resolveNode", { backendNodeId: n.backendDOMNodeId });
        nameless.push(n.role.value + " " + (await session.send("Runtime.callFunctionOn", { objectId: object.objectId, functionDeclaration: "function () { return this.outerHTML.slice(0, 90); }" })).result.value);
      }
      none(`every control of ${name} has a name and a role`, nameless);
    }

    let page = await wide.visit("planner");
    const at = selector => page.locator(".pl-row").nth(2).locator(selector);
    await page.locator(".pl-row").nth(2).focus();
    await page.keyboard.press("Tab");
    const box = await at(".pl-select").boundingBox();
    check("planner: Tab reaches a tick box that can be seen", await at(".pl-select").evaluate(e => e === document.activeElement && +getComputedStyle(e.parentElement).opacity === 1) && box.width >= 16, JSON.stringify(box));
    await page.keyboard.press("Space");
    check("...Space ticks it", (await page.locator("#selectedCount").innerText()) === "1 task selected");
    await page.keyboard.press("Space");
    for (const [stop, selector] of [["the check mark", ".pl-check"], ["the rules", ".pl-rulechip"], ["Start focus", ".pl-focus"], ["Details", "[data-action=open]"], ["Delete", "[data-action=delete]"]]) {
      await page.keyboard.press("Tab");
      check(`...then ${stop}, in sight`, await at(selector).evaluate(e => { const r = e.getBoundingClientRect(); return e === document.activeElement && r.width >= 22 && +getComputedStyle(e.parentElement).opacity === 1; }), await now(page));
    }
    await page.evaluate(() => { window.redrawn = document.querySelector(".pl-row"); });
    await page.selectOption("#plSort", "due");
    await page.locator(".pl-row").nth(2).focus();
    const id = await page.evaluate(() => document.activeElement.dataset.id);
    await page.evaluate(() => SyllabixPlanner.refresh());
    check("a redraw of the list keeps the keyboard where it was", await page.evaluate(id => !window.redrawn.isConnected && document.activeElement.dataset.id === id, id), await now(page));
    let answer;
    await page.route("**/planner/task/*/details", async route => { await new Promise(go => { answer = go; }); await route.continue(); });
    await page.keyboard.press("Enter");
    await page.waitForSelector("#inspector .pl-insp-title");
    check("Enter opens the details and goes there, before the server has answered", await inside(page, "#inspector"));
    await page.keyboard.press("?");
    await page.keyboard.press("Escape");
    check("...where the list of shortcuts returns the focus", await inside(page, "#inspector") && (await page.getAttribute("#workspace", "data-inspector")) === "open");
    answer();
    await page.waitForSelector("#plInspMemory, #plInspRules");
    check("...and it stays when they arrive", await inside(page, "#inspector"));
    await page.unroute("**/planner/task/*/details");
    await page.locator("#inspector").focus();
    await page.keyboard.press("Shift+Tab");
    check("...going back to the list closes them, so the focus is never underneath", (await page.getAttribute("#workspace", "data-inspector")) === "closed");
    await page.locator('.pl-view[data-view="active"]').focus();
    await page.keyboard.press("ArrowLeft");
    check("arrow keys change the view", (await page.getAttribute('.pl-view[data-view="blocked"]', "aria-selected")) === "true" && await page.locator('.pl-view[data-view="blocked"]').evaluate(e => e === document.activeElement));

    page = await wide.visit("focus, check-in");
    const seen = new Set();
    for (let i = 0; i < 12; i++) { await page.keyboard.press("Tab"); seen.add(await page.evaluate(() => document.activeElement === document.body || !!document.activeElement.closest("#fxCheckin"))); }
    check("focus: Tab stays in the check-in", !seen.has(false));
    await page.keyboard.press("Escape");
    check("...Esc closes it and the timer has the focus", !(await page.isVisible("#fxCheckin")) && (await now(page)) === "btnPrimary", await now(page));
    await page.locator("#fxSoundBtn").focus();
    await page.keyboard.press("Enter");
    await page.keyboard.press("ArrowDown");
    check("focus: arrows move through the sounds", (await page.evaluate(() => document.activeElement.dataset.sound)) === "pink");
    await page.keyboard.press("Escape");
    check("...and Esc returns to their button", !(await page.isVisible("#fxSoundMenu")) && (await now(page)) === "fxSoundBtn");
    page = await wide.visit("calendar");
    const week = await page.evaluate(() => SPCal.state.cursor);
    await page.locator('.cal-views [data-view="week"]').focus();
    await page.keyboard.press("ArrowRight");
    check("calendar: → on the view tabs changes the view, not the week", await page.evaluate(w => SPCal.state.view === "month" && SPCal.state.cursor === w, week));
  })(), (async () => {
    /* ---- drawers of a narrow window: in with the focus, Esc, and out again ---- */
    for (const name of ["dashboard", "calendar", "analytics"]) {
      const page = await narrow.visit(name);
      await page.locator("#railOpen").focus();
      await page.keyboard.press("Enter");
      const went = await inside(page, "#rail");
      for (let i = 0; i < 25; i++) await page.keyboard.press("Tab");
      const kept = await page.evaluate(() => document.activeElement === document.body || !document.activeElement.closest(".ws-main"));
      await page.locator("#rail .rail-link").first().focus();
      await page.keyboard.press("Escape");
      check(`${name}: the menu takes the focus, keeps it, and gives it back on Esc`, went && kept && !(await page.isVisible(".rail-nav")) && (await now(page)) === "railOpen", [went, kept, await now(page)].join());
      if (name === "analytics") continue;
      await page.locator("#inspectorToggle").focus();
      await page.keyboard.press("Enter");
      const there = await inside(page, "#inspector");
      await page.keyboard.press("Escape");
      check(`${name}: so does the side panel`, there && (await page.getAttribute("#workspace", "data-inspector")) === "closed" && (await now(page)) === "inspectorToggle", [there, await now(page)].join());
    }
  })()]);
  await wide.close("wide");
  await narrow.close("narrow");
}

({ viewports, themes, touch, keyboard })[mode]()
  .catch(err => check(`${mode}: ran to the end`, false, err.stack || err))
  .finally(finish);
