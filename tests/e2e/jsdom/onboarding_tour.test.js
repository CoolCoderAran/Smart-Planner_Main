/* Browser-logic tests for onboarding.js, tour.js and the vendored Driver.js, run in jsdom against real
 * rendered pages.   pytest tests/e2e -k jsdom   (needs: npm ci --prefix tests/e2e)                         */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs");
const path = require("path");
const S = path.join(__dirname, "..", "..", "..", "static") + "/";
/* Fixtures (real rendered pages + recorded API payloads) are written by tests/e2e/test_jsdom_suites.py. */
const OUT = (process.env.SYLLABIX_JSDOM_FIXTURES || path.join(__dirname, ".out")) + "/";
setTimeout(() => { console.log("WATCHDOG: test hung"); process.exit(2); }, 100000).unref();
let pass = 0, fail = 0;
const ok = (n, c, x) => { c ? pass++ : fail++; console.log((c ? "PASS " : "FAIL ") + n + (!c && x !== undefined ? "  [" + x + "]" : "")); };
const { until } = require("./wait");
const SCRIPTS = ["theme.js", "prefs.js", "shell.js", "toast.js", "planner_nlp.js", "quick_add.js", "dashboard.js", "vendor/driver/driver.js.iife.js", "onboarding.js", "tour.js"];

