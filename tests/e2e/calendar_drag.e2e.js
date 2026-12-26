/* Dragging events to another time in headless Chromium against a live Syllabix (tests/e2e/test_calendar_drag.py): with the mouse and
 * with a finger, onto free time and onto time that isn't free.
 *   node tests/e2e/calendar_drag.e2e.js <base-url> <email> <password>
 * Next week has, by day: Tue study block 10-11 · Wed Biology 10-11, and 14-15 in a hidden calendar · Thu school event 10-11 that can't be
 * changed, homework due at 15 · Fri a night shift 22-6. */
const { open, check, drain, api, settled, finish } = require("./lib");
const [base, email, password] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: the calendar hung"); process.exit(2); }, 100000).unref();
const HOUR = 56, TUE = 2, WED = 3, THU = 4, FRI = 5, SAT = 6;

async function calendar(viewport, options) {
  const opened = await open(base, viewport, options), { page } = opened;
  await page.goto(base + "/login");
  await page.fill("#email", email);
  await page.fill("#password", password);
  await Promise.all([page.waitForURL(/\/dashboard$/, { timeout: 20000 }), page.press("#password", "Enter")]);
  const block = title => page.locator(".wk-col .ev", { hasText: title }).first();
  const nextWeek = async () => { await page.goto(base + "/calendar"); await page.click("#calNext"); await block("Study: Essay").waitFor(); };
  await nextWeek();
  const days = await page.locator(".wk-col").evaluateAll(all => all.map(c => c.dataset.day));
  /** Where a time of a day is on the screen, once it is in sight. */
  const spot = async (day, hour) => page.evaluate(([day, hour, px]) => {
    const col = document.querySelectorAll(".wk-col")[day], r = col.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + hour * px };
  }, [day, hour, HOUR]);
  const scrollTo = hour => page.evaluate(top => { document.querySelector("#calView").scrollTop = top; }, hour * HOUR);
  /** "2 14:00" for an event on Tuesday at 2 PM, by where it is drawn. */
  const at = title => page.evaluate(([title, px]) => {
    const e = [...document.querySelectorAll(".wk-col .ev")].find(e => e.textContent.includes(title)), minutes = Math.round(parseFloat(e.style.top) / px * 60);
    return [...document.querySelectorAll(".wk-col")].indexOf(e.closest(".wk-col")) + " " + String(Math.floor(minutes / 60)).padStart(2, "0") + ":" + String(minutes % 60).padStart(2, "0");
  }, [title, HOUR]);
  const toast = () => page.locator(".toast:not(.leaving) .toast-text").last().innerText({ timeout: 3000 }).catch(() => "");
  const ghost = () => page.locator(".wk-ghost").evaluateAll(all => all.map(g => (g.classList.contains("is-taken") ? "taken " : "") + g.textContent).join());
  const saved = () => page.waitForResponse(r => /events\/update\//.test(r.url()), { timeout: 10000 });
  return { ...opened, days, block, nextWeek, saved, spot, scrollTo, at, toast, ghost };
}

