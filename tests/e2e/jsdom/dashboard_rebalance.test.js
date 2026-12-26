/* Dashboard "Rebalance week" button: the real dashboard.js in jsdom against real rendered pages and the
 * real recorded rebalance responses.   pytest tests/e2e -k jsdom   (needs: npm ci --prefix tests/e2e)        */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs"), path = require("path");
const S = path.join(__dirname, "..", "..", "..", "static") + "/";
/* Fixtures (real rendered pages + recorded API payloads) are written by tests/e2e/test_jsdom_suites.py. */
const OUT = (process.env.SYLLABIX_JSDOM_FIXTURES || path.join(__dirname, ".out")) + "/";
setTimeout(() => { console.log("WATCHDOG: hung"); process.exit(2); }, 30000).unref();
let pass = 0, fail = 0;
const ok = (n, c, x) => { c ? pass++ : fail++; console.log((c ? "PASS " : "FAIL ") + n + (!c && x !== undefined ? "  [" + x + "]" : "")); };
const { nextTurn, until, heldPosts, fakeSpeech } = require("./wait");
const strip = (html) => html.replace(/<script src="[^"]*"><\/script>/g, "");
const BEFORE = strip(fs.readFileSync(OUT + "rebal_before.html", "utf8"));
const AFTER = fs.readFileSync(OUT + "rebal_after.html", "utf8");
const API = JSON.parse(fs.readFileSync(OUT + "rebal_api.json", "utf8"));

function load(routes, { page = BEFORE, speech = false, mouse = true } = {}) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on("jsdomError", e => errors.push(e.message));
  vc.on("error", e => errors.push(String(e)));
  const dom = new JSDOM(page, { runScripts: "outside-only", url: "http://localhost/dashboard", pretendToBeVisual: true, virtualConsole: vc });
  const w = dom.window; w.__errors = errors; w.__calls = [];
  w.matchMedia = (q) => ({ matches: q.includes("min-width: 1280px") || mouse && q.includes("pointer: fine"), addEventListener() {}, removeEventListener() {} });
  const json = (data, status = 200) => ({ ok: status < 400, status, json: async () => data, text: async () => JSON.stringify(data) });
  w.fetch = async (url, o = {}) => {
    const method = (o.method || "GET").toUpperCase(), p = url.split("?")[0];
    w.__calls.push({ method, url: p, body: o.body ? JSON.parse(o.body) : null, disabled: w.document.getElementById("rebalanceBtn").disabled });
    await nextTurn();
    const r = routes[`${method} ${p}`];
    if (r) return r(json);
    return json({ error: "unexpected " + method + " " + p }, 500);
  };
  if (speech) fakeSpeech(w);
  w.eval(fs.readFileSync(S + "theme-boot.js", "utf8"));
  for (const f of ["theme.js", "prefs.js", "shell.js", "toast.js", "planner_nlp.js", "quick_add.js", "dashboard.js"]) w.eval(fs.readFileSync(S + f, "utf8"));
  return w;
}
const happy = {
  "POST /api/intelligence/rebalance": (j) => j(API.preview),
  "POST /api/intelligence/rebalance/apply": (j) => j(API.apply),
  "GET /dashboard": () => ({ ok: true, status: 200, text: async () => AFTER }),
};
const status = (w) => w.document.getElementById("rebalanceStatus");
const studyTitles = (w) => [...w.document.querySelectorAll(".tl-event strong")].map(e => e.textContent).filter(t => t.startsWith("Study"));

