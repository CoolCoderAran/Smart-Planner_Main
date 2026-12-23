/* Welcome steps of a new account + life of the sample data.
 *
 *   window.SPOnboarding.open()/close()   the "What's your focus right now?" dialog
 *   window.SPSample.clear(statusEl?)     POST /api/onboarding/clear-sample, then reload
 *
 * Finish and Skip post the answers to /api/onboarding/complete (saves study mode and time zone, seeds
 * the sample semester if it was chosen and then flags the guided tour to start), add the first task and
 * rule, and reload so every server-rendered panel shows the new data.
 */
(function () {
    "use strict";

    var $ = function (sel, root) { return (root || document).querySelector(sel); };
    var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };
    var ws = $("#workspace");
    if (!ws) return;

    function csrf() { var m = $('meta[name="csrf-token"]'); return m ? m.content : ""; }

    async function post(url, body) {
        var res;
        try {
            res = await fetch(url, {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrf(),
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "application/json"
                },
                body: JSON.stringify(body || {})
            });
        } catch (networkError) {
            // Never show the browser's raw "Failed to fetch" to a student.
            throw new Error("Couldn’t reach the server. Check your connection and try again.");
        }
        var data = {};
        try { data = await res.json(); } catch (e) { /* non-JSON error page */ }
        return { ok: res.ok, status: res.status, data: data };
    }

    function store(kind, key, value) {
        try {
            var area = kind === "session" ? window.sessionStorage : window.localStorage;
            if (value === undefined) return area.getItem(key);
            if (value === null) area.removeItem(key); else area.setItem(key, value);
        } catch (e) { /* private mode */ }
        return null;
    }

    /* ------------------------------------------------------------ modal */
    var overlay = $("#onboarding");
    if (overlay) {
        var dialog = $(".ob-dialog", overlay);
        var cards = $$("[data-study-mode]", overlay);
        var statusEl = $("#obStatus");
        var busy = false;
        var returnFocus = null;

        var required = function () { return overlay.getAttribute("data-required") === "true"; };
        var controls = function () {
            return $$("button, input, select", dialog).filter(function (c) { return !c.disabled && !c.closest("[hidden]"); });
        };

        var say = function (text, isError) {
            statusEl.textContent = text || "";
            statusEl.classList.toggle("is-error", !!isError);
        };

        var setBusy = function (on, pressed) {
            busy = on;
            $$("button, input, select", dialog).forEach(function (c) {
                c.disabled = on;
                c.classList.toggle("is-busy", on && c === pressed);
            });
            overlay.setAttribute("aria-busy", String(on));
        };

        var mark = function (group, chosen) {
            group.forEach(function (c) {
                c.classList.toggle("is-current", c === chosen);
                c.setAttribute("aria-pressed", String(c === chosen));
            });
        };

        var open = function () {
            returnFocus = document.activeElement;
            overlay.hidden = false;
            document.body.classList.add("ob-lock");
            ws.setAttribute("inert", "");           // the workspace is unreachable while asking
            ($(".ob-card.is-current", overlay) || cards[0]).focus();
        };

        var close = function () {
            if (required() || busy) return;         // the welcome steps end with Finish or Skip, never by accident
            overlay.hidden = true;
            document.body.classList.remove("ob-lock");
            ws.removeAttribute("inert");
            say("");
            if (returnFocus && returnFocus.focus) returnFocus.focus();
        };

        var reload = function (text) {
            say(text);
            window.setTimeout(function () { window.location.reload(); }, 350);
        };

        /* POST that resolves to the answer and throws the server's own words for a refusal. */
        var send = async function (url, body) {
            var r = await post(url, body);
            if (r.ok && r.data.success) return r.data;
            var error = new Error(r.data.error || "Something went wrong. Please try again.");
            error.code = r.data.code;
            throw error;
        };

        if (required()) welcomeSteps();
        else cards.forEach(function (card) {        // "Change focus": one answer, saved at once
            card.addEventListener("click", async function () {
                if (busy) return;
                setBusy(true, card);
                say("Saving…");
                try {
                    await send("/api/onboarding/complete", { study_mode: card.getAttribute("data-study-mode") });
                    reload("Saved.");
                } catch (err) {
                    setBusy(false);
                    say(err.message, true);
                }
            });
        });

        $("#obClose").addEventListener("click", close);
        overlay.addEventListener("mousedown", function (e) { if (e.target === overlay) close(); });
        overlay.addEventListener("keydown", function (e) {
            if (e.key === "Escape") { close(); return; }
            if (e.key !== "Tab") return;
            // Keep keyboard focus inside the dialog.
            var focusable = controls();
            if (!focusable.length) { e.preventDefault(); return; }
            var first = focusable[0], last = focusable[focusable.length - 1];
            if (e.shiftKey && (document.activeElement === first || document.activeElement === dialog)) { e.preventDefault(); last.focus(); }
            else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
        });

        var changeFocus = $("#changeFocus");
        if (changeFocus) changeFocus.addEventListener("click", open);

        window.SPOnboarding = { open: open, close: close };
        if (required()) open();                      // first visit: ask right away
    }

    /* The three steps of a new account. Nothing is sent before Finish or Skip. */
    function welcomeSteps() {
        var steps = $$(".ob-step", overlay), samples = $$("[data-sample]", overlay);
        var back = $("#obBack"), later = $("#obLater"), finishBtn = $("#obFinish"), skipBtn = $("#obSkip");
        var zone = $("#obZone"), zoneFix = $("#obZoneFix"), task = $("#obTask"), rule = $("#obRule");
        var step = 1, mode = null, sample = false;
        var saved = { setup: false, task: false, rule: false };      // so that a second try repeats only what failed

        function show(n) {
            step = n;
            steps.forEach(function (s, i) { s.hidden = i !== n - 1; });
            dialog.setAttribute("aria-labelledby", "obTitle" + (n > 1 ? n : ""));
            dialog.setAttribute("aria-describedby", "obDesc" + (n > 1 ? n : ""));
            $("#obProgress").textContent = n + " of " + steps.length;
            back.hidden = n === 1;
            later.hidden = n !== 1;
            finishBtn.hidden = n !== steps.length;
            say("");
            if (n === 3) preview();
            (n === 3 ? task : $(".ob-card.is-current", steps[n - 1]) || $(".ob-card", steps[n - 1])).focus();
        }

        /* ---- time zone ---- */
        var savedZone = zone.value, deviceZone = "";
        try { deviceZone = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { /* old browser */ }

        /* The wall clock in a time zone: {day: "2027-01-06", minutes: 1080} */
        function clockIn(name) {
            var p = {};
            new Intl.DateTimeFormat("en-US", { timeZone: name, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit",
                                               hour: "2-digit", minute: "2-digit" })
                .formatToParts(new Date()).forEach(function (part) { p[part.type] = part.value; });
            return { day: p.year + "-" + p.month + "-" + p.day, minutes: Number(p.hour) * 60 + Number(p.minute) };
        }
        function fillZones() {
            var names = [];
            try { names = Intl.supportedValuesOf("timeZone"); } catch (e) { /* old browser: the two we know */ }
            [savedZone, deviceZone, "UTC"].forEach(function (name) { if (name && names.indexOf(name) < 0) names.unshift(name); });
            zone.replaceChildren.apply(zone, names.map(function (name) { return new Option(name.replace(/_/g, " "), name); }));
            try { setZone(savedZone); } catch (e) { setZone(deviceZone || "UTC"); }      // a zone this browser doesn't know
        }
        function setZone(name) {
            zone.value = name;
            var here = clockIn(name), device = deviceZone ? clockIn(deviceZone) : here;
            $("#obClock").textContent = "It’s " + window.AppPrefs.formatTime(new Date(), { timeZone: name }) + " there.";
            zoneFix.hidden = here.day === device.day && here.minutes === device.minutes;
            zoneFix.textContent = "Use this device’s: " + deviceZone.replace(/_/g, " ");
        }
        zone.addEventListener("change", function () { setZone(zone.value); });
        zoneFix.addEventListener("click", function () { setZone(deviceZone); zone.focus(); });

        /* ---- first task ---- */
        function parse(text) {
            var now = clockIn(zone.value);
            return window.PlannerNLP.parse(text, { today: now.day, nowMinutes: now.minutes, courses: [], tasks: [] });
        }
        function preview() {
            var text = task.value.trim(), p = parse(text || task.placeholder), labels = [p.title];
            if (p.mode === "rule") labels = ["Rules go in the Planner’s bar. Type a task here."];
            else {
                if (p.due_date) labels.push(new Date(p.due_date + "T12:00:00Z")
                    .toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" }));
                if (p.due_time) labels.push(window.AppPrefs.formatTime(new Date("2000-01-01T" + p.due_time)));
                if (p.priority) labels.push("P" + p.priority);
                if (p.subject) labels.push("#" + p.subject);
                if (p.estimated_minutes) labels.push(p.estimated_minutes + " min");
                if (p.recurrence) labels.push("Repeats");
            }
            var box = $("#obPreview");
            box.textContent = text ? "Reads as " : "For example ";
            labels.filter(Boolean).forEach(function (label) {
                var chip = document.createElement("span");
                chip.className = "chip chip-steady";
                chip.textContent = label;
                box.append(chip, " ");
            });
        }
        task.addEventListener("input", preview);
        task.addEventListener("keydown", function (e) { if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); finish(finishBtn); } });

        /* ---- finish or skip: the answers given so far, then the task and the rule ---- */
        async function saveSetup(skipped) {
            var body = { study_mode: mode, skip: skipped || !mode, skip_sample: !sample, sample: "semester" };
            if (zone.value !== savedZone) body.timezone = zone.value;
            try {
                var done = await send("/api/onboarding/complete", body);
                if (done.start_tour) store("session", "sp_start_tour", "1");
                saved.setup = true;
            } catch (err) {
                if (err.code === "INVALID_TIMEZONE") { setBusy(false); setZone(savedZone); show(1); }
                throw err;
            }
        }
        async function saveTask(p) {
            var body = { title: p.title };
            ["subject", "priority", "due_date", "due_time", "estimated_minutes", "recurrence"].forEach(function (k) { if (p[k]) body[k] = p[k]; });
            if (p.tags.length > 1) body.notes = "Tags: " + p.tags.join(" ");
            await send("/planner/quick-add", body);
            saved.task = true;
        }
        async function saveRule() {
            try { await send("/api/rules", { lisp_code: rule.value, source_nl: rule.getAttribute("data-title") }); }
            catch (err) { if (err.code !== "RULE_EXISTS") throw err; }
            saved.rule = true;
        }
        async function finish(pressed) {
            if (busy) return;
            var skipped = pressed === skipBtn, text = skipped ? "" : task.value.trim(), p = text ? parse(text) : null;
            if (p && (p.mode === "rule" || !p.title)) {
                say(p.title ? "Rules go in the Planner’s bar. Type a task here, or leave this empty." : "Give the task a name too.", true);
                task.focus();
                return;
            }
            setBusy(true, pressed);
            say(sample && !saved.setup ? "Setting up your sample semester…" : "Saving…");
            try {
                if (!saved.setup) await saveSetup(skipped);
                if (p && !saved.task) await saveTask(p);
                if (!skipped && rule.checked && !saved.rule) await saveRule();
                reload("All set. Loading your plan…");
            } catch (err) {
                setBusy(false);
                say((saved.setup ? "Your setup is saved, but this isn’t yet: " : "") + err.message, true);
            }
        }

        cards.forEach(function (card) {
            card.addEventListener("click", function () { mode = card.getAttribute("data-study-mode"); mark(cards, card); show(2); });
        });
        samples.forEach(function (card) {
            card.addEventListener("click", function () { sample = card.getAttribute("data-sample") === "semester"; mark(samples, card); show(3); });
        });
        later.addEventListener("click", function () { mode = null; mark(cards, null); show(2); });
        back.addEventListener("click", function () { show(step - 1); });
        finishBtn.addEventListener("click", function () { finish(finishBtn); });
        skipBtn.addEventListener("click", function () { finish(skipBtn); });
        fillZones();
    }

    /* ------------------------------------------------------ sample data */
    var bar = $("#sampleBar");

    /* Clears the student's sample rows (never their own), then reloads. Resolves to true on success. */
    async function clearSample(statusNode) {
        var say = function (text, isError) {
            if (!statusNode) return;
            statusNode.textContent = text;
            statusNode.classList.toggle("is-error", !!isError);
        };
        say("Clearing…", false);
        try {
            var r = await post("/api/onboarding/clear-sample");
            if (!r.ok || !r.data.success) throw new Error(r.data.error || "We couldn’t clear the sample data. Please try again.");
            store("session", "sp_sample_dismissed", null);
            say("Sample data cleared. Starting fresh…", false);
            window.setTimeout(function () { window.location.reload(); }, 450);
            return true;
        } catch (err) {
            say(err && err.message ? err.message : "Couldn’t reach the server. Please try again.", true);
            return false;
        }
    }
    window.SPSample = { clear: clearSample };

    if (bar) {
        if (store("session", "sp_sample_dismissed") === "1") bar.hidden = true;
        var clearBtn = $("#sampleClear"), dismiss = $("#sampleDismiss"), sampleStatus = $("#sampleStatus");
        clearBtn.addEventListener("click", async function () {
            clearBtn.disabled = true;
            var ok = await clearSample(sampleStatus);
            if (!ok) clearBtn.disabled = false;
        });
        dismiss.addEventListener("click", function () {
            bar.hidden = true;
            store("session", "sp_sample_dismissed", "1");
        });
    }
})();


