/* The dashboard's side panel, the question that leads to it and the energy picker in it: the real dashboard.js in jsdom against
 * real rendered pages and recorded answers.   pytest tests/e2e -k jsdom   (needs: npm ci --prefix tests/e2e)        */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs"), path = require("path");
const { nextTurn, until, heldPosts } = require("./wait");
const S = path.join(__dirname, "..", "..", "..", "static") + "/";
/* Fixtures (real rendered pages + recorded API payloads) are written by tests/e2e/test_jsdom_suites.py. */
const OUT = (process.env.SYLLABIX_JSDOM_FIXTURES || path.join(__dirname, ".out")) + "/";
setTimeout(() => { console.log("WATCHDOG: hung"); process.exit(2); }, 30000).unref();
let pass = 0, fail = 0;
const ok = (n, c, x) => { c ? pass++ : fail++; console.log((c ? "PASS " : "FAIL ") + n + (!c && x !== undefined ? "  [" + JSON.stringify(x) + "]" : "")); };
const page = (name) => fs.readFileSync(OUT + name, "utf8").replace(/<script src="[^"]*"><\/script>/g, "");
const BEFORE = page("energy_before.html"), LOW = page("energy_low.html"), API = JSON.parse(fs.readFileSync(OUT + "energy_api.json", "utf8"));

function load(html, { wide = true, storage = {}, blocked = false } = {}) {
  const errors = [], vc = new VirtualConsole();
  vc.on("jsdomError", e => errors.push(e.message)); vc.on("error", e => errors.push(String(e)));
  const w = new JSDOM(html, { runScripts: "outside-only", url: "http://localhost/dashboard", pretendToBeVisual: true, virtualConsole: vc }).window;
  w.__errors = errors;
  w.matchMedia = (q) => ({ matches: q.includes(wide ? "min-width: 1280px" : "max-width: 899px"), addEventListener() {}, removeEventListener() {} });
  Object.entries(storage).forEach(([k, v]) => w.localStorage.setItem(k, v));
  if (blocked) Object.defineProperty(w, "localStorage", { get() { throw new w.DOMException("blocked", "SecurityError"); } });
  heldPosts(w, () => w.page); w.page = html;
  for (const f of ["theme-boot.js", "theme.js", "prefs.js", "shell.js", "toast.js", "planner_nlp.js", "quick_add.js", "dashboard.js"]) w.eval(fs.readFileSync(S + f, "utf8"));
  return w;
}
const parts = (w) => {
  const d = w.document, $ = (s) => d.querySelector(s);
  return {
    d, $, open: () => $("#workspace").dataset.inspector === "open", nudge: () => $("#energyNudge"), note: () => $("#energyNote").textContent.trim(),
    pressed: () => [...d.querySelectorAll('.energy-level[aria-pressed="true"]')].map(b => b.dataset.level).join(), level: (name) => $(`.energy-level[data-level="${name}"]`),
    quiet: () => $("#energyNudge").classList.contains("is-quiet"), toast: () => [...d.querySelectorAll(".toast:not(.leaving) .toast-text")].map(t => t.textContent).pop(),
    idle: () => !$("#energy").hasAttribute("aria-busy") && !$("#schedule").hasAttribute("aria-busy"), post: async () => { await until(() => w.__posts.length); return w.__posts.shift(); },
    esc: () => d.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true })),
  };
};

