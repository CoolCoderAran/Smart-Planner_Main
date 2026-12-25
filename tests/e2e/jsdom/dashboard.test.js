/* The dashboard: the real dashboard.js in jsdom against real rendered pages and the real recorded answers to "Plan my week".
 *   pytest tests/e2e -k jsdom   (needs: npm ci --prefix tests/e2e)                                                        */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs"), path = require("path");
const S = path.join(__dirname, "..", "..", "..", "static") + "/";
/* Fixtures (real rendered pages + recorded API payloads) are written by tests/e2e/test_jsdom_suites.py. */
const OUT = (process.env.SYLLABIX_JSDOM_FIXTURES || path.join(__dirname, ".out")) + "/";
setTimeout(() => { console.log("WATCHDOG: hung"); process.exit(2); }, 30000).unref();
let pass = 0, fail = 0;
const ok = (n, c, x) => { c ? pass++ : fail++; console.log((c ? "PASS " : "FAIL ") + n + (!c && x !== undefined ? "  [" + x + "]" : "")); };
const { nextTurn, until, heldPosts } = require("./wait");
const read = (name) => fs.readFileSync(OUT + name, "utf8");
const strip = (html) => html.replace(/<script src="[^"]*"><\/script>/g, "");
const BEFORE = strip(read("dash_before.html")), TICKED = read("dash_ticked.html"), AFTER = read("dash_planned.html");
const API = JSON.parse(read("dash_api.json"));

function load(routes, page = BEFORE, saved = {}) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on("jsdomError", e => errors.push(e.message));
  vc.on("error", e => errors.push(String(e)));
  const dom = new JSDOM(page, { runScripts: "outside-only", url: "http://localhost/dashboard", pretendToBeVisual: true, virtualConsole: vc });
  const w = dom.window; w.__errors = errors; w.__calls = [];
  w.matchMedia = (q) => ({ matches: q.includes("min-width: 1280px"), addEventListener() {}, removeEventListener() {} });
  for (const [key, value] of Object.entries(saved)) w.localStorage.setItem(key, value);
  const json = (data, status = 200) => ({ ok: status < 400, status, json: async () => data, text: async () => JSON.stringify(data) });
  w.fetch = async (url, o = {}) => {
    const method = (o.method || "GET").toUpperCase(), p = url.split("?")[0];
    w.__calls.push({ method, url: p, body: o.body ? JSON.parse(o.body) : null });
    await nextTurn();
    const r = routes[`${method} ${p}`];
    if (r) return r(json);
    return json({ error: "unexpected " + method + " " + p }, 500);
  };
  w.eval(fs.readFileSync(S + "theme-boot.js", "utf8"));
  for (const f of ["theme.js", "prefs.js", "toast.js", "planner_nlp.js", "dashboard.js"]) w.eval(fs.readFileSync(S + f, "utf8"));
  return w;
}
const happy = {
  "POST /api/intelligence/rebalance": (j) => j(API.preview),
  "POST /api/intelligence/rebalance/apply": (j) => j(API.apply),
  "GET /dashboard": () => ({ ok: true, status: 200, text: async () => AFTER }),
};
const status = (w) => w.document.getElementById("weekStatus"), button = (w) => w.document.getElementById("planBtn");
const busy = (w) => w.document.getElementById("schedule").hasAttribute("aria-busy");
const studyTitles = (w) => [...w.document.querySelectorAll(".tl-event strong")].map(e => e.textContent).filter(t => t.startsWith("Study"));
const card = (w) => { const row = w.document.querySelector("#startWith .task-row"); return row && row.querySelector(".task-title").textContent; };
const later = " You can undo it later, too: Syllabix AI → History.";

