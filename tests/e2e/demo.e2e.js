/* The guest demo in headless Chromium against a live Syllabix (tests/e2e/test_demo_browser.py), on a desktop, on a phone and without
 * JavaScript: with one click from the landing and the login page into a planner full of work, the banner on every page in all
 * four themes, and out again.
 *   node tests/e2e/demo.e2e.js <base-url> */
const { open, check, drain, settled, finish } = require("./lib");
const audit = require("./audit");
const base = process.argv[2];
setTimeout(() => { console.log("FAIL watchdog: the demo checks hung"); process.exit(2); }, 200000).unref();

const THEMES = ["obsidian", "modern", "glass", "midnight"];
const DESKTOP = { width: 1440, height: 900 }, PHONE = { width: 375, height: 812 };
const PAGES = ["/planner", "/dashboard", "/calendar", "/ai", "/focus", "/analytics", "/weekly-reset", "/docs", "/settings"];
const BANNER = "Demo Mode — changes reset automatically • Create a free account for your own tasks.";
const calm = "*, *::before, *::after { transition: none !important; animation: none !important; }";
const none = (name, list) => check(name, list.length === 0, list.slice(0, 4).join(" | "));
const wear = (page, theme) => page.evaluate(t => document.documentElement.setAttribute("data-theme", t), theme);
const bannerText = page => page.locator(".demo-bar p").evaluate(p => p.textContent.replace(/\s+/g, " ").trim());

/* From "/" or "/login" into the demo, with a double click, as impatient people do. */
async function enter(page, label, path) {
  await page.goto(base + path);
  const button = page.locator("form[data-demo] button");
  check(`${label}: ${path} offers the demo`, (await button.textContent()).trim() === "Try Live Demo (No Sign-Up)" && await button.isVisible());
  await button.evaluate(b => b.form.addEventListener("submit", () => sessionStorage.setItem("said", b.textContent.trim() + (b.disabled ? "" : " (and could be clicked again)"))));
  await Promise.all([page.waitForURL(base + "/planner"), button.dblclick()]);
  const said = await page.evaluate(() => sessionStorage.getItem("said"));
  check(`${label}: a click shows that something is happening, and counts once`, said === "Getting your demo ready…", said);
  await page.waitForSelector("#plList .pl-row");
  const rows = await page.locator("#plList .pl-row").count(), view = await page.locator('.pl-view[aria-selected="true"], .pl-view.is-active, .pl-view[aria-pressed="true"]').first().textContent();
  check(`${label}: and opens a week full of work`, rows >= 10 && /Next 7 days/.test(view), `${rows} rows in ${view.trim()}`);
  check(`${label}: with the banner on top`, await bannerText(page) === BANNER && (await page.locator(".demo-bar").boundingBox()).y === 0, await bannerText(page));
}

async function leave(page, label) {
  await Promise.all([page.waitForURL(base + "/"), page.click(".demo-bar button")]);
  check(`${label}: Exit Demo leads to the landing page`, (await page.locator("form[data-demo] button").textContent()).trim() === "Try Live Demo (No Sign-Up)");
  await page.goto(base + "/planner");
  check(`${label}: and nobody is signed in any more`, page.url() === base + "/login", page.url());
}

