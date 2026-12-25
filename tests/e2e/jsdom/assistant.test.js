/* Syllabix AI: the real ai.js, intelligence.js and toast.js in jsdom, on the real page of a student with two conversations, a rule
 * and a syllabus, and on the page of a new one. The server only answers when the test says so, an answer word by word.
 *   pytest tests/e2e -k jsdom   (needs: npm ci --prefix tests/e2e)        */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs"), path = require("path");
const S = path.join(__dirname, "..", "..", "..", "static") + "/";
const OUT = (process.env.SYLLABIX_JSDOM_FIXTURES || path.join(__dirname, ".out")) + "/";
setTimeout(() => { console.log("WATCHDOG: hung"); process.exit(2); }, 60000).unref();
let pass = 0, fail = 0;
const ok = (n, c, x) => { c ? pass++ : fail++; console.log((c ? "PASS " : "FAIL ") + n + (!c && x !== undefined ? "  [" + JSON.stringify(x) + "]" : "")); };
const { heldPosts, pageClock, until, nextTurn } = require("./wait");
const read = (name) => fs.readFileSync(OUT + name, "utf8"), copy = (x) => JSON.parse(JSON.stringify(x));
const API = JSON.parse(read("assistant_api.json")), PAGES = { known: read("assistant_page.html"), fresh: read("assistant_new.html"), off: read("assistant_off.html") };
const [PLANNED, ASKED] = API.threads.threads;                       // the newest conversation, with proposals, and an older one
const SCRIPTS = ["theme-boot.js", "theme.js", "prefs.js", "shell.js", "toast.js"].map(f => fs.readFileSync(S + f, "utf8"))
  .concat(fs.readFileSync(S + "ai.js", "utf8") + "\n" + fs.readFileSync(S + "intelligence.js", "utf8"));        // (they share their top level)