function load(file, { fetchImpl, flagTour, zone } = {}) {
  const page = fs.readFileSync(OUT + file, "utf8");
  const html = (zone ? page.replace("<option selected>America/New_York</option>", `<option selected>${zone}</option>`) : page).replace(/<script src="[^"]*"><\/script>/g, "");
  const vc = new VirtualConsole(); let reloads = 0;
  vc.on("jsdomError", (e) => { if (/navigation/i.test(e.message)) reloads++; });
  const dom = new JSDOM(html, { runScripts: "outside-only", url: "http://localhost/dashboard", pretendToBeVisual: true, virtualConsole: vc });
  const w = dom.window;
  Object.defineProperty(w, "__reloads", { get: () => reloads });
  w.matchMedia = (q) => ({ matches: q.includes("min-width: 1280px"), addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
  w.Element.prototype.scrollIntoView = function () {};
  w.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  const calls = []; w.__calls = calls;
  w.fetch = async (url, opts) => { calls.push({ url, opts }); return (fetchImpl || (async () => ({ ok: true, status: 200, json: async () => ({ success: true }) })))(url, opts); };
  if (flagTour) w.sessionStorage.setItem("sp_start_tour", "1");
  w.eval(fs.readFileSync(S + "theme-boot.js", "utf8"));
  for (const f of SCRIPTS) w.eval(fs.readFileSync(S + f, "utf8"));
  return w;
}
const esc = (w, el) => (el || w.document).dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
const progress = (w) => { const p = w.document.querySelector(".driver-popover .driver-popover-progress-text"); return p ? p.textContent : null; };
const next = async (w) => {
  const before = progress(w);
  w.document.querySelector(".driver-popover .driver-popover-next-btn").click();
  await until(() => progress(w) && progress(w) !== before);
};
const tourClosed = (w) => until(() => !w.document.querySelector(".driver-popover"));
const posted = (w, url) => until(() => w.__calls.some(c => c.url === url));

(async () => {
  /* ===== A. first visit: the three welcome steps ===== */
  const API = "/api/onboarding/complete";
  const bodies = (w, url) => w.__calls.filter(c => c.url === url).map(c => JSON.parse(c.opts.body));
  const usable = (w) => [...w.document.querySelectorAll("#onboarding :is(button, input, select)")].filter(c => !c.disabled && !c.closest("[hidden]"));
  const step = (w) => { const s = w.document.querySelector(".ob-step:not([hidden])"); return s && s.dataset.step; };
  const walk = (w, mode, sample) => { w.document.querySelector(`[data-study-mode="${mode}"]`).click(); w.document.querySelector(`[data-sample="${sample}"]`).click(); };
  const type = (w, text) => { const i = w.document.querySelector("#obTask"); i.value = text; i.dispatchEvent(new w.Event("input", { bubbles: true })); };
  const replies = (map) => async (url) => { const [status, body] = map[url] || [200, { success: true }]; return { ok: status < 400, status, json: async () => body }; };
  {
    const w = load("dom_new.html"); const d = w.document; const $ = (s) => d.querySelector(s);
    const ov = $("#onboarding"), ws = $("#workspace");
    ok("A: modal open on first visit, at step 1 of 3", !ov.hidden && ov.getAttribute("data-required") === "true" && step(w) === "1" && $("#obProgress").textContent === "1 of 3");
    ok("A: workspace inert + page scroll locked while asking", ws.hasAttribute("inert") && d.body.classList.contains("ob-lock"));
    ok("A: the focus is in the window, on no card: it would look chosen", d.activeElement === $(".ob-dialog"), d.activeElement && d.activeElement.className);
    ok("A: a rule is offered in words, not as code", /Also add a rule: No math after 7 PM/.test($(".ob-rule").textContent) && !/defrule/.test($(".ob-dialog").textContent));
    ok("A: close button hidden in required mode", $("#obClose").hidden);
    esc(w, ov); ok("A: Escape can't dismiss the steps by accident", !ov.hidden);
    ov.dispatchEvent(new w.MouseEvent("mousedown", { bubbles: true })); ok("A: nor can a click on the backdrop", !ov.hidden);
    ok("A: tour refuses to start over the modal", w.SPTour.start() === false && !d.querySelector(".driver-popover"));
    const btns = usable(w);
    btns[btns.length - 1].focus(); ov.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true }));
    ok("A: Tab from the last control wraps to the first", d.activeElement === btns[0]);
    btns[0].focus(); ov.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Tab", shiftKey: true, bubbles: true, cancelable: true }));
    ok("A: Shift+Tab from the first wraps to the last", d.activeElement === btns[btns.length - 1]);

    $('[data-study-mode="finals_crunch"]').click();
    ok("A: a card moves on to step 2, focused and announced", step(w) === "2" && d.activeElement === $(".ob-dialog") && $(".ob-dialog").getAttribute("aria-labelledby") === "obTitle2");
    $("#obBack").click();
    ok("A: Back shows the answer that was given", step(w) === "1" && $('[data-study-mode="finals_crunch"]').getAttribute("aria-pressed") === "true" && d.activeElement.dataset.studyMode === "finals_crunch");
    walk(w, "finals_crunch", "semester");
    ok("A: step 3 starts in the task field with an example read out", step(w) === "3" && d.activeElement.id === "obTask" && /^For example Lab report .*5:00.*P1 #Bio 45 min/.test($("#obPreview").textContent), $("#obPreview").textContent);
    type(w, "Essay draft p2 #english 1h");
    ok("A: the preview follows what is typed", /^Reads as Essay draft P2 #English 1 h /.test($("#obPreview").textContent), $("#obPreview").textContent);
    ok("A: nothing was sent before Finish", w.__calls.length === 0, w.__calls.length);
    w.fetch = (url, opts) => { w.__calls.push({ url, opts }); return new Promise(() => {}); };   // stays pending
    $("#obFinish").click(); await posted(w, API);
    const post = w.__calls[0], body = JSON.parse(post.opts.body);
    ok("A: Finish posts every answer (JSON + CSRF header)", body.study_mode === "finals_crunch" && body.sample === "semester" && body.skip_sample === false && body.skip === false && !("timezone" in body) && post.opts.headers["X-CSRF-Token"] && post.opts.headers["Content-Type"] === "application/json", post.opts.body);
    ok("A: every control disabled while saving; status announced", usable(w).length === 0 && /Setting up your sample semester/.test($("#obStatus").textContent));
  }
  {
    const w = load("dom_new.html", { fetchImpl: replies({ [API]: [200, { success: true, start_tour: true }] }) });
    walk(w, "balanced", "semester"); type(w, "Lab report fri 5pm p1 #bio 45m"); w.document.querySelector("#obRule").checked = true;
    w.document.querySelector("#obFinish").click(); await until(() => w.__reloads === 1);
    const task = bodies(w, "/planner/quick-add")[0], rule = bodies(w, "/api/rules")[0];
    ok("A: the first task is added after the setup", w.__calls[0].url === API && task.title === "Lab report" && task.priority === 1 && task.due_time === "17:00" && task.subject === "Bio" && task.estimated_minutes === 45, JSON.stringify(task));
    ok("A: ...and the rule, if it was ticked", /^\(defrule no-late-math :hard/.test(rule.lisp_code), JSON.stringify(rule));
    ok("A: success flags the tour for after the reload", w.sessionStorage.getItem("sp_start_tour") === "1");
    ok("A: success reloads the page (server-rendered sample data)", w.__reloads === 1, w.__reloads);
  }
  {
    const w = load("dom_new.html", { fetchImpl: replies({ [API]: [500, { error: "Boom from server" }] }) });
    walk(w, "daily_flow", "none"); w.document.querySelector("#obFinish").click();
    await until(() => w.document.querySelector("#obStatus").classList.contains("is-error"));
    ok("A: server error shown inline; controls usable again", w.document.querySelector("#obStatus").textContent === "Boom from server" && usable(w).length > 0);
    ok("A: no reload / no tour flag after an error", w.__reloads === 0 && !w.sessionStorage.getItem("sp_start_tour"));
  }
  {
    const w = load("dom_new.html", { fetchImpl: replies({ "/planner/quick-add": [400, { error: "No such day." }] }) });
    walk(w, "daily_flow", "none"); type(w, "Essay draft"); w.document.querySelector("#obFinish").click();
    await until(() => w.document.querySelector("#obStatus").classList.contains("is-error"));
    ok("A: a task that can't be added doesn't undo the setup", /Your setup is saved.*No such day/.test(w.document.querySelector("#obStatus").textContent), w.document.querySelector("#obStatus").textContent);
    w.document.querySelector("#obFinish").click(); await until(() => bodies(w, "/planner/quick-add").length === 2);
    ok("A: ...and a second try repeats only the task", bodies(w, API).length === 1);
    await until(() => !w.document.querySelector("#obSkip").disabled); w.document.querySelector("#obSkip").click(); await until(() => w.__reloads === 1);
    ok("A: ...or the student goes on without it", bodies(w, "/planner/quick-add").length === 2);
  }
  {
    const w = load("dom_new.html", { fetchImpl: async () => { throw new Error("offline"); } });
    w.document.querySelector("#obSkip").click();
    await until(() => /Couldn.t reach the server/.test(w.document.querySelector("#obStatus").textContent));
    ok("A: network failure -> friendly message, can retry", !w.document.querySelector("#obSkip").disabled && w.__reloads === 0);
  }
  {
    const w = load("dom_new.html"); w.document.querySelector("#obSkip").click(); await until(() => w.__reloads === 1);
    const body = bodies(w, API)[0];
    ok("A: 'Skip setup' records a skip, not an answer (no sample, no tour)", body.skip === true && body.study_mode === null && body.skip_sample === true && w.__calls.length === 1 && !w.sessionStorage.getItem("sp_start_tour"), JSON.stringify(body));
  }
  {
    const w = load("dom_new.html"); w.document.querySelector('[data-study-mode="finals_crunch"]').click(); w.document.querySelector("#obSkip").click(); await posted(w, API);
    ok("A: skipping later keeps the answers given so far", bodies(w, API)[0].study_mode === "finals_crunch" && bodies(w, API)[0].skip === true);
  }
  {
    const w = load("dom_new.html"); w.document.querySelector("#obLater").click(); w.document.querySelector('[data-sample="none"]').click();
    type(w, "/rule no math after 7pm"); w.document.querySelector("#obFinish").click();
    ok("A: a rule typed as a task is explained, not saved as one", /Rules go in the Planner/.test(w.document.querySelector("#obStatus").textContent) && w.__calls.length === 0);
    type(w, ""); w.document.querySelector("#obFinish").click(); await posted(w, API);
    ok("A: 'Decide later' leaves the study mode open", bodies(w, API)[0].study_mode === null && bodies(w, API)[0].skip === true);
  }
  {
    const w = load("dom_new.html", { fetchImpl: replies({ [API]: [400, { error: "That timezone isn't recognised.", code: "INVALID_TIMEZONE" }] }) });
    const zone = w.document.querySelector("#obZone"), saved = zone.value;
    ok("A: the time zone starts at the saved one, with its clock", saved === "America/New_York" && /^It’s \d+:\d\d/.test(w.document.querySelector("#obClock").textContent), w.document.querySelector("#obClock").textContent);
    zone.value = "Asia/Tokyo"; zone.dispatchEvent(new w.Event("change", { bubbles: true }));
    walk(w, "balanced", "none"); w.document.querySelector("#obFinish").click();
    await until(() => w.document.querySelector("#obStatus").classList.contains("is-error"));
    const odd = load("dom_new.html", { zone: "Mars/Olympus" });
    ok("A: a saved zone this browser doesn't know can't trap the student", step(odd) === "1" && odd.document.querySelector("#obZone").value !== "Mars/Olympus" && odd.document.activeElement.classList.contains("ob-dialog"));
    ok("A: a changed time zone is sent; a refused one leads back to step 1", bodies(w, API)[0].timezone === "Asia/Tokyo" && step(w) === "1" && zone.value === saved && /timezone/.test(w.document.querySelector("#obStatus").textContent));
  }

  /* ===== B. sample data: banner + 3-step tour ===== */
  {
    const w = load("dom_sample.html"); const d = w.document; const $ = (s) => d.querySelector(s);
    ok("B: modal hidden after onboarding; workspace usable", $("#onboarding").hidden && !$("#workspace").hasAttribute("inert"));
    const bar = $("#sampleBar");
    ok("B: banner visible with the 1-click clear button", bar && !bar.hidden && /Clear sample data & start fresh/.test($("#sampleClear").textContent));
    $("#sampleDismiss").click();
    ok("B: banner dismissible (remembered this session)", bar.hidden && w.sessionStorage.getItem("sp_sample_dismissed") === "1");
    ok("B: dismissal is per-session (returns in a new tab/visit)", !load("dom_sample.html").document.querySelector("#sampleBar").hidden);

    ok("B: help/tour button in the header", !!$("#tourBtn") && /tour/i.test($("#tourBtn").getAttribute("aria-label")));
    ok("B: SPTour.start() begins the tour", w.SPTour.start() === true);
    let pop = $(".driver-popover");
    ok("B: popover themed with sp-tour; labelled dialog", pop && pop.classList.contains("sp-tour") && pop.getAttribute("role") === "dialog" && pop.getAttribute("aria-label") === "Syllabix tour");
    ok("B: step 1 = Dictation Bar", /Capture anything, hands-free/.test(pop.querySelector(".driver-popover-title").textContent) && /with its day, time, course and length\. Or press the microphone/.test(pop.querySelector(".driver-popover-description").textContent));
    ok("B: progress '1 of 3'", /1 of 3/.test(pop.querySelector(".driver-popover-progress-text").textContent), pop.querySelector(".driver-popover-progress-text").textContent);
    ok("B: step 1 highlights #dictation", $("#dictation").classList.contains("driver-active-element"));
    await until(() => d.querySelector(".driver-overlay")); ok("B: overlay rendered", !!d.querySelector(".driver-overlay"));
    await next(w); pop = $(".driver-popover");
    ok("B: step 2 = Adaptive Schedule Canvas (#schedule)", /adaptive schedule/i.test(pop.querySelector(".driver-popover-title").textContent) && $("#schedule").classList.contains("driver-active-element") && /2 of 3/.test(pop.querySelector(".driver-popover-progress-text").textContent));
    pop.querySelector(".driver-popover-prev-btn").click(); await until(() => /1 of 3/.test(progress(w) || ""));
    ok("B: Back returns to step 1", /Capture anything/.test($(".driver-popover .driver-popover-title").textContent));
    await next(w); await next(w); pop = $(".driver-popover");
    ok("B: step 3 = Terra Context drawer (#inspector), '3 of 3'", /Syllabix Intelligence context/.test(pop.querySelector(".driver-popover-title").textContent) && $("#inspector").classList.contains("driver-active-element") && /3 of 3/.test(pop.querySelector(".driver-popover-progress-text").textContent));
    ok("B: drawer is open for step 3", w.SPShell.isInspectorOpen());
    ok("B: step 3 primary CTA is 'Keep exploring'", /Keep exploring/.test(pop.querySelector(".driver-popover-next-btn").textContent), pop.querySelector(".driver-popover-next-btn").textContent);
    const cta = pop.querySelector(".sp-tour-clear");
    ok("B: step 3 also offers 'Clear sample data & start fresh'", cta && /Clear sample data & start fresh/.test(cta.textContent));
    cta.click(); await until(() => w.__reloads === 1);
    ok("B: that CTA calls /api/onboarding/clear-sample then reloads", w.__calls.some(c => c.url === "/api/onboarding/clear-sample") && w.__reloads === 1, w.__reloads);
  }
  {
    const w = load("dom_sample.html"); const d = w.document;
    w.SPTour.start(); await next(w); await next(w);
    d.querySelector(".driver-popover .driver-popover-next-btn").click(); await tourClosed(w);
    ok("B: 'Keep exploring' closes the tour without touching data", !d.querySelector(".driver-popover") && !w.__calls.some(c => c.url === "/api/onboarding/clear-sample"));
    d.querySelector("#tourBtn").click(); await until(() => d.querySelector(".driver-popover"));
    ok("B: replay from the header button works", !!d.querySelector(".driver-popover"));
    d.querySelector(".driver-popover-close-btn").click(); await tourClosed(w);
    ok("B: closing mid-tour with X works; can replay again", !d.querySelector(".driver-popover") && w.SPTour.start() === true);
  }
  {
    const w = load("dom_sample.html", { fetchImpl: async () => ({ ok: false, status: 500, json: async () => ({ error: "Nope" }) }) });
    w.document.querySelector("#sampleClear").click(); await until(() => w.document.querySelector("#sampleStatus").textContent === "Nope");
    ok("B: banner clear failure -> error shown, button re-enabled, no reload", w.document.querySelector("#sampleStatus").textContent === "Nope" && !w.document.querySelector("#sampleClear").disabled && w.__reloads === 0);
  }
  {
    const w = load("dom_sample.html"); w.document.querySelector("#sampleClear").click(); await until(() => w.__reloads === 1);
    ok("B: banner clear posts to /api/onboarding/clear-sample and reloads", w.__calls.some(c => c.url === "/api/onboarding/clear-sample") && w.__reloads === 1, w.__reloads);
  }
  {
    const w = load("dom_sample.html", { flagTour: true }); await until(() => w.document.querySelector(".driver-popover"));
    ok("B: tour auto-starts once after onboarding (flag consumed)", !!w.document.querySelector(".driver-popover") && w.sessionStorage.getItem("sp_start_tour") === null);
  }

  /* ===== C. after clearing ===== */
  {
    const w = load("dom_clear.html"); const d = w.document;
    ok("C: no sample banner once cleared", !d.querySelector("#sampleBar"));
    w.SPTour.start(); await next(w); await next(w);
    ok("C: replayed tour ends with only 'Keep exploring'", !!d.querySelector(".driver-popover") && !d.querySelector(".sp-tour-clear") && /Keep exploring/.test(d.querySelector(".driver-popover-next-btn").textContent));
  }
  {
    const w = load("dom_clear.html"); const d = w.document;
    w.SPShell.closeInspector(); w.SPTour.start(); await next(w); await next(w);
    const during = w.SPShell.isInspectorOpen();
    d.querySelector(".driver-popover .driver-popover-next-btn").click(); await tourClosed(w);
    ok("C: drawer opens for step 3 then returns to how the student had it", during === true && w.SPShell.isInspectorOpen() === false);
    ok("C: the tour never changed the saved drawer preference", w.localStorage.getItem("sp_dash_panel") === null);
  }

  /* ===== D. recalibrate ===== */
  {
    const w = load("dom_sample.html"); const d = w.document; const ov = d.querySelector("#onboarding");
    d.querySelector("#changeFocus").click();
    ok("D: 'Change focus' reopens it as dismissible", !ov.hidden && ov.getAttribute("data-required") === "false" && !d.querySelector("#obClose").hidden);
    esc(w, ov);
    ok("D: Escape closes it and returns the workspace", ov.hidden && !d.querySelector("#workspace").hasAttribute("inert"));
    ok("D: current mode is marked", !!d.querySelector(".ob-card.is-current"));
    d.querySelector("#changeFocus").click(); d.querySelector('[data-study-mode="daily_flow"]').click(); await until(() => w.__reloads === 1);
    ok("D: a new focus is one question, saved at once", bodies(w, API)[0].study_mode === "daily_flow" && !d.querySelector('.ob-step[data-step="2"]'));
  }
  console.log(`\n${pass} passed, ${fail} failed`); process.exit(fail ? 1 : 0);
})();


