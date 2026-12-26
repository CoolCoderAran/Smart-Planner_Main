/* The pages that everybody can open, in headless Chromium (tests/e2e/test_public_browser.py): readable, nothing cut off, usable with a
 * thumb and with the keyboard; the sample on the landing page, the menu on phones and the newsletter form work.
 *   node tests/e2e/public.e2e.js <base-url> */
const { open, check, drain, settled, finish } = require("./lib");
const audit = require("./audit");
const base = process.argv[2];
setTimeout(() => { console.log("FAIL watchdog: the public pages hung"); process.exit(2); }, 150000).unref();

const SIZES = [["desktop", { width: 1440, height: 900 }], ["phone", { width: 390, height: 844 }], ["small phone", { width: 320, height: 640 }]];
const PAGES = ["/", "/about", "/privacy", "/terms", "/contact", "/login", "/signup", "/forgot-password"];
const HEADINGS = { "/": "#engine h2", "/about": "h1", "/privacy": "h1", "/terms": "h1" };
const calm = "*, *::before, *::after { transition: none !important; animation: none !important; } html { scroll-behavior: auto !important; }";
const none = (name, list) => check(name, list.length === 0, list.slice(0, 5).join(" | "));
const seen = (page, text) => page.getByText(text).first().isVisible();

async function sample(page, label) {
  const plan = () => page.locator("#demo").innerText(), rows = page.locator("#demo li.sp-row");
  await page.waitForFunction(() => document.querySelectorAll("#demo li.sp-row").length === 6 && /98%/.test(document.querySelector("#demo").innerText));
  check(`${label}: the sample plans a week by itself`, /CHANCE TO FINISH ON TIME/i.test(await plan()) && /5 tasks became 14 subtasks/.test(await plan()), await plan());
  await page.getByRole("button", { name: "Voice Brain-Dump" }).click();
  await page.waitForFunction(() => /94%/.test(document.querySelector("#demo").innerText));
  check(`${label}: ...and another one`, await rows.count() === 6 && /Practice until 6 PM daily/.test(await plan()), await plan());

  await page.getByRole("button", { name: "Keep tonight" }).click();
  await page.getByText("All right, it stays tonight.").waitFor();
  check(`${label}: "Keep tonight" does something`, !(await seen(page, "Move to Thu 1:10 PM")) && await seen(page, "11:30 PM to 1:00 AM"));
  await page.locator("article").getByRole("button", { name: "Undo" }).click();
  await page.getByRole("button", { name: "Move to Thu 1:10 PM" }).click();
  await page.getByText("Done. You can stop at 12:30").waitFor();
  check(`${label}: and so does moving it`, await seen(page, "Stats, last 30 min") && await seen(page, "Ends at 12:30 AM"));
}

async function newsletter(page, label) {
  const field = page.locator("#newsletter-email"), box = await field.boundingBox();
  check(`${label}: the newsletter field is one for a finger`, box.height >= 44 && box.width >= 180, JSON.stringify(box));
  const size = parseFloat(await field.evaluate(e => getComputedStyle(e).fontSize));
  if (label !== "desktop") check(`${label}: ...and iPhones don't zoom in on it`, size >= 16, size);
  await field.fill("not an address");
  await page.getByRole("button", { name: "Subscribe" }).click();
  await page.getByText("Enter a valid email address").waitFor();
  await field.fill(`public-${label.replace(" ", "-")}@e2e.test`);
  await page.getByRole("button", { name: "Subscribe" }).click();
  await page.getByText("on the list").waitFor();
  check(`${label}: somebody subscribes without leaving the page`, page.url() === base + "/", page.url());
}

async function menu(page, label) {
  const button = page.getByRole("button", { name: "Menu" }), list = page.locator("#mobile-menu");
  const state = async () => [await list.isVisible(), await button.getAttribute("aria-expanded")].join();
  const closed = await state();
  await button.click();
  check(`${label}: the menu opens`, closed === "false,false" && await state() === "true,true" && await list.getByText("How It Works").isVisible(), await state());
  await page.keyboard.press("Escape");
  check(`${label}: Escape closes it and goes back to its button`, await state() === "false,false" && await button.evaluate(b => b === document.activeElement), await state());
  await button.click();
  await page.locator("main").dispatchEvent("click");
  check(`${label}: a tap beside it closes it`, await state() === "false,false", await state());
}

