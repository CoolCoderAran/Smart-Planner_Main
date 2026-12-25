/* Focus Mode: the real study.js, shell.js and toast.js in jsdom, on the real page of a student with study blocks and finished sessions.
 * The clock is the test's: it jumps while the page sleeps, as with a closed laptop. The server only answers a change when the test says so.
 *   pytest tests/e2e -k jsdom   (needs: npm ci --prefix tests/e2e)        */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs"), path = require("path");
const S = path.join(__dirname, "..", "..", "..", "static") + "/";
const OUT = (process.env.SYLLABIX_JSDOM_FIXTURES || path.join(__dirname, ".out")) + "/";
setTimeout(() => { console.log("WATCHDOG: hung"); process.exit(2); }, 60000).unref();
let pass = 0, fail = 0;
const ok = (n, c, x) => { c ? pass++ : fail++; console.log((c ? "PASS " : "FAIL ") + n + (!c && x !== undefined ? "  [" + JSON.stringify(x) + "]" : "")); };
const { heldPosts, pageClock, until, nextTurn } = require("./wait");
const read = (name) => fs.readFileSync(OUT + name, "utf8");
const API = JSON.parse(read("focus_api.json")), PAGE = read("focus_page.html"), PLANNER = read("focus_pill.html");
const script = f => fs.readFileSync(S + f, "utf8");
const MINUTE = 60000, HOUR = 60 * MINUTE;
const iso = (ms) => new Date(ms).toISOString().replace(/\.\d+Z$/, "Z");

