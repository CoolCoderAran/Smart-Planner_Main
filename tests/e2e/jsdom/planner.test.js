/* The planner shows every change at once: real planner_app.js + toast.js in jsdom, on a real page and real answers.
 * The server of these tests only answers when it is told to, so that each step is checked before the answer, after it and
 * after a refusal.   pytest tests/e2e -k jsdom   (needs: npm ci --prefix tests/e2e)        */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs"), path = require("path");
const S = path.join(__dirname, "..", "..", "..", "static") + "/";
/* Fixtures (a real rendered page + recorded API payloads) are written by tests/e2e/test_jsdom_suites.py. */
const OUT = (process.env.SYLLABIX_JSDOM_FIXTURES || path.join(__dirname, ".out")) + "/";
setTimeout(() => { console.log("WATCHDOG: hung"); process.exit(2); }, 60000).unref();
let pass = 0, fail = 0;
const ok = (n, c, x) => { c ? pass++ : fail++; console.log((c ? "PASS " : "FAIL ") + n + (!c && x !== undefined ? "  [" + JSON.stringify(x) + "]" : "")); };
const { heldPosts, pageClock, until, nextTurn, fakeSpeech } = require("./wait");
const API = JSON.parse(fs.readFileSync(OUT + "planner_api.json", "utf8"));
const PAGE = fs.readFileSync(OUT + "planner_page.html", "utf8").replace(/<script src="[^"]*"><\/script>/g, "");
const IDS = API.ids, copy = (x) => JSON.parse(JSON.stringify(x));

function load({ view = "active", search = "", speech = false, renamed = {} } = {}) {
  const rename = (text) => Object.entries(renamed).reduce((t, [from, to]) => t.split(from).join(to), text);
  const errors = [], vc = new VirtualConsole();
  vc.on("jsdomError", e => errors.push(e.message));
  const dom = new JSDOM(rename(PAGE), { runScripts: "outside-only", url: "http://localhost/planner" + search, pretendToBeVisual: true, virtualConsole: vc });
  const w = dom.window;
  w.__errors = errors;
  w.matchMedia = (q) => ({ matches: q.includes("min-width: 1280px") || q.includes("hover: hover"), addEventListener() {}, removeEventListener() {} });
  w.Element.prototype.scrollIntoView = function () {};
  w.confirm = (text) => { w.__asked = text; return true; };
  w.localStorage.setItem("sp_planner_view", view);
  w.server = JSON.parse(rename(JSON.stringify(API.view)));                                       // what GET /planner/view answers: tests change it
  heldPosts(w, (url) => url === "/planner/view" ? copy(w.server) : url === "/planner/insights/rules" ? API.rules
    : url === "/api/rules" ? { rules: [] } : url === "/api/risk/summary" ? API.risk
      : /\/details$/.test(url) ? API.details[url.split("/")[3]] : { error: "unexpected " + url });
  pageClock(w);
  if (speech) fakeSpeech(w);
  for (const f of ["theme-boot.js", "theme.js", "prefs.js", "shell.js", "planner_nlp.js", "quick_add.js", "toast.js", "planner_app.js"]) w.eval(fs.readFileSync(S + f, "utf8"));
  return w;
}
const $ = (w, s) => w.document.querySelector(s), $$ = (w, s) => [...w.document.querySelectorAll(s)];
const row = (w, title) => $$(w, ".pl-row").find(r => r.querySelector(".pl-title").textContent === title);
const rowText = (w, title) => row(w, title) ? row(w, title).textContent : "";
const press = (w, el) => el.dispatchEvent(new w.MouseEvent("click", { bubbles: true, cancelable: true }));
const key = (w, el, k, o = {}) => el.dispatchEvent(new w.KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true, ...o }));
const type = (w, el, text) => { el.value = text; el.dispatchEvent(new w.Event("input", { bubbles: true })); };
const toasts = (w) => $$(w, ".toast:not(.leaving)").map(t => t.querySelector(".toast-text").textContent);
const button = (w, label) => $$(w, ".toast:not(.leaving) .toast-action").filter(b => b.textContent === label).pop();
const status = (w) => $(w, "#plStatus").textContent;
const task = (w, id) => w.server.tasks.find(t => t.id === id);
const count = (w, view) => $(w, `[data-count="${view}"]`).textContent;
const add = (w, text) => { const bar = $(w, "#plInput"); type(w, bar, text); key(w, bar, "Enter"); };
/** The next request that changes something, once the page has sent it. */
const post = async (w) => { await until(() => w.__posts.length); return w.__posts.shift() || { url: "nothing was sent", body: {}, answer() {}, cut() {} }; };
/** All loading that the page does by itself has been answered and shown. */
const settle = async (w) => { await nextTurn(); await until(() => !w.__loading); await nextTurn(); };
const REFUSED = { error: "Not now." };
const undoOf = (action, ids, created = []) => ({ action, task_ids: ids, created_ids: created });

