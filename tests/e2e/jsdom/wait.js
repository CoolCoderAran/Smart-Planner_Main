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

module.exports = { nextTurn, until, trackRequests, settle };
