/* The welcome steps, the "?" window and /docs in headless Chromium against a live Syllabix (tests/e2e/test_guide.py):
 * a new student gets through the welcome steps with the keyboard alone and never sees them again -> "?" on every page ->
 * every shortcut on the list does what the list says -> a rule copied from /docs is pasted into the Planner, without AI.
 *   node tests/e2e/guide.e2e.js <base-url> <email> <password>                                                       */
const { open, check, drain, api, overflowX, settled, finish } = require("./lib");
const [base, email, password] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: the guide hung"); process.exit(2); }, 120000).unref();

(async () => {
  const { page, problems, close } = await open(base, { width: 1440, height: 900 });
  const clean = step => { const p = drain(problems); check(`${step}: no console errors, page errors or 5xx`, p.length === 0, p.join(" | ")); };
  const go = async path => { await page.goto(base + path); await settled(page); };
  const press = key => page.keyboard.press(key);
  const isOpen = () => page.evaluate(() => document.getElementById("shortcuts").open);
  const focused = () => page.evaluate(() => { const a = document.activeElement; return a.id || a.dataset.studyMode || a.dataset.sample || a.tagName; });
  const until = (fn, arg) => page.waitForFunction(fn, arg, { timeout: 10000 }).then(() => true, () => false);
  const leaveField = () => page.evaluate(() => document.activeElement.blur());
  const signIn = async (on, path) => {
    await on.goto(base + path);
    await on.fill("#email", email);
    await on.fill("#password", password);
    await Promise.all([on.waitForURL(/\/dashboard$/, { timeout: 20000 }), on.press("#password", "Enter")]);
  };
  try {
    /* ---- the welcome steps, without a mouse ---- */
    await signIn(page, "/signup");
    check("a new account is welcomed", await page.isVisible("#onboarding") && /^1 of 3$/i.test(await page.locator("#obProgress").innerText()));
    await press("?");
    check("? doesn't cover the welcome steps", !(await isOpen()));
    await page.reload();
    check("leaving without an answer decides nothing: the steps are still there", await page.isVisible("#onboarding"));
    check("the time zone is this device's, so there is nothing to fix", (await page.inputValue("#obZone")) === "America/New_York" && !(await page.isVisible("#obZoneFix")));
    await page.selectOption("#obZone", "Asia/Tokyo");
    check("another one shows its clock and the way back", /^It’s .* there\.$/.test(await page.locator("#obClock").innerText()) && /America\/New York/.test(await page.locator("#obZoneFix").innerText()));
    await page.locator('[data-study-mode="finals_crunch"]').focus();
    await press("Tab");
    await press("Enter");
    const inDialog = () => page.evaluate(() => document.activeElement.matches(".ob-dialog"));
    check("Enter on a card leads to step 2, where no card looks chosen yet", /^2 of 3$/i.test(await page.locator("#obProgress").innerText()) && await inDialog(), await focused());
    await press("Tab");
    await press("Tab");
    await press("Enter");
    check("...and to step 3, in the task field", (await focused()) === "obTask", await focused());
    await page.keyboard.type("Is it due? Physics worksheet tomorrow 4pm p2 #physics 30m");
    check("the preview reads the task", /Is it due\? Physics worksheet.*4:00.PM.*P2.*#Physics.*30 min/s.test(await page.locator("#obPreview").innerText()), await page.locator("#obPreview").innerText());
    await press("Tab");
    await press("Space");
    check("the rule can be ticked from the keyboard", await page.isChecked("#obRule"));
    await page.locator("#obTask").focus();
    await Promise.all([page.waitForEvent("load"), press("Enter")]);
    await settled(page);
    check("Enter finishes: no welcome, no sample data, no tour", !(await page.isVisible("#onboarding")) && !(await page.isVisible("#sampleBar")) && !(await page.isVisible(".driver-popover")));
    await go("/planner");
    await page.click('.pl-view[data-view="active"]');
    check("the first task is in the planner", /Is it due\? Physics worksheet/.test(await page.locator("#plList .pl-row").first().innerText()));
    check("...and so is the rule", await until(() => document.querySelector("#plRuleChips .pl-rule-name")?.textContent === "No math after 7 PM"));
    const phone = await open(base, { width: 390, height: 844 }, { isMobile: true });
    await signIn(phone.page, "/login");
    check("another device doesn't ask again", !(await phone.page.isVisible("#onboarding")));
    await phone.page.goto(base + "/docs");
    await phone.page.click("[data-shortcuts-open]");
    check("without a keyboard, a button on /docs opens the list, which fits a phone", await phone.page.isVisible("#shortcuts") && (await overflowX(phone.page)) <= 1);
    await phone.close("guide-phone");
    clean("welcome");

    /* ---- ? on every page ---- */
    for (const path of ["/dashboard", "/planner", "/calendar", "/ai", "/focus", "/analytics", "/settings", "/docs"]) {
      await go(path);
      await page.evaluate(() => document.querySelector("#railCollapse").focus());
      await press("?");
      const seen = await page.evaluate(() => {
        const d = document.getElementById("shortcuts"), box = d.getBoundingClientRect();
        return { modal: d.matches(":modal"), inside: d.contains(document.activeElement), keys: d.querySelectorAll("kbd").length,
                 fits: box.top >= 0 && box.bottom <= innerHeight };
      });
      const named = await page.getByRole("dialog", { name: "Keyboard shortcuts" }).count();
      check(`${path}: ? opens a labelled modal that holds the focus`, seen.modal && seen.inside && seen.fits && seen.keys > 20 && named === 1, JSON.stringify({ ...seen, named }));
      for (let i = 0; i < 6; i++) await press("Tab");
      check(`${path}: Tab never reaches the page behind it`, await page.evaluate(() => document.activeElement === document.body || document.getElementById("shortcuts").contains(document.activeElement)));
      await press("Escape");
      check(`${path}: Esc closes it and gives the focus back`, !(await isOpen()) && (await focused()) === "railCollapse", await focused());
    }
    await press("?");
    await press("?");
    check("? closes it too", !(await isOpen()));
    await press("?");
    await page.mouse.click(5, 5);
    check("...and so does a click beside it", !(await isOpen()));
    clean("? on every page");

    /* ---- ? is a question mark while typing ---- */
    for (const [path, field] of [["/planner", "#plInput"], ["/docs", "#docSearch"], ["/dashboard", "#dictInput"], ["/focus", "#brainDumpNotes"]]) {
      await go(path);
      if (path === "/focus") { await page.click("#fxMore summary"); await page.click("#fxTabNotes"); }
      await page.fill(field, "");
      await page.locator(field).focus();
      await page.keyboard.type("why?");
      check(`${path}: ? can be typed into ${field}`, (await page.inputValue(field)) === "why?" && !(await isOpen()));
    }

    /* ---- the shortcuts on the list are real, and rest while the list is open ---- */
    await go("/calendar");
    const view = () => page.evaluate(() => window.SPCal.state.view), day = () => page.evaluate(() => window.SPCal.state.cursor);
    await press("?");
    await press("n");
    await press("m");
    check("calendar: page shortcuts rest while the list is open", !(await page.isVisible("#eventModal")) && (await view()) !== "month", await view());
    await press("Escape");
    for (const [key, name] of [["d", "day"], ["m", "month"], ["a", "agenda"], ["w", "week"]]) { await press(key); check(`calendar: ${key.toUpperCase()} shows the ${name}`, (await view()) === name, await view()); }
    const today = await day();
    await press("ArrowRight");
    const later = await day();
    await press("t");
    check("calendar: → goes on, T comes back to today", later !== today && (await day()) === today, later);
    await press("n");
    check("calendar: N opens a new event", await page.isVisible("#eventModal"));
    await page.locator("#eventModal [data-close]").first().focus();
    await press("?");
    check("calendar: ? doesn't cover the event editor", !(await isOpen()));
    await press("Escape");

    await go("/planner");
    for (const title of ["Alpha", "Beta"]) check(`a task called ${title}`, (await api(page, "POST", "/planner/quick-add", { title, priority: 3 })).status === 201);
    await go("/planner");
    await page.click('.pl-view[data-view="active"]');
    await leaveField();
    await press("/");
    check("planner: / jumps to the bar", (await focused()) === "plInput");
    await page.keyboard.type("Alp");
    await press("Escape");
    check("planner: Esc clears it", (await page.inputValue("#plInput")) === "");
    const order = () => page.locator('[data-group="p3"] .pl-row .pl-title').allInnerTexts();
    const before = await order();
    await page.locator('[data-group="p3"] .pl-row').first().focus();
    const moved = page.waitForResponse(r => r.url().endsWith("/planner/reorder"));
    await press("Alt+ArrowDown");
    check("planner: Alt ↓ moves the task down", (await moved).status() === 200 && (await order()).join() === [...before].reverse().join(), (await order()).join());
    await page.locator('[data-group="p3"] .pl-row').first().focus();
    await press("Enter");
    check("planner: Enter opens the task", await until(() => document.querySelector("#workspace").dataset.inspector === "open"));
    await press("?");
    await press("Escape");
    check("planner: Esc closes the list alone, not the task behind it", !(await isOpen()) && (await page.getAttribute("#workspace", "data-inspector")) === "open");
    await press("?");
    await page.click("#shortcutsClose");
    check("...and so does its button", !(await isOpen()) && (await page.getAttribute("#workspace", "data-inspector")) === "open");
    await press("Escape");
    check("...and the next Esc the task", await until(() => document.querySelector("#workspace").dataset.inspector === "closed"));

    await go("/dashboard");
    const selected = () => page.locator(".week-day").evaluateAll(all => all.findIndex(d => d.getAttribute("aria-selected") === "true"));
    await page.locator(".week-day").first().focus();
    await press("ArrowRight");
    const second = await selected();
    await press("End");
    const last = await selected();
    await press("Home");
    check("dashboard: arrows, End and Home move between the days", [second, last, await selected()].join() === "1,6,0", [second, last, await selected()].join());

    await go("/focus");
    await page.click("#btnPrimary");
    await page.waitForFunction(() => isRunning);
    await leaveField();
    await press("Space");
    check("focus: Space pauses", await until(() => isPaused));
    await press("Space");
    check("focus: ...and resumes", await until(() => isRunning && !isPaused));
    await press("m");
    check("focus: M answers for the sound", /sound|Muted/i.test(await page.locator("#fxStatus").innerText()));
    const zen = () => page.getAttribute("#fxZenBtn", "aria-pressed"), during = await zen();      // a session starts in it
    await press("Escape");
    check("focus: Esc leaves the distraction-free view", during === "true" && (await zen()) === "false", during);
    const ended = page.waitForResponse(r => r.url().endsWith("/focus/abandon"));
    await page.click("#btnEnd");
    await page.click("#btnEnd");                                                // asks to confirm
    await ended;

    await go("/settings");
    await press("/");
    check("settings: / jumps to the search", await page.evaluate(() => document.activeElement.matches("input") && !!document.activeElement.closest(".settings-search")));
    await page.fill("#f-display_name", "Keyboard Fan");
    const stored = page.waitForResponse(r => r.url().endsWith("/api/settings") && r.request().method() === "POST");
    await press("Control+s");
    check("settings: Ctrl S saves", (await stored).status() === 200);
    clean("shortcuts");

    /* ---- /docs: search, copy, paste ---- */
    await go("/docs");
    await press("/");
    check("docs: / jumps to the search", (await focused()) === "docSearch");
    await page.keyboard.type("exam");
    const entries = () => page.locator("[data-doc]").evaluateAll(all => all.filter(e => e.offsetParent && e.closest("#docs")).map(e => e.innerText));
    const hits = await entries();
    check("docs: the search leaves only what matches", hits.length >= 2 && hits.length <= 6 && hits.some(t => /rest-after-exams/.test(t)) && !(await page.isVisible("#add")), hits.length);
    check("...and says how much that is", (await page.locator("#docStatus").innerText()) === `${hits.length} results`);
    await page.fill("#docSearch", "xyzzy");
    check("docs: nothing found is said in one line", (await entries()).length === 0 && /Nothing matches “xyzzy”/.test(await page.locator("#docStatus").innerText()));
    await press("Escape");
    check("docs: Esc brings everything back", (await page.isVisible("#add")) && (await page.isVisible("#keys")));
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"], { origin: base });
    await page.getByRole("button", { name: "Copy the rule “Leave 30 minutes free after an exam”" }).click();
    check("docs: a rule is copied", await until(() => /^Copied/.test(document.querySelector("#docStatus").textContent)));
    await go("/planner");
    await press("/");
    await press("Control+v");
    check("planner: a finished rule is recognised", /check and save this rule/.test(await page.locator("#plChips").innerText()), await page.locator("#plChips").innerText());
    await press("Enter");
    check("planner: ...and active at once, without AI", await until(() => /^“30 minutes free after an exam” counts from the next plan on\.$/.test(document.querySelector("#plStatus").textContent)), await page.locator("#plStatus").innerText());
    check("...in the sidebar too", await until(() => [...document.querySelectorAll("#plRuleChips .pl-rule-name")].some(n => /exam/.test(n.textContent))));
    clean("docs");
    await page.fill("#plInput", '/rule (defrule oops :hard "x" (slot) (slot-hour');
    await press("Enter");
    check("planner: a broken rule is refused in plain words, and stays in the bar", await until(() => /can’t read this rule/.test(document.querySelector("#plStatus").textContent)) && /oops/.test(await page.inputValue("#plInput")));
    drain(problems);                                                            // the browser logs that 400
  } catch (err) {
    check("the guide ran to the end", false, err.stack || err);
  } finally {
    await close("guide");
    finish();
  }
})();
