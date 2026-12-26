/* The dashboard and today's energy in headless Chromium against a live Syllabix (tests/e2e/test_energy_browser.py): five slim cards
 * in one row at any width, a side panel that waits until it is asked for, and one tap that plans the day.
 *   node tests/e2e/energy.e2e.js <base-url> <email> <password>
 * The student lives where it is noon and has three study blocks this afternoon: 15, 20 and 45 minutes. */
const { open, check, drain, settled, finish } = require("./lib");
const { fakeSpeech } = require("./jsdom/wait");
const [base, email, password] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: the day hung"); process.exit(2); }, 100000).unref();

(async () => {
  const { page, problems, close } = await open(base, { width: 1440, height: 900 });
  const study = () => page.locator(".day-panel:not([hidden]) .tl-event strong").evaluateAll(all => all.map(e => e.textContent).filter(t => t.startsWith("Study: ")).sort().join());
  const panel = () => page.getAttribute("#workspace", "data-inspector"), note = () => page.locator("#energyNote").innerText();
  const pick = async button => { await button; await page.waitForFunction(() => !document.querySelector("#energy").hasAttribute("aria-busy")); };
  const named = name => page.getByRole("button", { name }).first();
  const ALL = "Study: Essay,Study: Reading,Study: Vocabulary", LIGHT = "Study: Reading,Study: Vocabulary";
  await page.addInitScript({ content: `(${fakeSpeech})(window); window.SpeechRecognition = window.webkitSpeechRecognition;` });
  try {
    await page.goto(base + "/login");
    await page.fill("#email", email);
    await page.fill("#password", password);
    await Promise.all([page.waitForURL(/\/dashboard$/, { timeout: 20000 }), page.press("#password", "Enter")]);
    await settled(page);

    /* ---- closed, and the page has the room ---- */
    check("the side panel is closed, and a tab at the edge asks", (await panel()) === "closed" && await named("Energy today?").isVisible());
    check("there is one place for a new task: the bar", (await page.getByText("New task").count()) === 0 && await page.isVisible("#dictInput"));
    const wrong = [], days = [];
    for (const width of [1920, 1440, 1366, 1280, 1279, 1024, 900, 768, 640, 390, 320]) {
      await page.setViewportSize({ width, height: 900 });
      await page.waitForFunction(() => !document.getAnimations().some(a => a.playState === "running"));
      const seen = await page.evaluate(() => {
        const box = s => document.querySelector(s).getBoundingClientRect(), cards = [...document.querySelectorAll(".metric")].map(c => c.getBoundingClientRect()), nudge = box("#energyNudge");
        const cut = [...document.querySelectorAll(".metric, .metric-label, .metric-value, .nudge")].filter(e => e.checkVisibility() && e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).display !== "inline").map(e => `${e.className} "${e.textContent.trim().replace(/\s+/g, " ")}" ${e.scrollWidth} > ${e.clientWidth}`);
        /* the time of a card is never cut off, whatever it is, also in the wide font of a computer that doesn't get ours */
        const pair = document.querySelector(".metric-pair"), slim = document.querySelector(".metric-pair + .slim-only"), was = [pair.innerHTML, slim.innerHTML], times = [["0 min", "2 h", 0], ["45 min", "2 h", 45], ["1 h 45 min", "2 h 30 min", 105]];
        for (const font of ["", "DejaVu Sans"]) for (const [now, goal, minutes] of innerWidth < 360 ? times.slice(0, 2) : times) {
          document.querySelector(".metrics").style.fontFamily = font;
          pair.firstElementChild.innerHTML = now.replace(/ (h|min)/g, "<small> $1 </small>"); pair.lastElementChild.textContent = "of " + goal; slim.innerHTML = minutes + "<small> min</small>";
          const line = pair.getBoundingClientRect(), time = pair.firstElementChild.getBoundingClientRect(), rest = pair.lastElementChild.getBoundingClientRect(), card = pair.closest(".metric");
          const whole = pair.checkVisibility() ? time.right <= line.right + 1 && time.bottom <= line.bottom + 4 && (rest.top >= line.bottom - 1 || rest.right <= line.right + 1) : card.scrollWidth <= card.clientWidth + 1;
          if (!whole || card.offsetHeight > 80) cut.push(`${now} of ${goal} ${font}`);
        }
        document.querySelector(".metrics").style.fontFamily = ""; [pair.innerHTML, slim.innerHTML] = was;
        const covered = [".dictation", ".metrics", ".week", ".day-panels", ".section-head"].filter(s => { const b = box(s); return b.right > nudge.left && b.left < nudge.right && b.bottom > nudge.top && b.top < nudge.bottom; });
        const main = box(".ws-main"), row = box(".metrics"), aside = Math.abs((row.left - main.left) - (main.right - row.right));
        const input = document.querySelector("#dictInput"), line = document.querySelector("#dictLine"), before = box(".dictation").height;
        const type = text => { input.value = text; input.dispatchEvent(new Event("input")); return Math.abs(box(".dictation").height - before) + Math.max(0, line.scrollWidth - line.clientWidth); };
        const jump = type("Compare the two poems by Emily Dickinson next friday 11:59pm #english 1h30m p2 every fri") + type("");
        const week = box(".week"), last = [...document.querySelectorAll(".week-day")].map(d => Math.max(0, Math.min(1, (week.right - d.getBoundingClientRect().left) / d.offsetWidth))).filter(part => part > 0);
        return { shown: last.reduce((a, b) => a + b, 0), jump, cards: cards.length, rows: new Set(cards.map(c => Math.round(c.top))).size, height: cards[0].height, cut, covered, sideways: document.documentElement.scrollWidth - innerWidth, wide: row.width, aside };
      });
      if (width >= 768 ? seen.shown < 6.95 : width <= 480 && !(seen.shown % 1 > 0.25 && seen.shown % 1 < 0.75)) days.push(`${width}: ${seen.shown.toFixed(2)}`);
      if (seen.jump || seen.wide > 1200 || seen.aside > 2 || seen.cards !== 5 || seen.rows !== 1 || seen.height > 80 || seen.cut.length || seen.covered.length || seen.sideways > 0) wrong.push(width + ": " + JSON.stringify(seen));
    }
    check("five slim cards in one row, from a small phone to a big screen, in the middle of it, nothing lies on anything, and nothing jumps while somebody types", !wrong.length, wrong.join(" | "));
    check("all seven days are there from a tablet on, and on a phone half of one shows that there are more", !days.length, days.join(" | "));
    await page.click("#dictMic");
    await page.evaluate(() => window.__ears.hear("Compare the two poems by Emily Dickinson and write down what they have in common by Friday…"));
    const heard = await page.locator("#dictInput").evaluate(e => ({ end: Math.round(e.scrollLeft + e.clientWidth), all: e.scrollWidth, shown: e.clientWidth, dots: getComputedStyle(e).textOverflow, day: document.querySelector("#dictFacts").textContent }));
    check("on a small phone, what is spoken stays in sight, and what is understood", heard.all > heard.shown && heard.end >= heard.all - 1 && heard.dots === "clip" && !!heard.day, JSON.stringify(heard));
    await page.click("#dictMic");
    await page.fill("#dictInput", "");
    await page.setViewportSize({ width: 1440, height: 900 });

    /* ---- a low day, and back ---- */
    await page.evaluate(() => { window.samePage = true; });
    check("the afternoon has three study blocks", (await study()) === ALL, await study());
    await named("Energy today?").click();
    check("the tab opens the panel at the three levels", (await panel()) === "open" && await page.evaluate(() => document.activeElement.dataset.level === "low"));
    await pick(named(/^Low/).click());
    check("low: the essay moves to another day, and the page follows", (await study()) === LIGHT && await page.evaluate(() => window.samePage === true), await study());
    check("...it says what happened", /^Lighter now: 35 instead of 80 min\. “Essay” moved to (tomorrow|[A-Z]\w+day), \d+:\d\d [AP]M\.$/.test(await note()), await note());
    check("...and the advice agrees", /^Low energy/.test(await page.locator("#pacingText").innerText()));
    await pick(named("Undo").click());
    check("undo: the day is as it was", (await study()) === ALL && (await note()) === "Your day is as it was before.", await note());

    /* ---- by keyboard, and it lasts ---- */
    await page.locator('[data-level="low"]').focus();
    await pick(page.keyboard.press("Enter"));
    check("the keyboard can do it, too, and stays there", (await study()) === LIGHT && await page.evaluate(() => document.activeElement.dataset.level === "low" && document.activeElement.getAttribute("aria-pressed") === "true"));
    await page.click("#rebalanceBtn");
    await page.waitForFunction(() => document.querySelector("#rebalanceStatus.is-success, #rebalanceStatus.is-error"));
    check("Rebalance week plans the big task, but not into a low day", (await study()) === LIGHT && /is-success/.test(await page.getAttribute("#rebalanceStatus", "class")), await study());
    await page.reload();
    await settled(page);
    check("after a reload the panel is as the student left it, and so is the level", (await panel()) === "open" && (await page.getAttribute('[data-level="low"]', "aria-pressed")) === "true" && /^Lighter now/.test(await note()));
    await page.click("#inspectorClose");
    const small = await page.locator("#energyNudge").boundingBox();
    check("closed again, only a small battery is left at the edge", (await panel()) === "closed" && small.width <= 36 && small.height <= 60, JSON.stringify(small));
    check("...that a screen reader calls by its name", await named(/^Low energy · 35 min left today/).isVisible() && await page.evaluate(() => document.activeElement === document.body || document.activeElement.id === "inspectorToggle"));
    check("a clean console on the desktop", drain(problems).length === 0);

    /* ---- a phone ---- */
    await page.setViewportSize({ width: 390, height: 844 });
    await page.reload();
    await settled(page);
    const row = page.locator("#energyNudge");
    check("phone: the answer is a slim row above the cards", /Low energy · 35 min left today\s+Change/.test(await row.innerText()) && (await row.boundingBox()).height < 72 && (await panel()) === "closed", JSON.stringify(await row.boundingBox()));
    await row.click();
    check("phone: it opens the panel over the page", await page.isVisible("#scrim") && await page.locator('[data-level="low"]').evaluate(e => e === document.activeElement));
    await pick(named(/^High/).click());
    check("phone: high adds work to the day as it was planned", /^More today: 1\d\d instead of 80 min\. “Statistics” comes on top/.test(await note()), await note());
    await page.keyboard.press("Escape");
    check("phone: back on the page, the row says so", /High energy · [12] h( \d+ min)? left today/.test(await row.innerText()) && !(await page.isVisible("#scrim")), await row.innerText());
    const late = drain(problems);
    check("a clean console on the phone", late.length === 0, late.join(" | "));
  } catch (e) {
    check("the day went through without a crash", false, e.message);
  }
  await close("energy");
  finish();
})();