(async () => {
  /* ===== a wide screen: closed until it is opened, and then as the student leaves it ===== */
  {
    const w = load(BEFORE), p = parts(w);
    ok("the panel is closed at first, and nothing in it can be reached", !p.open() && p.$("#inspector").hasAttribute("inert") && p.$("#inspectorToggle").getAttribute("aria-expanded") === "false");
    ok("the question is there", !p.quiet() && /Energy today\?/.test(p.nudge().textContent) && !p.pressed());
    p.nudge().click();
    ok("it opens the panel at the picker", p.open() && !p.$("#inspector").hasAttribute("inert") && p.d.activeElement === p.level("low"));
    ok("...which doesn't cover the page", p.$("#scrim").hidden && !p.$(".ws-main").hasAttribute("inert"));
    ok("next time it is open", parts(load(BEFORE, { storage: { ...w.localStorage } })).open());
    p.$("#inspectorClose").click();
    ok("closed again, the keyboard is back at the question", !p.open() && p.d.activeElement === p.nudge());
    ok("...and it is quiet for the rest of the day", p.quiet() && w.localStorage.getItem("sp_energy_seen") === p.nudge().dataset.day);
    const storage = { ...w.localStorage };
    ok("...also after a reload", parts(load(BEFORE, { storage })).quiet() && !parts(load(BEFORE, { storage })).open());
    ok("the next day it asks again", !parts(load(BEFORE.replace(/data-day="[\d-]+">\s*<svg class="battery"/, 'data-day="2099-01-01"><svg class="battery"'), { storage })).quiet());
    p.$("#inspectorToggle").click(); const opened = p.open(); p.$("#inspectorToggle").click();
    ok("the button in the header opens and closes it, too", opened && !p.open());
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== a private window, where nothing can be stored ===== */
  {
    const w = load(BEFORE, { blocked: true }), p = parts(w);
    p.nudge().click(); p.$("#inspectorClose").click();
    ok("without storage it is quiet as long as the page is open", !p.open() && p.quiet() && !w.__errors.length, w.__errors);
  }

  /* ===== the tour borrows the panel ===== */
  {
    const w = load(BEFORE), p = parts(w);
    w.SPShell.openInspector(); const during = w.SPShell.isInspectorOpen(); w.SPShell.closeInspector();
    ok("the tour opens and closes it without a trace", during && !p.open() && !p.quiet() && w.localStorage.getItem("sp_dash_panel") === null);
  }

  /* ===== a small screen: a drawer that never opens by itself ===== */
  {
    const w = load(BEFORE, { wide: false, storage: { sp_dash_panel: "open" } }), p = parts(w);
    ok("small: closed, whatever the big screen remembers", !p.open());
    p.nudge().click();
    ok("small: over the page, and Tab stays in it", p.open() && !p.$("#scrim").hidden && p.$(".ws-main").hasAttribute("inert") && p.d.activeElement === p.level("low"));
    p.esc();
    ok("small: Esc closes it, back to the question", !p.open() && p.d.activeElement === p.nudge() && p.quiet());
    p.$("#inspectorToggle").click(); p.$("#scrim").click();
    ok("small: so does a tap beside it", !p.open() && p.$("#scrim").hidden);
    ok("small: what the big screen remembers stays", w.localStorage.getItem("sp_dash_panel") === "open");
  }

  /* ===== one tap plans the day ===== */
  {
    const w = load(BEFORE), p = parts(w), live = p.$("#energyNote");
    p.nudge().click(); p.level("low").focus(); p.level("low").click();
    ok("low: shown at once", p.pressed() === "low" && !p.idle() && p.note() === "Planning your day…" && p.$("#energyUndo").hidden, p.note());
    p.level("high").click();
    let sent = await p.post();
    ok("low: sent once, a second tap has to wait", sent.url === "/api/energy" && sent.body.level === "low" && sent.csrf && !w.__posts.length && p.pressed() === "low");
    w.page = LOW; sent.answer(API.low); await until(p.idle);
    ok("low: says what came of it, in the same live region", p.note() === `${API.low.energy.note.head} ${API.low.energy.note.text}` && live === p.$("#energyNote") && live.getAttribute("role") === "status", p.note());
    ok("low: can be taken back, and the keyboard is where it was", !p.$("#energyUndo").hidden && p.d.activeElement === p.level("low"));
    ok("low: the page follows without a reload", new RegExp(`Low energy · ${API.low.energy.minutes_left} min left today`).test(p.nudge().textContent) && p.quiet() && /Low energy/.test(p.$("#pacingText").textContent), p.nudge().textContent);
    p.level("low").click(); await nextTurn();
    ok("low: the level that is chosen already does nothing", !w.__posts.length && p.idle());

    p.$("#energyUndo").focus(); p.$("#energyUndo").click();
    ok("undo: at once, and the focus isn't lost with the button", !p.pressed() && /back/.test(p.note()) && p.d.activeElement === p.level("low"));
    sent = await p.post(); w.page = BEFORE; sent.answer(API.back); await until(p.idle);
    ok("undo: the day is as it was, and it may ask again", sent.body.level === null && p.note() === "Your day is as it was before." && p.$("#energyUndo").hidden && /Energy today\?/.test(p.nudge().textContent), p.note());
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== when it doesn't work ===== */
  {
    const w = load(LOW), p = parts(w), was = p.note();
    ok("a reload shows the level, what came of it and Undo", p.pressed() === "low" && was.startsWith(API.low.energy.note.head) && !p.$("#energyUndo").hidden && p.quiet());
    p.level("high").click(); (await p.post()).answer({ error: "Too many energy plans in a short period." }, 429); await until(p.idle);
    ok("refused: the level before is back, and a toast says why", p.pressed() === "low" && p.note() === was && !p.$("#energyUndo").hidden && p.toast() === "Too many energy plans in a short period.", p.toast());
    p.level("okay").click(); (await p.post()).cut(); await until(p.idle);
    ok("no connection: the same", p.pressed() === "low" && p.note() === was && /Couldn’t reach the server/.test(p.toast()));
    p.level("high").click(); const sent = await p.post(); const real = w.fetch;
    w.fetch = async (...args) => (args[1] && args[1].method === "POST" ? real(...args) : { ok: false, status: 500 });
    sent.answer({ success: true, energy: { level: "high", undo: true, minutes_left: 90, note: { head: "More <b>today</b>.", text: "“<img src=x>” comes on top." } } }); await until(p.idle);
    ok("saved, but the page can't be renewed: the level stays and the toast says so", p.pressed() === "high" && /^Saved, but the schedule/.test(p.toast()));
    ok("a title is text, never markup", p.note() === "More <b>today</b>. “<img src=x>” comes on top." && !p.$("#energyNote img"));
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== renewing the page leaves a question alone that hasn't changed: it would slide in again ===== */
  {
    const w = load(BEFORE), p = parts(w), question = p.nudge();
    p.$(".task-check-form").dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
    (await p.post()).answer({ success: true, undo: {} }); await until(() => !w.__loading); await nextTurn();
    ok("a ticked task doesn't make it ask again", p.nudge() === question && question.isConnected);
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})();
