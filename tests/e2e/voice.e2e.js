/* The microphone of Syllabix AI in headless Chromium, with the browser's real recorder and its built-in test microphone (it beeps),
 * against a live Syllabix with a stand-in for AssemblyAI behind it. What the stand-in answers, in this order, and what it must have
 * got is in tests/e2e/test_voice_browser.py.
 *   node tests/e2e/voice.e2e.js <base-url> <email> <password> */
const { open, check, drain, settled, finish } = require("./lib");
const audit = require("./audit");
const [base, email, password] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: nobody answered"); process.exit(2); }, 100000).unref();
const BEEPS = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"];

(async () => {
  const visit = async (size, isMobile = false) => {
    const tab = await open(base, size, { isMobile, args: BEEPS }), { page } = tab;
    await page.addInitScript(audit);
    await page.addInitScript(() => {                                            // every microphone that was opened, to see whether it is let go
      const ask = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
      window.mics = [];
      navigator.mediaDevices.getUserMedia = async wish => { const mic = await ask(wish); window.mics.push(mic); return mic; };
    });
    await page.goto(base + "/login");
    await page.fill("#email", email);
    await page.fill("#password", password);
    await Promise.all([page.waitForURL(/\/dashboard$/, { timeout: 20000 }), page.press("#password", "Enter")]);
    await page.goto(base + "/ai");
    await settled(page);
    return tab;
  };
  const { page, problems, close } = await visit({ width: 1440, height: 900 });
  const mic = page.getByRole("button", { name: "Speak your message" }), field = page.locator("#userInput"), line = page.locator("#voiceLine");
  const until = state => page.waitForSelector(`#voiceLine[data-state="${state}"]:not([hidden])`, { timeout: 15000 });
  const aloud = () => page.locator("#voiceSaid").innerText(), text = () => field.inputValue(), focused = () => page.evaluate(() => document.activeElement.id);
  const released = () => page.evaluate(() => window.mics.length > 0 && window.mics.every(m => m.getTracks().every(t => t.readyState === "ended")));
  const places = () => page.evaluate(() => ["voiceMic", "sendBtn"].map(id => { const b = document.getElementById(id).getBoundingClientRect(); return [b.x, b.y].map(Math.round); }).join());
  const high = () => field.evaluate(e => [Math.round(e.getBoundingClientRect().height), e.scrollHeight]);
  const speak = async () => { await mic.click(); await until("listening"); await page.waitForFunction(() => /0:01/.test(document.querySelector("#voiceText").textContent)); await mic.click(); };
  let asked = 0;
  page.on("request", r => { if (/\/api\/ai\/chat/.test(r.url())) asked++; });
  try {
    /* ---- speak, check, send ---- */
    const before = await places(), [idle] = await high();
    check("the chat has a microphone, and nothing else is different", await mic.isVisible() && (await mic.getAttribute("aria-pressed")) === "false" && !(await line.isVisible()));
    await mic.click();
    await until("listening");
    check("pressed, it listens and says what happens to the recording", (await mic.getAttribute("aria-pressed")) === "true" && /^Listening… 0:0\d of 2:00/.test(await line.innerText()) && /AssemblyAI.*we don’t keep the recording\. Privacy/.test(await line.innerText()), await line.innerText());
    check("...but not aloud, or it would hear that", (await aloud()) === "");
    check("the buttons stay where they are", (await places()) === before, `${before} -> ${await places()}`);
    await page.waitForFunction(() => /0:02/.test(document.querySelector("#voiceText").textContent));                // (long enough for three beeps)
    await page.evaluate(() => { voiceMic.click(); voiceMic.click(); });         // an impatient finger: the second one changes nothing
    await until("done");
    const [height, needed] = await high();
    check("pressed again: what was meant stands in the field, all of it to be seen", (await text()) === "Plan my week around the biology exam." && height >= needed, `${await text()} ${height} ${needed}`);
    check("...ready to be checked: the cursor is there, a screen reader is told, the microphone is off", (await focused()) === "userInput" && /Check them, then send them/.test(await aloud()) && await released() && (await places()) === before);
    check("...and nothing has gone to the chat", asked === 0 && (await page.locator(".user-message").count()) === 0);
    await page.keyboard.type(" Please.");
    check("the hint goes with the first change", !(await line.isVisible()));
    await speak();
    await until("done");
    check("more is added behind it", (await text()) === "Plan my week around the biology exam. Please. And there is soccer on Tuesday.", await text());
    await page.route("**/api/ai/chat/stream", r => r.fulfill({ status: 200, contentType: "text/event-stream", body: 'event: final\ndata: {"message": "Sure.", "suggested_actions": [], "proposed_schedule": []}\n\n' }));
    await field.fill(Array(9).fill("A long message.").join("\n"));
    const [most] = await high();
    await page.keyboard.press("Enter");
    await page.getByText("Sure.").waitFor();
    check("a long message grows the field to a point, and sending it makes it small again", most > 100 && most < 150 && (await high())[0] === idle && asked === 1, `${idle} ${most} ${await high()}`);

    /* ---- not after all ---- */
    await mic.click();
    await until("listening");
    await page.getByRole("button", { name: "Cancel" }).click();
    check("cancelled while it listens: gone, and the microphone is off", !(await line.isVisible()) && await released() && (await focused()) === "voiceMic");
    await page.keyboard.press("Space");
    await until("listening");
    await page.waitForFunction(() => /0:01/.test(document.querySelector("#voiceText").textContent));
    await page.keyboard.press("Space");
    await until("writing");
    check("the keyboard can do it, too; meanwhile the button is busy", (await mic.getAttribute("aria-busy")) === "true" && (await aloud()) === "Writing it down…");
    const dropped = page.waitForEvent("requestfailed", r => r.url().endsWith("/api/ai/voice"));
    await page.keyboard.press("Escape");
    await dropped;
    check("Esc while it is written down: nothing arrives", !(await line.isVisible()) && (await text()) === "" && (await mic.getAttribute("aria-busy")) === "false");
    await page.evaluate(() => {                                                 // (from within the page: fast on any computer)
      const button = document.getElementById("voiceMic"), again = setInterval(() => { if (button.getAttribute("aria-pressed") === "true") { clearInterval(again); button.click(); } }, 1);
      button.click();
    });
    await until("failed");
    check("pressed twice by accident: it says how it works", /too short\. Press the microphone, speak, and press it again/.test(await line.innerText()), await line.innerText());
    drain(problems);

    /* ---- when it doesn't work ---- */
    await speak();
    await until("failed");
    check("AssemblyAI is busy: it says so, and the recording isn't lost", /busy right now/.test(await line.innerText()) && /busy right now/.test(await aloud()) && await page.locator("#voiceAgain").isVisible(), await line.innerText());
    check("...(that is the one error in the console)", drain(problems).every(p => /503/.test(p)));
    await page.getByRole("button", { name: "Try again" }).click();
    await until("done");
    check("...try again sends the same one", (await text()) === "Second try.", await text());
    await field.fill("");
    let kind = "abort";
    await page.route("**/api/ai/voice", r => kind === "abort" ? r.abort() : r.fulfill({ status: 413, contentType: "text/html", body: "<h1>Request Entity Too Large</h1>" }));
    await speak();
    await until("failed");
    check("no connection: it says so", /Check your connection/.test(await line.innerText()), await line.innerText());
    kind = "html";
    await page.getByRole("button", { name: "Try again" }).click();
    await page.getByText("That couldn’t be written down.").first().waitFor();
    check("an answer that isn't from Syllabix: no wrong blame, and another try", await page.locator("#voiceAgain").isVisible());
    await page.unroute("**/api/ai/voice");
    await page.keyboard.press("Escape");
    check("Esc lets go of it", !(await line.isVisible()));
    drain(problems);
    await speak();
    await until("failed");
    check("nothing to hear: a question about the microphone", /Didn’t catch anything\. Is your microphone on\?/.test(await line.innerText()) && !(await page.locator("#voiceAgain").isVisible()), await line.innerText());
    await mic.click();
    await page.waitForFunction(() => /0:01/.test(document.querySelector("#voiceText").textContent));
    await page.evaluate(() => { const now = Date.now.bind(Date); Date.now = () => now() + 121000; });
    await until("done");
    check("after two minutes it stops by itself and keeps what was said", (await text()) === "That was long." && await released(), await text());
    await field.fill("");
    for (const [name, says] of [["NotAllowedError", "Allow it in your browser’s site settings"], ["NotFoundError", "No microphone was found"], ["OddError", "The microphone didn’t start: odd."]]) {
      await page.evaluate(name => { navigator.mediaDevices.getUserMedia = () => Promise.reject(new DOMException("odd", name)); }, name);
      await mic.click();
      await page.waitForFunction(says => document.querySelector("#voiceText").textContent.includes(says), says, { timeout: 5000 });
      check(`${name}: “${says}”`, (await mic.getAttribute("aria-pressed")) === "false" && (await mic.getAttribute("aria-busy")) === "false");
    }
    check("a clean console on the desktop", drain(problems).length === 0);
    await close("voice-desktop");

    /* ---- readable, reachable and nothing cut, in every state and theme; on a phone as well ---- */
    for (const [size, viewport, isMobile] of [["desktop", { width: 1440, height: 900 }, false], ["phone", { width: 375, height: 812 }, true]]) {
      const { page, problems, close } = await visit(viewport, isMobile), wrong = [];
      const state = s => page.waitForSelector(`#voiceLine[data-state="${s}"]:not([hidden])`, { timeout: 15000 });
      const press = () => isMobile ? page.locator("#voiceMic").tap() : page.locator("#voiceMic").click();
      const look = async what => {
        for (const theme of ["obsidian", "modern", "glass", "midnight"]) {
          await page.evaluate(t => document.documentElement.setAttribute("data-theme", t), theme);
          await page.waitForFunction(() => !document.getAnimations().some(a => a.playState === "running" && a.effect.getTiming().iterations !== Infinity));
          wrong.push(...(await page.evaluate(() => AUDIT.contrast())).map(p => `${theme}, ${what}: ${p}`));
        }
        wrong.push(...(await page.evaluate(() => [...AUDIT.layout(), ...AUDIT.touch()])).map(p => `${what}: ${p}`));
      };
      await look("at first");
      await press(); await state("listening"); await look("listening");
      await page.waitForFunction(() => !/0:00/.test(document.querySelector("#voiceText").textContent));
      await press(); await state("done"); await look("done");
      const [height, needed] = await page.locator("#userInput").evaluate(e => [Math.round(e.getBoundingClientRect().height), e.scrollHeight]);
      check(`${size}: all of the text can be read`, height >= needed && needed > 28, `${height} ${needed}`);
      if (isMobile) check("phone: no keyboard comes up over the text", (await page.evaluate(() => document.activeElement.id)) !== "userInput");
      await page.evaluate(() => { navigator.mediaDevices.getUserMedia = () => Promise.reject(new DOMException("", "NotAllowedError")); });
      await press(); await state("failed"); await look("blocked");
      check(`${size}: readable in all four themes, nothing cut or covered, big enough for a finger`, !wrong.length, wrong.slice(0, 6).join(" | "));
      check(`${size}: a clean console`, drain(problems).length === 0);
      await close("voice-" + size);
    }
  } catch (e) {
    check("the conversation ran to the end", false, e.message + " " + (e.stack || "").split("\n").find(l => /voice\.e2e/.test(l)));
    await close("voice").catch(() => null);
  }
  finish();
})();
