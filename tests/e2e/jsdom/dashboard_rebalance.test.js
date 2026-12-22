/* Dashboard "Rebalance Week" button: the real dashboard.js in jsdom against real rendered pages and the
 * real recorded rebalance responses.   pytest tests/e2e -k jsdom   (needs: npm ci --prefix tests/e2e)        */
const { JSDOM, VirtualConsole } = require("jsdom");
const fs = require("fs"), path = require("path");
const S = path.join(__dirname, "..", "..", "..", "static") + "/";
/* Fixtures (real rendered pages + recorded API payloads) are written by tests/e2e/test_jsdom_suites.py. */
const OUT = (process.env.SYLLABIX_JSDOM_FIXTURES || path.join(__dirname, ".out")) + "/";
setTimeout(() => { console.log("WATCHDOG: hung"); process.exit(2); }, 30000).unref();
let pass = 0, fail = 0;
const ok = (n, c, x) => { c ? pass++ : fail++; console.log((c ? "PASS " : "FAIL ") + n + (!c && x !== undefined ? "  [" + x + "]" : "")); };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const strip = (html) => html.replace(/<script src="[^"]*"><\/script>/g, "");
const BEFORE = strip(fs.readFileSync(OUT + "rebal_before.html", "utf8"));
const AFTER = fs.readFileSync(OUT + "rebal_after.html", "utf8");
const API = JSON.parse(fs.readFileSync(OUT + "rebal_api.json", "utf8"));

function load(routes) {
  const errors = [];
  const vc = new VirtualConsole();
  vc.on("jsdomError", e => errors.push(e.message));
  vc.on("error", e => errors.push(String(e)));
  const dom = new JSDOM(BEFORE, { runScripts: "outside-only", url: "http://localhost/dashboard", pretendToBeVisual: true, virtualConsole: vc });
  const w = dom.window; w.__errors = errors; w.__calls = [];
  w.matchMedia = (q) => ({ matches: q.includes("min-width: 1280px"), addEventListener() {}, removeEventListener() {} });
  const json = (data, status = 200) => ({ ok: status < 400, status, json: async () => data, text: async () => JSON.stringify(data) });
  w.fetch = async (url, o = {}) => {
    const method = (o.method || "GET").toUpperCase(), p = url.split("?")[0];
    w.__calls.push({ method, url: p, body: o.body ? JSON.parse(o.body) : null, disabled: w.document.getElementById("rebalanceBtn").disabled });
    await sleep(5);
    const r = routes[`${method} ${p}`];
    if (r) return r(json);
    return json({ error: "unexpected " + method + " " + p }, 500);
  };
  w.eval(fs.readFileSync(S + "theme-boot.js", "utf8"));
  for (const f of ["theme.js", "prefs.js", "dashboard.js"]) w.eval(fs.readFileSync(S + f, "utf8"));
  return w;
}
const happy = {
  "POST /api/intelligence/rebalance": (j) => j(API.preview),
  "POST /api/intelligence/rebalance/apply": (j) => j(API.apply),
  "GET /dashboard": () => ({ ok: true, status: 200, text: async () => AFTER }),
};
const until = async (w, cond) => { for (let i = 0; i < 200 && !cond(); i++) await sleep(10); };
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
    await until(w, () => !btn.disabled);
    const seq = w.__calls.map(c => `${c.method} ${c.url}`);
    ok("calls the existing routes in order, then re-fetches the page", JSON.stringify(seq) === JSON.stringify(
      ["POST /api/intelligence/rebalance", "POST /api/intelligence/rebalance/apply", "GET /dashboard"]), seq);
    ok("preview asks for a 7-day horizon", w.__calls[0].body.horizon_days === 7);
    ok("apply sends the stored proposal + recommended option",
      w.__calls[1].body.proposal_id === API.preview.proposal_id && w.__calls[1].body.option === API.preview.best);
    ok("button stayed disabled for every request", w.__calls.every(c => c.disabled));
    ok("schedule refreshed with the saved study blocks", studyTitles(w).length === API.apply.created, studyTitles(w));
    ok("success status with the apply summary", status(w).classList.contains("is-success")
      && status(w).textContent.startsWith(API.apply.summary));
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
    btn.click(); await until(w, () => !btn.disabled);
    ok("429: error message shown", status(w).classList.contains("is-error") && /Too many rebalances/.test(status(w).textContent));
    ok("429: no apply, no refresh", w.__calls.length === 1);
    ok("429: no script errors", w.__errors.length === 0, w.__errors);
  }
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance/apply": (j) => j({ error: "stale", code: "PLAN_STALE" }, 409) });
    const btn = w.document.getElementById("rebalanceBtn");
    btn.click(); await until(w, () => !btn.disabled);
    ok("stale plan: tells the student to try again", status(w).classList.contains("is-error") && /Press Rebalance Week again/.test(status(w).textContent));
  }
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance": () => Promise.reject(new TypeError("Failed to fetch")) });
    const btn = w.document.getElementById("rebalanceBtn");
    btn.click(); await until(w, () => !btn.disabled);
    ok("network failure: error shown, button re-enabled", status(w).classList.contains("is-error") && !btn.disabled);
  }

  /* ===== nothing to plan ===== */
  {
    const w = load({ ...happy, "POST /api/intelligence/rebalance": (j) => j({ success: true, empty: true, message: "No open tasks need study time right now." }) });
    const btn = w.document.getElementById("rebalanceBtn");
    btn.click(); await until(w, () => !btn.disabled);
    ok("empty plan: friendly message, no apply", status(w).textContent === "No open tasks need study time right now." && w.__calls.length === 1);
  }

  /* ===== another module can still take over via the event hook ===== */
  {
    const w = load(happy);
    w.document.addEventListener("sp:rebalance-week", e => e.preventDefault());
    w.document.getElementById("rebalanceBtn").click(); await sleep(30);
    ok("preventDefault() on sp:rebalance-week skips the built-in run", w.__calls.length === 0);
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})();
