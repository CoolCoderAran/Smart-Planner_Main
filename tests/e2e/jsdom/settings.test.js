/* The settings page: the real settings.js, theme.js, shell.js and toast.js in jsdom, on the real pages of a student with a password,
 * a Google calendar and a school feed that broke, and of one who logs in with Google. The server only answers when the test says so.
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
const API = JSON.parse(read("settings_api.json")), PAGES = { password: read("settings_page.html"), google: read("settings_google.html") };
const SCRIPTS = ["theme-boot.js", "theme.js", "prefs.js", "shell.js", "toast.js", "settings.js"].map(f => fs.readFileSync(S + f, "utf8"));

function load(page = "password") {
  const errors = [], vc = new VirtualConsole();
  vc.on("jsdomError", e => errors.push(e.message)); vc.on("error", e => errors.push(String(e)));
  const w = new JSDOM(PAGES[page].replace(/<script src="[^"]*"><\/script>/g, ""), { runScripts: "outside-only", url: "http://localhost/settings", pretendToBeVisual: true, virtualConsole: vc }).window;
  w.__errors = errors;
  w.matchMedia = () => ({ matches: true, addEventListener() {}, removeEventListener() {} });
  w.Element.prototype.scrollIntoView = function () {};
  Object.assign(w.HTMLDialogElement.prototype, { showModal() { this.open = true; }, close(value) { this.open = false; if (value !== undefined) this.returnValue = value; this.dispatchEvent(new w.Event("close")); } });      // jsdom has none
  heldPosts(w, (url) => url === "/api/settings/usage" ? API.usage : url === "/api/calendar/connections" ? API.connections : { error: "unexpected " + url });
  pageClock(w);
  SCRIPTS.forEach(code => w.eval(code));
  return w;
}
const $ = (w, s) => w.document.querySelector(s), $$ = (w, s) => [...w.document.querySelectorAll(s)];
const post = async (w) => { await until(() => w.__posts.length); return w.__posts.shift() || { url: "nothing was sent", body: { changes: {} }, answer() {}, cut() {} }; };
const settle = async (w) => { await nextTurn(); await until(() => !w.__loading); await nextTurn(); await nextTurn(); };
const type = (w, sel, text) => { const f = $(w, sel); f.value = text; f.dispatchEvent(new w.Event("input", { bubbles: true })); };
const submit = (w, sel) => $(w, sel).dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
const toasts = (w) => $$(w, ".toast:not(.leaving)").map(t => t.querySelector(".toast-text").textContent);
const pill = (w, theme) => { $(w, "#themeBtn").click(); $(w, `[data-theme-choice="${theme}"]`).click(); };
const looks = (w) => [$(w, "#themeName").textContent, w.document.documentElement.dataset.theme, $(w, '#f-theme [aria-checked="true"]').dataset.value].join();
const unsaved = (w) => !$(w, "#saveTray").hidden;
const answer = (w, changes) => ({ success: true, settings: { ...API.settings, ...changes } });

(async () => {
  /* ===== the theme: the button at the top and the tiles are one thing ===== */
  {
    const w = load(); await settle(w);
    ok("the page opens in the student's theme, with nothing unsaved", looks(w) === "Calm Obsidian,obsidian,obsidian" && !unsaved(w), looks(w));
    pill(w, "glass");
    ok("the button at the top changes the tile as well", looks(w) === "Glassmorphism,glass,glass" && !unsaved(w), looks(w));
    (await post(w)).answer(answer(w, { theme: "glass" })); await settle(w);
    $(w, '#f-time_format [data-value="24h"]').click();
    ok("...and the page stays like that when something else is changed", looks(w) === "Glassmorphism,glass,glass" && unsaved(w), looks(w));
    $(w, "#discardBtn").click();
    $(w, '#f-theme [data-value="midnight"]').click();
    ok("a tile shows the theme at once, on the button too, and isn't saved yet", looks(w) === "Midnight Cyber,midnight,midnight" && unsaved(w) && !w.__posts.length, looks(w));
    $(w, "#discardBtn").click();
    ok("discarded: the one before it", looks(w) === "Glassmorphism,glass,glass" && !unsaved(w), looks(w));
    $(w, '#f-theme [data-value="modern"]').click(); $(w, "#saveBtn").click();
    let sent = await post(w);
    ok("saved with the button below", JSON.stringify(sent.body) === '{"changes":{"theme":"modern"}}', sent.body);
    sent.answer(answer(w, { theme: "modern" })); await settle(w);
    pill(w, "glass");
    sent = await post(w);
    ok("...after which the button at the top still saves the one from before", sent.body.changes.theme === "glass", sent.body);
    for (const t of ["midnight", "obsidian", "modern", "obsidian"]) pill(w, t);
    ok("several quick choices: one request at a time", !w.__posts.length);
    sent.answer(answer(w, { theme: "glass" })); sent = await post(w);
    ok("...and then the last one", sent.body.changes.theme === "obsidian" && looks(w) === "Calm Obsidian,obsidian,obsidian", [sent.body, looks(w)]);
    sent.answer(answer(w, { theme: "obsidian" })); await settle(w);
    ok("...which stays", !w.__posts.length && looks(w) === "Calm Obsidian,obsidian,obsidian", looks(w));
    pill(w, "glass"); (await post(w)).cut(); await settle(w); pill(w, "modern");
    ok("one that couldn't be saved doesn't stop the next", (await post(w)).body.changes.theme === "modern" && looks(w) === "Modern Light,modern,modern");
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== a new address ===== */
  {
    const w = load(), box = () => $(w, "#addressDialog").open, field = "#address-password"; await settle(w);
    type(w, "#f-display_name", "Maya R."); $(w, "#saveBtn").click();
    let sent = await post(w);
    ok("other settings need no password", !box() && !("password" in sent.body) && sent.body.changes.display_name === "Maya R.");
    sent.answer(answer(w, { display_name: "Maya R." })); await settle(w);
    type(w, "#f-email", ` ${API.saved.settings.email} `); $(w, "#saveBtn").click(); await nextTurn();
    ok("a new address asks for the password first", box() && !w.__posts.length && $(w, "#addressNew").textContent === API.saved.settings.email);
    submit(w, "#addressForm"); await nextTurn();
    ok("...an empty one isn't sent", box() && !w.__posts.length && $(w, '[data-error-for="email_password"]').textContent === "Enter your password.");
    $(w, "#addressCancel").click();
    ok("...cancel keeps what was typed", !box() && unsaved(w) && $(w, "#f-email").value.trim() === API.saved.settings.email);
    $(w, "#saveBtn").click(); type(w, field, "nope"); submit(w, "#addressForm");
    sent = await post(w);
    ok("...it goes along with the address", sent.body.password === "nope" && sent.body.changes.email === API.saved.settings.email, sent.body);
    sent.answer(API.wrong, 403); await settle(w);
    ok("a wrong one: the window stays open and says so", box() && $(w, '[data-error-for="email_password"]').textContent === "That’s not your password." && toasts(w).join() === "Setting saved.", toasts(w));
    type(w, field, "right"); submit(w, "#addressForm");
    (await post(w)).answer({ ...API.saved, settings: { ...API.saved.settings, display_name: "Maya R." } }); await settle(w);
    ok("the right one: saved, and the page shows the new address everywhere", !box() && !unsaved(w) && $(w, "#loggedInAs").textContent === API.saved.settings.email);
    ok("...and says what comes next", toasts(w).pop() === `Your address is ${API.saved.settings.email} now. Open the link we’ve sent there to confirm it.`, toasts(w));
    type(w, "#f-email", "taken@example.com"); $(w, "#saveBtn").click(); type(w, field, "right"); submit(w, "#addressForm");
    (await post(w)).answer({ error: "Some settings need attention.", fields: { email: "That email is already used by another account." } }, 400); await settle(w);
    ok("an address somebody else has: it says so at the field", !box() && $(w, '[data-error-for="email"]').textContent === "That email is already used by another account." && unsaved(w));
    ok("no script errors", !w.__errors.length, w.__errors);
  }
  {
    const w = load("google"); await settle(w);
    ok("without a password there is nothing to type, but a way to one", !$(w, "input#f-email") && /set a password first/.test($(w, '[data-row="email"]').textContent) && !!$(w, '[data-row="email"] a[href="/forgot-password"]') && $(w, "#passwordForm").hidden);
    ok("...and the page works", !w.__errors.length, w.__errors);
  }

  /* ===== the rest ===== */
  {
    const w = load(); await settle(w);
    type(w, "#pw-new", "éÀ٣ prüfung-lang");
    ok("the password check knows letters and digits of every alphabet, as the server does", $$(w, "#pwRules li").every(li => li.classList.contains("met")), $$(w, "#pwRules li.met").map(li => li.dataset.rule));
    type(w, "#pw-new", "Passwordé123");
    ok("...and an “é” is no symbol", $$(w, "#pwRules li:not(.met)").map(li => li.dataset.rule).join() === "symbol");
    ok("Google Calendar says when it was synced", $(w, "#gcalPill").textContent === "Connected" && /^Synced [A-Z][a-z]{2} \d+, \d+:\d\d (AM|PM)$/.test($(w, "#gcalDetail").textContent) && !$(w, "#gcalSync").hidden, $(w, "#gcalDetail").textContent);
    ok("the other calendars are listed, with what is wrong with them", $$(w, "#otherCalendars li").map(li => li.textContent).join() === "Canvas" + API.feed_error && $(w, "#otherCalendars li").classList.contains("is-off"), $(w, "#otherCalendars").textContent);
    ok("the use of the day", $(w, "#aiUsageText").textContent === "0 of 50 requests used today. You get new ones at midnight.");
    $(w, '[data-reset-section="ai"]').click();
    ok("restoring the defaults asks in a sentence", $(w, "#confirmTitle").textContent === "Restore the defaults for “Syllabix AI”?");
    $(w, "#confirmDialog").close("cancel");
    for (const [what, removed, says] of [["completed-tasks", 3, "3 tasks deleted."], ["achievements", 1, "1 badge deleted."], ["chat-history", 0, "There was nothing to delete."]]) {
      $(w, `[data-clear="${what}"]`).click(); $(w, "#confirmDialog").close("ok");
      const sent = await post(w); sent.answer({ success: true, removed }); await until(() => toasts(w).includes(says));
      ok(`cleared: “${says}”`, sent.url === "/api/settings/data/" + what && toasts(w).includes(says), toasts(w));
    }
    ok("no script errors", !w.__errors.length, w.__errors);
  }

  /* ===== a tab that has been logged out ===== */
  {
    const w = load(); await settle(w);
    type(w, "#f-display_name", "Maya R."); $(w, "#saveBtn").click();
    (await post(w)).answer({ error: "This page is out of date. Reload it, then try again.", code: "CSRF_FAILED" }, 403, { "X-Page-Outdated": "1" });
    await until(() => toasts(w).length > 1);
    const says = "You’ve logged out or in again since you opened this page. Reload it to go on.";
    ok("says what has happened, with a button that helps", toasts(w).includes(says) && $$(w, ".toast-action").map(b => b.textContent).join() === "Reload", toasts(w));
    ok("...and keeps what was typed", $(w, "#f-display_name").value === "Maya R." && unsaved(w));
    w.pass(60000);
    ok("...it stays until it is used", toasts(w).join() === says, toasts(w));
    $(w, "#saveBtn").click(); (await post(w)).answer({ error: "Again." }, 403, { "X-Page-Outdated": "1" }); await until(() => toasts(w).includes("Again."));
    ok("...and comes only once", toasts(w).filter(t => t === says).length === 1);
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})();
