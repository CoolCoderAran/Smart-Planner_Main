/* The Weekly Reset and the feedback window: the real weekly_reset.js, feedback.js and toast.js in jsdom, on the real page of a
 * student with three tasks left over. The server only answers when the test says so.   pytest tests/e2e -k jsdom        */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs"), path = require("path");
const S = path.join(__dirname, "..", "..", "..", "static") + "/";
const OUT = (process.env.SYLLABIX_JSDOM_FIXTURES || path.join(__dirname, ".out")) + "/";
setTimeout(() => { console.log("WATCHDOG: hung"); process.exit(2); }, 30000).unref();
let pass = 0, fail = 0;
const ok = (n, c, x) => { c ? pass++ : fail++; console.log((c ? "PASS " : "FAIL ") + n + (!c && x !== undefined ? "  [" + JSON.stringify(x) + "]" : "")); };
const { heldPosts, pageClock, until, nextTurn } = require("./wait");
const read = (name) => fs.readFileSync(OUT + name, "utf8");
const BEFORE = read("reset_before.html"), AFTER = read("reset_after.html"), API = JSON.parse(read("reset_api.json"));

function load() {
  const errors = [], vc = new VirtualConsole();
  vc.on("jsdomError", e => errors.push(e.message));
  const dom = new JSDOM(BEFORE.replace(/<script src="[^"]*"><\/script>/g, ""), { runScripts: "outside-only", url: "http://localhost/weekly-reset?from=mail#x", pretendToBeVisual: true, virtualConsole: vc });
  const w = dom.window;
  w.__errors = errors; w.page = BEFORE;
  w.matchMedia = () => ({ matches: true, addEventListener() {}, removeEventListener() {} });
  Object.assign(w.HTMLDialogElement.prototype, { showModal() { this.open = true; }, close() { this.open = false; } });          // jsdom has none
  heldPosts(w, () => w.page);
  pageClock(w);
  for (const f of ["toast.js", "feedback.js", "weekly_reset.js"]) w.eval(fs.readFileSync(S + f, "utf8"));
  return w;
}
const $ = (w, s) => w.document.querySelector(s), $$ = (w, s) => [...w.document.querySelectorAll(s)];
const post = async (w) => { await until(() => w.__posts.length); return w.__posts.shift() || { url: "nothing was sent", body: {}, answer() {}, cut() {} }; };
const settle = async (w) => { await nextTurn(); await until(() => !w.__loading); await nextTurn(); };
const shown = (w) => $$(w, ".rs-open li").filter(li => !li.hidden).map(li => li.querySelector(".rs-title").textContent);
const row = (w, title) => $$(w, ".rs-open li").find(li => li.querySelector(".rs-title").textContent === title);
const toasts = (w) => $$(w, ".toast:not(.leaving)").map(t => t.querySelector(".toast-text").textContent);
const undo = (w) => $$(w, ".toast:not(.leaving) .toast-action").pop();

(async () => {
  /* ===== the Weekly Reset ===== */
  {
    const w = load(), all = shown(w);
    ok("the example: three tasks are left over", all.length === 3 && all.includes(API.moved), all);
    row(w, API.moved).querySelector('[name="move"]').click();
    ok("move: gone at once, the others stay", shown(w).length === 2 && !shown(w).includes(API.moved));
    ok("move: the keyboard goes on to the next task", w.document.activeElement.name === "move" && !w.document.activeElement.closest("li").hidden, w.document.activeElement.outerHTML.slice(0, 80));
    let sent = await post(w);
    ok("move: only this one is sent", sent.url === "/weekly-reset" && JSON.stringify(sent.body) === JSON.stringify({ move: [API.id] }) && !!sent.csrf, sent.body);
    w.page = AFTER;
    sent.answer(API.answer);
    await until(() => toasts(w).length); await settle(w);
    ok("move: saved, with Undo", toasts(w)[0] === API.answer.summary + "." && undo(w).textContent === "Undo", toasts(w));
    ok("move: the page has what the server has", shown(w).length === 2 && $(w, "#resetCount").textContent === "2 tasks", $(w, "#rsOpen").textContent);
    undo(w).click();
    sent = await post(w);
    ok("undo: takes back that change", sent.url === `/api/intelligence/revisions/${API.answer.revision_id}/undo`, sent.url);
    w.page = BEFORE;
    sent.answer({ success: true }); await until(() => shown(w).length === 3);
    ok("undo: the task is back in its place", JSON.stringify(shown(w)) === JSON.stringify(all), shown(w));

    $(w, '[name="archive"][value="all"]').click();
    ok("archive all: everything is gone at once", shown(w).length === 0);
    sent = await post(w);
    ok("archive all: “all” means all, not only what is listed", JSON.stringify(sent.body) === JSON.stringify({ archive: "all" }), sent.body);
    sent.answer({ error: "Not now." }, 503); await until(() => shown(w).length === 3);
    ok("refused: everything is back, and a message says why", toasts(w).join() === "Couldn’t save that: Not now." && !undo(w), toasts(w));
    row(w, all[2]).querySelector('[name="archive"]').click();
    ok("the last one: the keyboard goes to the one before", w.document.activeElement.name === "archive" && w.document.activeElement.value === row(w, all[1]).dataset.task);
    (await post(w)).cut(); await until(() => shown(w).length === 3);
    ok("no connection: the same, with a hint", /check your connection/.test(toasts(w).pop()), toasts(w));
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== Feedback / Report a bug ===== */
  {
    const w = load(), dialog = $(w, "#feedback"), message = $(w, "#feedbackMessage"), error = $(w, "#feedbackError"), form = $(w, "#feedbackForm");
    ok("feedback: closed at first", !dialog.open);
    $(w, "[data-feedback-open]").click();
    ok("feedback: the sidebar opens it", dialog.open && dialog.getAttribute("aria-labelledby") === "feedbackTitle" && message.hasAttribute("autofocus"));
    ok("feedback: it says what is sent, and that is only the path", $(w, "#feedbackPage").textContent === "/weekly-reset");
    form.requestSubmit();
    ok("feedback: nothing to send yet", error.textContent === "Write a few words first." && message.getAttribute("aria-invalid") === "true" && !w.__posts.length && w.document.activeElement === message);
    message.value = "It could be blue."; form.elements.kind.value = "bug";
    form.requestSubmit(); form.requestSubmit();
    let sent = await post(w);
    ok("feedback: sent once, with the kind and the path, nothing else", !w.__posts.length && sent.url === "/api/feedback" &&
      JSON.stringify(sent.body) === JSON.stringify({ message: "It could be blue.", kind: "bug", route: "/weekly-reset" }) && !!sent.csrf, sent.body);
    sent.answer({ error: "Too many attempts. Please try again in 12 minutes." }, 429); await until(() => error.textContent);
    ok("feedback refused: the reason, and the text is still there", dialog.open && /12 minutes/.test(error.textContent) && message.value === "It could be blue." && !$(w, "#feedbackSend").disabled);
    $(w, "#feedbackCancel").click();
    ok("feedback: closing keeps the draft", !dialog.open && message.value === "It could be blue.");
    $(w, "[data-feedback-open]").click();
    ok("feedback: ...and opening it again clears the old error", dialog.open && !error.textContent && !message.hasAttribute("aria-invalid"));
    let behind = 0; w.document.addEventListener("keydown", () => { behind++; });
    message.dispatchEvent(new w.KeyboardEvent("keydown", { key: "n", bubbles: true }));
    message.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true }));
    sent = await post(w);
    ok("feedback: Ctrl+Enter sends it, and no key reaches the page behind", sent.body.message === "It could be blue." && behind === 0, behind);
    sent.cut(); await until(() => error.textContent);
    ok("feedback without a connection: says so", /Check your connection/.test(error.textContent));
    form.requestSubmit(); (await post(w)).answer({ success: true, message: "Thank you." }, 201); await until(() => !dialog.open);
    ok("feedback sent: closed, emptied, and a thank-you", message.value === "" && form.elements.kind.value === "idea" && toasts(w)[0] === "Thank you.", toasts(w));
    $(w, "[data-feedback-open]").click(); dialog.click();
    ok("feedback: a click beside it closes it", !dialog.open);
    ok("feedback: no script errors", !w.__errors.length, w.__errors);
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})();