async function desktop() {
  const { page, problems, close } = await open(base, DESKTOP);
  await page.addInitScript(audit);
  for (const path of ["/", "/login"]) for (const theme of THEMES) {              // these two look the same whatever theme is stored
    await page.goto(base + path);
    await page.evaluate(t => localStorage.setItem("appTheme", t), theme);
    await page.reload();
    await settled(page);
    const bad = await page.evaluate(() => [...AUDIT.contrast(), ...AUDIT.layout()].filter(f => /Try Live Demo|look first/.test(f)));
    none(`${path} with "${theme}" stored: the button is readable`, bad);
  }
  await page.evaluate(() => localStorage.clear());
  await enter(page, "desktop", "/");

  for (const path of PAGES) {
    await page.goto(base + path);
    await page.addStyleTag({ content: calm });
    await settled(page);
    const bar = page.locator(".demo-bar"), exit = page.getByRole("button", { name: "Exit Demo" });
    check(`${path} has the banner`, await bannerText(page) === BANNER && await exit.isVisible());
    for (const theme of THEMES) {
      await wear(page, theme);
      const look = await bar.evaluate(el => ({ height: el.offsetHeight, y: el.getBoundingClientRect().y, back: getComputedStyle(el).backgroundColor }));
      none(`${path} in ${theme}: readable, nothing cut off`, [...await page.evaluate(() => [...AUDIT.contrast(), ...AUDIT.layout()]), ...(look.height > 48 || look.y !== 0 ? [JSON.stringify(look)] : [])]);
    }
  }

  await page.goto(base + "/planner");
  await page.addStyleTag({ content: calm });
  await settled(page);
  for (const theme of THEMES) {
    await wear(page, theme);
    await page.evaluate(() => AUDIT.rest());
    const met = new Set(), bad = [];
    for (let i = 0; i < 60 && met.size < 2; i++) {
      await page.keyboard.press("Tab");
      const problem = await page.evaluate(() => AUDIT.focus()), name = await page.evaluate(() => document.activeElement.closest(".demo-bar") && document.activeElement.textContent.trim());
      if (name) { met.add(name); if (problem) bad.push(problem); }
    }
    check(`${theme}: the keyboard reaches both, with a visible ring`, met.has("Create a free account") && met.has("Exit Demo") && !bad.length, [...met, ...bad].join(" | "));
  }

  await page.click("#themeBtn");                                                  // a guest can choose a theme, and keeps it
  await Promise.all([page.waitForResponse(r => r.url().endsWith("/api/settings") && r.ok()), page.click('[data-theme-choice="glass"]')]);
  await page.goto(base + "/calendar");
  await page.click("#inspectorToggle");
  await page.waitForSelector("#inspConnect section");
  check("the theme a guest picks stays", await page.evaluate(() => document.documentElement.dataset.theme) === "glass");
  check("the calendar says what needs an account", /with an account of your own/.test(await page.textContent("#inspConnect")) && !(await page.isVisible("#addCalendarBtn")) && await page.locator("[data-add]").count() === 0);
  await page.goto(base + "/settings");
  await page.fill("#settingsSearch", "password");
  check("the settings don't offer what a guest doesn't have", await page.isVisible("#searchEmpty") && await page.locator("#security, #integrations, #f-email, .danger-zone").count() === 0);

  await Promise.all([page.waitForURL(base + "/signup"), page.click(".demo-bar a")]);
  check("Create a free account opens the form", await page.isVisible('form[action="/signup"] #email') && /starts? with a fresh planner/.test(await page.textContent(".auth-sub")));
  await page.goto(base + "/login");
  check("and the demo is still there", (await page.locator("form[data-demo] button").textContent()).trim() === "Back to your demo");
  await Promise.all([page.waitForURL(base + "/planner"), page.click("form[data-demo] button")]);
  await leave(page, "desktop");
  none("desktop: a clean console", drain(problems));
  await close("demo-desktop");
}

async function phone() {
  const { page, problems, close } = await open(base, PHONE, { isMobile: true });
  await page.addInitScript(audit);
  await page.goto(base + "/");
  await settled(page);
  none("phone: the button fits on the landing page", await page.evaluate(() => [...AUDIT.layout(), ...AUDIT.touch()].filter(f => /Try Live Demo|wider/.test(f))));
  await enter(page, "phone", "/login");
  for (const path of PAGES) {
    await page.goto(base + path);
    await page.addStyleTag({ content: calm });
    await settled(page);
    const box = await page.getByRole("button", { name: "Exit Demo" }).boundingBox(), bar = await page.locator(".demo-bar").boundingBox();
    none(`phone: ${path} fits, with a small banner and a button for a thumb`, [...await page.evaluate(() => [...AUDIT.layout(), ...AUDIT.touch()]),
      ...(box.height < 36 || box.x + box.width > 375 || bar.height > 70 ? [JSON.stringify({ box, bar })] : [])]);
  }
  await leave(page, "phone");
  none("phone: a clean console", drain(problems));
  await close("demo-phone");
}

async function withoutScripts() {
  const { page, close } = await open(base, DESKTOP, { javaScriptEnabled: false });
  await page.goto(base + "/");
  await Promise.all([page.waitForURL(base + "/planner"), page.click("form[data-demo] button")]);
  check("without JavaScript: the demo opens, with its banner", (await page.locator(".demo-bar p").textContent()).replace(/\s+/g, " ").trim() === BANNER);
  await Promise.all([page.waitForURL(base + "/"), page.click(".demo-bar button")]);
  check("without JavaScript: and Exit Demo works", await page.locator("form[data-demo] button").isVisible());
  await close("demo-without-scripts");
}

(async () => {
  await Promise.all([desktop(), phone(), withoutScripts()]);
  finish();
})().catch(e => { console.log("FAIL crashed: " + (e.stack || e)); process.exit(1); });