(async () => {
  ok("recorded plan has blocks to apply", API.preview.proposal_id && API.apply.created >= 1, JSON.stringify(API.apply));

  /* ===== Plan my week: preview -> apply -> the page is renewed in place ===== */
  {
    const w = load(happy), d = w.document, btn = button(w);
    const tabs = [...d.querySelectorAll(".week-day")];
    tabs[3].click();
    const picked = tabs[3].getAttribute("data-day");
    ok("no study blocks before", studyTitles(w).length === 0);
    btn.focus(); btn.click(); btn.click();
    ok("it says that it is working, and the keyboard stays where it is", busy(w) && /^Planning your week/.test(status(w).textContent) && d.activeElement === btn && !btn.disabled);
    await until(() => !busy(w));
    const seq = w.__calls.map(c => `${c.method} ${c.url}`);
    ok("pressed twice, planned once: the existing routes in order, then the page again", JSON.stringify(seq) === JSON.stringify(
      ["POST /api/intelligence/rebalance", "POST /api/intelligence/rebalance/apply", "GET /dashboard"]), seq);
    ok("preview asks for a 7-day horizon", w.__calls[0].body.horizon_days === 7);
    ok("apply sends the stored proposal + recommended option",
      w.__calls[1].body.proposal_id === API.preview.proposal_id && w.__calls[1].body.option === API.preview.best);
    ok("schedule refreshed with the saved study blocks", studyTitles(w).length === API.apply.created, studyTitles(w));
    ok("it says in plain words what has changed", !status(w).classList.contains("is-error") &&
      status(w).textContent === `Your week is planned: ${API.apply.created} study block${API.apply.created === 1 ? "" : "s"} added.` + later, status(w).textContent);
    ok("the keyboard is on the new button", button(w) !== btn && d.activeElement === button(w));
    ok("selected day kept across the refresh", d.querySelector(".week-day.is-selected").getAttribute("data-day") === picked
      && !d.getElementById("day-" + picked).hidden);
    ok("one of everything (no duplication)", [".week", "#startWith .task-row", "#planBtn", ".day-panel:not([hidden])"].every(s => d.querySelectorAll(s).length === 1) && d.querySelectorAll(".metric").length === 5);
    const fresh = [...d.querySelectorAll(".week-day")];
    fresh[1].click();
    ok("new tabs are wired (click)", fresh[1].getAttribute("aria-selected") === "true" && !d.getElementById("day-" + fresh[1].getAttribute("data-day")).hidden);
    fresh[1].dispatchEvent(new w.KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    ok("new tabs are wired (keyboard)", fresh[2].getAttribute("aria-selected") === "true");
    button(w).click(); ok("...and so is the button", busy(w)); await until(() => !busy(w));
    ok("no script errors", w.__errors.length === 0, w.__errors);
  }
  for (const [changes, words] of [[{ created: 2, moved: 1, removed: 3 }, "Your week is planned: 2 study blocks added, 1 moved, 3 removed." + later],
                                  [{ created: 0, moved: 0, removed: 0, revision_id: null }, "Your week is already well planned. Nothing had to change."]]) {
    const w = load({ ...happy, "POST /api/intelligence/rebalance/apply": (j) => j({ ...API.apply, ...changes }) });
    button(w).click(); await until(() => !busy(w));
    ok("what changed: " + words.slice(0, 50) + "…", status(w).textContent === words && !!w.document.querySelector(".toast-action") === (changes.created > 0), status(w).textContent);
  }

  {
    const page = read("dash_look_back.html"), w = load({ ...happy, "GET /dashboard": () => ({ ok: true, status: 200, text: async () => page }) }, strip(page));
    button(w).focus(); button(w).click(); await until(() => !busy(w));
    ok("the keyboard is on the button also if “Look back” stands before it", /Look back/.test(w.document.getElementById("weekFix").textContent) && w.document.activeElement === button(w), w.document.activeElement.textContent);
  }

  /* ===== it can't be planned: a message, nothing applied, and the button works again ===== */
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance": (j) => j({ error: "Too many week plans in a short period. Please wait a moment and try again.", code: "RATE_LIMITED" }, 429) });
    button(w).click(); await until(() => !busy(w));
    ok("429: error message shown", status(w).classList.contains("is-error") && /^Too many week plans/.test(status(w).textContent));
    ok("429: no apply, no refresh", w.__calls.length === 1);
    button(w).click(); await until(() => !busy(w));
    ok("429: it can be tried again", w.__calls.length === 2 && w.__errors.length === 0, w.__errors);
  }
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance/apply": (j) => j({ error: "stale", code: "PLAN_STALE" }, 409) });
    button(w).click(); await until(() => !busy(w));
    ok("stale plan: tells the student to try again", status(w).classList.contains("is-error") && /Press “Plan my week” again\.$/.test(status(w).textContent));
  }
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance": () => Promise.reject(new TypeError("Failed to fetch")) });
    button(w).click(); await until(() => !busy(w));
    ok("network failure: it says so", status(w).classList.contains("is-error") && /Couldn’t reach the server/.test(status(w).textContent));
  }
  {
    const w = load({ ...happy, "GET /dashboard": () => ({ ok: false }) });
    button(w).click(); await until(() => !busy(w));
    ok("saved, but the page can't be loaded again: it says that", /^Saved, but the page couldn’t be refreshed/.test(status(w).textContent));
  }
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance": (j) => j({ success: true, empty: true, message: "No open tasks need study time right now." }) });
    button(w).click(); await until(() => !busy(w));
    ok("empty plan: friendly message, no apply", status(w).textContent === "No open tasks need study time right now." && w.__calls.length === 1);
  }

  /* ===== the one task to start with ===== */
  {
    const w = load({}), d = w.document;
    heldPosts(w, () => w.page); w.page = TICKED;
    const tick = d.querySelector("#startWith .task-check"), copies = () => [...d.querySelectorAll(".task-row")].filter(r => r.querySelector(".task-title").textContent === "Problem set 5");
    ok("the card has the task that is due next", card(w) === "Problem set 5" && copies().length === 2, card(w));
    tick.focus(); tick.closest("form").dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
    ok("ticked off on the card: done at once, on its own day as well", copies().every(r => r.classList.contains("is-done")));
    await until(() => w.__posts.length); w.__posts.shift().answer({ success: true, undo: {} });
    await until(() => card(w) === "Essay draft");
    ok("...then the next one is there, and the keyboard is on it", card(w) === "Essay draft" && d.activeElement === d.querySelector("#startWith .task-check"), card(w));
    ok("start: no script errors", w.__errors.length === 0, w.__errors);
  }

  /* ===== "Skip" the look back at last week ===== */
  {
    const w = load({}, strip(read("dash_late.html"))), d = w.document, fix = () => d.getElementById("weekFix").textContent.replace(/\s+/g, " ").trim();
    heldPosts(w, () => w.page); w.page = read("dash_skipped.html");
    ok("somebody who has fallen behind sees one button", /3 still open Skip Sort out last week$/.test(fix()) && d.querySelectorAll("#weekFix .btn").length === 1, fix());
    const skip = () => { const b = d.querySelector("#resetNote button"); b.focus(); b.closest("form").dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true })); };
    const post = async () => { await until(() => w.__posts.length); return w.__posts.shift(); };
    skip();
    ok("skip: the line is gone at once, the keyboard is on the button beside it", d.getElementById("resetNote").hidden && d.activeElement === d.querySelector("#weekFix > .btn"));
    (await post()).answer({ error: "Not now." }, 503); await until(() => !d.getElementById("resetNote").hidden);
    ok("skip refused: the line is back, a toast says why", !d.getElementById("resetNote").hidden && /Couldn’t save that: Not now\./.test(d.querySelector(".toast").textContent));
    skip(); const sent = await post(); sent.answer({ success: true }); await until(() => fix() === "Rescue my week");
    ok("skipped: the button is the one for this week", sent.url === "/weekly-reset" && sent.body.done === true && fix() === "Rescue my week" && d.activeElement === d.querySelector("#weekFix > .btn"), fix());
    ok("skip: no script errors", w.__errors.length === 0, w.__errors);
  }

  /* ===== the side panel ===== */
  {
    const w = load({}), ws = w.document.getElementById("workspace"), toggle = w.document.getElementById("inspectorToggle"), open = () => ws.dataset.inspector === "open";
    ok("the side panel is closed at first, also on a wide screen", !open());
    toggle.click();
    ok("...opens on request, and this is remembered", open() && toggle.getAttribute("aria-expanded") === "true" && w.localStorage.getItem("sp_dash_panel") === "open");
    ok("...for the next visit", load({}, BEFORE, { sp_dash_panel: "open" }).document.getElementById("workspace").dataset.inspector === "open");
    ok("...whatever was chosen on the calendar", load({}, BEFORE, { sp_ws_inspector: "open" }).document.getElementById("workspace").dataset.inspector === "closed");
    w.document.getElementById("inspectorClose").click();
    ok("...and closes again", !open() && w.localStorage.getItem("sp_dash_panel") === "closed" && w.document.activeElement === toggle);
  }

  /* ===== tasks: ticked and added at once, taken back if the server refuses ===== */
  {
    const w = load({}), d = w.document;
    heldPosts(w, () => w.page); w.page = BEFORE;
    const rowOf = (title) => [...d.querySelectorAll("#weekBody .task-row")].find(r => r.querySelector(".task-title").textContent === title);
    const toasts = () => [...d.querySelectorAll(".toast:not(.leaving)")], done = (title) => rowOf(title).classList.contains("is-done");
    const undo = () => toasts().map(t => t.querySelector(".toast-action")).filter(b => b && b.textContent === "Undo").pop();
    const post = async () => { await until(() => w.__posts.length); return w.__posts.shift(); };
    const tick = (title) => rowOf(title).querySelector("form").dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
    ok("the example has the task on two days", !!rowOf("Essay draft") && !done("Essay draft"));
    tick("Essay draft");
    ok("tick: done at once, with an Undo button", done("Essay draft") && toasts()[0].querySelector(".toast-text").textContent === "Done: “Essay draft”" && !!undo());
    tick("Essay draft");
    let sent = await post();
    ok("tick: pressed twice, sent once", /\/planner\/toggle\/\d+$/.test(sent.url) && sent.body.completed === true && !w.__posts.length, sent);
    sent.answer({ error: "Not now." }, 409); await until(() => !done("Essay draft"));
    ok("tick refused: open again, a toast says why, nothing to undo", toasts().length === 1 && toasts()[0].textContent === "Couldn’t complete “Essay draft”: Not now." && !undo(), toasts().map(t => t.textContent));
    tick("Essay draft"); undo().click();
    ok("undo: open again at once", !done("Essay draft"));
    const receipt = { action: "complete", task_ids: [1], created_ids: [] };
    sent = await post(); sent.answer({ success: true, undo: receipt }); sent = await post();
    ok("undo: sent after the tick, with the server's receipt", sent.url === "/planner/undo" && JSON.stringify(sent.body) === JSON.stringify(receipt), sent);
    sent.answer({ error: "Gone." }, 404); await until(() => /Couldn’t undo that: Gone\./.test(d.body.textContent));
    await until(() => !w.__loading && !done("Essay draft"));
    ok("undo refused: says so, and then shows what the server has", !done("Essay draft"));

    const input = d.getElementById("addInput"), send = d.getElementById("addBtn"), said = () => d.getElementById("addStatus").textContent;
    input.value = "Water the <b>plants</b> today"; send.click();
    ok("add: a row at once, the title as text, and room for the next one", !!rowOf("Water the <b>plants</b>") && input.value === "" && !!d.querySelector(".day-panel:not([hidden]) .task-pending"));
    send.click();
    sent = await post();
    ok("add: an empty bar adds nothing", sent.body.title === "Water the <b>plants</b>" && !w.__posts.length, JSON.stringify(sent.body));
    sent.cut(); await until(() => !d.querySelector(".task-pending"));
    ok("add without a connection: the row is gone, the text is back as it was typed, a toast says why", input.value === "Water the <b>plants</b> today" && /Couldn’t reach the server/.test(toasts().pop().textContent), toasts().map(t => t.textContent));
    send.click(); input.value = "Next"; sent = await post(); w.page = AFTER;
    sent.answer({ success: true, task: { title: "Water the plants", due_date: null } }, 201); await until(() => studyTitles(w).length);
    ok("add: the page is renewed in place once it is saved", !d.querySelector(".task-pending") && input.value === "Next" && said() === "Added “Water the plants”.", said());
    send.click(); (await post()).answer({ success: true, task: { title: "Next", due_date: "2027-01-08", due_time: "23:59" } }, 201); await until(() => /Next/.test(said()));
    ok("add: it says when it is due, the way people say it", said() === "Added “Next”, due Friday, Jan 8.", said());
    ok("tasks: no script errors", w.__errors.length === 0, w.__errors);
  }

  /* ===== the bar reads a line the way the Planner's bar does ===== */
  {
    const w = load({}), d = w.document, input = d.getElementById("addInput"), said = () => d.getElementById("addStatus").textContent;
    heldPosts(w, () => w.page); w.page = BEFORE;
    const day = (n) => new Date(Date.now() + n * 864e5).toISOString().slice(0, 10);                        // (this student lives by UTC)
    const type = (text) => { input.value = text; d.getElementById("addBtn").click(); };
    const add = async (text) => { type(text); await until(() => w.__posts.length); return w.__posts.shift() || { body: {}, answer() {} }; };
    const save = async (sent, task) => { sent.answer({ success: true, task }, 201); await until(() => said().startsWith("Added “" + task.title) && !w.__loading); await nextTurn(); };
    const is = (sent, want) => sent.url === "/planner/quick-add" && Object.keys(sent.body).length === Object.keys(want).length && Object.keys(want).every(k => JSON.stringify(sent.body[k]) === JSON.stringify(want[k]));
    let sent = await add("Return the calculator tomorrow 4pm p1 #bio 45m");
    ok("read: a time, a course and a length; what is left is the title", is(sent, { title: "Return the calculator", due_date: day(1), due_time: "16:00", priority: 1, subject: "Biology", estimated_minutes: 45 })
      && d.querySelector(".task-pending .task-title").textContent === "Return the calculator", JSON.stringify(sent.body));
    await save(sent, { title: "Return the calculator", due_date: "2027-01-08", due_time: "16:00" });
    ok("read: the line under the bar has the time as well", /^Added “Return the calculator”, due Friday, Jan 8, 4:00\sPM\.$/.test(said()), said());
    sent = await add("Write it up wed of week 3 after “Problem set 5” #bio #lab");
    ok("read: a week of the semester, what has to be done before, and a second tag", is(sent, { title: "Write it up", due_date: "2027-01-27", subject: "Biology", depends_on: [API.ids["Problem set 5"]], notes: "Tags: #bio #lab" }), JSON.stringify(sent.body));
    w.page = TICKED; await save(sent, { title: "Write it up", due_date: "2027-01-27", due_time: "23:59" });
    sent = await add("Hand it in after “Problem set 5”"); await save(sent, { title: "Hand it in", due_date: null });
    ok("read: it knows what has changed since the page was opened, and says what it can't find", is(sent, { title: "Hand it in" }) && said() === "Added “Hand it in”. Couldn’t find “Problem set 5”, so it won’t wait for that.", said());
    w.Date.now = () => Date.now() + 864e5;
    sent = await add("Call home today");
    ok("read: “today” is the day on which it is typed, also if the page was left open overnight", is(sent, { title: "Call home", due_date: day(1) }), JSON.stringify(sent.body));
    await save(sent, { title: "Call home", due_date: null });
    for (const [text, why] of [["/rule no math after 7pm", "Rules go in the Planner’s bar. Type a task here."], ["tomorrow 5pm p1", "Give the task a name too."]]) {
      d.getElementById("addBtn").focus(); type(text); await nextTurn();
      ok(`read: “${text}” isn't a task: it says so, and the text stays`, !w.__posts.length && !d.querySelector(".task-pending") && input.value === text && said() === why && d.activeElement === input, said());
    }
    ok("read: no script errors", w.__errors.length === 0, w.__errors);
    const other = load({}, BEFORE.replace(/"time_format": ?"12h"/, '"time_format": "24h"').replace(/"semester_start": ?"2027-01-11"/, '"semester_start": null'));
    heldPosts(other, () => BEFORE);
    const line = other.document.getElementById("addStatus");
    other.document.getElementById("addInput").value = "Essay week 3 4pm"; other.document.getElementById("addBtn").click(); await until(() => other.__posts.length);
    other.__posts.shift().answer({ success: true, task: { title: "Essay week 3", due_date: "2027-01-08", due_time: "16:00" } }, 201); await until(() => /^Added/.test(line.textContent));
    ok("read: the time on the student's own clock, and what is missing to read the rest", line.textContent === "Added “Essay week 3”, due Friday, Jan 8, 16:00. “week 3” needs your semester start date (Syllabix AI → Week plan).", line.textContent);
  }

  /* ===== why each block is there, and Undo ===== */
  {
    const w = load(happy), d = w.document;
    button(w).click(); await until(() => !busy(w));
    const why = [...d.querySelectorAll(".tl-event .why")], texts = API.preview.options[0].blocks.map(b => "Why here: " + b.why.text);
    ok("every study block says why it is there, in the scheduler's words", why.length === API.apply.created && why.every(x => texts.includes(x.textContent.trim())), why.map(x => x.textContent));
    ok("...and in the tooltip, with everything else that holds", why.every(x => x.closest(".tl-event").title.includes("Why here? ")));
    const undo = [...d.querySelectorAll(".toast-action")].pop();
    w.fetch = async (url) => { w.__undo = url; return { ok: true, status: 200, json: async () => ({ success: true }), text: async () => BEFORE }; };
    undo.click(); await until(() => !studyTitles(w).length);
    ok("Undo takes that revision back and shows the week as it was", /as it was before/.test(status(w).textContent) && w.__undo === "/dashboard" && !studyTitles(w).length, status(w).textContent);
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})();
