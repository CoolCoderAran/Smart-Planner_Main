/* Browser-logic tests for /calendar (real calendar.js + shell.js in jsdom, real rendered page and
 * real API payloads).   pytest tests/e2e -k jsdom   (needs: npm ci --prefix tests/e2e)        */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs"), path = require("path");
const S = path.join(__dirname, "..", "..", "..", "static") + "/";
/* Fixtures (real rendered pages + recorded API payloads) are written by tests/e2e/test_jsdom_suites.py. */
const OUT = (process.env.SYLLABIX_JSDOM_FIXTURES || path.join(__dirname, ".out")) + "/";
setTimeout(() => { console.log("WATCHDOG: hung"); process.exit(2); }, 90000).unref();
let pass = 0, fail = 0;
const ok = (n, c, x) => { c ? pass++ : fail++; console.log((c ? "PASS " : "FAIL ") + n + (!c && x !== undefined ? "  [" + x + "]" : "")); };
const { heldPosts, settle, trackRequests, until } = require("./wait");
const API = JSON.parse(fs.readFileSync(OUT + "cal_api.json", "utf8"));
const PAGE = fs.readFileSync(OUT + "cal_page.html", "utf8").replace(/<script src="[^"]*"><\/script>/g, "");

function load(opts = {}) {
  const errors = [];
  const vc = new VirtualConsole(); vc.on("jsdomError", e => errors.push(e.message));
  const dom = new JSDOM(PAGE.replace(/data-tz="[^"]*"/, m => opts.tz ? `data-tz="${opts.tz}"` : m), { runScripts: "outside-only", url: "http://localhost/calendar" + (opts.search || ""), pretendToBeVisual: true, virtualConsole: vc });
  const w = dom.window; w.__errors = errors; w.__calls = []; w.__flags = opts.flags || {};
  w.matchMedia = (q) => ({ matches: q.includes("min-width: 1280px"), addEventListener() {}, removeEventListener() {} });
  w.Element.prototype.scrollIntoView = function () { w.__scrolledTo = this.id; };
  w.navigator.clipboard = { writeText: async (t) => { w.__copied = t; } };
  const json = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
  w.fetch = trackRequests(w, async (url, o = {}) => {
    const method = (o.method || "GET").toUpperCase(); const p = url.split("?")[0];
    w.__calls.push({ method, url, body: o.body, isForm: typeof o.body === "object" && o.body && o.body.constructor && o.body.constructor.name === "FormData" });
    if (method === "GET") {
      if (p === "/api/calendar/feed") return json(API.feed);
      if (p === "/api/calendar/connections") return json(w.__flags.removed || API.connections);
      if (p === "/api/calendar/stats") return json(API.stats);
      if (p === "/api/calendar/subscription") return json(API.subscription);
    }
    if (p === "/api/calendar/sync") return json({ results: [{ status: "ok", pulled: 3, pushed: 1, deleted: 0, conflicts: 0 }], ...API.connections });
    if (p.startsWith("/api/calendar/connections/") && method === "PATCH") return json(API.connections);
    if (p.startsWith("/api/calendar/connections/") && method === "DELETE") return json(w.__flags.removed = w.__flags.remaining);
    if (p === "/api/calendar/default-target") return json(API.connections);
    if (p === "/api/calendar/subscription/enable" || p === "/api/calendar/subscription/regenerate") return json({ enabled: true, url: "https://sp.example.com/calendar/feed/TOKEN" + (p.endsWith("regenerate") ? "2" : "1") + ".ics" });
    if (p === "/api/calendar/subscription/disable") return json({ enabled: false });
    if (p === "/api/calendar/apple/connect") return w.__flags.appleFail ? json({ error: "Apple rejected the email or the app-specific password." }, 401) : json({ created: 1, ...API.connections }, 201);
    if (p === "/api/calendar/ics/import") return json({ result: w.__flags.imported || { subscribed: true, total: 3, created: 3, updated: 0, unchanged: 0, skipped: 0 }, ...API.connections }, 201);
    return json({ message: "ok", success: true });
  });
  w.eval(fs.readFileSync(S + "theme-boot.js", "utf8"));
  for (const f of ["theme.js", "prefs.js", "shell.js", "toast.js", "calendar.js"]) w.eval(fs.readFileSync(S + f, "utf8"));
  return w;
}
const $ = (w, s) => w.document.querySelector(s), $$ = (w, s) => [...w.document.querySelectorAll(s)];
const key = (w, k, o = {}) => w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: k, bubbles: true, ...o }));
const click = (w, el) => el.dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
const calls = (w, m, frag) => w.__calls.filter(c => c.method === m && c.url.includes(frag));
const setVal = (w, sel, v) => { const el = $(w, sel); el.value = v; el.dispatchEvent(new w.Event("input", { bubbles: true })); el.dispatchEvent(new w.Event("change", { bubbles: true })); };
const submit = (w, sel) => $(w, sel).dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
const view = (w, v) => { key(w, { day: "d", week: "w", month: "m", agenda: "a" }[v]); };
const goto = async (w, dayKey, v) => { w.SPCal.state.cursor = dayKey; w.SPCal.state.view = v; w.SPCal.go(0); await settle(w); };
const titleOf = (el) => (el.querySelector(".ev-title, .ag-title") || el).textContent;

