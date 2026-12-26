/* Settings page controller.
 *
 * Every control in settings.html carries data-setting="<key>". This file keeps
 * a "draft" copy of all values, tracks what differs from the last saved copy,
 * validates, saves through POST /api/settings and keeps a handful of live
 * previews (theme, focus-cycle strip, summaries) in sync.
 */
(function () {
    "use strict";

    // ------------------------------------------------------------------
    // Boot data and tiny helpers
    // ------------------------------------------------------------------
    const TEXT = window.SPText;                       // prefs.js: numbers, lengths and dates as on every page
    const boot = JSON.parse(document.getElementById("settings-data").textContent);
    let server = Object.assign({}, boot.settings);   // last saved values
    const draft = Object.assign({}, boot.settings);  // what the controls show now

    const $ = (selector, root) => (root || document).querySelector(selector);
    const $$ = (selector, root) => Array.from((root || document).querySelectorAll(selector));
    const csrfToken = () => (document.querySelector('meta[name="csrf-token"]') || {}).content || "";

    const controls = new Map();   // key -> element
    $$("[data-setting]").forEach(el => controls.set(el.dataset.setting, el));

    let saving = false;

    // ------------------------------------------------------------------
    // API
    // ------------------------------------------------------------------
    class ApiError extends Error {
        constructor(message, status, fields) {
            super(message);
            this.status = status;
            this.fields = fields || {};
        }
    }

    async function api(url, body, method) {
        const options = {
            method: method || (body === undefined ? "GET" : "POST"),
            headers: { "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrfToken() }
        };
        if (body !== undefined) {
            options.headers["Content-Type"] = "application/json";
            options.body = JSON.stringify(body);
        }

        let response;
        try {
            response = await fetch(url, options);
        } catch (_) {
            throw new ApiError("Syllabix can’t be reached. Check your connection.", 0);
        }

        let payload = {};
        try { payload = await response.json(); } catch (_) { /* non-JSON error page */ }

        if (!response.ok) {                          // (logged out in another tab: toast.js says so, and nothing typed here is lost)
            throw new ApiError(
                payload.error || payload.message || "That didn’t work. Please try again.",
                response.status,
                payload.fields
            );
        }
        return payload;
    }

    // ------------------------------------------------------------------
    // Toasts and confirm dialog
    // ------------------------------------------------------------------
    function toast(message, type) {
        window.SPToast.show(message, { kind: type });
    }

    function confirmDialog({ title, body, okLabel, danger }) {
        const dialog = $("#confirmDialog");
        $("#confirmTitle").textContent = title;
        $("#confirmBody").textContent = body;
        const ok = $("#confirmOk");
        ok.textContent = okLabel || "Confirm";
        ok.className = "sbtn " + (danger === false ? "sbtn-primary" : "sbtn-danger");
        dialog.returnValue = "";
        return new Promise(resolve => {
            dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
            dialog.showModal();
        });
    }

    // ------------------------------------------------------------------
    // Reading and writing controls
    // ------------------------------------------------------------------
    function readControl(key) {
        const el = controls.get(key);
        switch (el.dataset.kind) {
            case "bool":
                return el.checked;
            case "group": {
                const on = $('[role="radio"][aria-checked="true"]', el);
                const value = on ? on.dataset.value : "";
                return el.dataset.cast === "int" ? Number(value) : value;
            }
            case "int":
                return el.value === "" ? "" : Number(el.value);
            default:
                return el.value;
        }
    }

    function writeControl(key, value) {
        const el = controls.get(key);
        if (!el) return;
        switch (el.dataset.kind) {
            case "bool":
                el.checked = Boolean(value);
                break;
            case "group":
                $$('[role="radio"]', el).forEach(button => {
                    const selected = button.dataset.value === String(value);
                    button.setAttribute("aria-checked", selected ? "true" : "false");
                    button.tabIndex = selected ? 0 : -1;
                });
                // Keep at least one stop in the tab order even for an unknown value.
                if (!$('[aria-checked="true"]', el)) {
                    const first = $('[role="radio"]', el);
                    if (first) first.tabIndex = 0;
                }
                break;
            default:
                el.value = value === null || value === undefined ? "" : String(value);
        }
    }

    function writeAll() {
        controls.forEach((_, key) => writeControl(key, draft[key]));
        refreshEverything();
    }

    const normalise = value => (typeof value === "string" ? value.trim() : value);
    const isDirtyKey = key => String(normalise(draft[key])) !== String(normalise(server[key]));
    const dirtyKeys = () => Array.from(controls.keys()).filter(isDirtyKey);

    // ------------------------------------------------------------------
    // Errors
    // ------------------------------------------------------------------
    function showError(key, message) {
        $$(`[data-error-for="${key}"]`).forEach(p => { p.textContent = message; p.hidden = false; });
        const el = controls.get(key);
        if (el) {
            el.setAttribute("aria-invalid", "true");
            const row = el.closest(".s-row");
            if (row) row.classList.add("has-error");
        }
    }

    function clearError(key) {
        $$(`[data-error-for="${key}"]`).forEach(p => { p.textContent = ""; p.hidden = true; });
        const el = controls.get(key);
        if (el) {
            el.removeAttribute("aria-invalid");
            const row = el.closest(".s-row");
            if (row && !$$(".field-error:not([hidden])", row).length) row.classList.remove("has-error");
        }
    }

    function clearAllErrors(root) {
        $$(".field-error", root).forEach(p => { p.textContent = ""; p.hidden = true; });
        $$(".has-error", root).forEach(row => row.classList.remove("has-error"));
        $$("[aria-invalid]", root).forEach(el => el.removeAttribute("aria-invalid"));
    }

    // ------------------------------------------------------------------
    // Derived UI (previews, summaries, dirty markers)
    // ------------------------------------------------------------------
    function num(value, fallback) {
        const n = Number(value);
        return Number.isFinite(n) && value !== "" ? n : fallback;
    }

    function formatClock(hhmm, format) {
        const match = /^(\d{2}):(\d{2})$/.exec(hhmm || "");
        if (!match) return hhmm || "";
        const h = Number(match[1]);
        const m = match[2];
        if (format === "24h") return `${match[1]}:${m}`;
        return `${h % 12 === 0 ? 12 : h % 12}:${m} ${h < 12 ? "AM" : "PM"}`;
    }

    const NUMBER_WORDS = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten"];

    function renderCycle() {
        const focus = Math.max(1, num(draft.default_focus_mins, 25));
        const short = Math.max(1, num(draft.break_mins, 5));
        const long = Math.max(1, num(draft.long_break_mins, 15));
        const every = Math.min(10, Math.max(2, Math.round(num(draft.long_break_every, 4))));

        const segments = [];
        for (let i = 1; i <= every; i++) {
            segments.push({ kind: "focus", minutes: focus });
            segments.push(i < every ? { kind: "break", minutes: short } : { kind: "long", minutes: long });
        }
        const total = segments.reduce((sum, s) => sum + s.minutes, 0);

        $("#cycleStrip").replaceChildren(...segments.map(segment => {
            const el = document.createElement("div");
            el.className = "seg seg-" + segment.kind;
            el.style.flexGrow = String(segment.minutes);
            el.style.flexBasis = "0";
            if (segment.minutes / total >= 0.04) el.textContent = `${segment.minutes}m`;
            return el;
        }));

        $("#cycleSummary").textContent =
            `${NUMBER_WORDS[every]} ${focus}-minute sessions with ${short}-minute breaks, ` +
            `then a ${long}-minute long break. One full cycle takes ${TEXT.duration(total)}.`;
    }

    function renderPlannerPreview() {
        const priority = { 1: "high", 2: "medium", 3: "low" }[draft.default_priority] || "medium";
        const subject = String(draft.default_subject || "General").trim() || "General";
        $("#plannerPreview").textContent =
            `A new task starts as ${priority} priority, about ${num(draft.default_task_minutes, 30)} minutes long, ` +
            `due at ${formatClock(draft.default_due_time, draft.time_format)} under “${subject}”.`;
    }

    function renderWindowSummary() {
        const el = $("#windowSummary");
        const start = draft.work_start;
        const end = draft.work_end;
        if (!start || !end) { el.textContent = ""; return; }
        if (start >= end) { el.textContent = "The finish time needs to be after the start time."; return; }
        const [sh, sm] = start.split(":").map(Number);
        const [eh, em] = end.split(":").map(Number);
        const minutes = (eh * 60 + em) - (sh * 60 + sm);
        el.textContent =
            `Study blocks between ${formatClock(start, draft.time_format)} and ${formatClock(end, draft.time_format)} ` +
            `(${TEXT.duration(minutes)}).`;
    }

    function renderAboutCount() {
        const length = String(draft.ai_about || "").length;
        $("#aboutCount").textContent = `${length} / 500 characters`;
    }

    function renderSwitchStates() {
        $$("[data-switch-state]").forEach(label => {
            const key = label.dataset.switchState;
            label.textContent = draft[key] ? "On" : "Off";
        });
    }

    function renderSoundControls() {
        const on = Boolean(draft.sound_enabled);
        $("#f-sound_volume").disabled = !on;
        $("#testChime").disabled = !on;
        $("#volumeOut").textContent = `${num(draft.sound_volume, 60)}%`;
    }

    function renderDirtyMarkers() {
        const dirty = new Set(dirtyKeys());

        $$(".s-row").forEach(row => {
            const keys = $$("[data-setting]", row).map(el => el.dataset.setting);
            row.classList.toggle("is-dirty", keys.some(key => dirty.has(key)));
        });

        $$("[data-nav]").forEach(link => {
            const section = document.getElementById(link.dataset.nav);
            const dot = $(".dirty-dot", link);
            if (!section || !dot) return;
            const hasDirty = $$("[data-setting]", section).some(el => dirty.has(el.dataset.setting));
            dot.hidden = !hasDirty;
        });

        const tray = $("#saveTray");
        tray.hidden = dirty.size === 0;
        $("#saveTrayText").textContent =
            `${dirty.size} unsaved change${dirty.size === 1 ? "" : "s"}`;
        $("#saveBtn").disabled = saving;
        $("#saveBtn").textContent = saving ? "Saving…" : "Save changes";
        $("#discardBtn").disabled = saving;
    }

    function previewDisplayPrefs() {
        if (window.AppTheme.get() !== draft.theme) window.AppTheme.set(draft.theme, { persist: false });          // the button at the top follows
        window.AppPrefs.apply({ interface_size: draft.interface_size, reduce_motion: draft.reduce_motion });
    }
    /* The button at the top saves a theme by itself, so for this page it is the saved one. */
    document.addEventListener("themechange", event => {
        if (!event.detail.kept) return;
        server.theme = draft.theme = event.detail.theme;
        writeControl("theme", draft.theme);
        refreshEverything();
    });

    function renderTimezonePreview() {
        const el = $("#tzPreview");
        const zone = String(draft.timezone || "").trim();
        if (!zone) { el.textContent = ""; return; }
        try {
            const text = new Intl.DateTimeFormat("en-US", {
                timeZone: zone,
                weekday: "short",
                hour: "numeric",
                minute: "2-digit",
                hour12: draft.time_format !== "24h",
                timeZoneName: "short"
            }).format(new Date());
            el.textContent = `It’s ${text} there right now.`;
        } catch (_) {
            el.textContent = "That time zone isn’t known. Start typing a city, like America/New_York.";
        }
    }

    function renderMemberSince() {
        const date = new Date(server.member_since);
        $("#memberSince").textContent = isNaN(date.getTime())
            ? "—"
            : TEXT.date(date, { year: "numeric", month: "long", day: "numeric" });
    }

    function refreshEverything() {
        renderCycle();
        renderPlannerPreview();
        renderWindowSummary();
        renderAboutCount();
        renderSwitchStates();
        renderSoundControls();
        renderTimezonePreview();
        renderDirtyMarkers();
        previewDisplayPrefs();
        updateNotifyStatus();
    }

    // ------------------------------------------------------------------
    // Control events
    // ------------------------------------------------------------------
    function onDraftChanged(key) {
        draft[key] = readControl(key);
        clearError(key);
        if (key === "work_start" || key === "work_end") { clearError("work_start"); clearError("work_end"); }
        refreshEverything();
    }

    controls.forEach((el, key) => {
        if (el.dataset.kind === "group") {
            const buttons = $$('[role="radio"]', el);
            buttons.forEach((button, index) => {
                button.addEventListener("click", () => {
                    writeControl(key, button.dataset.value);
                    onDraftChanged(key);
                });
                button.addEventListener("keydown", event => {
                    const forward = ["ArrowRight", "ArrowDown"].includes(event.key);
                    const backward = ["ArrowLeft", "ArrowUp"].includes(event.key);
                    if (!forward && !backward) return;
                    event.preventDefault();
                    const next = buttons[(index + (forward ? 1 : -1) + buttons.length) % buttons.length];
                    next.focus();
                    next.click();
                });
            });
        } else if (key === "notify_timer_end") {
            el.addEventListener("change", handleNotifyToggle);
        } else {
            el.addEventListener(el.dataset.kind === "bool" ? "change" : "input", () => onDraftChanged(key));
        }
    });

    // ------------------------------------------------------------------
    // Validation before saving (mirrors the server so errors appear instantly)
    // ------------------------------------------------------------------
    function validateClient(keys) {
        let ok = true;
        keys.forEach(key => {
            const el = controls.get(key);
            if (el.dataset.kind === "int") {
                const min = Number(el.min);
                const max = Number(el.max);
                const value = draft[key];
                if (value === "" || !Number.isInteger(value) || value < min || value > max) {
                    showError(key, `Enter a whole number from ${min} to ${max}.`);
                    ok = false;
                }
            } else if (key === "email" && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(String(draft.email).trim())) {
                showError(key, "Enter a valid email address.");
                ok = false;
            } else if (key === "default_subject" && !String(draft.default_subject).trim()) {
                showError(key, "This can’t be empty.");
                ok = false;
            } else if (key === "timezone") {
                try { new Intl.DateTimeFormat([], { timeZone: String(draft.timezone).trim() }); }
                catch (_) { showError(key, "That time zone isn’t known."); ok = false; }
            }
        });
        const startKey = keys.includes("work_start") || keys.includes("work_end");
        if (startKey && draft.work_start >= draft.work_end) {
            showError("work_end", "Finish time must be after the start time.");
            ok = false;
        }
        return ok;
    }

    function focusFirstError() {
        const first = $(".s-row.has-error [data-setting], .s-row.has-error .field");
        if (first) first.scrollIntoView({ block: "center" });
        if (first && typeof first.focus === "function") first.focus({ preventScroll: true });
    }

    // ------------------------------------------------------------------
    // Save / discard / reset
    // ------------------------------------------------------------------
    function adoptServerSettings(settings, keysToSync) {
        server = Object.assign({}, settings);
        if ($("#loggedInAs")) $("#loggedInAs").textContent = settings.email || settings.username;
        (keysToSync || Array.from(controls.keys())).forEach(key => { draft[key] = settings[key]; });

        // Mirror display-related values into the global prefs used on other pages.
        if (window.APP_PREFS) {
            Object.keys(window.APP_PREFS).forEach(key => {
                if (key in settings) window.APP_PREFS[key] = settings[key];
            });
        }
    }

    /** Whoever has the address can have the account, so a new one needs the password: then a window asks for it first, and calls
     *  this again. */
    async function save(password) {
        if (saving) return;
        const keys = dirtyKeys(), newAddress = keys.includes("email");
        if (!keys.length) return;

        clearAllErrors($("#settingsMain"));
        if (!validateClient(keys)) {
            toast("Fix the highlighted settings, then save again.", "error");
            focusFirstError();
            return;
        }

        if (newAddress && !password) {
            askForPassword(String(draft.email).trim());
            return;
        }

        const changes = {};
        keys.forEach(key => { changes[key] = typeof draft[key] === "string" ? draft[key].trim() : draft[key]; });

        saving = true;
        renderDirtyMarkers();
        try {
            const result = await api("/api/settings", newAddress ? { changes, password } : { changes });
            adoptServerSettings(result.settings, keys);
            writeAll();
            if (newAddress) addressDialog.close();
            toast(!newAddress ? (keys.length === 1 ? "Setting saved." : `${keys.length} settings saved.`)
                : `Your address is ${server.email} now. ` + (result.confirmation_sent ? "Open the link we’ve sent there to confirm it." : "Please confirm it: the top of the next page has a link for that."),
                  "success");
        } catch (error) {
            if ((error.fields || {}).email_password) {       // the window stays, for another try
                showError("email_password", error.fields.email_password);
                $("#address-password").select();
                return;
            }
            addressDialog.close();
            Object.entries(error.fields || {}).forEach(([key, message]) => {
                if (controls.has(key)) showError(key, message);
            });
            toast(error.message, "error");
            focusFirstError();
        } finally {
            saving = false;
            renderDirtyMarkers();
        }
    }

    const addressDialog = $("#addressDialog");
    function askForPassword(address) {
        $("#addressNew").textContent = address;
        $("#address-password").value = "";
        clearError("email_password");
        addressDialog.showModal();
    }
    $("#addressForm").addEventListener("submit", event => {
        event.preventDefault();
        clearError("email_password");
        const password = $("#address-password").value;
        if (password) save(password);
        else showError("email_password", "Enter your password.");
    });
    $("#address-password").addEventListener("input", () => clearError("email_password"));
    $("#addressCancel").addEventListener("click", () => addressDialog.close());

    function discard() {
        controls.forEach((_, key) => { draft[key] = server[key]; });
        clearAllErrors($("#settingsMain"));
        writeAll();
        toast("Changes discarded.");
    }

    async function resetSection(sectionId) {
        const section = document.getElementById(sectionId);
        const title = $("h2", section).textContent;
        const approved = await confirmDialog({
            title: `Restore the defaults for “${title}”?`,
            body: "These settings go back to how they were at the beginning, and that is saved at once. The other sections stay as they are.",
            okLabel: "Restore defaults",
            danger: false
        });
        if (!approved) return;

        try {
            const result = await api("/api/settings/reset", { section: sectionId });
            const sectionKeys = $$("[data-setting]", section).map(el => el.dataset.setting);
            adoptServerSettings(result.settings, sectionKeys);
            clearAllErrors(section);
            writeAll();
            toast(`“${title}” is back to the defaults.`, "success");
        } catch (error) {
            toast(error.message, "error");
        }
    }

    $("#saveBtn").addEventListener("click", () => save());
    $("#discardBtn").addEventListener("click", discard);
    $$("[data-reset-section]").forEach(button =>
        button.addEventListener("click", () => resetSection(button.dataset.resetSection)));

    window.addEventListener("beforeunload", event => {
        if (dirtyKeys().length) { event.preventDefault(); event.returnValue = ""; }
    });

    // ------------------------------------------------------------------
    // Timezone helpers
    // ------------------------------------------------------------------
    (function fillTimezones() {
        const list = $("#timezoneList");
        let zones = [];
        try { zones = Intl.supportedValuesOf("timeZone"); } catch (_) { /* older browser */ }
        if (!zones.includes("UTC")) zones = ["UTC"].concat(zones);
        list.append(...zones.map(zone => Object.assign(document.createElement("option"), { value: zone })));
    })();

    $("#detectTimezone").addEventListener("click", () => {
        try {
            const detected = Intl.DateTimeFormat().resolvedOptions().timeZone;
            if (!detected) throw new Error("none");
            writeControl("timezone", detected);
            onDraftChanged("timezone");
            toast(`Detected ${detected}. Save to keep it.`);
        } catch (_) {
            toast("Your browser doesn’t say which time zone this is. Please type it.", "error");
        }
    });
    setInterval(renderTimezonePreview, 30000);

    // ------------------------------------------------------------------
    // Sound and notifications
    // ------------------------------------------------------------------
    function playChime() {
        const volume = Math.max(0, Math.min(100, num(draft.sound_volume, 60))) / 100;
        if (!volume) { toast("The volume is at 0%."); return; }
        try {
            const Context = window.AudioContext || window.webkitAudioContext;
            const ctx = new Context();
            const start = ctx.currentTime;
            [660, 880, 990].forEach((freq, i) => {
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                const t = start + i * 0.22;
                osc.type = "sine";
                osc.frequency.value = freq;
                gain.gain.setValueAtTime(0.0001, t);
                gain.gain.exponentialRampToValueAtTime(0.3 * volume + 0.0001, t + 0.03);
                gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.3);
                osc.connect(gain);
                gain.connect(ctx.destination);
                osc.start(t);
                osc.stop(t + 0.32);
            });
            setTimeout(() => ctx.close(), 1500);
        } catch (_) {
            toast("Your browser couldn’t play the sound.", "error");
        }
    }
    $("#testChime").addEventListener("click", playChime);

    function updateNotifyStatus() {
        const status = $("#notifyStatus");
        const toggle = controls.get("notify_timer_end");
        if (!("Notification" in window)) {
            status.textContent = "This browser has no notifications.";
            toggle.disabled = true;
            return;
        }
        const messages = {
            granted: "Your browser has allowed notifications from this site.",
            denied: "Notifications are blocked. Allow them for this site in your browser settings, then turn this on.",
            default: "Your browser will ask for permission when you turn this on."
        };
        status.textContent = messages[Notification.permission] || "";
    }

    async function handleNotifyToggle() {
        const toggle = controls.get("notify_timer_end");
        if (toggle.checked && "Notification" in window && Notification.permission !== "granted") {
            let permission = Notification.permission;
            if (permission === "default") {
                try { permission = await Notification.requestPermission(); } catch (_) { permission = "denied"; }
            }
            if (permission !== "granted") {
                toggle.checked = false;
                toast("Notifications aren’t allowed, so this stays off.", "error");
            }
        }
        onDraftChanged("notify_timer_end");
    }

    // ------------------------------------------------------------------
    // Password
    // ------------------------------------------------------------------
    const passwordForm = $("#passwordForm");
    const pwRules = {            // as in settings_store.password_is_secure and auth.js: letters of every alphabet count
        len: value => value.length >= 12,
        upper: value => /\p{Lu}/u.test(value),
        lower: value => /\p{Ll}/u.test(value),
        digit: value => /\p{Nd}/u.test(value),
        symbol: value => /[^\p{L}\p{N}]/u.test(value)
    };

    $("#pw-new").addEventListener("input", event => {
        $$("#pwRules li").forEach(item => item.classList.toggle("met", pwRules[item.dataset.rule](event.target.value)));
        clearError("new_password");
    });
    $("#pw-current").addEventListener("input", () => clearError("current_password"));
    $("#pw-confirm").addEventListener("input", () => clearError("confirm_password"));

    $("#pwToggle").addEventListener("click", event => {
        const show = event.currentTarget.getAttribute("aria-pressed") !== "true";
        event.currentTarget.setAttribute("aria-pressed", String(show));
        event.currentTarget.textContent = show ? "Hide passwords" : "Show passwords";
        $$('input[type="password"], input[data-was-password]', passwordForm).forEach(input => {
            input.type = show ? "text" : "password";
            input.toggleAttribute("data-was-password", show);
        });
    });

    passwordForm.addEventListener("submit", async event => {
        event.preventDefault();
        ["current_password", "new_password", "confirm_password"].forEach(clearError);

        const current = $("#pw-current").value;
        const next = $("#pw-new").value;
        const confirm = $("#pw-confirm").value;

        if (!current) { showError("current_password", "Enter your current password."); return; }
        if (!Object.values(pwRules).every(rule => rule(next))) {
            showError("new_password", "Use 12+ characters with upper and lower case letters, a number and a symbol.");
            return;
        }
        if (next !== confirm) { showError("confirm_password", "The new passwords don’t match."); return; }

        const submit = $("#passwordSubmit");
        submit.disabled = true;
        try {
            const result = await api("/api/settings/password", {
                current_password: current, new_password: next, confirm_password: confirm
            });
            passwordForm.reset();
            $$("#pwRules li").forEach(item => item.classList.remove("met"));
            toast(result.message, "success");
        } catch (error) {
            Object.entries(error.fields || {}).forEach(([key, message]) => showError(key, message));
            toast(error.message, "error");
        } finally {
            submit.disabled = false;
        }
    });

    $("#revokeSessions").addEventListener("click", async () => {
        const approved = await confirmDialog({
            title: "Log out other devices?",
            body: "Every other browser and device has to log in again. You stay logged in here.",
            okLabel: "Log out others"
        });
        if (!approved) return;
        try {
            const result = await api("/api/settings/sessions/revoke", {});
            toast(result.message, "success");
        } catch (error) {
            toast(error.message, "error");
        }
    });

    // ------------------------------------------------------------------
    // Data: usage, clearing, deleting
    // ------------------------------------------------------------------
    async function loadUsage() {
        try {
            const usage = await api("/api/settings/usage");
            $$("[data-usage]").forEach(el => {
                const value = usage[el.dataset.usage];
                el.textContent = Number.isFinite(value) ? TEXT.number(value) : "—";
            });

            const meter = $("#aiMeter");
            const used = usage.ai_requests_today, limit = usage.ai_daily_limit;
            const percent = Math.min(100, Math.round((used / limit) * 100));
            $("#aiMeterFill").style.width = percent + "%";
            meter.setAttribute("aria-valuenow", String(percent));
            meter.classList.toggle("is-high", percent >= 80 && percent < 100);
            meter.classList.toggle("is-full", percent >= 100);
            $("#aiUsageText").textContent = `${used} of ${limit} requests used today. You get new ones at midnight.`;
        } catch (error) {
            $("#aiUsageText").textContent = "That can’t be shown right now.";
        }
    }

    /** Older versions kept conversations in this browser, for a few hours without the student's name. */
    function forgetOldChats() {
        try {
            [String(server.username).toLowerCase(), "default"].forEach(name => localStorage.removeItem("terra_chat_history_" + name));
        } catch (_) { /* a browser that stores nothing has nothing left either */ }
    }

    const WHAT = { "completed-tasks": "task", "focus-history": "focus session", "achievements": "badge", "chat-history": "conversation" };
    $$("[data-clear]").forEach(button => {
        button.addEventListener("click", async () => {
            const approved = await confirmDialog({
                title: button.dataset.title,
                body: button.dataset.body,
                okLabel: "Delete"
            });
            if (!approved) return;
            button.disabled = true;
            try {
                const result = await api(`/api/settings/data/${button.dataset.clear}`, { confirm: true });
                if (button.dataset.clear === "chat-history") forgetOldChats();
                toast(result.removed ? `${TEXT.count(result.removed, WHAT[button.dataset.clear])} deleted.` : "There was nothing to delete.", "success");
                loadUsage();
            } catch (error) {
                toast(error.message, "error");
            } finally {
                button.disabled = false;
            }
        });
    });

    // Delete account
    const deleteDialog = $("#deleteDialog");
    const deleteForm = $("#deleteForm");
    const deletePassword = $("#del-password");
    const deleteConfirm = $("#del-confirm");
    const deleteSubmit = $("#deleteSubmit");

    const syncDeleteButton = () => {
        deleteSubmit.disabled = !(deleteConfirm.value.trim() === "DELETE" && (deletePassword.value || "optional" in deletePassword.dataset));
    };
    deletePassword.addEventListener("input", () => { clearError("password"); syncDeleteButton(); });
    deleteConfirm.addEventListener("input", () => { clearError("confirmation"); syncDeleteButton(); });

    $("#deleteAccountBtn").addEventListener("click", () => {
        deleteForm.reset();
        clearAllErrors(deleteForm);
        syncDeleteButton();
        deleteDialog.showModal();
    });
    $("#deleteCancel").addEventListener("click", () => deleteDialog.close());

    deleteForm.addEventListener("submit", async event => {
        event.preventDefault();
        clearAllErrors(deleteForm);
        deleteSubmit.disabled = true;
        try {
            const result = await api("/api/settings/delete-account", {
                password: deletePassword.value,
                confirmation: deleteConfirm.value.trim()
            });
            window.location.href = result.redirect || "/";
        } catch (error) {
            Object.entries(error.fields || {}).forEach(([key, message]) => showError(key, message));
            if (!error.fields || !Object.keys(error.fields).length) toast(error.message, "error");
            syncDeleteButton();
        }
    });

    // ------------------------------------------------------------------
    // Google Calendar
    // ------------------------------------------------------------------
    const gcal = {
        pill: $("#gcalPill"), detail: $("#gcalDetail"),
        connect: $("#gcalConnect"), sync: $("#gcalSync"), disconnect: $("#gcalDisconnect")
    };

    function setGcalState(state, label, detail, buttons) {
        gcal.pill.dataset.state = state;
        gcal.pill.textContent = label;
        gcal.detail.textContent = detail || "";
        gcal.connect.hidden = !buttons.includes("connect");
        gcal.sync.hidden = !buttons.includes("sync");
        gcal.disconnect.hidden = !buttons.includes("disconnect");
    }

    /** "Synced Dec 25, 5:28 PM", or what is wrong with it. */
    function calendarState(connection) {
        const at = connection.last_synced_at && new Date(connection.last_synced_at);
        if (connection.status !== "connected") return connection.last_error || "Needs your attention";
        return at ? `${connection.is_file ? "Imported" : "Synced"} ${TEXT.date(at, { month: "short", day: "numeric" })}, ${TEXT.time(at)}` : "Not synced yet";
    }

    async function loadCalendars() {
        const list = $("#otherCalendars"), line = (cls, ...parts) => { const li = document.createElement("li"); li.className = cls; li.append(...parts); return li; };
        let found;
        try {
            found = await api("/api/calendar/connections");
        } catch (error) {
            setGcalState("warn", "Unknown", "That couldn’t be checked. Try again in a moment.", []);
            list.replaceChildren(line("hint", "They can’t be shown right now."));
            return;
        }
        const google = found.connections.find(c => c.provider === "google"), others = found.connections.filter(c => c.provider !== "google");
        if (google) {
            const fine = google.status === "connected";
            setGcalState(fine ? "on" : "warn", fine ? "Connected" : "Needs attention", calendarState(google), fine ? ["sync", "disconnect"] : ["connect", "disconnect"]);
        } else if (!found.providers.some(p => p.id === "google" && p.configured)) {
            setGcalState("off", "Unavailable", "Google Calendar can’t be connected here yet.", []);
        } else {
            setGcalState("off", "Not connected", "Google asks you whether that’s all right.", ["connect"]);
        }
        list.replaceChildren(...(others.length ? others.map(c => {
            const name = document.createElement("strong"), state = document.createElement("span");
            name.textContent = c.name;
            state.textContent = calendarState(c);
            return line(c.status === "connected" ? "" : "is-off", name, state);
        }) : [line("hint", "None yet.")]));
    }

    gcal.connect.addEventListener("click", () => { window.location.href = "/api/calendar/google/connect"; });

    gcal.sync.addEventListener("click", async () => {
        gcal.sync.disabled = true;
        gcal.sync.textContent = "Syncing…";
        try {
            const result = await api("/api/calendar/google/sync", {});
            toast(result.message, "success");
            loadUsage();
        } catch (error) {
            toast(error.message, "error");
        } finally {
            gcal.sync.disabled = false;
            gcal.sync.textContent = "Sync now";
            loadCalendars();
        }
    });

    gcal.disconnect.addEventListener("click", async () => {
        const approved = await confirmDialog({
            title: "Disconnect Google Calendar?",
            body: "What came from Google goes from Syllabix, what you made here stays. In Google Calendar nothing changes.",
            okLabel: "Disconnect"
        });
        if (!approved) return;
        try {
            await api("/api/calendar/google/disconnect", {});
            toast("Google Calendar disconnected.", "success");
        } catch (error) {
            toast(error.message, "error");
        }
        loadCalendars();
    });

    // ------------------------------------------------------------------
    // Search
    // ------------------------------------------------------------------
    const searchInput = $("#settingsSearch");
    const main = $("#settingsMain");

    function runSearch() {
        const query = searchInput.value.trim().toLowerCase();
        const tokens = query.split(/\s+/).filter(Boolean);
        main.classList.toggle("is-searching", tokens.length > 0);
        let anyVisible = false;

        $$(".s-section").forEach(section => {
            const heading = $("h2", section).textContent.toLowerCase();
            const sectionMatches = tokens.length > 0 && tokens.every(token => heading.includes(token));
            const items = $$(".s-row, .cycle, .s-preview, .usage-grid, .danger-zone", section);
            let visibleCount = 0;

            items.forEach(item => {
                const haystack = (item.dataset.keywords || item.textContent).toLowerCase();
                const match = !tokens.length || sectionMatches || tokens.every(token => haystack.includes(token));
                item.hidden = !match;
                if (match) visibleCount++;
            });

            section.hidden = tokens.length > 0 && visibleCount === 0;
            if (!section.hidden) anyVisible = true;

            const link = $(`[data-nav="${section.id}"]`);
            if (link) link.classList.toggle("is-hidden", section.hidden);
        });

        $("#searchEmpty").hidden = anyVisible || !tokens.length;
        $("#searchEmptyTerm").textContent = query;
    }

    searchInput.addEventListener("input", runSearch);
    searchInput.addEventListener("keydown", event => {
        if (event.key === "Escape") { searchInput.value = ""; runSearch(); searchInput.blur(); }
    });

    document.addEventListener("keydown", event => {
        const target = event.target;
        const typing = target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName));

        if (event.key === "/" && !typing && !event.metaKey && !event.ctrlKey) {
            event.preventDefault();
            searchInput.focus();
            searchInput.select();
        } else if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
            event.preventDefault();
            save();
        }
    });

    // ------------------------------------------------------------------
    // Section highlighting in the rail
    // ------------------------------------------------------------------
    function markCurrent(id) {
        $$("[data-nav]").forEach(link =>
            link.setAttribute("aria-current", link.dataset.nav === id ? "true" : "false"));
    }

    if ("IntersectionObserver" in window) {
        const observer = new IntersectionObserver(entries => {
            const visible = entries.filter(entry => entry.isIntersecting)
                .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top)[0];
            if (visible) markCurrent(visible.target.id);
        }, { rootMargin: "-20% 0px -65% 0px" });
        $$(".s-section").forEach(section => observer.observe(section));
    }
    $$("[data-nav]").forEach(link =>
        link.addEventListener("click", () => markCurrent(link.dataset.nav)));
    markCurrent((window.location.hash || "#profile").slice(1));
    window.addEventListener("load", () => setTimeout(() => document.documentElement.classList.add("is-open")));

    // ------------------------------------------------------------------
    // Go
    // ------------------------------------------------------------------
    writeAll();
    renderMemberSince();
    loadUsage();
    loadCalendars();
    $$(".is-demo [data-own-account]").forEach(el => el.remove());      // everything above has what it needs, and the search won't find them
})();




