/* Syllabix quick-add fast-parser (zero latency, offline).
 *
 * JavaScript twin of backend/planner_nlp.py: same patterns, same order, same date conventions
 * (relative_dates.py). Both run tests/fixtures/planner_nlp_cases.json, so they can't drift.
 * See planner_nlp.py for the full list of what is recognised.
 *
 *   PlannerNLP.parse(text, { today: "2027-01-06", nowMinutes: 1080, semesterStart: "2027-01-11"|null,
 *                            courses: ["Biology"], tasks: [{id, title}] })
 *   -> { mode, title, priority, due_date, due_time, estimated_minutes, subject, tags, recurrence,
 *        depends_on: [{title, id}], rule_text, spans: [{start, end, kind, text, value}], warnings }
 *   PlannerNLP.fields(parsed)
 *   -> what POST /planner/quick-add is sent for it, the same from every bar
 */
(function (root, factory) {
    if (typeof module === "object" && module.exports) module.exports = factory();
    else root.PlannerNLP = factory();
}(typeof self !== "undefined" ? self : this, function () {
    "use strict";

    var WEEKDAYS = { monday: 0, mon: 0, tuesday: 1, tues: 1, tue: 1, wednesday: 2, weds: 2, wed: 2,
        thursday: 3, thurs: 3, thur: 3, thu: 3, friday: 4, fri: 4, saturday: 5, sat: 5, sunday: 6, sun: 6 };
    var DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
    var MONTHS = { january: 1, jan: 1, february: 2, feb: 2, march: 3, mar: 3, april: 4, apr: 4, may: 5,
        june: 6, jun: 6, july: 7, jul: 7, august: 8, aug: 8, september: 9, sept: 9, sep: 9, october: 10,
        oct: 10, november: 11, nov: 11, december: 12, dec: 12 };
    var NUMBER_WORDS = { a: 1, an: 1, one: 1, two: 2, three: 3, four: 4, five: 5, six: 6, seven: 7,
        eight: 8, nine: 9, ten: 10, eleven: 11, twelve: 12 };
    var PRIORITY_WORDS = { urgent: 1, critical: 2, important: 2, nonessential: 3, "non-essential": 3,
        high: 1, medium: 2, low: 3 };

    var WD = "(monday|mon|tuesday|tues|tue|wednesday|weds|wed|thursday|thurs|thur|thu|friday|fri|saturday|sat|sunday|sun)";
    var MON = "(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)";
    var MAX_OFFSET_DAYS = 3660;                  // "in 99999999 weeks" is not a due date
    var NUMW = "(\\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)";
    var PRE = "(?:(?:due|by|on|before)\\s+)?";
    var END = "(?!\\w|['’]s\\b)";          // "today's lecture" is a title, not a due date

    var PATTERNS = [
        ["depends", "\\bafter\\s+[\"“'‘]([^\"”'’]+)[\"”'’]"],
        ["recurrence", "\\bevery\\s+(day|weekday|week|" + WD + "(?:\\s*(?:/|,|&|and)\\s*" + WD + ")*)" + END],
        ["recurrence", "\\b(daily|weekly|weekdays)" + END],
        ["duration", "\\b(?:for\\s+)?(an?|one)\\s+hour\\s+and\\s+a\\s+half" + END],
        ["duration", "\\b(?:for\\s+)?(half\\s+an\\s+hour|a\\s+half\\s+hour|half\\s+hour)" + END],
        ["duration", "\\b(?:for\\s+)?(\\d+)h(\\d{1,2})m?" + END],
        ["duration", "\\b(?:for\\s+)?(\\d+(?:\\.\\d+)?)\\s*(h|hr|hrs|hour|hours)(?:\\s*(?:and\\s+)?(\\d+)\\s*(m|min|mins|minute|minutes))?" + END],
        ["duration", "\\b(?:for\\s+)?(\\d+)\\s*(m|min|mins|minute|minutes)" + END],
        ["duration", "\\b(?:for\\s+)?(a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\\s+(hours?|minutes?|mins?)" + END],
        ["time", "\\b(?:at\\s+)?(\\d{1,2})(?::([0-5]\\d))?\\s*(a\\.?m\\.?|p\\.?m\\.?)(?=$|[\\s,.;!?])"],
        ["time", "\\b(?:at\\s+)?(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)" +
            "(?:\\s+(o'?clock|fifteen|thirty|forty[\\s-]five))?\\s*(a\\.?m\\.?|p\\.?m\\.?)(?=$|[\\s,.;!?])"],
        ["time", "\\b(?:at\\s+)?([01]?\\d|2[0-3]):([0-5]\\d)" + END],
        ["time", "\\b(?:at\\s+)?(noon|midnight)" + END],
        ["date", "\\b" + PRE + "(\\d{4})-(\\d{1,2})-(\\d{1,2})" + END],
        ["date", "\\b" + PRE + "(day after tomorrow|overmorrow)" + END],
        ["date", "\\b" + PRE + "(today|tonight)" + END],
        ["date", "\\b" + PRE + "(tomorrow|tmrw|tmr)" + END],
        ["date", "\\b" + PRE + "in\\s+" + NUMW + "\\s+(days?|weeks?)" + END],
        ["date", "\\b" + PRE + "(?:end of (this |next |current )?(month|week)|(eow|eom))" + END],
        ["date", "\\b" + PRE + "next week" + END],
        ["date", "\\b" + PRE + "(?:" + WD + "\\s+(?:of\\s+|in\\s+)?)?week\\s+(\\d{1,2})(?:,?\\s+" + WD + ")?" + END],
        ["date", "\\b" + PRE + "(this coming |this |next |coming )?" + WD + END],
        ["date", "\\b" + PRE + MON + "\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?(?:,?\\s+(\\d{4}))?" + END],
        ["date", "\\b" + PRE + "(\\d{1,2})(?:st|nd|rd|th)?\\s+" + MON + "\\.?(?:,?\\s+(\\d{4}))?" + END],
        ["date", "\\b" + PRE + "(\\d{1,2})/(\\d{1,2})(?:/(\\d{2}|\\d{4}))?" + END],
        ["priority", "\\b(high|medium|low)\\s+priority" + END],
        ["priority", "\\bp([1-3])" + END],
        ["priority", "\\b(urgent|critical|important|non-?essential)" + END],
        ["priority", "(?:^|(?<=\\s))(!{1,3})(?=\\s|$)"],
        ["tag", "(?:^|(?<=[\\s(]))([#!@])([A-Za-z][\\w-]*)"]
    ].map(function (p) { return [p[0], new RegExp(p[1], "gi")]; });

    /* Dictation disfluencies at the start of a transcript ("um, add a lab report ..."). */
    var LEAD_FILLERS = /^(?:(?:u+m+|u+h+m*|e+r+m+|h+m+)\b[\s,.;:-]*)+/i;
    /* Spoken minutes after a spelled-out hour ("five thirty pm"). */
    var MINUTE_WORDS = { "oclock": 0, "o'clock": 0, fifteen: 15, thirty: 30, "forty five": 45 };
    var LEAD_IMPERATIVE = /^(?:please\s+)?(?:add|create|make|new task)(?:\s+(?:a|an|the))?(?:\s+(?:new\s+)?task)?(?:\s+|$)/i;
    var LEAD = /^(?:due|by|on|at|for|before|and|every|of|to)\s+/i;
    var TRAIL = /\s+(?:due|by|on|at|for|before|and|every)$/i;
    var ONLY = /^(?:due|by|on|at|for|before|and|every)$/i;

    /* ---- dates as UTC-noon Date objects: no timezone or DST surprises ---- */
    function D(y, m, d) {
        var x = new Date(Date.UTC(y, m - 1, d, 12));
        return (x.getUTCFullYear() === y && x.getUTCMonth() === m - 1 && x.getUTCDate() === d) ? x : null;
    }
    function fromIso(s) { var p = String(s).split("-").map(Number); return D(p[0], p[1], p[2]); }
    function iso(d) {
        return d.getUTCFullYear() + "-" + String(d.getUTCMonth() + 1).padStart(2, "0") + "-" + String(d.getUTCDate()).padStart(2, "0");
    }
    function add(d, days) { return new Date(d.getTime() + days * 86400000); }
    function weekday(d) { return (d.getUTCDay() + 6) % 7; }            // Monday = 0
    function monday(d) { return add(d, -weekday(d)); }
    function endOfMonth(y, m) { return new Date(Date.UTC(y, m, 0, 12)); }  // m is 1-based
    function addMonths(d, n) { var m = d.getUTCMonth() + n; return D(d.getUTCFullYear() + Math.floor(m / 12), (m % 12 + 12) % 12 + 1, 1); }
    function num(t) { t = t.toLowerCase(); return /^\d+$/.test(t) ? parseInt(t, 10) : NUMBER_WORDS[t]; }
    function yearFor(month, day, threshold) {
        var y = threshold.getUTCFullYear();
        for (var i = 0; i < 2; i++) {
            var c = D(y + i, month, day);
            if (c && c >= threshold) return c;
        }
        return null;
    }
    function lowerGroups(m) { return m.slice(1).map(function (g) { return typeof g === "string" ? g.toLowerCase() : g; }); }
    function full(rx, s) { var m = new RegExp("^(?:" + rx + ")$", "i").exec(s); return m; }

    function resolveDate(m, today, semester) {
        var g = lowerGroups(m), text = m[0].toLowerCase(), body = text.replace(/^(?:due|by|on|before)\s+/, ""), mm;
        if (/^\d{4}-/.test(body)) return [D(+g[0], +g[1], +g[2]), null];
        if (body === "day after tomorrow" || body === "overmorrow") return [add(today, 2), null];
        if (body === "today" || body === "tonight") return [today, null];
        if (body === "tomorrow" || body === "tmrw" || body === "tmr") return [add(today, 1), null];
        if ((mm = full("in\\s+" + NUMW + "\\s+(days?|weeks?)", body))) {
            var days = num(mm[1]) * (/^week/.test(mm[2].toLowerCase()) ? 7 : 1);
            return [days <= MAX_OFFSET_DAYS ? add(today, days) : null, null];
        }
        if ((mm = full("end of (this |next |current )?(month|week)|(eow|eom)", body))) {
            var which = (mm[1] || "").trim(), unit = mm[2] || (mm[3] === "eow" ? "week" : "month");
            if (unit === "month") {
                var base = which === "next" ? addMonths(today, 1) : today;
                return [endOfMonth(base.getUTCFullYear(), base.getUTCMonth() + 1), null];
            }
            var friday = add(monday(today), (which === "next" ? 7 : 0) + 4);
            return [which === "next" ? friday : (friday > today ? friday : today), null];
        }
        if (body === "next week") return [add(monday(today), 11), null];
        if ((mm = full("(?:" + WD + "\\s+(?:of\\s+|in\\s+)?)?week\\s+(\\d{1,2})(?:,?\\s+" + WD + ")?", body))) {
            var week = parseInt(mm[2], 10);
            if (!semester) return [null, "“week " + week + "” needs your semester start date (Syllabix AI → Week plan)."];
            if (week < 1 || week > 30) return [null, null];
            var wd = mm[1] || mm[3];
            return [add(monday(semester), (week - 1) * 7 + (wd ? WEEKDAYS[wd.toLowerCase()] : 4)), null];
        }
        if ((mm = full("(this coming |this |next |coming )?" + WD, body))) {
            var w = WEEKDAYS[mm[2].toLowerCase()];
            if ((mm[1] || "").trim() === "next") return [add(monday(today), 7 + w), null];
            return [add(today, ((w - weekday(today)) % 7 + 7) % 7), null];
        }
        var threshold = add(semester || today, -7), month, day, year;
        if ((mm = full(MON + "\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?(?:,?\\s+(\\d{4}))?", body))) {
            month = MONTHS[mm[1].toLowerCase()]; day = +mm[2]; year = mm[3];
        } else if ((mm = full("(\\d{1,2})(?:st|nd|rd|th)?\\s+" + MON + "\\.?(?:,?\\s+(\\d{4}))?", body))) {
            month = MONTHS[mm[2].toLowerCase()]; day = +mm[1]; year = mm[3];
        } else {
            mm = full("(\\d{1,2})/(\\d{1,2})(?:/(\\d{2}|\\d{4}))?", body);
            month = +mm[1]; day = +mm[2]; year = mm[3];
            if (year && year.length === 2) year = "20" + year;
        }
        return [year ? D(+year, month, day) : yearFor(month, day, threshold), null];
    }

    function resolveTime(m) {
        var g = lowerGroups(m);
        if (g[0] === "noon") return "12:00";
        if (g[0] === "midnight") return "23:59";
        var hour = /^\d+$/.test(g[0]) ? parseInt(g[0], 10) : NUMBER_WORDS[g[0]];
        var minute = /^\d+$/.test(g[1] || "0") ? parseInt(g[1] || "0", 10) : MINUTE_WORDS[g[1].replace(/[\s-]+/g, " ")];
        if (g.length > 2 && g[2]) {
            var mer = g[2].replace(/\./g, "");
            if (hour < 1 || hour > 12) return null;
            if (mer === "pm" && hour !== 12) hour += 12;
            if (mer === "am" && hour === 12) hour = 0;
        }
        return String(hour).padStart(2, "0") + ":" + String(minute).padStart(2, "0");
    }

    function resolveDuration(m) {
        var text = m[0].toLowerCase(), g = lowerGroups(m);
        if (text.indexOf("and a half") >= 0) return 90;
        if (text.indexOf("half") >= 0) return 30;
        if (/\d+h\d/.test(text)) return parseInt(g[0], 10) * 60 + parseInt(g[1], 10);
        if (g[0] && /^\d+(?:\.\d+)?$/.test(g[0])) {
            if (g.length >= 2 && g[1] && g[1].charAt(0) === "h") {
                return Math.floor(parseFloat(g[0]) * 60 + (g.length > 2 && g[2] ? parseInt(g[2], 10) : 0) + 0.5);
            }
            return parseInt(g[0], 10);
        }
        var n = NUMBER_WORDS[g[0]];
        return g[1].indexOf("hour") === 0 ? n * 60 : n;
    }

    function recurrenceOf(m) {
        var body = m[0].toLowerCase().replace(/^every\s+/, "");
        if (body === "day" || body === "daily") return "daily";
        if (body === "weekday" || body === "weekdays") return "weekly:mon,tue,wed,thu,fri";
        if (body === "week" || body === "weekly") return "weekly";
        var found = body.match(new RegExp(WD, "g")) || [], days = [];
        found.forEach(function (w) { var d = WEEKDAYS[w]; if (days.indexOf(d) < 0) days.push(d); });
        days.sort();
        return days.length ? "weekly:" + days.map(function (d) { return DAY_KEYS[d]; }).join(",") : null;
    }

    function nextOccurrence(rec, start) {
        if (rec === "daily") return start;
        if (rec && rec.indexOf("weekly:") === 0) {
            var wanted = rec.slice(7).split(",").map(function (k) { return DAY_KEYS.indexOf(k); });
            for (var i = 0; i < 7; i++) { var d = add(start, i); if (wanted.indexOf(weekday(d)) >= 0) return d; }
        }
        return start;
    }

    function subjectOf(tag, courses) {
        var name = tag.slice(1).replace(/[-_]+/g, " ").trim(), lower = name.toLowerCase(), i;
        for (i = 0; i < courses.length; i++) if (courses[i].toLowerCase() === lower) return courses[i];
        var starts = courses.filter(function (c) { return c.toLowerCase().indexOf(lower) === 0; });
        if (starts.length === 1) return starts[0];
        if (name !== lower) return name;
        return name.split(" ").map(function (w) { return w.charAt(0).toUpperCase() + w.slice(1); }).join(" ");
    }

    function resolveDep(title, tasks) {
        var t = title.trim().toLowerCase();
        var exact = tasks.filter(function (x) { return String(x.title || "").trim().toLowerCase() === t; });
        if (exact.length === 1) return exact[0].id;
        var part = tasks.filter(function (x) { return t && String(x.title || "").toLowerCase().indexOf(t) >= 0; });
        return part.length === 1 ? part[0].id : null;
    }

    function parse(text, ctx) {
        ctx = ctx || {};
        text = String(text || "");
        var today = fromIso(ctx.today), semester = ctx.semesterStart ? fromIso(ctx.semesterStart) : null;
        var nowMinutes = ctx.nowMinutes || 0, courses = ctx.courses || [], tasks = ctx.tasks || [];
        var out = { mode: "task", title: "", priority: null, due_date: null, due_time: null, estimated_minutes: null,
            subject: null, tags: [], recurrence: null, depends_on: [], rule_text: null, spans: [], warnings: [] };
        var rule = /^\s*\/rule(?:\s+|$)([\s\S]*)$/i.exec(text);
        if (rule) { out.mode = "rule"; out.rule_text = out.title = rule[1].trim(); return out; }

        var masked = text.split(""), dateValue = null, timeValue = null;
        function consume(m, kind, value) {
            for (var i = m.index; i < m.index + m[0].length; i++) masked[i] = " ";
            out.spans.push({ start: m.index, end: m.index + m[0].length, kind: kind, text: m[0], value: value });
        }
        PATTERNS.forEach(function (p) {
            var kind = p[0], rx = p[1], snapshot = masked.join(""), matches = [], m;
            rx.lastIndex = 0;
            while ((m = rx.exec(snapshot)) !== null) {
                matches.push(m);
                if (m[0] === "") rx.lastIndex++;
            }
            matches.forEach(function (m) {
                if (masked.slice(m.index, m.index + m[0].length).join("") !== text.slice(m.index, m.index + m[0].length)) return;
                var value;
                if (kind === "depends") {
                    var title = m[1].trim();
                    if (title) { out.depends_on.push({ title: title, id: resolveDep(title, tasks) }); consume(m, kind, title); }
                } else if (kind === "recurrence" && out.recurrence === null) {
                    value = recurrenceOf(m);
                    if (value) { out.recurrence = value; consume(m, kind, value); }
                } else if (kind === "duration" && out.estimated_minutes === null) {
                    value = resolveDuration(m);
                    if (value && value >= 1 && value <= 1440) { out.estimated_minutes = value; consume(m, kind, value); }
                } else if (kind === "time" && timeValue === null) {
                    value = resolveTime(m);
                    if (value) { timeValue = value; consume(m, kind, value); }
                } else if (kind === "date" && dateValue === null) {
                    var words = text.slice(m.index, m.index + m[0].length).match(/[A-Za-z]+/g) || [];
                    if (words.some(function (w) { return WEEKDAYS[w.toLowerCase()] !== undefined && /^[A-Z]{3,}$/.test(w); })) return;
                    var r = resolveDate(m, today, semester);
                    if (r[1] && out.warnings.indexOf(r[1]) < 0) out.warnings.push(r[1]);
                    if (r[0]) { dateValue = r[0]; consume(m, kind, iso(r[0])); }
                } else if (kind === "priority" && out.priority === null) {
                    var g = m[1].toLowerCase();
                    value = /^\d$/.test(g) ? +g : (g.charAt(0) === "!" ? g.length : PRIORITY_WORDS[g]);
                    if (value) { out.priority = value; consume(m, kind, value); }
                } else if (kind === "tag") {
                    var tag = m[1] + m[2];
                    out.tags.push(tag);
                    if (out.subject === null) out.subject = subjectOf(tag, courses);
                    consume(m, kind, tag);
                }
            });
        });

        if (out.recurrence === "weekly") out.recurrence = "weekly:" + DAY_KEYS[weekday(dateValue || today)];
        if (!dateValue && (timeValue || out.recurrence)) {
            // A time alone means today, or tomorrow once that time has passed; a recurrence starts
            // at its first matching day from there.
            var start = today;
            if (timeValue) {
                var hm = timeValue.split(":").map(Number);
                start = hm[0] * 60 + hm[1] > nowMinutes ? today : add(today, 1);
            }
            dateValue = out.recurrence ? nextOccurrence(out.recurrence, start) : start;
        }
        out.due_date = dateValue ? iso(dateValue) : null;
        out.due_time = timeValue;

        var title = masked.join("").replace(/\s+/g, " ").trim();
        title = title.replace(LEAD_FILLERS, "").replace(LEAD_IMPERATIVE, "");
        for (var i = 0; i < 3; i++) {
            title = title.replace(LEAD, "").replace(TRAIL, "").replace(ONLY, "").trim().replace(/^[\s,;:-]+|[\s,;:-]+$/g, "");
        }
        out.title = title;
        out.spans.sort(function (a, b) { return a.start - b.start; });
        return out;
    }

    function fields(p) {                                // (Syllabix AI reads a line, too, and may add notes)
        var out = { title: p.title }, notes = p.notes ? [p.notes] : [];
        var needs = p.depends_on.map(function (d) { return d.id; }).filter(Boolean);
        ["subject", "priority", "due_date", "due_time", "estimated_minutes", "recurrence"].forEach(function (k) { if (p[k]) out[k] = p[k]; });
        if (needs.length) out.depends_on = needs;
        if (p.tags.length > 1) notes.push("Tags: " + p.tags.join(" "));
        if (notes.length) out.notes = notes.join("\n");
        return out;
    }

    return { parse: parse, fields: fields, nextOccurrence: function (rec, isoDate) { return iso(nextOccurrence(rec, fromIso(isoDate))); } };
}));