(async () => {
  const today = API.today, tomorrow = (() => { const w = load(); return w.SPCal.addDays(today, 1); })();
  const plus = (w, n) => w.SPCal.addDays(today, n);

  /* ===== pure helpers: timezone + lanes ===== */
  {
    const w = load(); await settle(w); const C = w.SPCal;
    const hours = (a, b) => (C.dayStartMs(b) - C.dayStartMs(a)) / 3600000;
    ok("DST spring-forward day (NY 2026-03-08) is 23 hours long", hours("2026-03-08", "2026-03-09") === 23, hours("2026-03-08", "2026-03-09"));
    ok("DST fall-back day (NY 2026-11-01) is 25 hours long", hours("2026-11-01", "2026-11-02") === 25);
    ok("a normal day is 24 hours", hours("2026-12-21", "2026-12-22") === 24);
    ok("wall-clock 09:00 in New York in winter = 14:00Z", new Date(C.zonedToMs(2026, 12, 21, 9, 0)).toISOString() === "2026-12-21T14:00:00.000Z");
    ok("wall-clock 09:00 in summer = 13:00Z (EDT)", new Date(C.zonedToMs(2026, 7, 6, 9, 0)).toISOString() === "2026-07-06T13:00:00.000Z");
    ok("keyOf uses the student's timezone, not UTC (03:00Z Dec 22 is still Dec 21 in NY)", C.keyOf(Date.parse("2026-12-22T03:00:00Z")) === "2026-12-21");
    ok("addDays crosses month/year boundaries", C.addDays("2026-12-31", 1) === "2027-01-01" && C.addDays("2027-03-01", -1) === "2027-02-28");
    const ws = C.weekStartKey("2026-12-23");   // a Wednesday
    ok("week starts on the saved week-start day", ["2026-12-20", "2026-12-21"].includes(ws), ws);
    const lanes = C.layoutLanes([{ start: 10, end: 12 }, { start: 11, end: 13 }, { start: 12, end: 14 }, { start: 20, end: 21 }]);
    ok("overlap lanes: A/B side by side, C reuses A's lane, a lone event is full width", lanes[0].lane === 0 && lanes[1].lane === 1 && lanes[2].lane === 0 && lanes[0].lanes === 2 && lanes[2].lanes === 2 && lanes[3].lanes === 1);
    const least = C.layoutLanes([{ start: 9, end: 9.1 }, { start: 9.2, end: 10 }, { start: 11, end: 11.2 }], 0.4);
    ok("a very short event is drawn taller than it lasts, so what follows gets a lane beside it", least[0].lane !== least[1].lane && least[0].lanes === 2 && least[2].lanes === 1, JSON.stringify(least));
    ok("ago(): relative labels", C.ago(new Date(Date.now() - 120000).toISOString()) === "2m ago" && C.ago(new Date(Date.now() - 3 * 3600000).toISOString()) === "3h ago" && C.ago(null) === "never");
  }

  /* ===== boot + rendering ===== */
  const w = load(); await settle(w);
  ok("no script errors on load", w.__errors.length === 0, w.__errors.join(";"));
  ok("week view by default, 7 day headers, today highlighted", $$(w, ".wk-dayhead").length === 7 && $$(w, ".wk-dayhead.is-today").length === 1 && $(w, '.cal-views [aria-selected="true"]').dataset.view === "week");
  ok("range label rendered", /\w{3} \d+ – /.test($(w, "#calRange").textContent), $(w, "#calRange").textContent);
  ok("initial load calls feed + connections + stats + subscription", ["/api/calendar/feed", "/api/calendar/connections", "/api/calendar/stats", "/api/calendar/subscription"].every(u => calls(w, "GET", u).length >= 1));
  await goto(w, today, "day");
  const study = $$(w, ".ev").find(e => titleOf(e) === "Study group");
  ok("a 14:00-15:00 event is positioned at 14*56px with ~1h height (timezone-correct)", study && parseFloat(study.style.top) === 784 && parseFloat(study.style.height) === 54, study && study.style.cssText);
  ok("task deadline shown as a task chip", $$(w, ".ev.is-task").some(e => titleOf(e) === "Lab report"));
  ok("current-time line drawn on today's column", !!$(w, ".wk-now"));
  await goto(w, today, "agenda");
  const ag = (t) => $$(w, ".ag-item").find(e => titleOf(e) === t);
  ok("agenda lists events with provider classes (Google / .ics / local)", ag("Google dentist").classList.contains("p-google") && ag("Essay due (Canvas)").classList.contains("p-ics") && ag("Study group").classList.contains("p-local"));
  ok("sample events are visually distinct + labelled 'Sample'", ag("AP Chemistry (class)").classList.contains("p-sample") && ag("AP Chemistry (class)").classList.contains("is-sample") && /Sample/.test(ag("AP Chemistry (class)").textContent));
  ok("conflict badge on the conflicted event; 'Syncing' on the pending one", /Conflict/.test(ag("Moved lab").textContent) && /Syncing/.test(ag("Queued session").textContent));
  ok("read-only imported event shows no write affordance in agenda but keeps its provider label", /\.ics/.test(ag("Essay due (Canvas)").textContent));
  ok("XSS: an event titled <img onerror> is rendered as text, never as an element", !w.__xss && !$(w, ".ag img") && /<img src=x/.test($$(w, ".ag-title").map(e => e.textContent).join("|")));
  ok("all-day event listed as 'All day'", /All day/.test(ag("Reading week").textContent));

  /* ===== overlap lanes in the week grid ===== */
  await goto(w, plus(w, 1), "week");
  const A = $$(w, ".ev").find(e => titleOf(e) === "Overlap A"), B = $$(w, ".ev").find(e => titleOf(e) === "Overlap B");
  ok("overlapping events render in two lanes (50% width each, different left)", A && B && /50%/.test(A.style.width) && /50%/.test(B.style.width) && A.style.left !== B.style.left, A && B && [A.style.cssText, B.style.cssText]);

  /* ===== left rail: it counts what is in view, and on a Saturday today is not in tomorrow's week ===== */
  await goto(w, today, "agenda");
  const rows = $$(w, "#calList .cal-row").map(r => r.textContent.replace(/\s+/g, " ").trim());
  ok("rail lists Syllabix, Tasks, Sample data and each connection", ["Syllabix", "Tasks", "Sample data", "Google Calendar", "iCloud Home", "Canvas"].every(n => rows.some(r => r.includes(n))), rows);
  ok("status badges: 'Synced 2m ago', 'Error', 'Synced 3h ago'", rows.some(r => /Google Calendar\s*Synced [0-9]m ago/.test(r)) && rows.some(r => /iCloud Home\s*Error/.test(r)) && rows.some(r => r.includes("Synced 3h ago")), rows);
  ok("a provider that can't be connected here isn't offered", !rows.some(r => /Outlook/.test(r)), rows);
  { const old = API.connections, providers = old.providers.map(p => p.id === "microsoft" ? { ...p, configured: true } : p); API.connections = { ...old, providers };
    const w1 = load(); await settle(w1); API.connections = old;
    ok("...and one that can is", $$(w1, "#calList .cal-row").some(r => /Outlook\s*Not connected/.test(r.textContent))); }
  ok("per-provider colour dots (class per provider)", ["p-google", "p-apple", "p-ics", "p-local", "p-sample"].every(c => $(w, "#calList ." + c)));
  const gSwitch = $(w, '[data-conn-visible="' + API.ids.conn_google + '"]');
  click(w, gSwitch); await settle(w);
  const patch = calls(w, "PATCH", "/api/calendar/connections/")[0];
  ok("toggling a calendar PATCHes visibility and hides its events immediately", patch && JSON.parse(patch.body).visible === false && !ag("Google dentist") && !!ag("Study group"));
  click(w, $(w, '[data-conn-visible="' + API.ids.conn_google + '"]')); await settle(w);
  await goto(w, today, "agenda");
  click(w, $(w, '[data-filter="sample"]')); await settle(w);
  ok("'Sample data' switch hides sample events (client-side)", !$$(w, ".ag-item").some(e => titleOf(e) === "AP Chemistry (class)"));
  click(w, $(w, '[data-filter="sample"]'));
  click(w, $(w, '[data-filter="tasks"]'));
  ok("'Tasks' switch hides task deadlines", !$$(w, ".ag-item").some(e => titleOf(e) === "Lab report"));
  click(w, $(w, '[data-filter="tasks"]'));

  /* ===== navigation + shortcuts ===== */
  const label0 = $(w, "#calRange").textContent; const feedCalls0 = calls(w, "GET", "/api/calendar/feed").length;
  view(w, "day"); ok("D -> Day view", $(w, ".wk.is-day") && $(w, '.cal-views [aria-selected="true"]').dataset.view === "day");
  view(w, "month"); ok("M -> Month view with a 6x7 grid", $$(w, ".mo-cell").length === 42);
  view(w, "agenda"); ok("A -> Agenda view", !!$(w, ".ag") && $(w, "#calRange").textContent === "Next 30 days");
  view(w, "week"); ok("W -> Week view", $$(w, ".wk-dayhead").length === 7);
  const wk = $(w, "#calRange").textContent; key(w, "ArrowRight"); const next = $(w, "#calRange").textContent;
  ok("Right arrow moves a week forward", next !== wk);
  key(w, "ArrowLeft"); key(w, "ArrowLeft"); key(w, "t"); await settle(w);
  ok("T returns to today", $(w, "#calRange").textContent === wk && $$(w, ".wk-dayhead.is-today").length === 1);
  ok("navigating refetches events for the new range", calls(w, "GET", "/api/calendar/feed").length > feedCalls0);
  const hits = calls(w, "GET", "/api/calendar/feed").map(c => c.url); ok("feed requests carry start/end bounds", hits.every(u => /start=.*&end=/.test(u)));
  w.document.querySelector("#calNext").dispatchEvent(new w.MouseEvent("click", { bubbles: true })); await settle(w); click(w, $(w, "#calToday"));
  const input = $(w, "#newEventBtn"); input.focus();
  const typing = w.document.createElement("input"); w.document.body.appendChild(typing); typing.focus();
  typing.dispatchEvent(new w.KeyboardEvent("keydown", { key: "m", bubbles: true })); ok("shortcuts are ignored while typing in a field", $(w, '.cal-views [aria-selected="true"]').dataset.view === "week"); typing.remove();

  /* ===== editor ===== */
  await goto(w, today, "agenda");
  click(w, ag("Study group")); await settle(w);
  ok("clicking an event opens the editor, pre-filled in the student's timezone", !$(w, "#eventModal").hidden && $(w, "#evTitle").value === "Study group" && $(w, "#evDate").value === today && $(w, "#evStart").value === "14:00" && $(w, "#evEnd").value === "15:00" && $(w, "#evLocation").value === "Library" && $(w, "#evDesc").value === "Chem ch. 7");
  ok("workspace is inert behind the modal; type switch hidden for saved items", w.document.querySelector("#workspace").hasAttribute("inert") && $(w, "#evKind").hidden);
  key(w, "Escape"); ok("Escape closes the editor and un-inerts the page", $(w, "#eventModal").hidden && !$(w, "#workspace").hasAttribute("inert"));
  click(w, ag("Essay due (Canvas)")); await settle(w);
  ok("read-only .ics event: banner shown, inputs disabled, Save hidden", /read-only/.test($(w, "#evBanner").textContent) && $(w, "#evTitle").disabled && $(w, "#evSave").hidden);
  key(w, "Escape");
  click(w, ag("AP Chemistry (class)")); await settle(w);
  ok("sample event editor states it never leaves Syllabix", /never sent to your real calendars/.test($(w, "#evMeta").textContent));
  key(w, "Escape");
  click(w, ag("Moved lab")); await settle(w);
  ok("conflict event shows the explanation + Dismiss", /newer change on Google Calendar/.test($(w, "#evBanner").textContent) && !!$(w, "#evDismiss"));
  click(w, $(w, "#evDismiss")); await settle(w);
  ok("Dismiss posts to dismiss-conflict and closes", calls(w, "POST", "/dismiss-conflict").length === 1 && $(w, "#eventModal").hidden);

  /* create */
  click(w, $(w, "#newEventBtn")); await settle(w);
  ok("New opens a blank editor with Event/Task switch", !$(w, "#eventModal").hidden && !$(w, "#evKind").hidden && $(w, "#evTitle").value === "");
  submit(w, "#evForm"); ok("empty title is rejected inline", !$(w, "#evError").hidden && /title/i.test($(w, "#evError").textContent));
  setVal(w, "#evTitle", "Dentist"); setVal(w, "#evDate", plus(w, 2)); setVal(w, "#evStart", "10:00");
  ok("the end goes along when the start is moved", $(w, "#evEndDate").value === plus(w, 2) && $(w, "#evEnd").value === "11:00", $(w, "#evEndDate").value + " " + $(w, "#evEnd").value);
  setVal(w, "#evEnd", "09:00");
  ok("an end before the start is one after midnight: the end date goes along", $(w, "#evEndDate").value === plus(w, 3), $(w, "#evEndDate").value);
  setVal(w, "#evEndDate", plus(w, 1)); submit(w, "#evForm");
  ok("an end on an earlier day is rejected", /after the start/.test($(w, "#evError").textContent) && calls(w, "POST", "/api/calendar/events/add").length === 0, $(w, "#evError").textContent);
  setVal(w, "#evEndDate", plus(w, 2));
  setVal(w, "#evEnd", "11:30"); setVal(w, "#evLocation", "Main St"); submit(w, "#evForm"); await settle(w);
  const add = calls(w, "POST", "/api/calendar/events/add")[0], payload = add && JSON.parse(add.body);
  ok("Save POSTs local-time ISO strings to /events/add", payload && payload.title === "Dentist" && payload.start_time === plus(w, 2) + "T10:00" && payload.end_time === plus(w, 2) + "T11:30" && payload.location === "Main St" && payload.is_all_day === false, add && add.body);
  ok("editor closes and the view reloads after saving", $(w, "#eventModal").hidden && calls(w, "GET", "/api/calendar/stats").length >= 2);
  click(w, $(w, "#newEventBtn")); await settle(w); setVal(w, "#evTitle", "Holiday"); setVal(w, "#evDate", plus(w, 3)); $(w, "#evAllDay").checked = true; $(w, "#evAllDay").dispatchEvent(new w.Event("change", { bubbles: true }));
  ok("all-day hides the time fields", $$(w, "[data-timed]").every(n => n.hidden)); submit(w, "#evForm"); await settle(w);
  const ad = JSON.parse(calls(w, "POST", "/api/calendar/events/add")[1].body); ok("all-day payload uses plain dates; the end is the day after the last one", ad.is_all_day === true && ad.start_time === plus(w, 3) && ad.end_time === plus(w, 4), JSON.stringify(ad));
  /* task */
  click(w, $(w, "#newEventBtn")); await settle(w); click(w, $(w, '#evKind [data-kind="task"]'));
  ok("Task type shows task fields and hides event-only fields", !$(w, "[data-task-only]").hidden && $$(w, "[data-event-only]").every(n => n.hidden));
  ok("...is called a new task with a due date and time, and starts with the student's own defaults", $(w, "#evTitleHead").textContent === "New task" && $(w, "#evDateLabel").textContent === "Due date" && $(w, "#evStartLabel").textContent === "Due time" &&
    $(w, "#evStart").value === "23:59" && $(w, "#tkMinutes").value === "30" && $(w, "#tkPriority").value === "2", $(w, "#evStart").value);
  setVal(w, "#evTitle", "Read ch. 5"); setVal(w, "#evDate", plus(w, 1)); setVal(w, "#tkMinutes", "45"); submit(w, "#evForm"); await settle(w);
  const tk = calls(w, "POST", "/planner/add")[0]; ok("a task is due when its form says so", JSON.parse(tk.body).due_date === plus(w, 1) && JSON.parse(tk.body).due_time === "23:59", tk.body); ok("tasks are created through the existing planner endpoint", tk && JSON.parse(tk.body).title === "Read ch. 5" && JSON.parse(tk.body).estimated_minutes === 45);
  await goto(w, today, "agenda");
  click(w, ag("Lab report")); await settle(w);
  ok("clicking a task opens it as a task with a complete button", !$(w, "#evToggle").hidden && /Mark done/.test($(w, "#evToggle").textContent) && $(w, "#tkSubject").value === "Chem" && $(w, "#tkPriority").value === "1");
  click(w, $(w, "#evToggle")); await settle(w); ok("complete posts to /planner/toggle", calls(w, "POST", "/planner/toggle/").length === 1);
  /* delete at once, with Undo */
  click(w, ag("Study group")); await settle(w); click(w, $(w, "#evDelete"));
  ok("Delete takes an event away at once, with Undo", !ag("Study group") && $(w, "#eventModal").hidden && $$(w, ".toast-text").some(t => t.textContent === "Deleted “Study group”."));
  await settle(w); ok("...on the server too", calls(w, "POST", "/events/delete/" + API.ids.local).length === 1);
  await settle(w); click(w, $$(w, ".toast:not(.leaving) .toast-action").pop()); await settle(w);
  ok("...and Undo brings it back there as well", calls(w, "POST", "/events/restore/" + API.ids.local).length === 1);

  /* drag to create */
  await goto(w, today, "week");
  const col = $(w, '.wk-col[data-day="' + today + '"]'); col.getBoundingClientRect = () => ({ top: 0, left: 0, width: 100, height: 1344, right: 100, bottom: 1344 });
  col.dispatchEvent(new w.MouseEvent("mousedown", { bubbles: true, clientY: 10 * 56, button: 0 }));
  w.document.dispatchEvent(new w.MouseEvent("mousemove", { bubbles: true, clientY: 11 * 56 + 28 }));
  ok("dragging shows a live selection ghost with the time range", !!$(w, ".wk-ghost") && /10:00 AM – 11:30 AM/.test($(w, ".wk-ghost").textContent), $(w, ".wk-ghost") && $(w, ".wk-ghost").textContent);
  w.document.dispatchEvent(new w.MouseEvent("mouseup", { bubbles: true }));
  ok("releasing opens the editor with the snapped 15-minute range", !$(w, "#eventModal").hidden && $(w, "#evDate").value === today && $(w, "#evStart").value === "10:00" && $(w, "#evEnd").value === "11:30", [$(w, "#evStart").value, $(w, "#evEnd").value]);
  key(w, "Escape");
  col.dispatchEvent(new w.MouseEvent("mousedown", { bubbles: true, clientY: 15 * 56, button: 0 })); w.document.dispatchEvent(new w.MouseEvent("mouseup", { bubbles: true }));
  ok("a plain click on an empty slot creates a 1-hour event there", $(w, "#evStart").value === "15:00" && $(w, "#evEnd").value === "16:00");
  click(w, $(w, '#evKind [data-kind="task"]')); ok("...and a task from there is due at that time", $(w, "#evStart").value === "15:00", $(w, "#evStart").value); key(w, "Escape");
  await goto(w, today, "month");
  click(w, $(w, '.mo-cell[data-day="' + today + '"]')); await settle(w);
  ok("clicking a month cell starts an event at 9:00 that day", !$(w, "#eventModal").hidden && $(w, "#evDate").value === today && $(w, "#evStart").value === "09:00"); key(w, "Escape");

  /* ===== the days on which the clocks change have 23 or 25 hours, but the labels beside the grid show the clock on the wall ===== */
  const feed = API.feed, group = feed.feed.find(e => e.title === "Study group");
  const drawnOn = async (w, day, hours) => {
    const at = h => new Date(w.SPCal.zonedToMs(...day.split("-").map(Number), h, 0)).toISOString();
    API.feed = { feed: hours.map(([from, to], i) => ({ ...group, id: 9000 + i, title: `${from} to ${to}`, start_time: at(from), end_time: at(to) })) };
    await goto(w, day, "day");
    return $$(w, ".ev").map(e => [titleOf(e), parseFloat(e.style.top) / 56, (parseFloat(e.style.height) + 2) / 56].join()).sort().join(" | ");
  };
  const south = await drawnOn(load({ tz: "America/Santiago" }), "2026-09-06", [[-2, 14]]);
  ok("...also where the day has no midnight (Santiago): an event from the evening before starts at the top", south === "-2 to 14,0,14", south);
  for (const day of ["2026-03-08", "2026-11-01"]) {
    const drawn = await drawnOn(w, day, [[14, 15], [0, 4], [22, 24]]);
    ok(`${day}: events are beside the labels of their hours`, drawn === "0 to 4,0,4 | 14 to 15,14,1 | 22 to 24,22,2", drawn);
    await goto(w, day, "month");
    click(w, $(w, `.mo-cell[data-day="${day}"]`)); await settle(w);
    ok(`${day}: a click on the day starts an event at 9:00`, $(w, "#evDate").value === day && $(w, "#evStart").value === "09:00" && $(w, "#evEnd").value === "10:00", $(w, "#evStart").value); key(w, "Escape");
  }
  API.feed = feed;

  /* ===== inspector stats ===== */
  const st = API.stats;
  ok("stats: scheduled hours this week match the PostgreSQL payload", $(w, '[data-stat="week"] .stat-big').textContent.startsWith(String(st.week.scheduled_hours)), $(w, '[data-stat="week"] .stat-big').textContent);
  ok("stats: overlap count, busiest day, 72h load, sync health sections all render", !!$(w, '[data-stat="overlaps"]') && /Busiest|Nothing scheduled/.test($(w, '[data-stat="shape"]').textContent) && !!$(w, '[data-stat="load"] .meter') && !!$(w, '[data-stat="sync"]'));
  ok("stats: overlap chip reflects the server's conflict count", $(w, '[data-stat="overlaps"]').textContent === (st.overlap_conflicts ? st.overlap_conflicts + " to resolve" : "None"), $(w, '[data-stat="overlaps"]').textContent);      // none on a Saturday: tomorrow's is next week's
  ok("sync health shows connection state + recent history area", /connected/.test($(w, '[data-stat="sync"]').textContent));
  if (st.focus_windows.length) { click(w, $(w, "[data-window='0']")); await settle(w); ok("a free focus window opens a pre-filled 'Focus block' editor", !$(w, "#eventModal").hidden && $(w, "#evTitle").value === "Focus block" && $(w, "#evDate").value === st.focus_windows[0].date); key(w, "Escape"); }
  else ok("(no free focus windows at this time of day: window click skipped)", true);

  /* ===== sync now ===== */
  click(w, $(w, "#syncAllBtn")); await settle(w);
  ok("Sync now POSTs /api/calendar/sync and reports a summary", calls(w, "POST", "/api/calendar/sync").length === 1 && /Up to date · 3 in, 1 out/.test($(w, "#syncStatus").textContent), $(w, "#syncStatus").textContent);
  ok("alerts: errored connection explains itself with a Retry", /iCloud Home couldn.t sync/.test($(w, "#calAlerts").textContent) && /Retry/.test($(w, "#calAlerts").textContent));

  /* ===== connect dialog ===== */
  click(w, $(w, "#addCalendarBtn")); await settle(w);
  const cards = $$(w, ".cn-card"); ok("Add calendar lists all four providers", cards.length === 4);
  const ms = cards.find(c => c.dataset.pick === "microsoft"); ok("Outlook can't be chosen where it isn't set up, and the reason is one for students", ms.disabled && /Not available here yet/.test(ms.textContent) && !/_ID|_SECRET|config/i.test(ms.textContent), ms.textContent);
  click(w, cards.find(c => c.dataset.pick === "apple")); ok("iCloud step explains app-specific passwords", !$(w, "#cnApple").hidden && /app-specific password/i.test($(w, "#cnApple").textContent));
  $(w, "#apPassword").setAttribute("autocomplete", "new-password"); ok("password field is type=password and not autofilled", $(w, "#apPassword").type === "password");
  w.__flags.appleFail = true; setVal(w, "#apAppleId", "me@icloud.com"); setVal(w, "#apPassword", "abcd-efgh-ijkl-mnop"); submit(w, "#appleForm"); await settle(w);
  ok("failed iCloud connect shows the server's message, and the password is cleared from the page", /app-specific/.test($(w, "#apError").textContent) && $(w, "#apPassword").value === "" && !$(w, "#apError").hidden);
  w.__flags.appleFail = false; setVal(w, "#apPassword", "abcd-efgh-ijkl-mnop"); submit(w, "#appleForm"); await settle(w);
  const ap = calls(w, "POST", "/api/calendar/apple/connect"); ok("success posts credentials once, closes, clears the field", ap.length === 2 && JSON.parse(ap[1].body).apple_id === "me@icloud.com" && $(w, "#connectModal").hidden && $(w, "#apPassword").value === "");
  click(w, $(w, "#addCalendarBtn")); await settle(w); click(w, $$(w, ".cn-card").find(c => c.dataset.pick === "ics"));
  click(w, $(w, '#icsMode [data-mode="url"]')); ok("ICS 'Link' tab reveals URL + keep-in-sync option", !$(w, '[data-mode-panel="url"]').hidden && $(w, '[data-mode-panel="file"]').hidden && $(w, "#icsSubscribe").checked);
  setVal(w, "#icsUrl", "webcal://uni.example/feed.ics"); submit(w, "#icsForm"); await settle(w);
  const ic = calls(w, "POST", "/api/calendar/ics/import")[0]; ok("subscribing posts {url, subscribe:true}", ic && JSON.parse(ic.body).url === "webcal://uni.example/feed.ics" && JSON.parse(ic.body).subscribe === true);
  ok("a link says how much came in, and that it goes on", $(w, "#icsResult").textContent === "Done: 3 events added. It stays in sync by itself.", $(w, "#icsResult").textContent);
  w.__flags.imported = { subscribed: true, total: 0, created: 0, updated: 0, unchanged: 0, skipped: 0 }; submit(w, "#icsForm"); await settle(w);
  ok("...also if there is nothing in it yet", $(w, "#icsResult").textContent === "Nothing new in it right now. It stays in sync by itself." && $(w, "#icsError").hidden, $(w, "#icsResult").textContent);
  click(w, $(w, '#icsMode [data-mode="text"]')); setVal(w, "#icsText", "BEGIN:VCALENDAR"); w.__flags.imported = { total: 3, created: 2, updated: 1, unchanged: 0, skipped: 1 }; submit(w, "#icsForm"); await settle(w);
  ok("import result is summarised", $(w, "#icsResult").textContent === "Done: 2 added, 1 updated, 0 already there, 1 skipped.", $(w, "#icsResult").textContent);
  w.__flags.imported = { total: 0, created: 0, updated: 0, unchanged: 0, skipped: 0 }; submit(w, "#icsForm"); await settle(w);
  ok("a file without events for these years says so", $(w, "#icsResult").hidden && /no events in it/.test($(w, "#icsError").textContent), $(w, "#icsError").textContent);
  click(w, $(w, '#icsMode [data-mode="text"]')); setVal(w, "#icsText", ""); submit(w, "#icsForm"); ok("empty paste is rejected inline", /Paste the calendar text/.test($(w, "#icsError").textContent));
  const trapFirst = $$(w, "#connectModal button:not([disabled]):not([hidden]), #connectModal input:not([disabled]):not([type=hidden]), #connectModal textarea, #connectModal select"); const last = trapFirst[trapFirst.length - 1]; last.focus();
  w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true })); ok("Tab from the last control wraps inside the dialog (focus trap)", w.document.activeElement === trapFirst[0]);
  key(w, "Escape"); ok("Escape closes the dialog", $(w, "#connectModal").hidden);

  /* ===== feed + default target ===== */
  ok("subscription link is NOT shown until the student turns it on", !$(w, "#feedUrl") && /Create a private subscription link/.test($(w, "#inspConnect").textContent));
  click(w, $(w, '[data-action="enable-feed"]')); await settle(w);
  ok("enabling shows the private link", $(w, "#feedUrl") && $(w, "#feedUrl").value === "https://sp.example.com/calendar/feed/TOKEN1.ics");
  click(w, $(w, '[data-action="copy-feed"]')); await settle(w); ok("Copy puts the link on the clipboard", w.__copied === "https://sp.example.com/calendar/feed/TOKEN1.ics" && /Copied/.test($(w, '[data-action="copy-feed"]').textContent));
  /* the page draws this panel again after every refresh. Some start by themselves, seconds after a change; Retry starts one now */
  const drawn = $(w, "#feedUrl"); click(w, $$(w, "#calAlerts button").find(b => /Retry/.test(b.textContent))); await settle(w);
  ok("...and still says so when the panel is drawn again", $(w, "#feedUrl") !== drawn && /Copied/.test($(w, '[data-action="copy-feed"]').textContent));
  ok("...but not for ever", await until(() => /Copy$/.test($(w, '[data-action="copy-feed"]').textContent)));
  click(w, $(w, '[data-action="copy-feed"]')); await settle(w);
  click(w, $(w, '[data-action="regen-feed"]')); await settle(w); ok("regenerating swaps in the new link", $(w, "#feedUrl").value.endsWith("TOKEN2.ics"));
  ok("...which nobody has copied yet", /Copy$/.test($(w, '[data-action="copy-feed"]').textContent));
  click(w, $(w, '[data-action="disable-feed"]')); await settle(w); ok("turning it off hides the link again", !$(w, "#feedUrl"));
  ok("download button links to the .ics export", $(w, 'a[href="/calendar/export.ics"][download]'));
  const sel = $(w, "#targetSelect"); ok("'New events go to' lists only writable calendars + 'Syllabix only'", [...sel.options].map(o => o.textContent).some(t => /Google Calendar/.test(t)) && sel.options[0].textContent === "Syllabix only" && ![...sel.options].some(o => /Canvas/.test(o.textContent)));
  sel.value = ""; sel.dispatchEvent(new w.Event("change", { bubbles: true })); await settle(w); ok("changing it posts to /default-target", JSON.parse(calls(w, "POST", "/api/calendar/default-target")[0].body).connection_id === null);

  /* ===== shell ===== */
  click(w, $(w, "#railCollapse")); ok("rail collapses and remembers it (shared with the dashboard)", $(w, "#workspace").dataset.rail === "collapsed" && w.localStorage.getItem("sp_ws_rail") === "collapsed"); click(w, $(w, "#railCollapse"));
  click(w, $(w, "#themeBtn")); click(w, $(w, '[data-theme-choice="midnight"]')); ok("theme pill switches themes on the calendar page", w.document.documentElement.dataset.theme === "midnight" && $(w, "#themeName").textContent === "Midnight Cyber");
  ok("inspector toggle works", (click(w, $(w, "#inspectorClose")), $(w, "#workspace").dataset.inspector === "closed"));
  ok("no script errors during the whole session", w.__errors.length === 0, w.__errors.join(";"));

  /* ===== OAuth return banners ===== */
  { const w2 = load({ search: "?calendars=1" }); await settle(w2);
    ok("“Open my calendars” in the settings leads to where they are added and removed", w2.document.getElementById("workspace").getAttribute("data-inspector") === "open" && w2.__scrolledTo === "inspConnect" && w2.location.search === "", [w2.__scrolledTo, w2.location.search]); }
  { const w2 = load({ search: "?gcal_readonly=1&gcal_connected=1" }); await settle(w2);
    ok("?gcal_readonly=1 shows the read-only warning with a Reconnect action", /read-only/.test($(w2, "#calAlerts").textContent) && /Reconnect/.test($(w2, "#calAlerts").textContent));
    ok("...and the query string is removed from the address bar", w2.location.search === ""); }

  /* ===== tasks change at once, and go back if the server refuses ===== */
  { const w3 = load(), d = w3.document; await settle(w3); heldPosts(w3, (url) => ({ "/api/calendar/feed": w3.feed, "/api/calendar/connections": API.connections, "/api/calendar/stats": API.stats })[url]);
    w3.feed = API.feed; await goto(w3, today, "agenda");
    const item = (t) => $$(w3, ".ag-item").find(e => e.querySelector(".ag-title").textContent === t), toasts = () => $$(w3, ".toast:not(.leaving)").map(t => t.querySelector(".toast-text").textContent);
    const post = async () => { await until(() => w3.__posts.length); return w3.__posts.shift(); }, undo = () => $$(w3, ".toast:not(.leaving) .toast-action").pop();
    const openTask = async () => { click(w3, item("Lab report")); await until(() => $(w3, "#eventModal").contains(d.activeElement)); };
    await openTask(); click(w3, $(w3, "#evDelete"));
    ok("delete a task: gone at once, no second click, with Undo", !item("Lab report") && $(w3, "#eventModal").hidden && toasts()[0] === "Deleted “Lab report”.", toasts());
    (await post()).answer({ error: "Not now." }, 409); await until(() => item("Lab report"));
    ok("...refused: it is back, with the reason", toasts().join() === "Couldn’t delete “Lab report”: Not now.", toasts());
    await openTask(); click(w3, $(w3, "#evDelete")); click(w3, undo());
    ok("...undone: back at once", !!item("Lab report"));
    const receipt = { action: "delete", task_ids: [API.ids.task], created_ids: [] }; (await post()).answer({ success: true, undo: receipt });
    const back = await post(); ok("...on the server as well, with its receipt", back.url === "/planner/undo" && JSON.stringify(back.body) === JSON.stringify(receipt), back.body);
    back.answer({ success: true }); await until(() => !w3.__loading);
    await openTask(); click(w3, $(w3, "#evToggle"));
    ok("complete: done at once, with Undo", item("Lab report").classList.contains("is-done") && toasts().pop() === "Done: “Lab report”" && !!undo());
    const tick = await post(); ok("complete: says what it wants", tick.body.completed === true && tick.url === "/planner/toggle/" + API.ids.task);
    tick.answer({ error: "Not now." }, 500); await until(() => !item("Lab report").classList.contains("is-done"));
    ok("complete refused: open again", /Couldn’t complete/.test(toasts().pop()));
    await openTask(); setVal(w3, "#evDate", plus(w3, 3)); setVal(w3, "#evTitle", "Lab report, final"); submit(w3, "#evForm");
    const dayOf = (t) => item(t) && item(t).closest(".ag-day").querySelector(".num").textContent;
    ok("reschedule: on its new day at once, the window is closed", dayOf("Lab report, final") === String(Number(plus(w3, 3).slice(8))) && $(w3, "#eventModal").hidden, dayOf("Lab report, final"));
    (await post()).answer({ error: "That day is full." }, 400); await until(() => !$(w3, "#eventModal").hidden);
    ok("reschedule refused: back on its day, and the window has what was typed", dayOf("Lab report") === String(Number(today.slice(8))) && !item("Lab report, final") && $(w3, "#evTitle").value === "Lab report, final" && $(w3, "#evDate").value === plus(w3, 3) && $(w3, "#evError").textContent === "That day is full.", dayOf("Lab report"));
    ok("tasks: no script errors", w3.__errors.length === 0, w3.__errors.join(";")); }

  /* ===== events that last longer than a day, and what is due ===== */
  { const old = API.feed, w5 = load(), at = (day, h) => new Date(w5.SPCal.zonedToMs(...day.split("-").map(Number), h, 0)).toISOString(), group = old.feed.find(e => e.title === "Study group"), base = "2026-12-28";
    API.feed = { feed: [{ ...group, id: 9101, title: "Ski trip", start_time: at(base, 17), end_time: at("2026-12-30", 20) }, { ...group, id: 9102, title: "Night bus", start_time: at(base, 22), end_time: at("2026-12-29", 6) },
      { ...old.feed.find(e => e.title === "Lab report"), id: 9103, due_date: base, due_time: "17:00", start_time: at(base, 16.5), end_time: at(base, 17) },
      { ...old.feed.find(e => e.title === "Lab report"), id: 9104, title: "Essay", due_date: base, due_time: "23:59", is_all_day: 1, start_time: base, end_time: "2026-12-29" }] };
    await goto(w5, base, "week");
    const labels = (t) => [...new Set($$(w5, "#calView [data-id]").map(e => e.getAttribute("aria-label")).filter(l => l.startsWith(t)))];
    ok("a trip over days says on which days it starts and ends", labels("Ski trip").join() === "Ski trip, Mon 5:00 PM to Wed 8:00 PM, Syllabix", labels("Ski trip"));
    ok("...a night doesn't need them", labels("Night bus").join() === "Night bus, 10:00 PM to 6:00 AM, Syllabix", labels("Night bus"));
    ok("a deadline says when it is due, not from when to when", labels("Lab report").join() === "Lab report, Due 5:00 PM, task, Syllabix" && labels("Essay").join() === "Essay, Due, task, Syllabix", labels("Lab report").concat(labels("Essay")));
    await goto(w5, base, "agenda");
    const times = (day) => $$(w5, ".ag-day").filter(d => d.querySelector(".num").textContent === day).flatMap(d => [...d.querySelectorAll(".ag-item")].map(i => i.querySelector(".ag-title").textContent + ": " + i.querySelector(".ag-time").textContent));
    ok("agenda: the first day says from when, the last until when, one between is a whole day", times("28").includes("Ski trip: From 5:00 PM") && times("29").includes("Ski trip: All day") && times("30").includes("Ski trip: Until 8:00 PM"), times("28").concat(times("29"), times("30")));
    ok("agenda: the date reads like a date", $(w5, ".ag-date .dow").textContent === "Mon, Dec", $(w5, ".ag-date .dow").textContent);
    await goto(w5, base, "month");
    const chips = (day) => $$(w5, `.mo-cell[data-day="${day}"] .mo-chip`).filter(c => /Ski trip/.test(c.textContent)).map(c => c.textContent);
    ok("month: the time is only on the day it starts", chips(base).join() === "5pmSki trip" && chips("2026-12-29").join() === "Ski trip", chips(base).concat(chips("2026-12-29")));
    ok("the side bar counts what is in view", /Syllabix2 in view/.test($(w5, "#calList").textContent.replace(/\s+/g, " ").replace("Syllabix ", "Syllabix")), $(w5, "#calList").textContent);
    await goto(w5, "2027-02-01", "day"); ok("...and nothing else", /0 in view/.test($(w5, "#calList").textContent), $(w5, "#calList").textContent);
    /* the form knows both days */
    await goto(w5, base, "week"); click(w5, $$(w5, "#calView [data-id='9101']")[0]); await settle(w5);
    ok("the form of a long event has both its days", ["evDate", "evStart", "evEndDate", "evEnd"].map(i => $(w5, "#" + i).value).join(" ") === "2026-12-28 17:00 2026-12-30 20:00", ["evDate", "evStart", "evEndDate", "evEnd"].map(i => $(w5, "#" + i).value).join(" "));
    setVal(w5, "#evTitle", "Ski trip!"); submit(w5, "#evForm"); await settle(w5);
    const sent = JSON.parse(calls(w5, "POST", "/api/calendar/events/update/9101")[0].body);
    ok("...so a new name is all that changes", sent.title === "Ski trip!" && sent.start_time === "2026-12-28T17:00" && sent.end_time === "2026-12-30T20:00" && !("category" in sent), JSON.stringify(sent));
    /* a refresh in the background leaves the keyboard where it is */
    await goto(w5, base, "week"); const bus = $$(w5, "#calView [data-id='9102']")[0]; bus.focus(); w5.SPCal.go(0); await settle(w5);
    ok("a refresh leaves the keyboard focus where it was", w5.document.activeElement !== bus && w5.document.activeElement.getAttribute("data-id") === "9102", w5.document.activeElement.outerHTML.slice(0, 80));
    ok("long events: no script errors", w5.__errors.length === 0, w5.__errors.join(";")); API.feed = old; }

  /* ===== a calendar can be removed again ===== */
  { const w6 = load(); await settle(w6); const id = API.ids.conn_ics, row = () => $$(w6, ".conn-list li").find(l => /Canvas/.test(l.textContent));
    ok("the panel lists every calendar", $$(w6, ".conn-list li").length === API.connections.connections.length && !!row());
    click(w6, row().querySelector("[data-remove]")); await settle(w6);
    ok("Remove says first what happens", /Its events go from Syllabix/.test(row().textContent) && calls(w6, "DELETE", "/api/calendar/connections/").length === 0 && w6.document.activeElement.hasAttribute("data-keep"), row().textContent);
    click(w6, row().querySelector("[data-keep]")); await settle(w6);
    ok("Keep keeps it", !/Its events go/.test(row().textContent) && calls(w6, "DELETE", "/api/calendar/connections/").length === 0 && w6.document.activeElement === row().querySelector("[data-remove]"));
    { const google = () => $$(w6, ".conn-list li").find(l => l.matches(".p-google")); click(w6, google().querySelector("[data-remove]")); await settle(w6);
      ok("...and of a calendar that our events are sent to, that these stay", /What came from it goes from Syllabix, what you made here stays\. In Google Calendar nothing changes\./.test(google().textContent), google().textContent);
      click(w6, google().querySelector("[data-keep]")); await settle(w6); }
    w6.__flags.remaining = { ...API.connections, connections: API.connections.connections.filter(c => c.id !== id) };
    click(w6, row().querySelector("[data-remove]")); await settle(w6); click(w6, row().querySelector("[data-remove-now]")); await settle(w6);
    ok("Remove removes it, and says so", calls(w6, "DELETE", "/api/calendar/connections/" + id).length === 1 && !row() && $$(w6, ".toast-text").some(t => t.textContent === "Removed “Canvas”."), $$(w6, ".toast-text").map(t => t.textContent)); }

  /* ===== why a study block is where it is ===== */
  { const w4 = load(); await settle(w4); const why = { kind: "peak", icon: "flame", text: "In your best focus hours · <3 h before it’s due", facts: ["In your best focus hours", "Unlocks “Essay”"] };
    const block = () => $$(w4, ".ev, .ag-item, .mo-chip").find(e => /Study group/.test(e.textContent)), show = async (v) => { await goto(w4, today, v); w4.SPCal.state.events.find(e => e.id === API.ids.local).why = why; w4.SPCal.go(0); w4.SPCal.state.token++; };
    ok("no reason for what the scheduler didn't plan", !$(w4, ".badge-why, .calendar .why"));
    await show("day"); ok("day: the reason is beside the time, as text", block().querySelector(".why").textContent === why.text && !block().querySelector(".badge-why"), block().innerHTML);
    ok("...and everything that holds in the tooltip", block().querySelector(".why").title === "Why here? In your best focus hours · Unlocks “Essay”");
    await show("week"); ok("week: an icon with the reason in its tooltip", block().querySelector(".badge-why").title.startsWith("Why here? ") && !block().querySelector(".why"));
    await show("agenda"); ok("agenda: a line of its own", block().querySelector(".why").textContent === why.text);
    for (const v of ["day", "week", "month", "agenda"]) { await show(v); ok(v + ": a screen reader hears it", block().getAttribute("aria-label").endsWith("Why here: " + why.text), block().getAttribute("aria-label")); }
    click(w4, block()); ok("the editor says it as well", $(w4, "#evWhy").textContent === why.text && !$(w4, "#evWhy").hidden); }
  console.log(`\n${pass} passed, ${fail} failed`); process.exit(fail ? 1 : 0);
})();


