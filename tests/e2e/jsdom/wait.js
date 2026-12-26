/* Condition waits for the jsdom suites, in place of fixed sleeps.
 *
 * The suites' fake fetch answers at once, so whatever the page does with an answer runs as promise callbacks.
 * One macrotask turn after those callbacks, the page has finished reacting. Anything the page itself
 * schedules on a timer (a reload, a delayed tour start) is waited for by its visible result instead. */

/** One macrotask turn: every promise callback queued so far has run. */
const nextTurn = () => new Promise(resolve => setTimeout(resolve, 0));

/** Resolves true as soon as cond() holds, checked once per macrotask turn for up to `ms`. On timeout it
 *  resolves false and the assertion that follows reports the failure under its own name. */
async function until(cond, ms = 3000) {
  const end = Date.now() + ms;
  for (;;) {
    let met = false;
    try { met = cond(); } catch (e) { met = false; }
    if (met) return true;
    if (Date.now() > end) return false;
    await nextTurn();
  }
}

/** Wrap a fake fetch so the page's open requests are counted on ``w.__inflight``. The wrapped fetch still
 *  runs synchronously up to its first await, so a call is recorded the moment the page makes it. */
function trackRequests(w, fetchImpl) {
  w.__inflight = 0;
  return function (...args) {
    w.__inflight++;
    let answer;
    try { answer = Promise.resolve(fetchImpl.apply(this, args)); } catch (e) { answer = Promise.reject(e); }
    const done = () => { w.__inflight--; };
    answer.then(done, done);
    return answer;
  };
}

/** Wait until every request the page has made is answered and handled. It first lets one turn pass, so a
 *  request the page makes after its own awaits is counted before the check. */
async function settle(w, ms = 3000) {
  await nextTurn();
  return until(() => w.__inflight === 0, ms);
}

/** A server that answers what the page loads at once, but every change only when the test says so: each one waits in
 *  ``w.__posts`` for ``answer(data, status, headers)`` or ``cut()`` (no connection). ``get(path)`` gives the data that is loaded, as
 *  it is when the page asks. With ``w.__delay = true`` that waits as well, for ``w.__release(how many)``. */
function heldPosts(w, get) {
  const waiting = [];
  const reply = (data, status = 200, headers = {}) => ({ ok: status < 400, status, headers: { get: name => headers[name] || null }, json: async () => data, text: async () => data });
  w.__posts = []; w.__loading = 0; w.__delay = false;
  w.__release = (n) => { if (n === undefined) w.__delay = false; waiting.splice(0, n === undefined ? waiting.length : n).forEach(go => go()); };
  w.fetch = (url, o = {}) => {
    w.__kept = o.keepalive;                                         // (the browser finishes such a request after the page has gone)
    if ((o.method || "GET").toUpperCase() !== "GET") return new Promise((resolve, reject) => w.__posts.push({
      url, body: o.body ? JSON.parse(o.body) : null, csrf: o.headers["X-CSRF-Token"],
      answer: (...what) => resolve(reply(...what)), cut: () => reject(new TypeError("Failed to fetch")) }));
    const data = get(url.split("?")[0]);
    w.__loading++;
    return (w.__delay ? new Promise(go => waiting.push(go)) : Promise.resolve()).then(() => { w.__loading--; return reply(data); });
  };
}

/** The page's own long timers (a second and more) run when ``w.pass(ms)`` says that so much time has passed. */
function pageClock(w) {
  const start = w.setTimeout.bind(w), stop = w.clearTimeout.bind(w), timers = new Map();
  let now = 0, last = 1e9;
  w.setTimeout = (run, ms = 0, ...args) => {
    if (ms < 1000) return start(run, ms, ...args);
    timers.set(++last, { at: now + ms, run });
    return last;
  };
  w.clearTimeout = (id) => { if (!timers.delete(id)) stop(id); };
  w.pass = (ms) => {
    now += ms;
    for (const [id, t] of [...timers]) if (t.at <= now && timers.delete(id)) t.run();
  };
}

/** The browser's speech recognition, which jsdom doesn't have. ``w.__ears`` is the one the page has made last. ``hear(...)`` tells
 *  the page all it has recognised so far, in the pieces browsers cut it into; one that ends in "…" may still change. As in real
 *  browsers, words can arrive after stop(), and one more event can be on its way when abort() is called. */
function fakeSpeech(w) {
  w.webkitSpeechRecognition = class {
    constructor() { w.__ears = this; this.calls = []; }
    start() { this.calls.push("start"); if (w.__noStart) throw new Error("no microphone here"); }
    stop() { this.calls.push("stop"); }
    abort() { this.calls.push("abort"); w.setTimeout(() => this.end("aborted"), 0); }
    hear(...pieces) {
      if (this.onresult) this.onresult({ results: pieces.map(said =>
        Object.assign([{ transcript: said.replace("…", ""), confidence: 0.9 }], { isFinal: !said.endsWith("…") })) });
    }
    end(error) { if (error && this.onerror) this.onerror({ error }); if (this.onend) this.onend(); }
  };
}

module.exports = { nextTurn, until, trackRequests, settle, heldPosts, pageClock, fakeSpeech };