/** opts: prefs, storage (what the browser remembers), active (the session on the server), search, worker, offline */
function load(opts = {}, page = PAGE, scripts = ["theme-boot.js", "theme.js", "prefs.js", "shell.js", "toast.js", "study.js"]) {
  const errors = [], vc = new VirtualConsole();
  vc.on("jsdomError", e => errors.push(e.message)); vc.on("error", e => errors.push(String(e)));
  const html = page.replace(/<script src="[^"]*"><\/script>/g, "").replace(/(<script type="application\/json" id="app-prefs">)(.*?)(<\/script>)/s,
    (_all, a, json, z) => a + JSON.stringify({ ...JSON.parse(json), sound_enabled: false, ...opts.prefs }) + z);
  const w = new JSDOM(html, { runScripts: "dangerously", url: "http://localhost/focus" + (opts.search || ""), pretendToBeVisual: true, virtualConsole: vc }).window;
  w.__errors = errors; w.__asked = []; w.__active = opts.active || null; w.__notes = opts.notes || ""; w.__told = [];
  w.matchMedia = () => ({ matches: true, addEventListener() {}, removeEventListener() {} });
  w.HTMLMediaElement.prototype.play = function () { this.__plays = true; return this.__broken ? Promise.reject(new Error("no sound")) : Promise.resolve(); };
  w.HTMLMediaElement.prototype.pause = function () { this.__plays = false; };
  Object.defineProperty(w.HTMLMediaElement.prototype, "paused", { get() { return !this.__plays; } });
  Object.entries(opts.storage || {}).forEach(([k, v]) => w.localStorage.setItem(k, v));
  if (opts.worker) w.Worker = class { constructor(url) { this.url = url; w.__worker = this; } terminate() { this.over = true; } };
  if (opts.told) w.Notification = Object.assign(class { constructor(title) { w.__told.push(title); } }, { permission: "granted" });
  heldPosts(w, (url) => { w.__asked.push(url); if (w.__offline) throw new TypeError("Failed to fetch");
    return url === "/focus/active" ? { active: w.__active } : url === "/focus/notes" ? { note: w.__notes } : API[url] || { error: "unexpected " + url }; });
  const get = w.fetch; w.fetch = (...a) => { try { return get(...a); } catch (e) { w.__loading = 0; return Promise.reject(e); } };
  pageClock(w);
  const every = new Map(); let ids = 0;
  w.setInterval = (run, ms) => { every.set(++ids, { run, ms }); return ids; };
  w.clearInterval = (id) => every.delete(id);
  w.__ticking = () => [...every.values()].some(t => t.ms === 1000);
  w.eval(`(() => { const Real = Date; let shift = ${opts.clock || 0}; window.__jump = ms => { shift += ms; };
    window.Date = class extends Real { constructor(...a) { if (a.length) super(...a); else super(Real.now() + shift); } static now() { return Real.now() + shift; } }; })()`);
  /** so much later; every timer that is due runs once, as after a sleep */
  w.later = (ms) => { w.__jump(ms); for (const t of [...every.values()]) if (t.ms <= ms) t.run(); };
  if (opts.offline) w.__offline = true;
  scripts.forEach(f => { const tag = w.document.createElement("script"); tag.textContent = script(f); w.document.body.append(tag); });      // (the test can look into them)
  return w;
}
const $ = (w, s) => w.document.querySelector(s), $$ = (w, s) => [...w.document.querySelectorAll(s)], text = (w, s) => $(w, s).textContent.trim().replace(/\s+/g, " ");
const settle = async (w) => { await nextTurn(); await until(() => !w.__loading); await nextTurn(); await nextTurn(); await nextTurn(); };
/** the oldest change of this kind that waits for an answer */
const post = async (w, url) => {
  const at = () => w.__posts.findIndex(p => p.url.endsWith("/focus/" + url));
  await until(() => at() >= 0, 800);
  return at() >= 0 ? w.__posts.splice(at(), 1)[0] : { url: "nothing was sent to " + url, body: {}, answer() {}, cut() {} };
};
const shows = (w) => [$(w, "#focusCockpit").dataset.state, text(w, "#phaseLabel"), text(w, "#timerDisplay")].join(" | ");
const ring = (w) => Math.round(parseFloat($(w, "#fxRingBar").style.strokeDasharray));
const remembered = (w) => Object.fromEntries(Object.keys(w.localStorage).map(k => [k, w.localStorage.getItem(k)]));
const come = (w, back) => { Object.defineProperty(w.document, "hidden", { value: !back, configurable: true }); w.document.dispatchEvent(new w.Event("visibilitychange")); };
/** what the server knows about a session that began so many ms ago */
const session = (ago, more = {}) => ({ ...API.active, started_at: iso(Date.now() - ago), paused_at: null, total_paused_seconds: 0, now: iso(Date.now()), ...more });
/** press Start focus and let the server begin a session of so many minutes */
async function start(w, minutes = 25) {
  $(w, "#btnPrimary").click();
  const sent = await post(w, "start"), now = iso(w.Date.now() - (w.__skew || 0));
  sent.answer({ ...API.started, started_at: now, now, planned_minutes: minutes });
  await settle(w);
  return sent;
}
const beat = async (w, data) => { w.later(30000); const sent = await post(w, "heartbeat"); sent.answer({ success: true, drift: null, session: data }); await settle(w); return sent; };

