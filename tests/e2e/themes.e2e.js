/* Theme x viewport smoke (tests/e2e/test_theme_matrix.py): every page of the app in all 4 themes at desktop
 * (1440x900) and mobile (390x844): the theme is applied, nothing overflows horizontally, and the console
 * stays clean. The pages for a forgotten password look the same in every theme, but have to work in all of them.
 *     node tests/e2e/themes.e2e.js <base-url> <email> <password> <path of a reset link>                    */
const { open, check, drain, api, overflowX, settled, finish } = require("./lib");
const [base, email, password, resetPath] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: the theme matrix hung"); process.exit(2); }, 300000).unref();

const THEMES = ["obsidian", "modern", "glass", "midnight"];
const VIEWPORTS = [["desktop", { width: 1440, height: 900 }, false], ["mobile", { width: 390, height: 844 }, true]];
const PAGES = ["/dashboard", "/planner", "/calendar", "/focus", "/ai", "/analytics", "/settings", "/docs", "/weekly-reset"];
const SIGNED_OUT = { "/forgot-password": "/forgot-password", "/reset-password": resetPath };

/** The two-coloured dots of the theme picker that aren't round. Eight times as big, the ring around a dot has to go on with the
 *  colour that is beside it. (Under a see-through ring the pattern used to start again with the colours swapped: a square, it seemed.) */
async function squarish(page) {
  const found = [];
  await page.click("#themeBtn");
  for (const dot of await page.locator("#themePill .swatch").all()) {
    await dot.evaluate(e => { e.style.zoom = 8; });
    const picture = (await dot.screenshot({ animations: "disabled" })).toString("base64");
    await dot.evaluate(e => { e.style.zoom = ""; });
    const swapped = await page.evaluate(async picture => {
      const image = await createImageBitmap(await (await fetch("data:image/png;base64," + picture)).blob());
      const canvas = new OffscreenCanvas(image.width, image.height).getContext("2d");
      canvas.drawImage(image, 0, 0);
      const at = (x, y) => canvas.getImageData(Math.round(x * image.width), Math.round(y * image.height), 1, 1).data;
      const far = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
      const upper = at(0.3, 0.3), lower = at(0.7, 0.7);                            // the two halves; then the ring on opposite sides
      return [[at(0.03, 0.5), at(0.97, 0.5)], [at(0.5, 0.03), at(0.5, 0.97)]].some(([a, b]) => far(a, upper) > far(b, upper) + 2 || far(b, lower) > far(a, lower) + 2);
    }, picture);
    if (swapped) found.push(await dot.getAttribute("class"));
  }
  await page.keyboard.press("Escape");
  return found;
}

(async () => {
  for (const [label, viewport, isMobile] of VIEWPORTS) {
    const { page, problems, close } = await open(base, viewport, { isMobile });
    try {
      await page.goto(base + "/login");
      await page.fill("#email", email);
      await page.fill("#password", password);
      await Promise.all([page.waitForURL(/\/dashboard$/, { timeout: 20000 }), page.press("#password", "Enter")]);
      await page.goto(base + "/settings#data");
      const top = () => page.evaluate(() => Math.round(document.querySelector("#data").getBoundingClientRect().top));
      const first = await top();
      check(`${label}: a link to a section of Settings opens there at once, below the bar`, first > 60 && first < 160 && Math.abs(first - await top()) < 3, first);
      drain(problems);
      for (const theme of THEMES) {
        await page.goto(base + "/dashboard");
        drain(problems);
        const saved = await api(page, "POST", "/api/settings", { changes: { theme } });
        check(`${theme} ${label}: theme saved`, saved.status === 200 && saved.data.settings.theme === theme, JSON.stringify(saved));
        for (const path of [...PAGES, ...Object.keys(SIGNED_OUT)]) {
          const name = `${theme} ${label} ${path}`;
          const resp = await page.goto(base + (SIGNED_OUT[path] || path), { waitUntil: "load" });
          await settled(page);
          check(`${name}: renders`, resp.status() === 200, resp.status());
          if (path in SIGNED_OUT) check(`${name}: shows its form`, await page.locator("form button[type=submit]").isVisible());
          else check(`${name}: theme applied`, (await page.getAttribute("html", "data-theme")) === theme);
          const over = await overflowX(page);
          check(`${name}: no horizontal overflow`, over <= 1, `${over}px wider than the viewport`);
          const p = drain(problems);
          check(`${name}: zero console errors`, p.length === 0, p.join(" | "));
          if (path === "/focus") {
            const cut = await page.evaluate(() => [...document.querySelectorAll(".fx-qlabel")].filter(e => e.scrollWidth > e.clientWidth).map(e => e.textContent));
            check(`${name}: when a task is up can be read to the end`, await page.locator(".fx-qlabel").count() > 2 && !cut.length, cut.join(" | "));
          }
          if (path === "/dashboard") { const odd = await squarish(page); check(`${theme} ${label}: the dots in the theme picker are round`, !odd.length, odd.join(", ")); }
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
