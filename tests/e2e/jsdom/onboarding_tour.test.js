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
const SCRIPTS = ["theme.js", "prefs.js", "dashboard.js", "vendor/driver/driver.js.iife.js", "onboarding.js", "tour.js"];

function load(file, { fetchImpl, flagTour } = {}) {
  const html = fs.readFileSync(OUT + file, "utf8").replace(/<script src="[^"]*"><\/script>/g, "");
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
  /* ===== A. first visit: the one-question modal ===== */
  {
    const w = load("dom_new.html"); const d = w.document; const $ = (s) => d.querySelector(s);
    const ov = $("#onboarding"), ws = $("#workspace");
    ok("A: modal open on first visit", !ov.hidden && ov.getAttribute("data-required") === "true");
    ok("A: workspace inert + page scroll locked while asking", ws.hasAttribute("inert") && d.body.classList.contains("ob-lock"));
    ok("A: focus lands on a card", d.activeElement && d.activeElement.classList.contains("ob-card"), d.activeElement && d.activeElement.className);
    ok("A: close button hidden in required mode", $("#obClose").hidden);
    esc(w, ov); ok("A: Escape can't dismiss the first answer", !ov.hidden);
    ov.dispatchEvent(new w.MouseEvent("mousedown", { bubbles: true })); ok("A: backdrop click can't dismiss it", !ov.hidden);
    ok("A: tour refuses to start over the modal", w.SPTour.start() === false && !d.querySelector(".driver-popover"));
    const btns = [...ov.querySelectorAll("button:not([disabled]):not([hidden])")];
    btns[btns.length - 1].focus(); ov.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true }));
    ok("A: Tab from the last control wraps to the first", d.activeElement === btns[0]);
    btns[0].focus(); ov.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Tab", shiftKey: true, bubbles: true, cancelable: true }));
    ok("A: Shift+Tab from the first wraps to the last", d.activeElement === btns[btns.length - 1]);
    w.fetch = (url, opts) => { w.__calls.push({ url, opts }); return new Promise(() => {}); };   // stays pending
    d.querySelector('[data-study-mode="finals_crunch"]').click(); await posted(w, "/api/onboarding/complete");
    const post = w.__calls.find(c => c.url === "/api/onboarding/complete");
    ok("A: card click posts study_mode (JSON + CSRF header)", post && JSON.parse(post.opts.body).study_mode === "finals_crunch" && post.opts.headers["X-CSRF-Token"] && post.opts.headers["Content-Type"] === "application/json", post && post.opts.body);
    ok("A: cards + skip disabled while saving; status announced", [...d.querySelectorAll(".ob-card")].every(c => c.disabled) && $("#obSkip").disabled && /Setting up your week/.test($("#obStatus").textContent));
  }
  {
    const w = load("dom_new.html", { fetchImpl: async () => ({ ok: true, status: 200, json: async () => ({ success: true, start_tour: true }) }) });
    w.document.querySelector('[data-study-mode="balanced"]').click(); await until(() => w.__reloads === 1);
    ok("A: success flags the tour for after the reload", w.sessionStorage.getItem("sp_start_tour") === "1");
    ok("A: success reloads the page (server-rendered sample week)", w.__reloads === 1, w.__reloads);
  }
  {
    const w = load("dom_new.html", { fetchImpl: async () => ({ ok: false, status: 500, json: async () => ({ error: "Boom from server" }) }) });
    w.document.querySelector('[data-study-mode="daily_flow"]').click();
    await until(() => w.document.querySelector("#obStatus").classList.contains("is-error"));
    const st = w.document.querySelector("#obStatus");
    ok("A: server error shown inline; cards usable again", st.textContent === "Boom from server" && st.classList.contains("is-error") && [...w.document.querySelectorAll(".ob-card")].every(c => !c.disabled));
    ok("A: no reload / no tour flag after an error", w.__reloads === 0 && !w.sessionStorage.getItem("sp_start_tour"));
  }
  {
    const w = load("dom_new.html", { fetchImpl: async () => { throw new Error("offline"); } });
    w.document.querySelector('[data-study-mode="balanced"]').click();
    await until(() => /Couldn.t reach the server/.test(w.document.querySelector("#obStatus").textContent));
    ok("A: network failure -> friendly message, can retry", /Couldn.t reach the server/.test(w.document.querySelector("#obStatus").textContent) && !w.document.querySelector(".ob-card").disabled);
  }
  {
    const w = load("dom_new.html"); w.document.querySelector("#obSkip").click(); await posted(w, "/api/onboarding/complete");
    const body = JSON.parse(w.__calls.find(c => c.url === "/api/onboarding/complete").opts.body);
    ok("A: 'Skip for now' posts skip_sample (no sample, no tour)", body.skip_sample === true && body.study_mode === "balanced");
  }

  /* ===== B. sample week: banner + 3-step tour ===== */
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
    ok("B: step 1 = Dictation Bar", /Capture anything, hands-free/.test(pop.querySelector(".driver-popover-title").textContent) && /Typing works today/.test(pop.querySelector(".driver-popover-description").textContent));
    ok("B: progress '1 of 3'", /1 of 3/.test(pop.querySelector(".driver-popover-progress-text").textContent), pop.querySelector(".driver-popover-progress-text").textContent);
    ok("B: step 1 highlights #dictation", $("#dictation").classList.contains("driver-active-element"));
    await until(() => d.querySelector(".driver-overlay")); ok("B: overlay rendered", !!d.querySelector(".driver-overlay"));
    await next(w); pop = $(".driver-popover");
    ok("B: step 2 = Adaptive Schedule Canvas (#schedule)", /adaptive schedule/i.test(pop.querySelector(".driver-popover-title").textContent) && $("#schedule").classList.contains("driver-active-element") && /2 of 3/.test(pop.querySelector(".driver-popover-progress-text").textContent));
    pop.querySelector(".driver-popover-prev-btn").click(); await until(() => /1 of 3/.test(progress(w) || ""));
    ok("B: Back returns to step 1", /Capture anything/.test($(".driver-popover .driver-popover-title").textContent));
    await next(w); await next(w); pop = $(".driver-popover");
    ok("B: step 3 = Terra Context drawer (#inspector), '3 of 3'", /Syllabix Intelligence context/.test(pop.querySelector(".driver-popover-title").textContent) && $("#inspector").classList.contains("driver-active-element") && /3 of 3/.test(pop.querySelector(".driver-popover-progress-text").textContent));
    ok("B: drawer is open for step 3", w.SPWorkspace.isInspectorOpen());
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
    w.SPWorkspace.closeInspector(); w.SPTour.start(); await next(w); await next(w);
    const during = w.SPWorkspace.isInspectorOpen();
    d.querySelector(".driver-popover .driver-popover-next-btn").click(); await tourClosed(w);
    ok("C: drawer opens for step 3 then returns to how the student had it", during === true && w.SPWorkspace.isInspectorOpen() === false);
    ok("C: the tour never changed the saved drawer preference", w.localStorage.getItem("sp_ws_inspector") === null);
  }

  /* ===== D. recalibrate ===== */
  {
    const w = load("dom_sample.html"); const d = w.document; const ov = d.querySelector("#onboarding");
    d.querySelector("#changeFocus").click();
    ok("D: 'Change focus' reopens it as dismissible", !ov.hidden && ov.getAttribute("data-required") === "false" && !d.querySelector("#obClose").hidden);
    esc(w, ov);
    ok("D: Escape closes it and returns the workspace", ov.hidden && !d.querySelector("#workspace").hasAttribute("inert"));
    ok("D: current mode is marked", !!d.querySelector(".ob-card.is-current"));
  }
  console.log(`\n${pass} passed, ${fail} failed`); process.exit(fail ? 1 : 0);
})();


