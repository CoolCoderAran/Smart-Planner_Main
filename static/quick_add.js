/* What the bars for new tasks have in common: the one on the dashboard, the Planner's, and the one in the welcome steps.
 *
 * PlannerNLP (planner_nlp.js) reads a text. SPQuickAdd tells it what it has to know, says in words what was read, makes the
 * request for POST /planner/quick-add out of it, and writes down what the student says into the microphone.
 *
 *   parse(text, know)       know: what the server said about the student, {today: "2027-01-06", now_minutes, semester_start,
 *                           courses, tasks: [{id, title}]}, and `at`, the Date.now() when it said so
 *   body(parsed)            the request
 *   missing(parsed)         a sentence about prerequisites that weren't found, or ""
 *   day, time, minutes, repeats, daysBetween, toDate      days and lengths, in words and in numbers
 *   dictation(bar)          the microphone (see below)
 */
(function () {
    "use strict";

    var FIELDS = ["subject", "priority", "due_date", "due_time", "estimated_minutes", "recurrence"], DAY = 86400000;

    /* ------------------------------------------------------------------ in words */
    function toDate(iso) { var p = iso.split("-").map(Number); return new Date(Date.UTC(p[0], p[1] - 1, p[2], 12)); }
    function daysBetween(from, to) { return Math.round((toDate(to) - toDate(from)) / DAY); }
    function day(iso, today, long) {
        var diff = daysBetween(today, iso), d = toDate(iso);
        if (diff === 0) return "Today";
        if (diff === 1) return "Tomorrow";
        if (diff === -1) return "Yesterday";
        if (diff > 1 && diff < 7) return d.toLocaleDateString(undefined, { weekday: long ? "long" : "short", timeZone: "UTC" });
        return d.toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC",
            year: d.getUTCFullYear() !== toDate(today).getUTCFullYear() ? "numeric" : undefined });
    }
    function time(hhmm) {
        if (!hhmm) return "";
        var p = hhmm.split(":").map(Number);
        if ((window.APP_PREFS || {}).time_format === "24h") return hhmm.slice(0, 5);
        var h = p[0] % 12 || 12;
        return h + (p[1] ? ":" + String(p[1]).padStart(2, "0") : "") + (p[0] < 12 ? " AM" : " PM");
    }
    function minutes(m) {
        m = Math.round(m || 0);
        if (m < 60) return m + " min";
        var h = Math.floor(m / 60), r = m % 60;
        return h + " h" + (r ? " " + r + " m" : "");
    }
    function repeats(rec) {
        if (!rec) return "";
        if (rec === "daily") return "Every day";
        var days = rec.replace("weekly:", "").split(",");
        if (days.join(",") === "mon,tue,wed,thu,fri") return "Every weekday";
        return "Every " + days.map(function (d) { return d.charAt(0).toUpperCase() + d.slice(1); }).join(", ");
    }

    /* ------------------------------------------------------------------ from the text to the request */
    /** What the student means by this text. Their "today" moves on with the clock: the page may have been open overnight. */
    function parse(text, know) {
        var now = know.now_minutes + Math.max(0, Math.floor((Date.now() - know.at) / 60000));
        var today = new Date(toDate(know.today).getTime() + Math.floor(now / 1440) * DAY).toISOString().slice(0, 10);
        var parsed = window.PlannerNLP.parse(text, { today: today, nowMinutes: now % 1440, semesterStart: know.semester_start,
                                                     courses: know.courses, tasks: know.tasks });
        parsed.today = today;
        return parsed;
    }
    function body(p) {
        var out = { title: p.title }, tags = p.tags || [];
        FIELDS.forEach(function (name) { if (p[name]) out[name] = p[name]; });
        var needed = p.depends_on.filter(function (d) { return d.id; }).map(function (d) { return d.id; });
        if (needed.length) out.depends_on = needed;
        var notes = [p.notes, tags.length > 1 ? "Tags: " + tags.join(" ") : ""].filter(Boolean);
        if (notes.length) out.notes = notes.join("\n");
        return out;
    }
    function missing(p) {
        var titles = p.depends_on.filter(function (d) { return !d.id; }).map(function (d) { return d.title; });
        return titles.length ? "Couldn’t find “" + titles.join("”, “") + "”, so it was added without that prerequisite." : "";
    }

    /* ------------------------------------------------------------------ the microphone */
    var SAVE = /\b(add (?:the |this )?task|add it|submit)[.!]?\s*$/i, BLOCKED = "Microphone access is blocked. Allow it in your browser’s site settings.";
    var TROUBLE = { "not-allowed": BLOCKED, "service-not-allowed": BLOCKED, "audio-capture": "No microphone was found.",
                    "no-speech": "Didn’t catch anything. Try again a little closer to the mic.",
                    "network": "Voice recognition needs a network connection.", "aborted": "" };

    /** The pieces the browser has recognised so far, as one text. Chrome on Android tells a piece again whenever it grows, and
     *  Edge ends sentences with a full stop, which is no part of a task. */
    function heard(results) {
        var pieces = [];
        for (var i = 0; i < results.length; i++) {
            var said = results[i][0].transcript.replace(/\bhashtag\s+(?=[a-z])/gi, "#").replace(/(\w\w)[.!?]+(?=\s|$)/g, "$1").trim();
            var last = pieces[pieces.length - 1];
            if (last && (said + " ").toLowerCase().indexOf(last.toLowerCase() + " ") === 0) pieces.pop();
            pieces.push(said);
        }
        return pieces.join(" ").replace(/\s+/g, " ").trim();
    }

    /** Dictation with the browser's own speech recognition. bar: {
     *    input, mic             the text field and the button
     *    listening(on, kind)    the microphone goes on or off
     *    changed()              there are new words in the field
     *    submit()               "add task" was said
     *    ended(kind)            the browser has stopped by itself, or after stop(): all words are in the field
     *    say(text, kind)        what went wrong }
     *  Whoever types or saves takes over: after that nothing that was said comes into the field any more. */
    function dictation(bar) {
        var Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
        var ears = null, on = false;                    // the one that may write into the field, and whether it still listens

        function show(now, kind) {
            if (on === now) return;
            on = now;
            bar.mic.setAttribute("aria-pressed", String(now));
            bar.listening(now, kind);
        }
        function drop() {
            var was = ears;
            ears = null;
            if (was) was.abort();
            show(false);
        }
        /** The last words may still come in. */
        function stop() {
            if (!on) return;
            show(false);
            ears.stop();
        }
        /** kind: "dictate", where "add task" saves it, or "prompt". */
        function toggle(kind) {
            if (!Recognition) { bar.say("Voice input isn’t supported in this browser. Try Chrome, Edge or Safari, or type instead.", "warn"); return; }
            if (on) { stop(); return; }
            drop();
            var mine = new Recognition(), before = bar.input.value.trim();
            function over() {
                if (ears !== mine) return;
                ears = null;
                show(false);
                bar.ended(kind);
            }
            mine.lang = navigator.language || "en-US";
            mine.interimResults = true;
            mine.continuous = kind === "dictate";
            mine.maxAlternatives = 1;
            mine.onresult = function (e) {
                if (ears !== mine) return;
                var said = heard(e.results), save = kind === "dictate" && e.results[e.results.length - 1].isFinal && SAVE.test(said);
                bar.input.value = [before, save ? said.replace(SAVE, "").trim() : said].filter(Boolean).join(" ");
                bar.input.scrollLeft = bar.input.scrollWidth;           // the last words are the ones to look at
                bar.changed();
                if (save) { drop(); bar.submit(); }
            };
            mine.onerror = function (e) {
                if (ears !== mine) return;
                var why = e.error in TROUBLE ? TROUBLE[e.error] : "Voice input stopped (" + e.error + ").";
                if (why) bar.say(why, "warn");
                over();
            };
            mine.onend = over;
            try { mine.start(); } catch (err) { bar.say("Couldn’t start voice input: " + err.message, "warn"); return; }
            ears = mine;
            show(true, kind);
            if (window.matchMedia("(pointer: fine)").matches) bar.input.focus();        // so that Enter saves; a phone would show its keyboard
        }
        if (!Recognition) bar.mic.classList.add("is-unsupported");
        bar.input.addEventListener("input", drop);
        bar.input.addEventListener("keydown", function (e) { if (e.key === "Escape") drop(); });
        return { supported: !!Recognition, on: function () { return on; }, toggle: toggle, stop: stop, drop: drop };
    }

    window.SPQuickAdd = { parse: parse, body: body, missing: missing, day: day, time: time, minutes: minutes, repeats: repeats,
                          daysBetween: daysBetween, toDate: toDate, dictation: dictation };
})();