(async () => {
  /* ===== adding ===== */
  {
    const w = load(); await settle(w);
    const before = Number(count(w, "active"));
    add(w, "Buy index cards p2 20m");
    const fresh = row(w, "Buy index cards");
    ok("add: the row is there before the server has answered", !!fresh && w.__posts.length <= 1 && fresh.classList.contains("is-pending"));
    ok("add: ...in its place, with a lit background", fresh.closest(".pl-group").dataset.group === "p2" && fresh.classList.contains("is-new"));
    ok("add: ...and counted", Number(count(w, "active")) === before + 1, count(w, "active"));
    ok("add: ...but can't be ticked, selected or opened until it is saved", !fresh.querySelector(".pl-select, .pl-actions") && fresh.querySelector(".pl-check").disabled);
    ok("add: the bar is ready for the next task", $(w, "#plInput").value === "");
    key(w, $(w, "#plInput"), "Enter");
    const sent = await post(w);
    ok("add: pressing Enter twice adds it once", sent.url === "/planner/quick-add" && sent.body.title === "Buy index cards" && !w.__posts.length && !/Type a task/.test(status(w)));
    w.server.tasks.push({ ...copy(task(w, IDS.plain)), id: 9001, title: "Buy index cards", priority: 2 });
    sent.answer({ success: true, task: { id: 9001 } }, 201);
    await until(() => /^Added “Buy index cards”/.test(status(w)));
    ok("add: once saved, it is a row like any other", row(w, "Buy index cards").dataset.id === "9001" && !!row(w, "Buy index cards").querySelector(".pl-select"));
    await settle(w);
    ok("add: ...and there is one of it", $$(w, ".pl-title").filter(t => t.textContent === "Buy index cards").length === 1);
    ok("add: no script errors", !w.__errors.length, w.__errors);
  }
  {
    const w = load(); await settle(w);
    add(w, "Buy index cards p2");
    (await post(w)).answer(REFUSED, 400);
    await until(() => toasts(w).length);
    ok("add refused: the row is gone", !row(w, "Buy index cards"));
    ok("add refused: a toast says why", toasts(w)[0] === "Couldn’t add “Buy index cards”: Not now." && !!$(w, ".toast.error"), toasts(w));
    ok("add refused: the text is back in the bar", $(w, "#plInput").value === "Buy index cards p2");
    type(w, $(w, "#plInput"), ""); add(w, "Water the plants"); type(w, $(w, "#plInput"), "Next thing");
    (await post(w)).cut();                                          // no connection
    await until(() => button(w, "Try again"));
    ok("add without a connection: what is being typed meanwhile stays", $(w, "#plInput").value === "Next thing" && /Check your connection/.test(toasts(w).pop()));
    press(w, button(w, "Try again"));
    type(w, $(w, "#plInput"), "");
    ok("add without a connection: “Try again” shows and sends it again", !!row(w, "Water the plants") && (await post(w)).body.title === "Water the plants");
  }
  {
    const w = load({ view: "today" }); await settle(w);
    add(w, "Someday maybe");
    (await post(w)).answer({ success: true, task: { id: 9002 } }, 201);
    await until(() => /^Added/.test(status(w)));
    ok("add: a task that this view doesn't show says where it is", /All active/.test(status(w)) && !row(w, "Someday maybe"), status(w));
  }

  {
    const w = load(); await settle(w);
    add(w, 'Read more after "Esay"');
    (await post(w)).answer({ success: true, task: { id: 9003 } }, 201);
    await until(() => /^Added/.test(status(w)));
    ok("add: a prerequisite that isn't there is said", status(w) === "Added “Read more”. Couldn’t find “Esay”, so it was added without that prerequisite.", status(w));
  }

  /* ===== completing, and undoing it ===== */
  {
    const w = load(); await settle(w);
    const done = Number(count(w, "completed"));
    ok("the example: “Read” waits for “Essay”", /Blocked by: Essay/.test(rowText(w, "Read")));
    press(w, row(w, "Essay").querySelector(".pl-check"));
    ok("complete: gone from the open tasks at once", !row(w, "Essay") && Number(count(w, "completed")) === done + 1);
    ok("complete: ...and what waited for it is unlocked", /Unlocked/.test(rowText(w, "Read")) && !/Blocked/.test(rowText(w, "Read")));
    ok("complete: ...with an Undo button", toasts(w)[0] === "Done: “Essay”" && !!button(w, "Undo"));
    press(w, button(w, "Undo"));
    ok("undo: the task is back at once", !!row(w, "Essay") && /Blocked by: Essay/.test(rowText(w, "Read")) && !toasts(w).length);
    const first = await post(w);
    ok("undo: the completion says what it wants, not just “switch”", first.url === "/planner/toggle/" + IDS.essay && first.body.completed === true, first);
    await settle(w);
    ok("undo: ...is only sent once the server has answered", !w.__posts.length);
    first.answer({ success: true, undo: undoOf("complete", [IDS.essay], [77]) });
    const second = await post(w);
    ok("undo: ...with exactly what the server said has to be undone", second.url === "/planner/undo" && JSON.stringify(second.body) === JSON.stringify(undoOf("complete", [IDS.essay], [77])), second);
    ok("undo: still there meanwhile", !!row(w, "Essay"));
    second.answer({ success: true, restored: 1 });
    await until(() => /^Restored “Essay”/.test(status(w))); await settle(w);
    ok("undo: ...and afterwards", !!row(w, "Essay") && !w.__errors.length, w.__errors);
  }
  {
    const w = load(); await settle(w);
    press(w, row(w, "Essay").querySelector(".pl-check"));
    (await post(w)).answer(REFUSED, 500);
    await until(() => $(w, ".toast.error"));
    ok("complete refused: open again, and “Read” waits again", !!row(w, "Essay") && /Blocked by: Essay/.test(rowText(w, "Read")));
    ok("complete refused: the reason, and nothing left to undo", JSON.stringify(toasts(w)) === JSON.stringify(["Couldn’t save that: Not now."]) && !button(w, "Undo"), toasts(w));
    press(w, row(w, "Weekly review").querySelector(".pl-check"));
    ok("complete: a repeating task says that the next one is there", /next one added \(Every Monday\)/.test(toasts(w).pop()), toasts(w));
    press(w, button(w, "Undo"));
    (await post(w)).answer(REFUSED, 500);
    await settle(w);
    ok("undone before it was refused: it is as the student wants it, no second complaint", !!row(w, "Weekly review") && !w.__posts.length && toasts(w).length === 1, toasts(w));
  }
  {
    const w = load(); await settle(w);
    press(w, row(w, "Essay").querySelector(".pl-check"));
    const sent = await post(w);
    task(w, IDS.essay).completed = true;
    sent.answer({ success: true, undo: undoOf("complete", [IDS.essay]) });
    await settle(w);
    press(w, button(w, "Undo"));
    ok("undo after everything was saved: back at once as well", !!row(w, "Essay"));
    (await post(w)).answer(REFUSED, 404);
    await until(() => $(w, ".toast.error"));
    ok("undo refused: it is done again, and a toast says why", !row(w, "Essay") && toasts(w)[0] === "Couldn’t undo that: Not now.", toasts(w));
    w.SyllabixPlanner.setView("completed");
    press(w, row(w, "Essay").querySelector(".pl-check"));
    ok("reopen: at once, and nothing to undo", !row(w, "Essay") && !button(w, "Undo"));
    const reopen = await post(w);
    ok("reopen: asks for an open task", reopen.body.completed === false);
    reopen.answer(REFUSED, 500);
    await until(() => row(w, "Essay"));
    ok("reopen refused: done again", /Couldn’t reopen “Essay”: Not now/.test(toasts(w).pop()), toasts(w));
  }

  /* ===== deleting ===== */
  {
    const w = load(); await settle(w);
    const was = rowText(w, "Project");
    press(w, row(w, "Project").querySelector('[data-action="delete"]'));
    ok("delete: gone at once, without a question", !row(w, "Project") && w.__asked === undefined);
    ok("delete: the toast says what went with it", toasts(w)[0] === "Deleted “Project” and 2 subtasks.", toasts(w));
    const sent = await post(w);
    w.server.tasks = w.server.tasks.filter(t => t.id !== IDS.project);
    sent.answer({ success: true, undo: undoOf("delete", [IDS.project]) });
    await settle(w);
    key(w, w.document.body, "z", { ctrlKey: true });
    ok("Ctrl+Z brings it back as it was", rowText(w, "Project") === was && !toasts(w).length, rowText(w, "Project"));
    ok("Ctrl+Z: sent as an undo", (await post(w)).url === "/planner/undo");
  }
  {
    const w = load(); await settle(w);
    press(w, row(w, "Project").querySelector('[data-action="delete"]'));
    $(w, "#plInput").focus();
    key(w, $(w, "#plInput"), "z", { ctrlKey: true });
    ok("Ctrl+Z in a text field is left to the text", !row(w, "Project") && toasts(w).length === 1);
    (await post(w)).answer(REFUSED, 500);
    await until(() => row(w, "Project"));
    ok("delete refused: it is back, with the reason", toasts(w)[0] === "Couldn’t save that: Not now.");
  }

  /* ===== how long a toast stays ===== */
  {
    const w = load(); await settle(w);
    const del = (title) => { press(w, row(w, title).querySelector('[data-action="delete"]')); return $$(w, ".toast").pop(); };
    del("Essay");
    w.pass(4900); ok("five seconds to undo: still there after 4.9", toasts(w).length === 1);
    w.pass(100); ok("...gone after 5", toasts(w).length === 0);
    const hovered = del("Read");
    hovered.dispatchEvent(new w.MouseEvent("mouseenter")); w.pass(60000);
    ok("it waits while the mouse is on it", toasts(w).length === 1);
    hovered.dispatchEvent(new w.MouseEvent("mouseleave")); w.pass(4999); const nearly = toasts(w).length; w.pass(1);
    ok("...and has its five seconds again afterwards", nearly === 1 && toasts(w).length === 0);
    const from = row(w, "Project").querySelector(".pl-check");
    const focused = del("Weekly review").querySelector("button");
    from.focus(); focused.focus(); w.pass(60000);
    ok("it waits while the keyboard is on it", toasts(w).length === 1);
    press(w, focused);
    ok("the keyboard is not lost when it closes", $(w, "#plList").contains(w.document.activeElement) || w.document.activeElement === $(w, "#plList"), w.document.activeElement.className);
    const region = $(w, "#toastRegion");
    ok("a screen reader hears of it", region.getAttribute("role") === "status" && region.getAttribute("aria-live") === "polite" && $$(w, "#toastRegion").length === 1);
    for (let i = 0; i < 5; i++) w.SPToast.show("Message " + i);
    ok("never more than three at once, the newest stay", JSON.stringify(toasts(w)) === JSON.stringify(["Message 2", "Message 3", "Message 4"]), toasts(w));
  }

  /* ===== several changes and old answers ===== */
  {
    const w = load(); await settle(w);
    press(w, row(w, "Essay").querySelector(".pl-check"));
    press(w, row(w, "Project").querySelector('[data-action="delete"]'));
    add(w, "Third thing");
    const first = await post(w); await settle(w);
    ok("changes are sent one by one, in their order", first.url.startsWith("/planner/toggle/") && !w.__posts.length);
    first.answer(REFUSED, 500);
    const second = await post(w);
    ok("a refused one is taken back, the later ones stay", !!row(w, "Essay") && !row(w, "Project") && !!row(w, "Third thing") && second.url === "/planner/delete/" + IDS.project);
    await settle(w); w.__delay = true;                              // the page asks for news now, and gets the answer much later
    const stale = w.SyllabixPlanner.refresh();
    w.server.tasks = w.server.tasks.filter(t => t.id !== IDS.project);
    second.answer({ success: true, undo: undoOf("delete", [IDS.project]) });
    const third = await post(w);
    w.__release(1); await stale;
    ok("an answer from before a change doesn't undo it on the page", !row(w, "Project") && !!row(w, "Third thing"));
    w.server.tasks.push({ ...copy(task(w, IDS.plain)), id: 9003, title: "Third thing" });
    third.answer({ success: true, task: { id: 9003 } }, 201);
    await until(() => /^Added/.test(status(w))); w.__release(); await settle(w);
    ok("...and in the end the page shows what the server has", !row(w, "Project") && row(w, "Third thing").dataset.id === "9003" && !w.__errors.length, w.__errors);
  }

  /* ===== rescheduling: drag, form, batch ===== */
  {
    const w = load({ view: "next7" }); await settle(w);
    const day = (title) => row(w, title) && row(w, title).closest(".pl-group").dataset.group, days = w.server.days.map(d => d.date);
    const drag = (type, el) => { const e = new w.Event(type, { bubbles: true, cancelable: true }); e.dataTransfer = { setData() {} }; e.clientY = 0; el.dispatchEvent(e); };
    const drop = (title, to) => { drag("dragstart", row(w, title)); const ul = $(w, `.pl-rows[data-group="${to}"]`); drag("dragover", ul); drag("drop", ul); };
    ok("the example: “Essay” is due tomorrow", day("Essay") === days[1], day("Essay"));
    drop("Essay", days[4]);
    ok("drag to another day: due then, at once", day("Essay") === days[4] && !!row(w, "Essay").querySelector(".pl-due"));
    const sent = await post(w);
    ok("...saved as such", sent.url === "/planner/reorder" && sent.body.due_date === days[4] && sent.body.moved_id === IDS.essay, sent.body);
    ok("...with an Undo button that says on which day it is now", /^“Essay” is due on [A-Z][a-z]+day now\.$/.test(toasts(w)[0]) && !!button(w, "Undo"), toasts(w));
    sent.answer(REFUSED, 409);
    await until(() => $(w, ".toast.error"));
    ok("drag refused: back on its day, with the reason", day("Essay") === days[1] && toasts(w)[0] === "Couldn’t move “Essay”: Not now.", toasts(w));
    drop("Essay", days[2]); const again0 = await post(w); again0.answer({ success: true, undo: { action: "edit", before: "signed" } });
    await until(() => button(w, "Undo")); press(w, button(w, "Undo"));
    const back = await post(w);
    ok("drag undone: back at once, and on the server with what it had signed", day("Essay") === days[1] && back.url === "/planner/undo" && back.body.before === "signed", back.body);
    back.answer({ success: true }); await settle(w);

    press(w, row(w, "Essay").querySelector('[data-action="open"]')); await settle(w);
    const field = (n) => $(w, `#plInspBody [data-field="${n}"]`);
    type(w, field("due_date"), days[3]); type(w, field("title"), "Essay, second draft");
    press(w, field("save"));
    ok("form: the row has the new day and title at once", day("Essay, second draft") === days[3] && $(w, ".pl-save-state").textContent === "Saving…");
    const save = await post(w);
    ok("...what has changed is sent, and nothing else: the phone may have changed the rest", save.url === "/planner/update/" + IDS.essay &&
      JSON.stringify(save.body) === JSON.stringify({ title: "Essay, second draft", due_date: days[3] }), save.body);
    save.answer({ error: "That title is taken." }, 400);
    await until(() => $(w, ".toast.error:not(.leaving)") && day("Essay"));
    ok("form refused: the row is as before", day("Essay") === days[1] && !row(w, "Essay, second draft"));
    ok("...the form keeps what was typed and says why", field("title").value === "Essay, second draft" && field("due_date").value === days[3] && $(w, ".pl-save-state.is-error").textContent === "That title is taken.");
    await settle(w);
    ok("...also after the page has caught up", field("title").value === "Essay, second draft" && field("due_date").value === days[3]);
    press(w, field("save"));
    const again = await post(w);
    Object.assign(task(w, IDS.essay), { title: "Essay, second draft", due_date: days[3] });
    again.answer({ success: true }); await until(() => $(w, ".pl-save-state.is-ok"));
    await settle(w);
    ok("form saved: says so, and the row stays", $(w, ".pl-save-state").textContent === "Saved" && day("Essay, second draft") === days[3]);
  }
  {
    const w = load(); await settle(w);
    const tick = (title) => { const box = row(w, title).querySelector(".pl-select"); box.checked = true; box.dispatchEvent(new w.Event("change", { bubbles: true })); };
    const batch = (action) => press(w, $(w, `[data-batch="${action}"]`)), selected = () => $$(w, ".pl-select:checked").length;
    const today = w.server.today;
    tick("Essay"); tick("Plain task");
    batch("shift_today");
    ok("batch: both are due today at once, and the bar is gone", /Today/.test(rowText(w, "Essay")) && /Today/.test(rowText(w, "Plain task")) && $(w, "#batchBar").hidden);
    const sent = await post(w);
    ok("...sent together", sent.url === "/planner/batch" && sent.body.action === "shift_today" && sent.body.task_ids.length === 2);
    sent.answer(REFUSED, 409); await until(() => $(w, ".toast.error"));
    ok("batch refused: as before, with the same tasks still selected", !/Today/.test(rowText(w, "Plain task")) && selected() === 2 && !$(w, "#batchBar").hidden && today, toasts(w));
    batch("shift_today"); (await post(w)).answer({ success: true, undo: { action: "edit", before: "signed" } });
    await until(() => button(w, "Undo"));
    ok("batch: moving to today can be undone", toasts(w).includes("Moved 2 tasks to today."), toasts(w));
    press(w, button(w, "Undo"));
    ok("...both have their old day again", !/Today/.test(rowText(w, "Essay")) && !/Today/.test(rowText(w, "Plain task")) && /Tomorrow/.test(rowText(w, "Essay")), rowText(w, "Essay"));
    (await post(w)).answer({ success: true }); await settle(w); w.pass(9000);
    tick("Essay"); tick("Plain task"); batch("delete");
    ok("batch delete takes them all, without the browser's own question: it can be undone", w.__asked === undefined && !row(w, "Essay") && !row(w, "Plain task") && toasts(w).pop() === "Deleted 2 tasks.", toasts(w));
    press(w, button(w, "Undo"));
    ok("batch delete undone: both are back", !!row(w, "Essay") && !!row(w, "Plain task"));
    (await post(w)).answer({ success: true, undo: undoOf("delete", [IDS.essay, IDS.plain]) });
    ok("...on the server, too", (await post(w)).body.task_ids.length === 2);
    tick("Read"); batch("complete");
    ok("batch complete can be undone as well", !row(w, "Read") && toasts(w).pop() === "Done: 1 task" && !!button(w, "Undo"), toasts(w));
  }

  /* ===== searching ===== */
  {
    const w = load({ view: "today" }); await settle(w);
    const bar = $(w, "#plInput"), group = (title) => row(w, title) && row(w, title).closest(".pl-group").dataset.group, list = () => $(w, "#plList").textContent;
    type(w, bar, "plain");
    ok("search: a task that isn't in this view is found all the same", group("Plain task") === "elsewhere" && /Not here, but in your planner/.test(list()), list());
    type(w, bar, "step two");
    ok("search: so is a step, which says why its task is there", group("Project") === "elsewhere" && row(w, "Project").querySelector(".pl-step").textContent === "Step two", rowText(w, "Project"));
    { const w2 = load({ view: "today", renamed: { "Step one": "Worksheet p1", "Step two": "Worksheet p2" } }); await settle(w2);
      const shown = (text) => { type(w2, $(w2, "#plInput"), text); return row(w2, "Project") && row(w2, "Project").querySelector(".pl-step").textContent; };
      ok("search: and it is the step that was typed, although p2 is a priority elsewhere", shown("worksheet p2") === "Worksheet p2" && shown("worksheet p1") === "Worksheet p1" && shown("worksh") === "Worksheet p1", rowText(w2, "Project")); }
    type(w, bar, "#english");
    ok("search: a course on its own shows its tasks", !!row(w, "Essay") && $$(w, ".pl-row").length === 1, list());
    type(w, bar, "#unheard-of");
    ok("search: a course without tasks says so", /No tasks for Unheard Of/.test(list()), list());
    type(w, bar, "essey");
    ok("search: nothing found, then Enter adds it", /No tasks match “essey”. Press Enter to add it./.test(list()));
    w.server.archived = [{ id: 7001, title: "Old project", subject: "Art" }]; await w.SyllabixPlanner.refresh(); type(w, bar, "proj");
    ok("search: the archive is part of the planner", !!row(w, "Project") && /Old project/.test(list()));
    w.SyllabixPlanner.setView("next7"); type(w, bar, "");
    const days = $$(w, ".pl-group").length;
    type(w, bar, "Essay");
    ok("typing: days without a match are left out, not “nothing due”", days === 7 && $$(w, ".pl-group").length === 1 && !/Nothing due/.test(list()), list());
    type(w, bar, "a");
    ok("search: a single letter doesn't bring up the whole planner", !$(w, '[data-group="elsewhere"]'));
    w.server.tasks = Array.from({ length: 40 }, (_, i) => ({ ...copy(task(w, IDS.plain)), id: 5000 + i, title: "Page " + i, due_date: "" })); await w.SyllabixPlanner.refresh(); type(w, bar, "page");
    ok("search: a long list ends somewhere, and says so", $$(w, ".pl-row").length === 30 && /… and 10 more/.test(list()), $$(w, ".pl-row").length);
    ok("search: no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== what was typed into the details is never lost ===== */
  {
    const w = load(); await settle(w);
    const field = (n) => $(w, `#plInspBody [data-field="${n}"]`), open = async (title) => { press(w, row(w, title).querySelector('[data-action="open"]')); await settle(w); };
    const isOpen = () => $(w, "#workspace").dataset.inspector === "open";
    await open("Essay"); type(w, field("notes"), "Ask Dana");
    press(w, $(w, "#plTitle") || $(w, "h1"));
    ok("a click beside the details closes them and saves the note", !isOpen() && toasts(w)[0] === "Saved your changes to “Essay”." && !!button(w, "Undo"), toasts(w));
    let sent = await post(w);
    ok("...just the note", sent.url === "/planner/update/" + IDS.essay && JSON.stringify(sent.body) === '{"notes":"Ask Dana"}', sent.body);
    Object.assign(task(w, IDS.essay), { notes: "Ask Dana" }); sent.answer({ success: true, undo: { action: "edit", before: "s1" } }); await settle(w);
    press(w, button(w, "Undo")); sent = await post(w);
    ok("...and Undo takes it back", sent.url === "/planner/undo" && sent.body.before === "s1", sent.body);
    Object.assign(task(w, IDS.essay), { notes: "" }); sent.answer({ success: true }); await settle(w); w.pass(9000);

    await open("Essay"); type(w, field("title"), "Essay on Hamlet"); key(w, w.document.body, "Escape");
    sent = await post(w); ok("Esc saves as well", !isOpen() && sent.body.title === "Essay on Hamlet" && !!row(w, "Essay on Hamlet"), sent.body);
    sent.answer({ error: "Not now." }, 500); await until(() => button(w, "Open"));
    ok("...refused: it says so and leads back", toasts(w).pop() === "Couldn’t save “Essay”: Not now." && !!row(w, "Essay"), toasts(w));
    press(w, button(w, "Open")); await settle(w);
    ok("...to the details, where everything is still typed in", isOpen() && field("title").value === "Essay on Hamlet");
    type(w, field("title"), ""); type(w, field("estimated_minutes"), ""); press(w, $(w, "#inspectorClose")); await nextTurn();
    ok("an empty title or time is no change", !w.__posts.length && !!row(w, "Essay"), w.__posts.map(p => p.body));

    await open("Essay"); type(w, field("subject"), " English  lit "); press(w, row(w, "Read").querySelector('[data-action="open"]'));
    sent = await post(w);
    ok("another task opens: the first one is saved", sent.url === "/planner/update/" + IDS.essay && sent.body.subject === "English lit" && isOpen() && field("title").value === "Read", sent.body);
    Object.assign(task(w, IDS.essay), { subject: "English lit" }); sent.answer({ success: true }); await settle(w);
    type(w, field("subtask"), "Find a quiet place"); key(w, w.document.body, "Escape"); await nextTurn();
    ok("a step that was only typed isn't added", !w.__posts.length);
    await open("Read"); ok("...but still there next time", field("subtask").value === "Find a quiet place");
    type(w, field("notes"), "Bring the book"); w.dispatchEvent(new w.Event("pagehide"));
    sent = await post(w); ok("leaving the page saves what is still open", sent.body.notes === "Bring the book" && w.__kept, sent.body);
    ok("details: no script errors", !w.__errors.length, w.__errors);
  }
  {
    const w = load(); await settle(w);
    press(w, row(w, "Essay").querySelector(".pl-check")); press(w, row(w, "Project").querySelector(".pl-check"));
    await post(w); await nextTurn(); const waiting = w.__posts.length;
    w.dispatchEvent(new w.Event("pagehide")); await nextTurn();
    ok("leaving the page: what waited for its turn goes out at once", waiting === 0 && w.__posts.length === 1 && w.__posts[0].url === "/planner/toggle/" + IDS.project, w.__posts.map(p => p.url));
  }

  /* ===== repeating ===== */
  {
    const w = load(); await settle(w);
    const field = (n) => $(w, `#plInspBody [data-field="${n}"]`), choose = (v) => { field("repeats").value = v; field("repeats").dispatchEvent(new w.Event("change", { bubbles: true })); };
    const days = () => $$(w, ".pl-day[aria-pressed=true]").map(b => b.getAttribute("aria-label")).join();
    press(w, row(w, "Plain task").querySelector('[data-action="open"]')); await settle(w);
    ok("repeating: off, and can be switched on", field("repeats").value === "" && !$(w, ".pl-days"));
    choose("certain");
    const due = new Date(task(w, IDS.plain).due_date + "T12:00:00Z").toLocaleDateString("en-US", { weekday: "long", timeZone: "UTC" });
    ok("...on certain days: the one it is due on to begin with", days() === due, days());
    press(w, $(w, `.pl-day[aria-label="${due}"]`)); ok("...the last day can't be switched off", days() === due);
    const other = due === "Monday" ? "Tuesday" : "Monday"; press(w, $(w, `.pl-day[aria-label="${other}"]`));
    ok("...more days", days().split(",").sort().join() === [due, other].sort().join(), days());
    press(w, field("save")); let sent = await post(w);
    ok("...are saved in the order of the week", /^weekly:(mon,\w+|mon,tue)$/.test(sent.body.recurrence) && Object.keys(sent.body).join() === "recurrence", sent.body);
    sent.answer({ success: true }); await settle(w);
    press(w, row(w, "Weekly review").querySelector('[data-action="open"]')); await settle(w);
    ok("a repeating task shows its days", field("repeats").value === "certain" && days() === "Monday", days());
    choose(""); press(w, field("save")); sent = await post(w);
    ok("...and can stop", sent.body.recurrence === "" && !$(w, ".pl-days"), sent.body);
    ok("repeating: no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== days and words ===== */
  {
    const w = load(); await settle(w);
    const day = new Date(w.server.today + "T12:00:00Z").toLocaleDateString("en-US", { weekday: "long", month: "long", day: "numeric", timeZone: "UTC" });
    ok("the headline names the student's day, whatever the clock of the computer says", $(w, "#current-date").textContent === day, $(w, "#current-date").textContent);
    ok("the tooltip of a due date is a sentence, not a code", /^Due [A-Z][a-z]+, [A-Z][a-z]+ \d+$/.test(row(w, "Essay").querySelector(".pl-due").title), row(w, "Essay").querySelector(".pl-due").title);
    const details = API.details[IDS.essay], tomorrow = w.server.days[1].date;
    details.memory = { enabled: true, state: { retrievability: 0.93, stability_days: 12.4, desired_retention: 0.9, due: false, next_review_at: new Date(Date.parse(tomorrow + "T12:00:00Z") + 14 * 36e5).toISOString() } };
    press(w, row(w, "Essay").querySelector('[data-action="open"]')); await settle(w);
    ok("a review tomorrow at 9 PM is tomorrow, although it is the day after in Greenwich", $$(w, ".pl-mem-stats strong").map(s => s.textContent).join() === "93%,12 days,Tomorrow", $(w, ".pl-mem-stats").textContent);
    ok("no words from the engine room", !/MCTS|FSRS|Lisp|retention|stability|optimizer|Pareto|calibrat/i.test($(w, "#workspace").textContent), ($(w, "#workspace").textContent.match(/.{20}(MCTS|FSRS|Lisp|retention|stability|optimizer|Pareto|calibrat).{20}/i) || [])[0]);
    const chips = (text) => { type(w, $(w, "#plInput"), text); return $$(w, "#plChips .pl-pchip:not(.is-title)").map(c => c.firstChild.nextSibling.textContent); };
    ok("chips: from three to four", chips("Meet Sam 3-4pm").join() === "3:00 PM – 4:00 PM", chips("Meet Sam 3-4pm"));
    ok("chips: every week", chips("Gym every week").join() === "Every week" && chips("Gym every mon/wed").join() === "Every Mon, Wed", chips("Gym every week"));
    delete details.memory;
  }

  /* ===== a finger can't point ===== */
  {
    const w = load(); await settle(w);
    const button = $(w, "#plSelect"), on = () => $(w, "#plList").classList.contains("is-selecting");
    press(w, button); ok("select: the tick boxes are there", on() && button.textContent === "Cancel" && button.getAttribute("aria-pressed") === "true");
    const box = row(w, "Essay").querySelector(".pl-select"); box.checked = true; box.dispatchEvent(new w.Event("change", { bubbles: true }));
    press(w, button); ok("select: cancelled, nothing is ticked any more", !on() && $(w, "#batchBar").hidden && !$$(w, ".pl-select:checked").length);
  }

  /* ===== subtasks ===== */
  {
    const w = load(); await settle(w);
    press(w, row(w, "Project").querySelector('[data-action="open"]')); await settle(w);
    const step = () => $$(w, ".pl-subs li")[0], ring = () => row(w, "Project").querySelector(".pl-ring").textContent;
    ok("the example: one of two steps is done", ring() === "1/2", ring());
    type(w, $(w, '[data-field="notes"]'), "half a sent");
    const open = $$(w, ".pl-subs li").find(li => !li.classList.contains("is-done")), title = open.textContent;
    press(w, open.querySelector("button"));
    const now = () => $$(w, ".pl-subs li").find(li => li.textContent === title);
    ok("subtask: ticked at once, in the form and in the row", now().classList.contains("is-done") && ring() === "2/2" && !!step());
    ok("subtask: what was typed elsewhere in the form stays", $(w, '[data-field="notes"]').value === "half a sent");
    (await post(w)).answer(REFUSED, 500); await until(() => $(w, ".toast.error"));
    ok("subtask refused: open again", !now().classList.contains("is-done") && ring() === "1/2" && /Couldn’t complete “/.test(toasts(w)[0]), toasts(w));
  }

  /* ===== why here? and Rescue my week ===== */
  {
    const w = load(); await settle(w);
    const why = (title) => row(w, title) && row(w, title).querySelector(".pl-why"), essay = task(w, IDS.essay).next_block.why;
    ok("trust badge: a planned row says why its block is there", why("Essay").textContent === "Why here: " + essay.text && why("Essay").classList.contains("why-" + essay.kind), why("Essay") && why("Essay").textContent);
    ok("trust badge: everything that holds is in the tooltip", why("Essay").title === "Why here? " + essay.facts.join(" · ") && essay.facts.length >= 2);
    ok("trust badge: with an icon that the page has", !!$(w, why("Essay").querySelector("use").getAttribute("href")));
    ok("trust badge: none where nothing is planned", !why("Plain task"));
    press(w, row(w, "Essay").querySelector('[data-action="open"]')); await settle(w);
    ok("trust badge: also in the schedule of the details", $(w, ".pl-blocks .why").textContent === "Why here: " + essay.text);
    w.SyllabixPlanner.setView("active");

    press(w, $$(w, "#plRisk button").find(b => /Rescue/.test(b.textContent)));
    (await post(w)).answer(API.rescue);
    await until(() => $$(w, ".pl-plan").length === 3);
    const shown = $$(w, ".pl-plan").map(p => [...p.querySelectorAll(".why")].map(x => x.textContent.replace("Why here: ", "")));
    ok("rescue: every plan gives reasons for its first changes", JSON.stringify(shown) === JSON.stringify(API.rescue.plans.map(p => p.highlights.map(h => h.why.text))) && shown.every(s => s.length), shown);
    const plan = API.rescue.plans[2], block = plan.option.blocks.filter(b => b.task_id === IDS.plain)[0];
    const apply = () => press(w, $$(w, ".pl-plan button")[2]);
    apply();
    ok("rescue: the panel closes at once, and the rows have the plan's times and reasons", $(w, "#plRescue").hidden && why("Plain task").textContent === "Why here: " + block.why.text, rowText(w, "Plain task"));
    (await post(w)).answer(REFUSED, 409); await until(() => $(w, ".toast.error"));
    ok("rescue refused: the panel and the old times are back", !$(w, "#plRescue").hidden && !why("Plain task") && toasts(w)[0] === `Couldn’t use “${plan.name}”: Not now.`, toasts(w));
    apply();
    const sent = await post(w);
    ok("rescue: applies the plan that was chosen", sent.url === "/api/rescue/apply" && sent.body.plan === plan.key && sent.body.proposal_id === API.rescue.proposal_id, sent.body);
    sent.answer(API.rescued); await until(() => button(w, "Undo"));
    ok("rescue: can be undone for five seconds", toasts(w).pop() === API.rescued.summary + ".");
    press(w, button(w, "Undo"));
    const undo = await post(w);
    ok("rescue undo: takes back that revision", undo.url === `/api/intelligence/revisions/${API.rescued.revision_id}/undo` && undo.csrf, undo);
    undo.answer({ success: true }); await until(() => /as it was before/.test(status(w)));
    ok("rescue undo: says so", !$$(w, ".toast.error:not(.leaving)").some(t => /undo/.test(t.textContent)));
    w.SPToast.applied("Saved.", 5, () => {}); press(w, button(w, "Undo"));
    (await post(w)).answer({ error: "Some items were edited after the AI change. Choose what to keep." }, 409); const led = await until(() => button(w, "Open history"));
    ok("rescue undo refused: leads to the history, where both can be compared", led && /Choose what to keep/.test(toasts(w).pop()), toasts(w));
    w.SPToast.applied("Nothing had to change.", null, () => {});
    ok("a plan that changed nothing has nothing to undo", toasts(w).pop() === "Nothing had to change." && !button(w, "Undo"));
    ok("rescue: no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== one calm line for what is late ===== */
  {
    const w = load({ view: "today" }); await settle(w);
    const banner = () => $(w, "#plRisk"), title = () => banner().querySelector("strong").textContent;
    const act = (label) => [...banner().querySelectorAll("button")].find(b => b.textContent.trim() === label);
    const ago = (n) => { const d = new Date(w.server.today + "T12:00:00Z"); d.setUTCDate(d.getUTCDate() - n); return d.toISOString().slice(0, 10); };
    await until(() => !banner().hidden);
    ok("a full week: one calm line, no alarm", title() === "This week is fuller than it fits" && !!act("Rescue my week") && !act("Look through them") && !banner().querySelector("[class*=danger], .is-high"), title());
    ok("...the numbers are there on request", !banner().querySelector("details").open && banner().querySelector("li").textContent === API.risk.summary.headline);
    const workDue = () => { const m = /^(?:(\d+) h ?)?(?:(\d+) min)? of work due/.exec($(w, "#plViewMeta").textContent) || []; return +(m[1] || 0) * 60 + +(m[2] || 0); };
    const count0 = count(w, "today"), work0 = workDue(), late = (id, t, n, more) => ({ ...copy(task(w, IDS.plain)), id, title: t, due_date: ago(n), is_overdue: true, ...more });
    w.server.tasks.push(late(8001, "Old poem", 9), late(8002, "Older poem", 40), late(8003, "Planned poem", 9, { next_block: copy(task(w, IDS.essay).next_block) }), late(8004, "Fresh poem", 1));
    w.server.waiting = [8001, 8002, 8003];
    await w.SyllabixPlanner.refresh();
    ok("late for days: they wait behind the line, not in the list", title() === "2 tasks from earlier are waiting" && !row(w, "Old poem") && !row(w, "Older poem"), title());
    ok("...a fresh one is among today's tasks, without a red word", /Was due yesterday/.test(rowText(w, "Fresh poem")) && !/overdue/i.test($(w, "#plList").textContent + banner().textContent));
    ok("...and only that one is counted", Number(count(w, "today")) === Number(count0) + 1, count(w, "today"));
    ok("...so is its work: not that of a task which waits, or is planned for another day", workDue() === work0 + task(w, 8004).estimated_minutes, $(w, "#plViewMeta").textContent);
    banner().querySelector("details").open = true;
    act("Look through them").focus(); press(w, act("Look through them"));
    ok("look through them: they are listed, with a way back", !!row(w, "Old poem") && row(w, "Old poem").closest(".pl-group").dataset.group === "waiting" && act("Put them away").getAttribute("aria-expanded") === "true");
    ok("...the keyboard stays on the button, and what was open stays open", w.document.activeElement === act("Put them away") && banner().querySelector("details").open);
    ok("...the number of today's tasks stays the same", Number(count(w, "today")) === Number(count0) + 1);
    press(w, row(w, "Old poem").querySelector(".pl-check"));
    ok("one is done: the line knows at once", title() === "“Older poem” is waiting from earlier", title());
    press(w, button(w, "Undo"));
    ok("...and its undo as well", title() === "2 tasks from earlier are waiting");
    press(w, act("Put them away"));
    ok("put away again", !row(w, "Old poem") && !!act("Look through them"));
    type(w, $(w, "#plInput"), "poem");
    ok("a search finds them all the same", !!row(w, "Old poem") && !!row(w, "Older poem"));
    type(w, $(w, "#plInput"), "");
    w.SyllabixPlanner.setView("active");
    ok("“All active” leaves nothing out", !!row(w, "Old poem") && !!row(w, "Planned poem"));
    press(w, act("Look through them"));
    ok("from another view, the button leads to them", w.SyllabixPlanner.state.view === "today" && !!row(w, "Old poem"));
    press(w, act("Put them away"));
    w.server.tasks = w.server.tasks.filter(t => t.id === 8003);          // late in the evening: what was left is planned for tomorrow
    await w.SyllabixPlanner.refresh();
    ok("nothing listed today: no work due either", /Nothing due today/.test($(w, "#plList").textContent) && /^0 min of work due/.test($(w, "#plViewMeta").textContent), $(w, "#plViewMeta").textContent);
    ok("late tasks: no script errors", !w.__errors.length, w.__errors);
  }
  {
    const w = load({ view: "today", search: "?rescue=1" });
    const sent = await post(w);
    ok("“Rescue my week” on the dashboard: the plans are asked for at once", sent.url === "/api/rescue/propose" && !$(w, "#plRescue").hidden && w.location.search === "", sent.url);
    sent.answer(API.rescue); await until(() => $$(w, ".pl-plan").length === 3);
    ok("...and shown", $$(w, ".pl-plan").length === 3);
  }

  /* ===== dictation ===== */
  {
    const w = load({ speech: true }); await settle(w);
    const bar = $(w, "#plInput"), mic = $(w, "#plMic"), on = () => mic.getAttribute("aria-pressed") === "true", chips = () => $(w, "#plChips").textContent;
    press(w, mic);
    ok("dictation: the microphone listens and says how to save", on() && w.__ears.calls.join() === "start" && /Listening…/.test(status(w)), status(w));
    ok("dictation: ...word by word, until it is told to stop, in the language of the browser", w.__ears.interimResults && w.__ears.continuous && w.__ears.lang === "en-US", w.__ears.lang);
    w.__ears.hear("Lab rep…"); w.__ears.hear("Lab report", " tomorrow at 5 p.m. for 45 minutes…");
    ok("dictation: the words are in the bar while they are spoken", bar.value === "Lab report tomorrow at 5 p.m. for 45 minutes", bar.value);
    ok("dictation: ...and are read like typed ones", /Tomorrow/.test(chips()) && /5:00 PM/.test(chips()) && /45 min/.test(chips()), chips());
    key(w, bar, "Enter");
    ok("dictation: Enter adds the task, and nobody listens any more", !!row(w, "Lab report") && bar.value === "" && !on());
    w.__ears.hear("Lab report", " tomorrow at 5 p.m. for 45 minutes.");
    ok("dictation: ...what the browser still has to say about it doesn't bring it back", bar.value === "", bar.value);
    let sent = await post(w);
    ok("dictation: ...and it is sent once, with its fields", sent.body.title === "Lab report" && sent.body.due_time === "17:00" && sent.body.estimated_minutes === 45 && !w.__posts.length, sent.body);
    sent.answer({ success: true, task: { id: 9101 } }, 201); await until(() => /^Added/.test(status(w)));

    press(w, mic); w.__ears.hear("Read chapter three…"); type(w, bar, "Read chapter three p1");
    ok("dictation: whoever types takes over", !on(), w.__ears.calls);
    w.__ears.hear("Read chapter three.");
    ok("dictation: ...and nothing that was typed is lost", bar.value === "Read chapter three p1", bar.value);
    press(w, mic); w.__ears.hear("on Friday");
    ok("dictation: the next words go behind what is there", bar.value === "Read chapter three p1 on Friday", bar.value);
    press(w, mic);
    ok("dictation: pressed again, it stops, and the last words may still come", !on() && w.__ears.calls.join() === "start,stop");
    w.__ears.hear("on Friday at noon"); w.__ears.end();
    ok("dictation: ...they did", bar.value === "Read chapter three p1 on Friday at noon" && !on(), bar.value);
    key(w, bar, "Escape");
    ok("dictation: Esc empties the bar", bar.value === "");

    press(w, mic); w.__ears.hear("water the plants", "water the plants");
    ok("dictation: Android says every phrase twice, the bar only once", bar.value === "water the plants", bar.value);
    w.__ears.hear("water the plants", "water the plants", "on", "on Sunday");
    ok("dictation: ...also when it grows", bar.value === "water the plants on Sunday", bar.value);
    w.__ears.hear("Water the plants", "on Sunday", "add task…");
    ok("dictation: ...“add task” counts once the browser is sure of it", on() && !row(w, "Water the plants"));
    w.__ears.hear("Water the plants", "on Sunday", "add task.");
    ok("dictation: “add task” adds it", !!row(w, "Water the plants") && bar.value === "" && !on(), bar.value);
    w.__ears.hear("Water the plants", "on Sunday", "add task.");
    sent = await post(w); await nextTurn();
    ok("dictation: ...once", sent.body.title === "Water the plants" && bar.value === "" && !w.__posts.length, w.__posts.length);

    press(w, mic); w.__ears.end();
    ok("dictation: nothing said, nothing left to read", !on() && status(w) === "", status(w));
    press(w, mic); w.__ears.hear("Buy milk"); key(w, bar, "Escape"); w.__ears.hear("Buy milk and eggs");
    ok("dictation: Esc empties the bar and stops listening", !on() && bar.value === "", bar.value);
    press(w, mic); w.__ears.onerror({ error: "network" });
    ok("dictation: an error ends it, also if the browser doesn't say so", !on() && /needs a network connection/.test(status(w)), status(w));
    press(w, mic); w.__ears.end("no-speech");
    ok("dictation: silence is no error, just a hint", !on() && /Didn’t catch anything/.test(status(w)), status(w));
    press(w, mic); w.__ears.end("not-allowed");
    ok("dictation: a blocked microphone says what to do", !on() && /Allow it in your browser/.test(status(w)), status(w));
    w.__noStart = true; press(w, mic); w.__noStart = false;
    ok("dictation: a microphone that can't start says so", !on() && /Couldn’t start voice input: no microphone here/.test(status(w)), status(w));

    press(w, $(w, "#plPrompt")); press(w, mic); w.__ears.hear("essay for english by friday, add task"); w.__ears.end();
    ok("voice prompt: once it is said, Syllabix AI would fill the fields", bar.value === "essay for english by friday, add task" && /AI isn’t available here yet/.test(status(w)) && !w.__ears.continuous, status(w));
    ok("dictation: no script errors", !w.__errors.length, w.__errors);
  }
  {
    const w = load(); await settle(w);
    press(w, $(w, "#plMic"));
    ok("dictation: a browser that can't listen says so", $(w, "#plMic").getAttribute("aria-pressed") === "false" && /isn’t supported in this browser/.test(status(w)), status(w));
  }

  /* ===== the archive ===== */
  {
    const w = load({ view: "completed" }); await settle(w);
    ok("nothing archived, nothing shown", !$(w, '[data-group="archived"]'));
    w.server.archived = [{ id: 7001, title: "Old project", subject: "Art" }, { id: 7002, title: "Older project", subject: "General" }];
    await w.SyllabixPlanner.refresh();
    const names = () => $$(w, ".pl-archived .pl-title").map(t => t.textContent).join();
    ok("archived tasks are under “Completed”", names() === "Old project,Older project" && $(w, ".pl-archived button").getAttribute("aria-label") === "Restore Old project", names());
    press(w, $(w, ".pl-archived button"));
    ok("restore: out of the archive at once", names() === "Older project");
    let sent = await post(w); sent.answer(REFUSED, 500); await until(() => $(w, ".toast.error"));
    ok("restore refused: still there, with the reason", names() === "Old project,Older project" && toasts(w)[0] === "Couldn’t restore “Old project”: Not now.", toasts(w));
    press(w, $(w, ".pl-archived button")); sent = await post(w);
    w.server.archived.shift();
    sent.answer({ success: true, restored: 1 }); await until(() => /is back/.test(status(w))); await settle(w);
    ok("restored: says where it is", sent.url === "/planner/restore/7001" && names() === "Older project" && /All active/.test(status(w)), status(w));
    w.server.archived = []; await w.SyllabixPlanner.refresh();
    ok("archive: no script errors", !names() && !w.__errors.length, w.__errors);
  }

  /* ===== the box under the bar that shows a new rule: code for those who want it, and words that need no code ===== */
  {
    const CODE = '(defrule no-late-math :hard "No math after 7 PM." (task slot) (null prev-task 3))', WHY = "null expects 1 arguments, got 2 in (null prev-task 3)";
    const good = { name: "no-late-math", kind: "hard", summary: "No math after 7 PM.", valid: true, lisp_code: CODE, compiled: { canonical: CODE } };
    const bad = { ...good, valid: false, error: WHY, lisp_error: "COMPILE_ERROR", compiled: undefined };
    const w = load({ renamed: { '"ai_configured": false': '"ai_configured": true', '"ai_configured":false': '"ai_configured":true' } }); await settle(w);
    const box = $(w, "#plRuleBox"), code = () => $$(w, "#plRuleBox pre").map(p => p.textContent);
    /** What stands in the box, piece by piece, without the code. */
    const words = () => { const walk = w.document.createTreeWalker(box, 4), out = []; while (walk.nextNode()) if (walk.currentNode.parentNode.tagName !== "PRE") out.push(walk.currentNode.data); return out; };
    const ask = async (rules, unsupported = []) => { add(w, "/rule something"); const sent = await post(w); sent.answer({ rules, unsupported }); await until(() => /Close/.test(box.textContent)); return words(); };
    const works = await ask([good]);
    ok("rule: what works is shown without a stray word", JSON.stringify(works) === JSON.stringify(["Rule", "No math after 7 PM.", "Show the code", "Save rule", "Close"]), works);
    ok("rule: ...with its code folded away, unchanged", code()[0] === CODE && !box.querySelector("details").open);
    const fails = await ask([bad]);
    ok("rule: what failed is explained without code", /can’t be saved/.test(fails.join(" ")) && /other words/.test(fails.join(" ")) && !/null|argument|undefined|[()]/.test(fails.join(" ")), fails);
    ok("rule: ...below the code, which stays as it was", code()[0] === CODE && box.querySelector("details").open && !box.querySelector(".btn-primary"));
    const partly = await ask([good, bad], ["play music", "a nap"]);
    ok("rule: what a rule can't do is said in one sentence", partly.includes("Syllabix can’t do this with a rule: play music; a nap."), partly);
    const nothing = await ask([]);
    ok("rule: no answer at all is explained too", nothing.length === 2 && /other words/.test(nothing[0]), nothing);
    add(w, "/rule " + CODE); let sent = await post(w);
    sent.answer({ error: "Syllabix doesn’t understand this rule.", detail: WHY }, 400); await until(() => /understand/.test(status(w)));
    ok("typed code: refused in words, the exact reason is folded away", !/null/.test(status(w)) && !box.hidden && !box.querySelector("details").open && code()[0] === WHY && !/null/.test(words().join(" ")), words());
    add(w, "/rule " + CODE); sent = await post(w);
    sent.answer({ success: true, rule: { words: "No math after 7 PM" } }, 201); await until(() => /counts from the next plan/.test(status(w)));
    ok("typed code: ...and is gone once the rule is right", box.hidden && !w.__errors.length, w.__errors);
  }

  /* ===== export menu ===== */
  {
    const w = load(); await settle(w);
    const menu = $(w, "#plExport");
    ok("export: CSV, .ics and JSON, without any script", JSON.stringify([...menu.querySelectorAll("a[download]")].map(a => a.getAttribute("href"))) ===
      JSON.stringify(["/planner/export?format=csv", "/calendar/export.ics", "/planner/export?format=json"]));
    menu.open = true; key(w, w.document.body, "Escape");
    ok("export: Esc closes the menu", !menu.open && w.document.activeElement === menu.querySelector("summary"));
    menu.open = true; press(w, w.document.body);
    ok("export: so does a click beside it", !menu.open);
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})();
