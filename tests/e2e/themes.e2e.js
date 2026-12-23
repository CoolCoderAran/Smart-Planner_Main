/* Theme x viewport smoke (tests/e2e/test_theme_matrix.py): every page of the app in all 4 themes at desktop
 * (1440x900) and mobile (390x844): the theme is applied, nothing overflows horizontally, and the console
 * stays clean.   node tests/e2e/themes.e2e.js <base-url> <email> <password>                               */
const { open, check, drain, api, overflowX, settled, finish } = require("./lib");
const [base, email, password] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: the theme matrix hung"); process.exit(2); }, 300000).unref();

const THEMES = ["obsidian", "modern", "glass", "midnight"];
const VIEWPORTS = [["desktop", { width: 1440, height: 900 }, false], ["mobile", { width: 390, height: 844 }, true]];
const PAGES = ["/dashboard", "/planner", "/calendar", "/focus", "/ai", "/analytics", "/settings"];

(async () => {
  for (const [label, viewport, isMobile] of VIEWPORTS) {
    const { page, problems, close } = await open(base, viewport, { isMobile });
    try {
      await page.goto(base + "/login");
      await page.fill("#email", email);
      await page.fill("#password", password);
      await Promise.all([page.waitForURL(/\/dashboard$/, { timeout: 20000 }), page.press("#password", "Enter")]);
      drain(problems);
      for (const theme of THEMES) {
        await page.goto(base + "/dashboard");
        drain(problems);
        const saved = await api(page, "POST", "/api/settings", { changes: { theme } });
        check(`${theme} ${label}: theme saved`, saved.status === 200 && saved.data.settings.theme === theme, JSON.stringify(saved));
        for (const path of PAGES) {
          const name = `${theme} ${label} ${path}`;
          const resp = await page.goto(base + path, { waitUntil: "load" });
          await settled(page);
          check(`${name}: renders`, resp.status() === 200, resp.status());
          check(`${name}: theme applied`, (await page.getAttribute("html", "data-theme")) === theme);
          const over = await overflowX(page);
          check(`${name}: no horizontal overflow`, over <= 1, `${over}px wider than the viewport`);
          const p = drain(problems);
          check(`${name}: zero console errors`, p.length === 0, p.join(" | "));
        }
      }
    } catch (err) {
      check(`${label}: matrix ran to the end`, false, err.stack || err);
    } finally {
      await close(`themes-${label}`);
    }
  }
  finish();
})();