(async () => {
  ok("recorded plan has blocks to apply", API.preview.proposal_id && API.apply.created >= 1, JSON.stringify(API.apply));

  /* ===== happy path: preview -> apply -> schedule re-rendered in place ===== */
  {
    const w = load(happy), d = w.document, btn = d.getElementById("rebalanceBtn");
    const tabs = [...d.querySelectorAll(".week-day")];
    tabs[3].click();
    const picked = tabs[3].getAttribute("data-day");
    ok("no study blocks before", studyTitles(w).length === 0);
    btn.click();
    ok("button disabled + busy while running", btn.disabled && btn.getAttribute("aria-busy") === "true");
    ok("status says it's working", /Rebalancing/.test(status(w).textContent));
    await until(() => !btn.disabled);
    const seq = w.__calls.map(c => `${c.method} ${c.url}`);
    ok("calls the existing routes in order, then re-fetches the page", JSON.stringify(seq) === JSON.stringify(
      ["POST /api/intelligence/rebalance", "POST /api/intelligence/rebalance/apply", "GET /dashboard"]), seq);
    ok("preview asks for a 7-day horizon", w.__calls[0].body.horizon_days === 7);
    ok("apply sends the stored proposal + recommended option",
      w.__calls[1].body.proposal_id === API.preview.proposal_id && w.__calls[1].body.option === API.preview.best);
    ok("button stayed disabled for every request", w.__calls.every(c => c.disabled));
    ok("schedule refreshed with the saved study blocks", studyTitles(w).length === API.apply.created, studyTitles(w));
    const said = [...w.document.querySelectorAll(".toast-text")].map(t => t.textContent);
    ok("what it did is said once, with Undo beside it, and how to undo it later", status(w).classList.contains("is-success") && said.join() === API.apply.summary + "."
      && status(w).textContent === "You can undo this any time under Syllabix AI → History.", [said, status(w).textContent]);
    ok("button re-enabled, not busy", !btn.disabled && !btn.hasAttribute("aria-busy") && !d.getElementById("schedule").hasAttribute("aria-busy"));
    ok("selected day kept across the refresh", d.querySelector(".week-day.is-selected").getAttribute("data-day") === picked
      && !d.getElementById("day-" + picked).hidden);
    ok("one set of tabs/panels (no duplication)", d.querySelectorAll(".week").length === 1 && d.querySelectorAll(".day-panels").length === 1);
    const fresh = [...d.querySelectorAll(".week-day")];
    fresh[1].click();
    ok("new tabs are wired (click)", fresh[1].getAttribute("aria-selected") === "true" && !d.getElementById("day-" + fresh[1].getAttribute("data-day")).hidden);
    fresh[1].dispatchEvent(new w.KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    ok("new tabs are wired (keyboard)", fresh[2].getAttribute("aria-selected") === "true");
    ok("no script errors", w.__errors.length === 0, w.__errors);
  }

  /* ===== server error: message shown, nothing applied, button usable again ===== */
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance": (j) => j({ error: "Too many rebalances in a short period. Please wait a moment and try again.", code: "RATE_LIMITED" }, 429) });
    const btn = w.document.getElementById("rebalanceBtn");
    btn.click(); await until(() => !btn.disabled);
    ok("429: error message shown", status(w).classList.contains("is-error") && /Too many rebalances/.test(status(w).textContent));
    ok("429: no apply, no refresh", w.__calls.length === 1);
    ok("429: no script errors", w.__errors.length === 0, w.__errors);
  }
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance/apply": (j) => j({ error: "stale", code: "PLAN_STALE" }, 409) });
    const btn = w.document.getElementById("rebalanceBtn");
    btn.click(); await until(() => !btn.disabled);
    ok("stale plan: tells the student to try again", status(w).classList.contains("is-error") && /Press “Rebalance week” again/.test(status(w).textContent));
  }
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance": () => Promise.reject(new TypeError("Failed to fetch")) });
    const btn = w.document.getElementById("rebalanceBtn");
    btn.click(); await until(() => !btn.disabled);
    ok("network failure: error shown, button re-enabled", status(w).classList.contains("is-error") && !btn.disabled);
  }

  /* ===== nothing to plan ===== */
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance": (j) => j({ success: true, empty: true, message: "No open tasks need study time right now." }) });
    const btn = w.document.getElementById("rebalanceBtn");
    btn.click(); await until(() => !btn.disabled);
    ok("empty plan: friendly message, no apply", status(w).textContent === "No open tasks need study time right now." && w.__calls.length === 1);
  }

  /* ===== tasks: ticked and added at once, taken back if the server refuses ===== */
  {
    const w = load({}), d = w.document;
    heldPosts(w, () => w.page); w.page = BEFORE;
    const rowOf = (title) => [...d.querySelectorAll(".task-row")].find(r => r.querySelector(".task-title").textContent === title);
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

    const input = d.getElementById("dictInput"), send = d.getElementById("dictSend");
    input.value = "Water <b>the</b> plants"; send.click();
    ok("add: a row at once, the text as text, and room for the next one", !!rowOf("Water <b>the</b> plants") && input.value === "" && !!d.querySelector(".day-panel:not([hidden]) .task-pending"));
    send.click();
    sent = await post();
    ok("add: an empty bar adds nothing", sent.url === "/planner/quick-add" && JSON.stringify(sent.body) === '{"title":"Water <b>the</b> plants"}' && !w.__posts.length && d.activeElement === input, sent.body);
    sent.cut(); await until(() => !d.querySelector(".task-pending"));
    ok("add without a connection: the row is gone, the text is back, a toast says why", input.value === "Water <b>the</b> plants" && /Couldn’t reach the server/.test(toasts().pop().textContent), toasts().map(t => t.textContent));
    send.click(); input.value = "Next"; sent = await post(); w.page = AFTER;
    sent.answer({ success: true }, 201); await until(() => studyTitles(w).length);
    ok("add: the page is renewed in place once it is saved", !d.querySelector(".task-pending") && input.value === "Next" && d.getElementById("dictTranscript").textContent === "Added “Water <b>the</b> plants”.", d.getElementById("dictTranscript").textContent);
    ok("tasks: no script errors", w.__errors.length === 0, w.__errors);
  }

  /* ===== the bar understands what the Planner's bar understands ===== */
  const KNOWS = { today: "2027-01-06", now_minutes: 15 * 60, semester_start: null, courses: ["Biology", "English"], tasks: [{ id: 7, title: "Run experiment" }] };
  const barPage = (knows) => BEFORE.replace(/(<script type="application\/json" id="barKnows">)[^<]*/, (_, tag) => tag + JSON.stringify({ ...KNOWS, ...knows }));
  const barOf = (w) => {
    const d = w.document, at = (id) => d.getElementById(id), plain = (e) => e.textContent.replace(/\u00a0/g, " ");
    return { input: at("dictInput"), mic: at("dictMic"), bar: at("dictation"), said: () => plain(at("dictTranscript")), line: () => [at("dictName"), at("dictFacts"), at("dictHint")].filter(e => !e.hidden).map(plain).join(" ").trim(),
      type: (text) => { at("dictInput").value = text; at("dictInput").dispatchEvent(new w.Event("input", { bubbles: true })); },
      enter: (o = {}) => at("dictInput").dispatchEvent(new w.KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true, ...o })) };
  };
  ok("the page tells the bar what it has to know", /id="barKnows">\{"courses":/.test(BEFORE) && barPage({}) !== BEFORE);
  {
    const w = load({}, { page: barPage({}) }), b = barOf(w), HINT = b.line();
    let courses = KNOWS.courses;
    heldPosts(w, () => barPage({ courses }));
    const post = async () => { await until(() => w.__posts.length); return w.__posts.shift(); };
    ok("bar: at first it says what it understands", /fri 5pm #bio 45m/.test(HINT) && !!w.document.getElementById(b.input.getAttribute("aria-describedby")).querySelector("#dictFacts") && !b.said(), HINT);
    b.type("Lab report");
    ok("bar: a name alone changes nothing", b.line() === HINT);
    b.type("Lab report tomorrow 5pm p1 #bio 45m");
    ok("bar: day, time, course, length and priority are said while they are typed", b.line() === "“Lab report” Tomorrow, 5:00 PM · Biology · 45 min · High priority", b.line());
    ok("bar: ...without reading every key press out to a screen reader", !b.said());
    b.enter({ isComposing: true });
    ok("bar: Enter in the middle of a character (Chinese, Japanese, …) doesn't add it", b.input.value !== "");
    b.enter();
    ok("bar: Enter adds it", b.input.value === "" && b.said() === "Adding…" && !b.line());
    let sent = await post();
    ok("bar: ...with every field the Planner sends", sent.url === "/planner/quick-add" && JSON.stringify(sent.body) === JSON.stringify(
      { title: "Lab report", subject: "Biology", priority: 1, due_date: "2027-01-07", due_time: "17:00", estimated_minutes: 45 }), sent.body);
    sent.answer({ error: "Not now." }, 409); await until(() => b.input.value);
    ok("bar: a refused task is back in the bar, and so is what was understood", b.input.value === "Lab report tomorrow 5pm p1 #bio 45m" && /^“Lab report” Tomorrow/.test(b.line()) && !b.said() &&
      w.document.querySelector(".toast.error .toast-text").textContent === "Couldn’t add “Lab report”: Not now.");
    b.enter(); sent = await post(); b.type("Next one friday"); sent.answer({ error: "Not now." }, 409); await until(() => w.document.querySelectorAll(".toast.error").length === 2);
    ok("bar: ...unless the next one is being typed already", b.input.value === "Next one friday" && b.line() === "“Next one” Friday", b.line());
    b.type("Lab report tomorrow 5pm p1 #bio 45m");
    b.enter(); sent = await post(); courses = ["Bio-Statistics", "English"]; sent.answer({ success: true }, 201); await until(() => /^Added/.test(b.said()));
    ok("bar: afterwards it says what was added", b.said() === "Added “Lab report” · Tomorrow, 5:00 PM · Biology · 45 min · High priority." && b.bar.classList.contains("is-final"), b.said());
    ok("bar: ...and doesn't tear “5:00 PM” apart", w.document.getElementById("dictTranscript").textContent.includes("Tomorrow,\u00a05:00\u00a0PM · Biology · 45\u00a0min"));
    b.type("");
    ok("bar: ...until something else is typed", b.line() === HINT && !b.said() && !b.bar.classList.contains("is-final"));
    await until(() => !w.__loading); await nextTurn(); b.type("Quiz #bio");
    ok("bar: with every change it learns what is new", b.line() === "“Quiz” Bio-Statistics", b.line());

    b.type('Write it up after "Run experiment" every fri 9am 1h30m #eng #lab');
    ok("bar: prerequisites, repeats and further tags", b.line() === "“Write it up” Friday, 9:00 AM · English · 1 h 30 min · Every Friday · After “Run experiment” · #lab", b.line());
    b.enter(); sent = await post();
    ok("bar: ...are sent as well", JSON.stringify([sent.body.depends_on, sent.body.recurrence, sent.body.notes, sent.body.estimated_minutes]) === '[[7],"weekly:fri","Tags: #eng #lab",90]', sent.body);
    sent.answer({ success: true }, 201);
    b.type('Read after "Rnu" week 5');
    ok("bar: what it can't make sense of, it says", /“Rnu” isn’t one of your open tasks · “week 5” needs your semester start date/.test(b.line()), b.line());
    b.enter(); (await post()).answer({ success: true }, 201); await until(() => /^Added “Read/.test(b.said()));
    ok("bar: ...and what became of it", /^Added “Read week 5”\. Couldn’t find “Rnu”, so it was added without that prerequisite\. “week 5” needs/.test(b.said()), b.said());
    b.type("tomorrow 5pm"); b.enter(); await nextTurn();
    ok("bar: a day without a name isn't a task yet", !w.__posts.length && b.input.value === "tomorrow 5pm" && b.bar.classList.contains("is-error") && b.said() === "It still needs a name.", b.said());
    b.type("tomorrow 5pm x");
    ok("bar: ...typing on clears that", !b.bar.classList.contains("is-error") && !b.said());
    ok("bar: no script errors", !w.__errors.length, w.__errors);

    b.type("/rule no math after 7pm");
    ok("bar: rules go on in the Planner", b.line() === "This rule goes on in the Planner.", b.line());
    b.enter(); await nextTurn();
    ok("bar: ...with Enter", !w.__posts.length && w.__errors.some(e => /navigation/i.test(e)), w.__errors);
  }
  {
    const w = load({}, { page: barPage({ now_minutes: 23 * 60 + 58, semester_start: "2027-01-04" }) }), b = barOf(w), now = w.Date.now;
    b.type("Read week 2");
    ok("bar: weeks count from the start of the semester", b.line() === "“Read” Jan 15", b.line());
    b.type("Call mom 11:59pm");
    ok("bar: a time that is still to come is today", b.line() === "“Call mom” Today, 11:59 PM", b.line());
    w.Date.now = () => now() + 5 * 60000;
    b.type("Essay tomorrow");
    ok("bar: after midnight, tomorrow is another day", b.line() === "“Essay” Tomorrow", b.line());
    heldPosts(w, () => barPage({})); b.enter(); await until(() => w.__posts.length);
    ok("bar: ...also for the server", w.__posts[0].body.due_date === "2027-01-08", w.__posts[0].body);
    b.type("Call mom 8am");
    ok("bar: ...and 8 AM is still to come", b.line() === "“Call mom” Today, 8:00 AM", b.line());
    const due = w.SPQuickAdd.parse("Essay tomorrow", { ...KNOWS, at: w.Date.now() + 24 * 60 * 60000 }).due_date;
    ok("bar: a clock that is put back doesn't bring yesterday back", due === "2027-01-07", due);
    w.APP_PREFS.time_format = "24h"; b.type("Call mom 11:59pm");
    ok("bar: 24 hours for those who want them", b.line() === "“Call mom” Today, 23:59", b.line());
  }
  {
    const day = (n) => [...load({}).document.querySelectorAll(".day-panel")][n].dataset.dayPanel;
    const w = load({}, { page: barPage({ today: day(0) }) }), b = barOf(w), d = w.document;
    heldPosts(w, () => barPage({ today: day(0) }));
    const where = () => { const row = d.querySelector(".task-pending"); return row && row.closest(".day-panel").dataset.dayPanel; };
    b.type("Essay tomorrow"); b.enter();
    ok("bar: the row is in the list of its day", where() === day(1), where());
    await until(() => w.__posts.length); w.__posts.shift().answer({ error: "x" }, 500); await until(() => !where());
    b.type("Essay in 3 weeks"); b.enter();
    ok("bar: ...or in none, if that is later than this week", !where() && b.said() === "Adding…");
    await until(() => w.__posts.length); w.__posts.shift().answer({ success: true }, 201); await until(() => /^Added/.test(b.said()));
  }

  /* ===== ...and listens ===== */
  {
    const w = load({}, { page: barPage({}), speech: true }), b = barOf(w), HINT = b.line(), on = () => b.mic.getAttribute("aria-pressed") === "true";
    heldPosts(w, () => barPage({}));
    b.mic.click();
    ok("voice: the microphone listens and says how to save", on() && b.bar.classList.contains("is-listening") && /^Listening…/.test(b.line()), b.line());
    ok("voice: with a mouse, the cursor goes into the bar, so that Enter saves", w.document.activeElement === b.input);
    ok("voice: ...but not aloud, or it would hear itself", !b.said());
    w.__ears.hear("Lab report…");
    ok("voice: the words are in the bar while they are spoken", b.input.value === "Lab report" && /^Listening…/.test(b.line()));
    w.__ears.hear("Lab report for tomorrow at 5:00 PM.", "Hashtag bio. 45 minutes. High priority…");
    ok("voice: ...and are read like typed ones", b.line() === "“Lab report” Tomorrow, 5:00 PM · Biology · 45 min · High priority", b.line());
    w.__ears.hear("Lab report for tomorrow at 5:00 PM.", "Hashtag bio. 45 minutes. High priority.", "Add task.");
    await until(() => w.__posts.length);
    ok("voice: “add task” adds it", !on() && b.input.value === "" && JSON.stringify(w.__posts[0].body) === JSON.stringify(
      { title: "Lab report", subject: "Biology", priority: 1, due_date: "2027-01-07", due_time: "17:00", estimated_minutes: 45 }), w.__posts[0].body);
    w.__ears.hear("Lab report"); await nextTurn();
    ok("voice: ...and then nobody listens any more", b.input.value === "" && w.__posts.length === 1 && w.__ears.calls.join() === "start,abort");
    w.__posts.shift().answer({ success: true }, 201); await until(() => /^Added “Lab report”/.test(b.said()));
    b.mic.click(); w.__ears.end();
    ok("voice: nothing said, nothing changed", !on() && b.line() === HINT && !b.said(), b.line());
    b.mic.click(); w.__ears.end("not-allowed");
    ok("voice: a blocked microphone says what to do, and that stays", !on() && b.bar.classList.contains("is-warn") && /Allow it in your browser/.test(b.said()) && !b.line(), b.said());
    b.mic.click();
    ok("voice: a new try clears that", on() && !b.said() && !b.bar.classList.contains("is-warn"));
    w.__ears.hear("Essay…"); b.enter(); await until(() => w.__posts.length);
    ok("voice: Enter adds what is there and stops listening", !on() && w.__posts[0].body.title === "Essay");
    ok("voice: no script errors", !w.__errors.length, w.__errors);
  }
  {
    const w = load({}, { page: barPage({}), speech: true, mouse: false }), b = barOf(w);
    b.mic.click();
    ok("voice: on a phone it doesn't, or the keyboard would come up", w.document.activeElement !== b.input && b.bar.classList.contains("is-listening"));
    w.__ears.hear("Essay…"); w.document.getElementById("dictSend").click(); w.__ears.hear("Essay tomorrow");
    ok("voice: there the button adds it", b.input.value === "" && b.said() === "Adding…" && !b.bar.classList.contains("is-listening"));
  }
  {
    const w = load({}, { page: barPage({}) }), b = barOf(w);
    b.mic.click();
    ok("voice: a browser that can't listen says so", b.mic.classList.contains("is-unsupported") && b.mic.getAttribute("aria-pressed") === "false" && /isn’t supported in this browser/.test(b.said()), b.said());
  }

  /* ===== Rebalance: why each block is there, and Undo ===== */
  {
    const w = load(happy), d = w.document, btn = d.getElementById("rebalanceBtn");
    btn.click(); await until(() => !btn.disabled);
    const why = [...d.querySelectorAll(".tl-event .why")], texts = API.preview.options[0].blocks.map(b => "Why here: " + b.why.text);
    ok("every study block says why it is there, in the scheduler's words", why.length === API.apply.created && why.every(x => texts.includes(x.textContent.trim())), why.map(x => x.textContent));
    ok("...and in the tooltip, with everything else that holds", why.every(x => x.closest(".tl-event").title.includes("Why here? ")));
    const undo = [...d.querySelectorAll(".toast-action")].pop();
    w.fetch = async (url) => { w.__undo = url; return { ok: true, status: 200, json: async () => ({ success: true }), text: async () => BEFORE }; };
    undo.click(); await until(() => !studyTitles(w).length);
    ok("Undo takes that revision back and shows the week as it was", /as it was before/.test(status(w).textContent) && w.__undo === "/dashboard" && !studyTitles(w).length, status(w).textContent);
  }

  /* ===== another module can still take over via the event hook ===== */
  {
    const w = load(happy);
    w.document.addEventListener("sp:rebalance-week", e => e.preventDefault());
    w.document.getElementById("rebalanceBtn").click(); await nextTurn();
    ok("preventDefault() on sp:rebalance-week skips the built-in run", w.__calls.length === 0);
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})();