/** Tab to a link that is just under the bar on top: the browser thinks it can be seen, unless the page says how much the bar covers. */
async function underTheBar(page, label) {
  await page.evaluate(() => AUDIT.rest());
  const link = await page.evaluate(() => {
    const all = [...document.querySelectorAll("main a[href], main button, footer a[href]")].filter(e => e.checkVisibility());
    const at = all.findIndex((e, i) => i > 2 && e.getBoundingClientRect().top + scrollY > 900);
    all[at - 1].focus({ preventScroll: true });
    scrollTo(0, all[at].getBoundingClientRect().top + scrollY - 15);
    return all[at].textContent.trim();
  });
  await page.keyboard.press("Tab");
  const at = await page.evaluate(() => [document.activeElement.textContent.trim(), AUDIT.focus()]);
  check(`${label}: the bar on top doesn't hide what the keyboard has reached`, at[0] === link && at[1] === "", JSON.stringify([link, ...at]));
}

async function keyboard(page, label) {
  await page.evaluate(() => AUDIT.rest());
  const bad = new Set(), met = new Set();
  for (let i = 0; i < 60; i++) {
    await page.keyboard.press("Tab");
    const problem = await page.evaluate(() => AUDIT.focus()), name = await page.evaluate(() => (document.activeElement.textContent || document.activeElement.name || "").trim().slice(0, 30));
    if (problem) bad.add(problem);
    met.add(name);
  }
  check(`${label}: the keyboard shows where it is`, met.size > 5 && !bad.size, [...bad].slice(0, 3).join(" | ") || [...met].join(" | "));
  await page.evaluate(() => { AUDIT.met = new Set(); });
  for (let i = 0; i < 60; i++) {                                                  // and back: now what comes next is above, where the bar is
    await page.keyboard.press("Shift+Tab");
    const problem = await page.evaluate(() => AUDIT.focus());
    if (problem) bad.add(problem);
  }
  none(`${label}: ...also on the way back`, [...bad]);
}

(async () => {
  await Promise.all(SIZES.map(async ([label, viewport]) => {
    const { page, problems, close } = await open(base, viewport, { isMobile: label !== "desktop" });
    await page.addInitScript(audit);
    for (const path of PAGES) {
      await page.goto(base + path);
      await page.addStyleTag({ content: calm });
      await settled(page);
      if (path === "/") await sample(page, label);
      none(`${label} ${path}: readable, nothing cut off`, await page.evaluate(() => [...AUDIT.contrast(), ...AUDIT.layout()]));
      if (label !== "desktop") none(`${label} ${path}: everything can be tapped`, await page.evaluate(() => AUDIT.touch()));
      const icons = await page.evaluate(() => [...document.querySelectorAll("svg use")].filter(u => !document.querySelector(u.getAttribute("href"))).map(u => u.getAttribute("href")));
      none(`${label} ${path}: no empty icon`, icons);
      if (label === "desktop") await keyboard(page, `${label} ${path}`);
      if (label === "desktop" && HEADINGS[path]) {
        const edges = await page.evaluate(heading => ["header a", heading, "footer a[href='/']"].map(s => Math.round(document.querySelector(s).getBoundingClientRect().left)), HEADINGS[path]);
        check(`${label} ${path}: header, text and footer start at the same edge`, new Set(edges).size === 1, edges.join());
      }
      if (["/about", "/privacy", "/terms"].includes(path)) await underTheBar(page, `${label} ${path}`);
      if (label !== "desktop" && ["/", "/privacy"].includes(path)) await menu(page, `${label} ${path}`);
      if (path === "/") await newsletter(page, label);
      none(`${label} ${path}: a clean console, and nobody else's server`, drain(problems));
    }
    await close("public-" + label.replace(" ", "-"));
  }));
  finish();
})().catch(e => { console.log("FAIL crashed: " + (e.stack || e)); process.exit(1); });