function load(page = "known", { hash = "", clock24 = false } = {}) {
  const errors = [], vc = new VirtualConsole();
  vc.on("jsdomError", e => errors.push(e.message)); vc.on("error", e => errors.push(String(e)));
  const html = PAGES[page].replace(/<script src="[^"]*"><\/script>/g, "").replace('"time_format": "12h"', `"time_format": "${clock24 ? "24h" : "12h"}"`);
  const w = new JSDOM(html, { runScripts: "dangerously", url: "http://localhost/ai" + hash, pretendToBeVisual: true, virtualConsole: vc }).window;
  w.__errors = errors;
  w.matchMedia = () => ({ matches: true, addEventListener() {}, removeEventListener() {} });
  w.Element.prototype.scrollIntoView = function () { w.__scrolledTo = this.id; };
  w.confirm = (text) => { w.__confirmed = text; return true; };
  w.TextDecoder = TextDecoder;
  w.server = { threads: page === "known" ? copy(API.threads) : { threads: [] }, messages: copy(API.messages) };
  heldPosts(w, (url) => url === "/api/ai/threads" ? copy(w.server.threads) : /\/messages$/.test(url) ? copy(w.server.messages[url.split("/")[4]])
    : url === "/api/intelligence/preferences" ? API.preferences : url === "/api/intelligence/calendars" ? { calendars: [{ id: 5, name: "Canvas", provider: "ics", is_hidden: false }] }
      : url === "/api/intelligence/revisions" ? API.revisions : { error: "unexpected " + url });
  const plain = w.fetch;                                            // questions are answered piece by piece, see ask()
  w.__questions = [];
  w.fetch = (url, o) => url === "/api/intelligence/ingest" ? plain(url, { ...o, body: null }) : url !== "/api/ai/chat/stream" ? plain(url, o) : new Promise((resolve, reject) => {
    const pieces = [], waiting = [];
    const give = piece => waiting.length ? waiting.shift()(piece) : pieces.push(piece);
    const read = () => new Promise((yes, no) => { const go = p => p.cut ? no(new TypeError("network error")) : yes(p); if (pieces.length) go(pieces.shift()); else waiting.push(go); });
    w.__questions.push({ body: JSON.parse(o.body), csrf: o.headers["X-CSRF-Token"],
      open: () => resolve({ ok: true, status: 200, body: { getReader: () => ({ read }) } }),
      say: (event, data) => give({ value: new TextEncoder().encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`), done: false }),
      raw: (text) => give({ value: new TextEncoder().encode(text), done: false }),
      end: () => give({ done: true }), cut: () => give({ cut: true }),
      refuse: (data, status) => resolve({ ok: false, status, json: async () => data }), offline: () => reject(new TypeError("Failed to fetch")) });
  });
  pageClock(w);
  SCRIPTS.forEach(code => w.eval(code));
  return w;
}
const $ = (w, s) => w.document.querySelector(s), $$ = (w, s) => [...w.document.querySelectorAll(s)];
const post = async (w) => { await until(() => w.__posts.length); return w.__posts.shift() || { url: "nothing was sent", body: {}, answer() {}, cut() {} }; };
const question = async (w) => { await until(() => w.__questions.length); return w.__questions.shift() || { body: {}, open() {}, say() {}, end() {}, cut() {}, refuse() {}, offline() {}, raw() {} }; };
const settle = async (w) => { await nextTurn(); await until(() => !w.__loading); await nextTurn(); await nextTurn(); };
const type = (w, text) => { const f = $(w, "#userInput"); f.value = text; f.dispatchEvent(new w.Event("input", { bubbles: true })); };
const enter = (w, more = {}) => $(w, "#userInput").dispatchEvent(new w.KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true, ...more }));
const send = (w, text) => { type(w, text); enter(w); };
const bubbles = (w) => $$(w, "#chatMessages .msg-bubble > p:first-child").map(p => p.textContent);
const toasts = (w) => $$(w, ".toast:not(.leaving)").map(t => t.querySelector(".toast-text").textContent);
const undo = (w) => $$(w, ".toast:not(.leaving) .toast-action").pop();
const field = (w) => $(w, "#userInput");
const chosen = (w) => $(w, "#threadSelect").selectedOptions[0].textContent;
const tab = (w, name) => $(w, `.intel-tab[data-tab="${name}"]`).click();
const shown = (w, sel) => $(w, sel).textContent.replace(/\s+/g, " ").trim();
const ENGINE = /MCTS|iteration|Monte Carlo|slot-|task-|\bref\b|Lisp|OPENAI|API|\(s\)|\d{4}-\d\d-\d\d|Syllabix Intelligence|undefined|null|NaN/;

(async () => {
  /* ===== the first look ===== */
  {
    const w = load("fresh"); await settle(w);
    const greeting = $(w, "#chatMessages").innerHTML;
    ok("a new student is greeted by name, with three things to ask", /^Hi \S+! I’m Syllabix AI\./.test(bubbles(w)[0]) && $$(w, "#chatMessages .chip").length === 3, bubbles(w));
    ok("...the message field and both buttons have names", field(w).getAttribute("aria-label") === "Your message" && $$(w, ".header-actions button").every(b => b.getAttribute("aria-label")));
    ok("...nothing is waiting in the panel", $(w, "#proposalActions").hidden && shown(w, "#proposalContainer") === "Nothing is waiting.");
    ok("...no engine words anywhere on the page", !ENGINE.test($(w, ".ai-layout").textContent), ($(w, ".ai-layout").textContent.match(ENGINE) || [])[0]);
    $(w, '[aria-label="New conversation"]').click(); await settle(w);
    ok("“New conversation” greets the same way", $(w, "#chatMessages").innerHTML === greeting && w.document.activeElement === field(w));
    $$(w, "#chatMessages .chip")[2].click(); $$(w, "#chatMessages .chip")[2].click();
    const q = await question(w);
    ok("a suggestion is asked once, however often it is pressed", /first today/.test(q.body.query) && !w.__questions.length && q.body.thread_id === null && !!q.csrf, q.body);
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== asking ===== */
  {
    const w = load(); await settle(w);
    ok("the last conversation is there, and chosen in the list", chosen(w) === PLANNED.title && bubbles(w).length === API.messages[PLANNED.id].messages.length && !("loading" in $(w, "#chatMessages").dataset), bubbles(w));
    send(w, "  And after that?\n"); await nextTurn();
    ok("a question shows at once, and the field is empty", bubbles(w).pop() === "And after that?" && field(w).value === "" && field(w).disabled && shown(w, "#terraStatusText") === "Thinking…");
    const q = await question(w);
    ok("...it goes into the conversation on the page", q.body.thread_id === PLANNED.id && q.body.query === "And after that?", q.body);
    q.open(); q.say("meta", { thread_id: PLANNED.id }); q.say("delta", { text: "First the " }); q.say("delta", { text: "" }); q.say("delta", { text: "essay." });
    await until(() => bubbles(w).pop() === "First the essay.");
    ok("...the answer shows while it is written", $(w, ".is-streaming") && bubbles(w).pop() === "First the essay.");
    const cut = `event: final\ndata: ${JSON.stringify({ message: "First the essay, then the lab.", suggested_actions: ["Move it <b>to</b> Friday"], proposed_tasks: [], proposed_schedule: [], message_id: 99, thread_id: PLANNED.id })}\n\n`;
    q.raw(cut.slice(0, 40)); q.raw(cut.slice(40)); q.end();
    await until(() => !field(w).disabled);
    ok("...also if a piece of it comes in two parts", bubbles(w).pop() === "First the essay, then the lab." && !$(w, ".is-streaming") && shown(w, "#terraStatusText") === "Ready");
    ok("...and brings suggestions, as text", $$(w, "#chatMessages .message:last-child .chip").map(c => c.textContent).join() === "Move it <b>to</b> Friday");
    ok("...what was proposed before is still waiting", $$(w, ".proposal-add").length === 2 && !$(w, "#proposalActions").hidden);
    enter(w); await nextTurn();
    ok("an empty field asks nothing", !w.__questions.length);
    type(w, "日本"); enter(w, { isComposing: true }); await nextTurn();
    ok("Enter that picks a character asks nothing", !w.__questions.length && field(w).value === "日本");
    type(w, "one\ntwo"); enter(w, { shiftKey: true }); await nextTurn();
    ok("Shift+Enter is a new line", !w.__questions.length);
  }

  /* ===== a new conversation ===== */
  {
    const w = load(); await settle(w);
    $(w, '[aria-label="New conversation"]').click(); await settle(w);
    ok("a new conversation is empty, and so is the panel", bubbles(w).length === 1 && /^Hi /.test(bubbles(w)[0]) && chosen(w) === "New conversation" && $(w, "#proposalActions").hidden);
    send(w, "Plan my lab");
    const q = await question(w);
    ok("...and its first message doesn’t go into the last one", q.body.thread_id === null, q.body);
    w.server.threads.threads.unshift({ id: 77, title: "Plan my lab" });
    q.open(); q.say("meta", { thread_id: 77 }); q.say("final", { message: "Sure.", suggested_actions: [], proposed_tasks: [], proposed_schedule: [] }); q.end();
    await until(() => chosen(w) === "Plan my lab");
    ok("...it is in the list, and chosen", chosen(w) === "Plan my lab" && bubbles(w).length === 3, chosen(w));
    send(w, "Thanks");
    ok("...the next message goes into it", (await question(w)).body.thread_id === 77);
  }

  /* ===== looking at another conversation while an answer is written ===== */
  {
    const w = load("fresh"); await settle(w);
    send(w, "Tell me more");
    const q = await question(w);
    q.open(); q.say("meta", { thread_id: 41 }); q.say("delta", { text: "Well," }); await until(() => bubbles(w).pop() === "Well,");
    $(w, '[aria-label="New conversation"]').click(); await settle(w);
    ok("moved on: the new conversation is empty and ready", bubbles(w).length === 1 && !field(w).disabled && shown(w, "#terraStatusText") === "Ready");
    type(w, "Something else");
    w.server.threads.threads = [{ id: 41, title: "Tell me more" }];
    q.say("final", { message: "Well, here it is.", suggested_actions: [], proposed_tasks: [{ title: "Read" }], proposed_schedule: [] }); q.end();
    await until(() => $$(w, "#threadSelect option").length === 2);
    ok("...the answer doesn’t land in it, nor does what it proposes", bubbles(w).length === 1 && $(w, "#proposalActions").hidden && chosen(w) === "New conversation", bubbles(w));
    ok("...and what is being typed stays", field(w).value === "Something else" && !field(w).disabled);
    enter(w);
    ok("...the next message starts a conversation of its own", (await question(w)).body.thread_id === null);
  }
  {
    const w = load(); await settle(w);
    send(w, "And now?");
    const q = await question(w); q.open(); q.say("meta", { thread_id: PLANNED.id });
    const list = $(w, "#threadSelect"), choose = async id => { list.value = id; list.dispatchEvent(new w.Event("change")); await settle(w); };
    await choose(ASKED.id);
    ok("another conversation shows what was said in it", bubbles(w).join("|") === API.messages[ASKED.id].messages.map(m => m.content).join("|"), bubbles(w));
    await choose(PLANNED.id);
    w.server.messages[PLANNED.id].messages.push({ id: 900, role: "user", content: "And now?" }, { id: 901, role: "assistant", content: "Rest.", payload: { message: "Rest." }, status: "complete" });
    q.say("final", { message: "Rest.", suggested_actions: [], proposed_tasks: [], proposed_schedule: [] }); q.end();
    await until(() => bubbles(w).pop() === "Rest.");
    ok("back in the first one, its answer comes in when it is finished", bubbles(w).slice(-2).join("|") === "And now?|Rest.", bubbles(w));
    w.__delay = true; list.value = ASKED.id; list.dispatchEvent(new w.Event("change"));
    w.__delay = false; list.value = PLANNED.id; list.dispatchEvent(new w.Event("change"));
    await until(() => bubbles(w).pop() === "Rest."); w.__release(); await settle(w);          // the first one's text comes last
    ok("chosen quickly one after the other, the last choice counts", bubbles(w).pop() === "Rest." && chosen(w) === PLANNED.title, bubbles(w));
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== when it doesn't work ===== */
  {
    const w = load("fresh"); await settle(w);
    const tries = async (text, act) => { send(w, text); act(await question(w)); await until(() => !field(w).disabled); };
    await tries("Plan my week", q => q.offline());
    ok("no connection: the text is back in the field, and the chat says why", field(w).value === "Plan my week" && /Check your connection/.test(bubbles(w).pop()) && !bubbles(w).includes("Plan my week"), bubbles(w));
    await tries("Plan my day", q => q.refuse({ error: "That was a lot at once. Please wait a minute, then try again.", code: "RATE_LIMITED" }, 429));
    ok("too many at once: the same", field(w).value === "Plan my day" && /^That was a lot/.test(bubbles(w).pop()) && !$$(w, ".user-message").length);
    await tries("Plan my month", q => { q.open(); q.say("meta", { thread_id: 8 }); q.say("error", { error: "Syllabix AI took too long to respond. Please try again.", code: "AI_TIMEOUT", partial_text: "" }); q.end(); });
    ok("no answer: the question stays in the conversation, and in the field for another try", $$(w, ".user-message").length === 1 && field(w).value === "Plan my month" && /took too long/.test(bubbles(w).pop()));
    await tries("Plan my year", q => { q.open(); q.say("meta", { thread_id: 8 }); q.say("delta", { text: "In January" }); q.cut(); });
    ok("the connection breaks half-way: what came stays, marked as unfinished", bubbles(w).pop() === "In January" && $(w, "#chatMessages .message:last-child").classList.contains("is-partial") && field(w).value === "");
    await tries("Plan it all", q => { q.open(); q.end(); });
    ok("it breaks before any answer: says so", /connection broke/.test(bubbles(w).pop()) && field(w).value === "Plan it all");
    await tries("Plan a heist", q => { q.open(); q.say("refusal", { text: "I can only help with studying." }); q.say("final", { message: "I can only help with studying.", refused: true, suggested_actions: [], proposed_tasks: [], proposed_schedule: [] }); q.end(); });
    ok("a refusal is an answer", bubbles(w).pop() === "I can only help with studying." && $(w, "#chatMessages .message:last-child").classList.contains("is-refusal") && field(w).value === "");
    ok("no script errors", !w.__errors.length, w.__errors);
  }
  {
    const w = load(); await settle(w);
    send(w, "Still there?");
    (await question(w)).refuse({ error: "Conversation not found.", code: "THREAD_NOT_FOUND" }, 404);
    const again = await question(w);
    ok("deleted on another device meanwhile: asked again in a new conversation", again.body.thread_id === null && again.body.query === "Still there?" && bubbles(w).join() === "Still there?" && $(w, "#proposalActions").hidden, bubbles(w));
  }

  /* ===== long messages ===== */
  {
    const w = load("fresh"); await settle(w);
    const note = () => $(w, "#inputNote");
    type(w, "x".repeat(3000)); ok("a long text needs no remark", note().hidden);
    type(w, "x".repeat(3900)); ok("close to the limit it says how much room is left", !note().hidden && note().textContent === "3,900 of 4,000 characters" && !note().classList.contains("is-over"));
    type(w, "x".repeat(4100)); enter(w); await nextTurn();
    ok("above it nothing is sent and nothing is lost", !w.__questions.length && field(w).value.length === 4100 && note().classList.contains("is-over") && /4,100 of 4,000/.test(toasts(w).pop()));
    type(w, "😀".repeat(4000)); ok("an emoji is one character", !note().classList.contains("is-over") && /^4,000 of/.test(note().textContent), note().textContent);
    enter(w); ok("...and 4,000 are fine", (await question(w)).body.query.length === 8000);
  }

  /* ===== proposals ===== */
  {
    const w = load(); await settle(w);
    const names = () => $$(w, ".proposal-task .proposal-title").map(t => t.textContent), last = API.messages[PLANNED.id].messages.filter(m => m.role === "assistant").pop();
    ok("what the last answer proposed is waiting", names().join() === "Outline,Draft" && $$(w, "#proposalContainer h4").map(h => h.textContent).join() === "2 new tasks,1 study block");
    ok("...in words", $$(w, ".proposal-meta").map(m => m.textContent).join("|") === "English · Due Wed, Jan 2, 5:00 PM · Top priority · 1 h 30 min|No due date · 30 min|Thu, Jan 3 · 4:00 PM – 6:00 PM", $$(w, ".proposal-meta").map(m => m.textContent));
    const chip = $(w, "#chatMessages .is-pointer");
    tab(w, "history"); chip.click();
    ok("the answer itself points to them", chip.textContent.trim() === "2 new tasks, 1 study block" && !$(w, '[data-panel="proposals"]').hidden && w.__scrolledTo === "proposalCard" && w.document.activeElement === $(w, ".proposal-add"));
    $$(w, ".proposal-add")[0].click();
    ok("adding one: no button can be pressed twice", $$(w, "#applyAll, .proposal-add").every(b => b.disabled));
    const one = await post(w);
    ok("...only this one is sent, with the answer it came with", one.url === "/planner/accept-proposal" && one.body.proposed_tasks.map(t => t.title).join() === "Outline" && one.body.message_id === last.id && !!one.csrf, one.body);
    one.answer({ success: true, revision_id: 5 }); await until(() => names().length === 1);
    ok("...it leaves the list, with Undo", names().join() === "Draft" && toasts(w).pop() === "“Outline” is in your Planner." && undo(w).textContent === "Undo");
    $(w, "#applyAll").click();
    const rest = await post(w); rest.answer({ success: true, revision_id: 6 });
    const blocks = await post(w);
    ok("add all: the rest, and the study time", rest.body.proposed_tasks.map(t => t.title).join() === "Draft" && blocks.url === "/api/calendar/apply-schedule" && blocks.body.blocks.length === 1 && blocks.body.message_id === last.id);
    blocks.answer({ error: "Not now." }, 409); await until(() => toasts(w).includes("Not now."));
    ok("...what is refused stays, what was added doesn’t come back", !names().length && $$(w, "#proposalContainer h4").map(h => h.textContent).join() === "1 study block" && !$(w, "#applyAll").disabled && shown(w, "#applyAll") === "Add it");
    $$(w, ".toast:not(.leaving) .toast-action")[0].click();
    const back = await post(w);
    ok("undo takes back exactly that change", back.url === "/api/intelligence/revisions/5/undo", back.url);
    back.answer({ success: true }); await until(() => names().length === 1);
    ok("...and only that task is waiting again", names().join() === "Outline", names());
    ok("no script errors", !w.__errors.length, w.__errors);
    const on24 = load("known", { clock24: true }); await settle(on24);
    ok("with a 24-hour clock, times are written that way", /Due Wed, Jan 2, 17:00/.test(on24.document.querySelector(".proposal-meta").textContent) && /16:00 – 18:00/.test($(on24, "#proposalContainer").textContent));
  }

  /* ===== deleting ===== */
  {
    const w = load(); await settle(w);
    $(w, '[aria-label="Delete this conversation"]').click();
    let sent = await post(w);
    sent.answer({ error: "Not now." }, 409); await until(() => toasts(w).length);
    ok("delete refused: it is still there", toasts(w)[0] === "Not now." && chosen(w) === PLANNED.title && bubbles(w).length > 1);
    $(w, '[aria-label="Delete this conversation"]').click();
    sent = await post(w); w.server.threads.threads.shift(); sent.answer({ success: true });
    await until(() => chosen(w) === ASKED.title); await settle(w);
    ok("deleted: the one before it shows", sent.url === `/api/ai/threads/${PLANNED.id}/delete` && /can’t be undone/.test(w.__confirmed) && bubbles(w)[0] === API.messages[ASKED.id].messages[0].content);
  }

  /* ===== plans ===== */
  {
    const w = load("known"); await settle(w);
    tab(w, "rebalance"); await settle(w);
    ok("the preferences are filled in", $(w, '[name="work_start"]').value === API.preferences.preferences.work_start && $$(w, "#workDays input").length === 7);
    ok("...with the calendars, by their names", shown(w, ".calendar-toggle") === "Canvas" && !/ics/.test($(w, "#calendarList").textContent));
    $(w, "#rebalanceBtn").click();
    (await post(w)).answer(API.plan); await until(() => $$(w, ".plan-option").length);
    const panel = $(w, "#rebalanceResult").textContent;
    ok("a plan is described in words, without the engine", !ENGINE.test(panel), (panel.match(new RegExp(".{0,40}(" + ENGINE.source + ").{0,40}")) || [])[0]);
    ok("...what it is about", new RegExp(`${API.plan.task_count} open tasks, planned for the next ${API.plan.preferences.horizon_days} days\\.`).test(panel), panel.slice(0, 80));
    ok("...what the student’s rules did", /Your rules at work“No math before noon” kept (“.+”|\d+ tasks) out of those times\./.test(panel), panel.slice(0, 300));
    ok("...when, what and why", $$(w, ".plan-blocks li")[0] && /^(Mon|Tue|Wed|Thu|Fri|Sat|Sun), [A-Z][a-z]{2} \d+, \d+:\d\d (AM|PM) /.test($(w, ".plan-blocks li").textContent) && $(w, ".plan-blocks li .why > span").textContent.length > 5, $(w, ".plan-blocks li").textContent);
    ok("...how good it is only for those who ask", $$(w, ".plan-rating").every(d => !d.open));
    const said = $(w, "#rebalanceResult").textContent;
    ok("...how full they get", said.includes("Your days stay about as full as usual: up to 1 h 40 min of study."), said.slice(0, 300));
    ok("...what the color of a day means", /(time to spare before a deadline: |Every deadline is far enough away\.)/.test(said), said.slice(0, 600));
    ok("...how full the days are, also for screen readers", /^How full each day gets\. (Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d+: /.test($(w, ".day-metrics").getAttribute("aria-label")));
    $(w, ".plan-option .glass-btn").click();
    const use = await post(w);
    ok("the first plan is the one that is used", use.url === "/api/intelligence/rebalance/apply" && use.body.option === API.plan.options[0].key && use.body.proposal_id === API.plan.proposal_id);
    use.answer(API.used); await until(() => toasts(w).length);
    ok("...with a sentence and Undo", toasts(w)[0] === API.used.summary + "." && /^Rebalanced \(.+\): \d+ new$/.test(API.used.summary) && !!undo(w), API.used.summary);
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== the syllabus ===== */
  {
    const w = load(); await settle(w);
    tab(w, "syllabus");
    $(w, '#ingestForm [name="text"]').value = "PSYC 101 …";
    $(w, "#ingestForm").dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
    ok("nothing is sent twice while it is read", $(w, "#ingestBtn").disabled);
    w.__posts.shift().answer(API.syllabus); await until(() => $$(w, ".ingest-item").length);
    const panel = $(w, "#ingestResult").textContent, rows = $$(w, ".ingest-item").map(r => r.textContent);
    ok("the coursework is listed in words", rows.length === 5 && /^Problem Set 1Assignment · (was )?due \w{3}, \w{3} \d+ \(“due Friday”\) · about 2 h$/.test(rows[0]) && !ENGINE.test(panel), rows[0]);
    ok("...with steps and what comes first", /3 steps|2 steps/.test(rows[2]) && /After: Problem Set 1, Read Chapters 1-3/.test(rows[2]), rows[2]);
    const over = API.syllabus.items.filter(i => i.is_over).length;
    ok("what is over already isn’t ticked, and it says so", over === 1 && $$(w, ".ingest-item input").filter(b => !b.checked).length === 1 && /1 of these are over already/.test(panel), over);
    $(w, "#ingestResult .glass-btn.primary").click();
    const add = await post(w);
    ok("only what is ticked is added", add.url === "/api/intelligence/ingest/apply" && add.body.refs.length === 4, add.body);
    add.answer(API.added); await until(() => toasts(w).length);
    ok("...with a sentence and Undo", /^Imported 4 tasks with \d steps from a syllabus \(PSYC 101/.test(toasts(w)[0]) && !!undo(w), toasts(w));
  }

  /* ===== the history ===== */
  {
    const w = load("known", { hash: "#history" }); await settle(w);
    const rows = $$(w, ".revision").map(r => r.textContent);
    ok("the history opens from a link, in words", rows.length === API.revisions.revisions.length && !ENGINE.test(rows.join()), rows);
    ok("...what was changed", rows.some(r => /\d+ study blocks? added/.test(r)) && rows.some(r => /tasks? added/.test(r)) && !/create|event/.test(rows.join()), rows);
    ok("...and what has been undone", rows.filter(r => /Undone/.test(r) && /Do it again/.test(r) && !/UndoUndo/.test(r)).length === 1);
    const first = API.revisions.revisions.find(r => r.status === "applied");
    $$(w, ".revision .glass-btn").find(b => b.textContent === "Undo").click();
    let sent = await post(w);
    ok("undo: asks for it", sent.url === `/api/intelligence/revisions/${first.id}/undo`);
    sent.answer({ error: "x", code: "REVISION_CONFLICT", conflicts: [{ item_id: 3, entity_type: "task", entity_id: 9, title: "Essay", changed_fields: ["due_date", "due_time", "title", "parent_id"] }] }, 409);
    await until(() => $(w, ".conflict-box"));
    ok("...changed since: asks what to keep, in words", /You’ve changed one of these since\./.test($(w, ".conflict-box").textContent) && /You changed: due date, title Keep/.test($(w, ".conflict").textContent), $(w, ".conflict-box").textContent);
    $$(w, ".conflict input")[1].click(); $(w, ".conflict-box .primary").click();
    sent = await post(w);
    ok("...and does what was chosen", JSON.stringify(sent.body.resolutions) === '{"3":"overwrite"}', sent.body);
    sent.answer({ success: true, changed: 2, linked_blocks_removed: 1, kept_manual: 0, pending_calendar_sync: 2 }); await until(() => $(w, "#revisionList .success"));
    ok("...with one sentence for each thing that happened", shown(w, "#revisionList .success") === "Undone. 1 study block for those tasks went with them. Your connected calendar follows in a moment.", shown(w, "#revisionList .success"));
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== without an AI service ===== */
  {
    const w = load("off"); await settle(w);
    ok("not available: says so without technical words", !$(w, "#aiNotConfigured").hidden && !ENGINE.test($(w, ".ai-layout").textContent) && shown(w, "#terraStatusText") === "Not available right now");
    send(w, "Plan my week"); await nextTurn();
    ok("...nothing is sent, and the text stays", !w.__questions.length && field(w).value === "Plan my week" && /stays in the field/.test(toasts(w)[0]));
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})();
