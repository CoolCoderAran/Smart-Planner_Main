/* Shared Playwright harness for the e2e scripts (run by tests/e2e/test_*.py against a live server).
 *
 * Hermetic: the pages load Alpine.js, Lucide and Google Fonts from CDNs; those requests are served
 * from pinned local copies (tests/e2e/package.json) and every other external request is blocked
 * and reported, so a run never depends on the network.
 *
 * Output protocol (parsed by tests/support/node.py): one "PASS name" / "FAIL name  [detail]" line per
 * check; exit code 1 if anything failed.
 *
 * After a failure, tests/e2e/.out/ has a picture of the page. With E2E_TRACE=1 also a recording of every
 * step before it: npx playwright show-trace tests/e2e/.out/<name>.zip */
const path = require("path");
const { chromium } = require("playwright");

const LOCAL = [
  [/cdn\.jsdelivr\.net\/npm\/alpinejs@[\d.]+\/dist\/cdn\.min\.js/, require.resolve("alpinejs/dist/cdn.min.js"), "application/javascript"],
  [/unpkg\.com\/lucide@[\d.]+\/dist\/umd\/lucide\.min\.js/, require.resolve("lucide/dist/umd/lucide.min.js"), "application/javascript"],
];

let pass = 0, fail = 0;
function check(name, ok, detail) {
  ok ? pass++ : fail++;
  console.log((ok ? "PASS " : "FAIL ") + name + (!ok && detail !== undefined ? "  [" + String(detail).replace(/\s+/g, " ").slice(0, 400) + "]" : ""));
  return ok;
}

async function open(base, viewport, { isMobile = false, javaScriptEnabled = true, args = [] } = {}) {
  const browser = await chromium.launch({ args });
  const context = await browser.newContext({ viewport, isMobile, hasTouch: isMobile, javaScriptEnabled, deviceScaleFactor: 1,
                                             timezoneId: "America/New_York", locale: "en-US" });
  const problems = [];
  await context.route(/^https?:\/\//, async route => {
    const url = route.request().url();
    if (url.startsWith(base)) return route.continue();
    const local = LOCAL.find(([re]) => re.test(url));
    if (local) return route.fulfill({ path: local[1], contentType: local[2] });
    if (/fonts\.(googleapis|gstatic)\.com/.test(url)) return route.fulfill({ status: 200, contentType: "text/css", body: "" });
    problems.push("unexpected external request: " + url);
    return route.abort();
  });
  const page = await context.newPage();
  page.on("console", m => { if (m.type() === "error") problems.push("console error: " + m.text()); });
  page.on("pageerror", e => problems.push("page error: " + e.message));
  page.on("response", r => { if (r.url().startsWith(base) && r.status() >= 500) problems.push(`HTTP ${r.status()} ${r.url()}`); });
  page.on("dialog", d => d.accept());
  const tracing = process.env.E2E_TRACE === "1", failedBefore = fail;
  if (tracing) await context.tracing.start({ screenshots: true, snapshots: true });
  async function close(name) {
    const file = path.join(__dirname, ".out", name), failed = fail > failedBefore;
    if (failed) await page.screenshot({ path: file + ".png", fullPage: true }).catch(e => console.log("no picture: " + e));
    if (tracing) await context.tracing.stop(failed ? { path: file + ".zip" } : {});
    await browser.close();
  }
  return { page, problems, close };
}

/** Problems collected since the last call (and clears them). */
function drain(problems) {
  const out = problems.splice(0, problems.length);
  return out;
}

/** No network in flight and two frames painted: late renders (charts, lists) have landed. */
async function settled(page) {
  await page.waitForLoadState("networkidle").catch(() => null);
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
}

async function api(page, method, url, body) {
  return page.evaluate(async ({ method, url, body }) => {
    const token = (document.querySelector('meta[name="csrf-token"]') || {}).content
               || (document.querySelector('input[name="csrf_token"]') || {}).value || "";
    const r = await fetch(url, { method, headers: { "Content-Type": "application/json", "X-CSRF-Token": token,
                                                    "X-Requested-With": "XMLHttpRequest" },
                                 body: body === undefined ? undefined : JSON.stringify(body) });
    let data = null;
    try { data = await r.json(); } catch (e) { /* not JSON */ }
    return { status: r.status, data };
  }, { method, url, body });
}

async function overflowX(page) {
  return page.evaluate(() => {
    const w = window.innerWidth;
    return Math.max(document.documentElement.scrollWidth, document.body ? document.body.scrollWidth : 0) - w;
  });
}

function finish() {
  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
}

module.exports = { open, check, drain, api, overflowX, settled, finish };