(async () => {
  let name = "calendar_drag", close = async () => {};
  try {
    const c = await calendar({ width: 1440, height: 900 }), { page, problems, days } = c;
    close = c.close;
    const sent = [];
    page.on("request", r => { if (/events\/update\//.test(r.url())) sent.push(r.postDataJSON()); });
    const step = async (day, hour) => { const p = await c.spot(day, hour); await page.mouse.move(p.x, p.y, { steps: 6 }); };
    const drag = async (from, to) => { await page.mouse.move(...Object.values(await c.spot(...from))); await page.mouse.down(); await step(...to); };
    await c.scrollTo(8);

    /* ---- onto free time ---- */
    let answer; const held = new Promise(r => { answer = r; });
    await page.route(/events\/update\//, async route => { await held; await route.continue(); }, { times: 1 });
    await drag([TUE, 10.5], [WED, 12.5]);
    check("the new time is shown under the mouse", (await c.ghost()) === "12:00 PM – 1:00 PM", await c.ghost());
    await Promise.all([page.waitForResponse(/calendar\/feed/), page.evaluate(() => window.SPCal.go(0))]); await settled(page);
    check("...also when the calendar is loaded again meanwhile", (await c.ghost()) === "12:00 PM – 1:00 PM", await c.ghost());
    check("...and the old place stays visible, but pale", await c.block("Study: Essay").evaluate(e => e.classList.contains("is-held")));
    await page.mouse.up();
    check("let go, it is there at once, before the server has answered", (await c.at("Study: Essay")) === "3 12:00" && !(await c.ghost()), await c.at("Study: Essay"));
    check("...and it says so", (await c.toast()) === "Moved “Study: Essay” to Wed 12:00 PM.", await c.toast());
    check("no editor opens", !(await page.isVisible("#eventModal")));
    let saved = c.saved(); answer(); await saved;
    check("only the times are sent, and what the server needs to know it by", JSON.stringify(sent) === JSON.stringify([{ title: "Study: Essay", start_time: days[WED] + "T12:00", end_time: days[WED] + "T13:00" }]), JSON.stringify(sent));
    const planned = async () => (await api(page, "GET", "/planner/view")).data.tasks.find(t => t.title === "Essay").next_block;
    check("the Planner knows the new time", (await planned()).start.startsWith(days[WED] + "T12:00"), JSON.stringify(await planned()));

    /* ---- and back ---- */
    saved = c.saved();
    await page.locator(".toast-action", { hasText: "Undo" }).last().click();
    check("Undo puts it back at once", (await c.at("Study: Essay")) === "2 10:00", await c.at("Study: Essay"));
    await saved;
    check("...on the server too", (await planned()).start.startsWith(days[TUE] + "T10:00"));
    await c.nextWeek(); await c.scrollTo(8);
    check("...and it is still so after a reload", (await c.at("Study: Essay")) === "2 10:00", await c.at("Study: Essay"));

    /* ---- time that isn't free ---- */
    sent.length = 0;
    await drag([TUE, 10.5], [WED, 11]);
    check("where something else is, the preview says so", (await c.ghost()) === "taken Not free: 10:30 AM – 11:30 AM", await c.ghost());
    await page.mouse.up();
    check("...and it stays where it was, with the reason", (await c.at("Study: Essay")) === "2 10:00" && (await c.toast()) === "“Study: Essay” stays where it was: “Biology” is at that time.", await c.toast());
    await drag([TUE, 10.5], [WED, 11.5]);
    check("right after it is free", (await c.ghost()) === "11:00 AM – 12:00 PM", await c.ghost());
    await page.keyboard.press("Escape");
    check("Esc puts it back", !(await c.ghost()) && (await c.at("Study: Essay")) === "2 10:00");
    await page.mouse.up();
    await drag([TUE, 10.5], [WED, 14.5]);
    check("a hidden calendar is not in the way", (await c.ghost()) === "2:00 PM – 3:00 PM", await c.ghost());
    await page.keyboard.press("Escape"); await page.mouse.up();
    await drag([TUE, 10.5], [TUE, 10.61]);
    check("a few pixels are no new time", (await c.ghost()) === "10:00 AM – 11:00 AM", await c.ghost());
    await page.mouse.up(); await settled(page);
    check("nothing of that was sent", !sent.length && !(await page.isVisible("#eventModal")), JSON.stringify(sent));

    /* ---- what stays put, and clicks ---- */
    for (const [title, hour] of [["School trip", 10.5], ["Homework", 14.75]]) {
      await drag([THU, hour], [FRI, 12.5]);
      check(`${title} can't be dragged`, !(await c.ghost()));
      await page.mouse.up();
    }
    await c.block("Study: Essay").hover();
    await page.mouse.down(); await page.mouse.move(...Object.values(await c.spot(TUE, 10.5)).map(v => v + 3)); await page.mouse.up();
    check("a click still opens the event, also with an unsteady hand", await page.isVisible("#eventModal") && (await page.inputValue("#evTitle")) === "Study: Essay" && (await page.inputValue("#evStart")) === "10:00");
    await page.keyboard.press("Escape");

    /* ---- over midnight, and to the edge ---- */
    await page.waitForFunction(() => !document.querySelector(".toast"));         // they are where the night is
    await c.scrollTo(24);
    await drag([FRI, 22.5], [THU, 21.5]);
    check("a night keeps its length", (await c.ghost()) === "9:00 PM – 5:00 AM", await c.ghost());
    saved = c.saved(); await page.mouse.up(); await saved;
    check("...and is there on both days", sent.length === 1 && sent[0].start_time === days[THU] + "T21:00" && sent[0].end_time === days[FRI] + "T05:00", JSON.stringify(sent));
    await c.scrollTo(8);
    await page.mouse.move(...Object.values(await c.spot(TUE, 10.5))); await page.mouse.down();
    const box = await page.locator("#calView").boundingBox(), low = (await c.spot(TUE, 0)).x;
    await page.mouse.move(low, box.y + box.height - 10, { steps: 6 });
    check("at the edge the day goes on", await page.waitForFunction(() => { const v = document.querySelector("#calView"); return v.scrollTop + v.clientHeight >= v.scrollHeight - 2; }, null, { timeout: 8000 }).then(() => true, () => false));
    check("...and the block never leaves its day", /^10:\d\d PM – |^11:\d\d PM – /.test(await c.ghost()), await c.ghost());
    await page.keyboard.press("Escape"); await page.mouse.up();
    drain(problems).forEach(p => check("no problems on the way", false, p));

    /* ---- refused ---- */
    await c.scrollTo(8);
    await page.route(/events\/update\//, route => route.fulfill({ status: 409, contentType: "application/json", body: '{"error":"Not now."}' }), { times: 1 });
    await drag([TUE, 10.5], [TUE, 13.5]);
    await page.mouse.up();
    await page.waitForSelector(".toast.error");
    check("refused: it is back, with the reason", (await c.at("Study: Essay")) === "2 10:00" && (await c.toast()) === "Couldn’t move “Study: Essay”: Not now.", await c.toast());
    drain(problems);                                                            // the browser logs that 409
    await close("calendar_drag");

    /* ---- with a finger ---- */
    name = "calendar_drag_phone";
    const m = await calendar({ width: 390, height: 760 }, { isMobile: true });
    close = m.close;
    const cdp = await m.page.context().newCDPSession(m.page);
    const touch = (type, p) => cdp.send("Input.dispatchTouchEvent", { type, touchPoints: p ? [p] : [] });
    await m.scrollTo(8); await m.block("Study: Essay").scrollIntoViewIfNeeded(); await m.scrollTo(8);
    const scrolled = () => m.page.evaluate(() => document.querySelector("#calView").scrollTop);
    let p = await m.spot(TUE, 10.5), before = await scrolled();
    await touch("touchStart", p);
    for (let i = 1; i <= 8; i++) await touch("touchMove", { x: p.x, y: p.y - i * 12 });
    await touch("touchEnd");
    await m.page.waitForFunction(from => document.querySelector("#calView").scrollTop > from + 30, before, { timeout: 5000 }).catch(() => null);
    check("a finger that swipes scrolls the day and moves nothing", (await scrolled()) > before + 30 && !(await m.ghost()) && (await m.at("Study: Essay")) === "2 10:00" && !(await m.toast()), (await scrolled()) + " " + before);
    await m.scrollTo(8); p = await m.spot(TUE, 10.5); before = await scrolled();
    await touch("touchStart", p);
    await m.page.waitForSelector(".wk-ghost", { timeout: 3000 });
    for (let i = 1; i <= 8; i++) await touch("touchMove", { x: p.x, y: p.y + i * HOUR * 2 / 8 });
    check("held for a moment, it goes along, and the day stands still", (await m.ghost()) === "12:00 PM – 1:00 PM" && (await scrolled()) === before, await m.ghost());
    saved = m.saved(); await touch("touchEnd");
    check("...and lands", (await m.at("Study: Essay")) === "2 12:00" && /^Moved “Study: Essay” to Tue 12:00 PM/.test(await m.toast()) && !(await m.page.isVisible("#eventModal")), await m.at("Study: Essay"));
    await saved;
    drain(m.problems).forEach(x => check("no problems on the phone", false, x));
  } catch (err) {
    check("the calendar ran to the end", false, err.stack || err);
  } finally {
    await close(name);
    finish();
  }
})();
