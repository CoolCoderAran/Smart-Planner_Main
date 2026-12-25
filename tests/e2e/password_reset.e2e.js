/* A forgotten password in the browser (tests/e2e/test_password_reset_page.py): log in -> "Forgot password?" -> the answer
 * -> the link of the mail -> a new password, typed twice -> log in with it.
 *     node tests/e2e/password_reset.e2e.js <base-url> <email> <path of a reset link> <new password>           */
const { open, check, drain, finish } = require("./lib");
const [base, email, resetPath, password] = process.argv.slice(2);
setTimeout(() => { console.log("FAIL watchdog: the password reset hung"); process.exit(2); }, 90000).unref();

(async () => {
  const { page, problems, close } = await open(base, { width: 1280, height: 860 });
  const clean = step => { const p = drain(problems); check(`${step}: no console errors, page errors or 5xx`, p.length === 0, p.join(" | ")); };
  const error = page.locator(".auth-error"), submit = page.locator("form:not([data-demo]) button[type=submit]");
  try {
    await page.goto(base + "/login");
    await page.getByRole("link", { name: "Forgot password?" }).click();
    await page.waitForURL(/\/forgot-password$/);
    await page.fill("#email", email.toUpperCase());
    await submit.click();
    await page.getByText("If an account exists for that email").waitFor();
    check("asking for a link is confirmed, and the form is gone", !(await submit.isVisible()));
    clean("forgot password");

    const outside = [];
    page.on("request", r => { if (!r.url().startsWith(base)) outside.push(r.headers().referer); });
    await page.goto(base + resetPath);
    check("the fields hide what is typed", (await page.locator("form input[type=password]").count()) === 2);
    await page.click(".auth-eye");
    check("the eye shows both", (await page.locator("form input[type=text]").count()) === 2);
    await page.fill("#password", password);
    await page.fill("#confirm_password", password + "x");
    await submit.click();
    await error.waitFor();
    check("two different passwords are refused", (await error.innerText()).trim() === "Passwords do not match.", await error.innerText());
    drain(problems);                                                            // the browser logs the 400
    await page.fill("#confirm_password", password);
    await error.waitFor({ state: "hidden" });
    check("typing on takes the message away", true);
    await submit.click();
    await page.getByRole("heading", { name: "Password updated" }).waitFor();
    check("no other site is told the address", outside.length > 0 && outside.every(r => !r), JSON.stringify(outside));
    clean("reset password");

    await page.getByRole("link", { name: "Log in", exact: true }).click();
    await page.fill("#email", email);
    await page.fill("#password", password);
    await Promise.all([page.waitForURL(/\/dashboard$/), submit.click()]);
    check("the new password opens the dashboard", true);
    drain(problems);

    await page.context().clearCookies();
    await page.goto(base + resetPath);
    check("the link works only once", await page.getByRole("heading", { name: "This link isn’t valid" }).isVisible());
    await page.getByRole("link", { name: "Request a new link" }).click();
    await page.waitForURL(/\/forgot-password$/);
    check("...and leads back to a new one", await page.locator("#email").isVisible());
  } catch (err) {
    check("the reset ran to the end", false, err.stack || err);
  } finally {
    await close("password_reset");
    finish();
  }
})();