(async () => {
  /* ===== the timer goes by the clock ===== */
  {
    const w = load({ told: true, prefs: { notify_timer_end: true, auto_start_breaks: true, auto_start_focus: true } }); await settle(w);
    ok("an idle page shows the length of a session", shows(w) === "idle | Focus time | 25:00" && text(w, "#fxRingSub") === "25 min", shows(w));
    const sent = await start(w);
    ok("Start focus begins a session", sent.url === "/focus/start" && sent.body.planned_minutes === 25 && /^running \| Focus time \| 2[45]:/.test(shows(w)) && text(w, "#fxRingSub") === "of 25 min", shows(w));
    w.later(10 * MINUTE);
    ok("ten minutes with the lid closed are ten minutes", / \| 1[45]:\d\d$/.test(shows(w)) && ring(w) === 40, [shows(w), ring(w)]);
    w.later(20 * MINUTE);
    const over = await post(w, "complete");
    ok("...and the end is not missed", over.url === "/focus/complete" && w.__told[0] === "Focus session complete", [over.url, w.__told]);
    over.answer({ success: true, minutes: 25 }); await settle(w);
    ok("the break starts by itself if the student wants that", shows(w) === "break | Break | 05:00" && text(w, "#fxRingSub") === "break", shows(w));
    ok("what was done is said in words", text(w, "#fxStatus") === "25 min of focus logged.", text(w, "#fxStatus"));
    w.later(3 * MINUTE);
    ok("a break goes by the clock as well", / \| 02:00$/.test(shows(w)) && ring(w) === 60, [shows(w), ring(w)]);
    const w2 = load({ storage: remembered(w), clock: 33 * MINUTE + 60000 }); await settle(w2);
    ok("the page is loaded again: the break goes on where it was", /^break \| Break \| 0[01]:\d\d$/.test(shows(w2)) && w2.__ticking() && text(w2, "#btnEnd") === "Skip break", shows(w2));
    w2.later(2 * MINUTE);
    ok("...and ends", shows(w2) === "idle | Focus time | 25:00" && !("sp_focus_break" in remembered(w2)), shows(w2));
    w.later(34 * MINUTE);
    ok("34 minutes with the lid closed end a break of 5 minutes", shows(w) === "idle | Focus time | 25:00" && w.__told[1] === "Your break is over", [shows(w), w.__told]);
    ok("...but no session begins for somebody who may not be there", !w.__posts.some(p => p.url === "/focus/start") && !w.__ticking());
    ok("no script errors", !w.__errors.length, w.__errors);
  }
  {
    const w = load({ prefs: { auto_start_breaks: true, auto_start_focus: true } }); await settle(w); await start(w);
    w.later(25 * MINUTE); (await post(w, "complete")).answer({ success: true, minutes: 25 }); await settle(w);
    w.later(5 * MINUTE + 2000);
    ok("a break that has just ended starts the next session if the student wants that", (await post(w, "start")).url === "/focus/start");
  }
  {
    const w = load({ storage: { sp_focus_break: JSON.stringify({ ends_at: Date.now() - MINUTE, seconds: 300, long: false }) } }); await settle(w);
    ok("a break that ended while the page was closed is over", shows(w) === "idle | Focus time | 25:00" && !("sp_focus_break" in remembered(w)), shows(w));
    const w2 = load({ storage: { sp_focus_break: JSON.stringify({ ends_at: Date.now() + 9 * MINUTE, seconds: 900, long: true }) } }); await settle(w2);
    ok("a long break is a long break after a reload", shows(w2) === "break | Long break | 09:00" && ring(w2) === 40, [shows(w2), ring(w2)]);
    $(w2, "#btnEnd").click();
    ok("...and can be skipped for good", shows(w2) === "idle | Focus time | 25:00" && !("sp_focus_break" in remembered(w2)), shows(w2));
  }
  {
    const w = load({ worker: true }); await settle(w); await start(w);
    ok("the ticks come from a worker, which a browser doesn't slow down in the background", w.__worker.url === "/static/ticker.js" && !w.__ticking());
    w.__jump(5 * MINUTE); w.__worker.onmessage({ data: 0 });
    ok("...and move the time", / \| (20:00|19:5\d)$/.test(shows(w)), shows(w));
    $(w, "#btnPause").click();
    ok("...until there is nothing to count", w.__worker.over === true);
    (await post(w, "pause")).answer({ success: true, paused_at: iso(w.Date.now()) }); await settle(w);
    $(w, "#btnPrimary").click(); (await post(w, "resume")).answer({ success: true, total_paused_seconds: 0 }); await settle(w);
    w.__worker.onerror();
    ok("a browser that refuses the worker counts by itself", w.__ticking());
  }

  /* ===== one session, two devices ===== */
  {
    const w = load(); await settle(w); await start(w);
    const id = API.started.session_id, on = (more) => ({ ...API.active, id, started_at: iso(Date.now()), paused_at: null, total_paused_seconds: 0, planned_minutes: 25, now: iso(w.Date.now()), ...more });
    let sent = await beat(w, on());
    ok("a session tells the server that it is still there", sent.url === "/focus/heartbeat" && sent.body.session_id === id && sent.body.active_seconds >= 29, sent.body);
    ok("...without asking for the figures below each time", w.__asked.filter(u => u === "/get_study_stats").length === 1, w.__asked);
    w.later(5 * MINUTE); await settle(w); w.__posts = [];
    await beat(w, on({ paused_at: iso(w.Date.now() - 3 * MINUTE) }));
    ok("paused on the phone: the laptop stops, too, with the time left there", /^paused \| Focus time \| 2[12]:/.test(shows(w)) && !w.__ticking() && /^Paused in another tab/.test(text(w, "#fxStatus")), [shows(w), text(w, "#fxStatus")]);
    await beat(w, on({ total_paused_seconds: 240 }));
    ok("resumed on the phone: it goes on here", /^running/.test(shows(w)) && w.__ticking() && /you resumed it/.test(text(w, "#fxStatus")), [shows(w), text(w, "#fxStatus")]);
    await beat(w, on({ total_paused_seconds: 240, planned_minutes: 40 }));
    ok("five minutes more there are five minutes more here", text(w, "#fxRingSub") === "of 40 min", text(w, "#fxRingSub"));

    w.later(30000); const early = await post(w, "heartbeat");
    $(w, "#btnPause").click(); const paused = await post(w, "pause");
    early.answer({ success: true, session: on({ total_paused_seconds: 240, planned_minutes: 40 }), drift: null }); await settle(w);
    ok("an answer from before the student pressed Pause is out of date", /^paused/.test(shows(w)) && paused.url === "/focus/pause", shows(w));
    paused.answer({ success: true, paused_at: iso(w.Date.now()) }); await settle(w);
    $(w, "#btnPrimary").click();
    (await post(w, "resume")).answer({ error: "Focus session is not paused.", code: "SESSION_NOT_PAUSED" }, 409); await settle(w);
    sent = await post(w, "heartbeat");
    ok("resumed there and here at once: the page asks what is right", sent.url === "/focus/heartbeat", sent.url);
    sent.answer({ success: true, session: on({ total_paused_seconds: 250, planned_minutes: 40 }), drift: null }); await settle(w);
    ok("...and follows", /^running/.test(shows(w)), shows(w));
    $(w, "#btnPause").click();
    (await post(w, "pause")).answer({ error: "Something went wrong. Please try again." }, 500); await settle(w);
    (await post(w, "heartbeat")).answer({ success: true, session: on({ total_paused_seconds: 250, planned_minutes: 40 }), drift: null }); await settle(w);
    ok("a pause that the server couldn't save says so", /^running/.test(shows(w)) && text(w, "#fxStatus") === "Something went wrong. Please try again.", [shows(w), text(w, "#fxStatus")]);

    w.__posts = []; come(w, false); come(w, true); sent = await post(w, "heartbeat");
    ok("back at the laptop, it looks at once", sent.url === "/focus/heartbeat", sent.url);
    sent.answer({ error: "This focus session has already ended.", code: "SESSION_NOT_ACTIVE" }, 409); await settle(w);
    ok("ended on the phone: it is over here", shows(w) === "idle | Focus time | 25:00" && /^This session was ended/.test(text(w, "#fxStatus")) && !w.__ticking(), [shows(w), text(w, "#fxStatus")]);
    w.later(2000); w.__active = session(2 * MINUTE); come(w, false); come(w, true); await settle(w);
    ok("started on the phone: it is here when the student comes back", /^running \| Focus time \| 2[23]:/.test(shows(w)), shows(w));
    ok("no script errors", !w.__errors.length, w.__errors);
  }
  {
    const w = load({ search: "?task_id=" + API.task }); await settle(w);
    $(w, "#btnPrimary").click(); w.__active = session(3 * MINUTE, { title: "Another one", task_id: null });
    (await post(w, "start")).answer({ error: "A Focus session is already active.", code: "FOCUS_ALREADY_ACTIVE" }, 409); await settle(w);
    ok("a session that runs elsewhere already is taken over", /^running/.test(shows(w)) && /running already/.test(text(w, "#fxStatus")), [shows(w), text(w, "#fxStatus")]);
    const w2 = load({ search: "?task_id=" + API.task, active: session(3 * MINUTE, { task_id: null }) }); await settle(w2);
    ok("whoever comes for another task hears why it isn't that one", /^You’re still in this session/.test(text(w2, "#fxStatus")), text(w2, "#fxStatus"));
  }
  {
    const w = load({ active: session(10 * MINUTE), clock: 7 * MINUTE }); await settle(w);
    ok("a device whose clock is seven minutes fast shows the same time", / \| (15:0\d|14:5\d)$/.test(shows(w)), shows(w));
    const w2 = load({ clock: -HOUR }); w2.__skew = -HOUR; await settle(w2); await start(w2);
    ok("...and one that is an hour slow starts with all of it", / \| (25:00|24:5\d)$/.test(shows(w2)), shows(w2));
    w2.later(5 * MINUTE);
    ok("...and counts down", / \| (20:00|19:5\d)$/.test(shows(w2)), shows(w2));
  }
  {
    const w = load(); await settle(w); await start(w); w.later(2 * MINUTE); await settle(w);
    w.__posts = []; $(w, "#btnPause").click(); (await post(w, "pause")).cut(); await settle(w);
    w.later(MINUTE); await settle(w);
    const again = await post(w, "pause");
    ok("a pause without a connection is sent before anything else", again.url === "/focus/pause" && JSON.parse(w.localStorage.sp_focus_pending).length === 1, again.url);
    again.cut(); await settle(w);
    ok("...and nothing from the server undoes it meanwhile", /^paused/.test(shows(w)) && !w.__posts.some(p => /heartbeat/.test(p.url)), [shows(w), w.__posts.map(p => p.url)]);
    const w2 = load({ storage: remembered(w), offline: true, clock: 3 * MINUTE }); await settle(w2); (await post(w2, "pause")).cut(); await settle(w2);
    ok("offline, the session is still there after a reload", /^paused \| Focus time \| (23:00|22:5\d)$/.test(shows(w2)) && /You’re offline/.test(text(w2, "#fxStatus")), [shows(w2), text(w2, "#fxStatus")]);
  }

  /* ===== what comes next ===== */
  {
    const w = load(); await settle(w);
    const rows = $$(w, ".fx-qitem").map(r => r.querySelector(".fx-qtitle").textContent + " | " + r.querySelector(".fx-qlabel").textContent + " | " + r.querySelector(".fx-qest").textContent);
    ok("the list shows how long the planned block is, not the estimate", rows[0] === `Call family | ${API["/focus/cockpit"].queue[0].label} | 20 min`, rows);
    ok("a list has an arrow", $(w, "#taskSelect").className.includes("fx-select") && $(w, "#modeSelect").className.includes("fx-select"));
    ok("the lengths of the presets are in words", $$(w, "#modeSelect option").map(o => o.textContent).join() === "Pomodoro: 25 min, 5 min break,Deep work: 90 min, 15 min break,Quick burst: 15 min, 3 min break,Exam crunch: 50 min, 10 min break,Your own times");
    const w2 = load({ search: "?task_id=" + API.task }); w2.eval(`API_TASK = ${JSON.stringify(API.with_task)}`); await settle(w2);
    w2.eval("FX.task = API_TASK.task; renderTaskChrome()");
    ok("what the focus sessions say about a task is a sentence, as in the Planner", text(w2, "#fxCalib") === API.with_task.task.calibration.text && /^You usually need \d h \d+ min for this, not 1 h \(1 focus session in English Literature\)\.$/.test(text(w2, "#fxCalib")), text(w2, "#fxCalib"));
  }

  /* ===== below: figures, sessions, notepad, sounds ===== */
  {
    const w = load({ notes: "Ask about the lab" }); await settle(w);
    ok("the figures are written like everywhere else", [text(w, "#currentStreak"), text(w, "#bestStreak"), text(w, "#goalProgressText"), text(w, "#totalMinutes")].join() === "1 day,1 day,0 min of 2 h,43 h 18 min",
      [text(w, "#currentStreak"), text(w, "#bestStreak"), text(w, "#goalProgressText"), text(w, "#totalMinutes")]);
    ok("...with a comma in thousands", (() => { API["/get_study_stats"].total_sessions = 2598; w.eval("loadStats()"); return true; })() && await until(() => text(w, "#totalSessions") === "2,598"), text(w, "#totalSessions"));
    const rows = $$(w, "#sessionHistory > li");
    ok("a session says what it was, how long and when", [text(w, "#sessionHistory strong"), text(w, "#sessionHistory .fx-history-head span")].join(" | ") === "Essay | Flowtime · 1 h 15 min · Mon, Jan 4", text(w, "#sessionHistory .fx-history-head"));
    ok("a short note can be read", rows[0].querySelector("p.fx-history-note").textContent === "Good start", rows[0].innerHTML);
    const long = rows[1].querySelector("details");
    ok("a long one opens", long.querySelector("summary").textContent === "First line" && long.querySelector("p").textContent === "First line\nand a second one", rows[1].innerHTML);
    ok("without a note there is none", !rows[2].querySelector(".fx-history-note") && /^General focus/.test(rows[2].textContent.trim()), rows[2].textContent);

    const pad = $(w, "#brainDumpNotes"), write = (v) => { pad.value = v; pad.dispatchEvent(new w.Event("input", { bubbles: true })); };
    ok("the notepad has what was written last time", pad.value === "Ask about the lab" && $(w, "#tabNotes").hidden);
    $(w, "#fxTabNotes").click();
    ok("its tab opens it", !$(w, "#tabNotes").hidden && $(w, "#tabHistory").hidden && $(w, "#fxTabNotes").getAttribute("aria-selected") === "true");
    write("Buy index cards"); w.dispatchEvent(new w.Event("pagehide"));
    let sent = await post(w, "notes");
    ok("leaving at once loses nothing", sent.url === "/focus/notes" && sent.body.note === "Buy index cards" && w.__kept === true, [sent.url, sent.body, w.__kept]);
    sent.answer({ success: true }); await settle(w);
    write("Buy index cards and pens"); w.eval("saveFocusNotes()"); sent = await post(w, "notes"); sent.cut(); await settle(w);
    ok("without a connection it says so", /^You’re offline/.test(text(w, "#notesState")) && $(w, "#notesState").classList.contains("is-error"), text(w, "#notesState"));
    w.__notes = "from the phone"; w.later(2000); come(w, false); (await post(w, "notes")).answer({ success: true }); await settle(w); come(w, true); await settle(w);
    ok("what was saved here and changed on the phone since is shown", pad.value === "from the phone", pad.value);
    write("typing…"); w.later(2000); w.__notes = "newer"; w.eval("loadFocusNotes()"); await settle(w);
    ok("...but never over something that is being written", pad.value === "typing…", pad.value);

    const sound = (name) => $(w, `.fx-sound[data-sound="${name}"]`), plays = () => $$(w, "audio").filter(a => !a.paused).map(a => a.id).join();
    ok("sounds are chosen in one place", $$(w, "[data-sound]").length === 7 && !$(w, ".ambient-btn"));
    sound("rain").click(); await settle(w);
    ok("a sound plays", plays() === "audioRain", plays());
    sound("cafe").click(); await settle(w);
    ok("...only one", plays() === "audioCafe", plays());
    w.document.body.dispatchEvent(new w.KeyboardEvent("keydown", { key: "m", bubbles: true }));
    ok("M mutes it", plays() === "" && /^Muted/.test(text(w, "#fxStatus")), [plays(), text(w, "#fxStatus")]);
    w.document.body.dispatchEvent(new w.KeyboardEvent("keydown", { key: "m", bubbles: true }));
    ok("...and brings it back", plays() === "audioCafe", plays());
    sound("").click(); await settle(w);
    ok("silence is silence", plays() === "", plays());
    $(w, "#audioFire").__broken = true; sound("fire").click(); await settle(w);
    ok("a sound that doesn't play says so", /^That sound doesn’t play/.test(text(w, "#fxStatus")), text(w, "#fxStatus"));
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== after a session ===== */
  {
    const w = load({ search: "?task_id=" + API.task }); await settle(w);
    w.eval(`FX.task = ${JSON.stringify(API.with_task.task)}; openCheckin(7, FX.task, 75)`);
    ok("the window after a session says how long it was", text(w, "#fxCheckinKicker") === "1 h 15 min logged", text(w, "#fxCheckinKicker"));
    $(w, '.fx-outcome[data-outcome="done"]').click(); $(w, "#fxCheckinForm").dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
    const sent = await post(w, "checkin");
    sent.answer({ success: true, outcome: "done", task_completed: true, followup: null, review: null, velocity: { before: { minutes: 60 }, after: { minutes: 75 } } }); await settle(w);
    ok("...and what has been learned from it in words", text(w, "#fxStatus") === "Marked done. A task like this now gets 1 h 15 min in new plans, not 1 h.", text(w, "#fxStatus"));
  }

  /* ===== every other page knows about the session ===== */
  {
    const shell = (opts) => load(opts, PLANNER.replace(/data-session="[^"]*"/, () => `data-session="${JSON.stringify(opts.active || null).replace(/"/g, "&quot;")}"`), ["theme-boot.js", "theme.js", "prefs.js", "shell.js", "toast.js"]);
    const pill = (w) => $(w, "#focusPill").hidden ? "hidden" : text(w, "#focusPill");
    let w = shell({});
    ok("no session, no sign of one", pill(w) === "hidden");
    w = shell({ active: session(12.5 * MINUTE, { planned_minutes: 25, title: "Essay" }) });
    ok("a running session shows how much time is left", pill(w) === "13 min left" && $(w, "#focusPill").getAttribute("aria-label") === "Focus session on “Essay”: 13 min left. Back to Focus Mode", [pill(w), $(w, "#focusPill").getAttribute("aria-label")]);
    w.later(5 * MINUTE);
    ok("...a little later, less", pill(w) === "8 min left", pill(w));
    w.later(9 * MINUTE);
    ok("...and when it is over, once with a word", pill(w) === "Time’s up" && $$(w, ".toast").length === 1 && /^Your focus time is over/.test(text(w, ".toast-text")), [pill(w), $$(w, ".toast").length]);
    w.later(9 * MINUTE);
    ok("...not again", $$(w, ".toast").length === 1);
    w.__active = null; come(w, false); come(w, true); await settle(w);
    ok("finished elsewhere: it goes", pill(w) === "hidden", pill(w));
    w.__active = session(HOUR + 30000, { planned_minutes: null, title: null }); w.dispatchEvent(Object.assign(new w.Event("storage"), { key: "sp_focus_live" })); await settle(w);
    ok("started in another tab: it comes, an open-ended one with the time so far", pill(w) === "1 h", pill(w));
    w.__active = session(HOUR, { paused_at: iso(Date.now() - 50 * MINUTE), planned_minutes: 25 }); w.dispatchEvent(Object.assign(new w.Event("storage"), { key: "sp_demo_focus_live" })); await settle(w);
    ok("a pause is a pause", pill(w) === "Paused", pill(w));
    ok("a session from yesterday is none", pill(shell({ active: session(13 * HOUR, { planned_minutes: null }) })) === "hidden");
    ok("a wrong clock doesn't matter here either", pill(shell({ active: session(10 * MINUTE, { planned_minutes: 25 }), clock: 8 * MINUTE })) === "15 min left");
    const d = shell({ active: session(MINUTE, { planned_minutes: 25 }) }); $(d, "body").insertAdjacentHTML("beforeend", '<a id="startIt" data-no-session>Start focus</a>'); d.later(5000);
    ok("...and nothing says Start focus meanwhile", $(d, "#startIt").hidden);
    ok("no script errors", !w.__errors.length && !d.__errors.length, [w.__errors, d.__errors]);
  }
  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})();
