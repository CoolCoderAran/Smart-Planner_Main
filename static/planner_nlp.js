/* Syllabix quick-add fast-parser (zero latency, offline).
 *
 * JavaScript twin of backend/planner_nlp.py: same patterns, same order, same date conventions
 * (relative_dates.py). Both run tests/fixtures/planner_nlp_cases.json, so they can't drift.
 * See planner_nlp.py for the full list of what is recognised.
 * There are no lookbehinds ("(?<=…)") in here: iPads with iPadOS 15 can't read them, and would show no Planner at all.
 *
 *   PlannerNLP.parse(text, { today: "2027-01-06", nowMinutes: 1080, semesterStart: "2027-01-11"|null,
 *                            courses: ["Biology"], tasks: [{id, title}] })
 *   -> { mode, title, priority, due_date, due_time, estimated_minutes, subject, tags, recurrence,
 *        depends_on: [{title, id}], rule_text, spans: [{start, end, kind, text, value}], warnings }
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
    var PRIORITY_WORDS = { urgent: 1, asap: 1, important: 1, critical: 1, "not urgent": 3, nonessential: 3, "non-essential": 3,
        high: 1, medium: 2, low: 3 };
    var PART_TIMES = { morning: 9 * 60, afternoon: 15 * 60, evening: 19 * 60, night: 21 * 60 };

    var WD = "(monday|mon|tuesday|tues|tue|wednesday|weds|wed|thursday|thurs|thur|thu|friday|fri|saturday|sat|sunday|sun)";
    var MON = "(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)";
    var MAX_OFFSET_DAYS = 3660, DAY_MINUTES = 24 * 60;                  // "in 99999999 weeks" is not a due date
    var NUMW = "(\\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)";
    var HOURW = "(\\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)";
    var MER = "(a\\.?m\\.?|p\\.?m\\.?)";
    var UNIT = "(h|hr|hrs|hour|hours|m|min|mins|minute|minutes)";
    var PRE = "(?:(?:due|by|on|before)\\s+)?";
    var AT = "(?:(?:at|by|before|until|till|til)\\s+)?";
    var PART = "(?:\\s+(morning|afternoon|evening|night))?";
    var END = "(?!\\w|['’]s\\b)";          // "today's lecture" is a title, not a due date
    var STOP = "(?=$|[\\s,.;!?)])";
    var DAY = WD + "(?:\\.(?=[\\s,]|$))?";

    var AFTER = /\bafter\s+["“'‘]([^"”'’]+)["”'’]/gi, QUOTED = /"[^"]*"|“[^”]*”/g;
    var PATTERNS = [
        ["recurrence", "\\bevery\\s+(day|weekday|week|" + WD + "(?:\\s*(?:/|,|&|and)\\s*" + WD + ")*)" + END],
        ["recurrence", "\\b(daily|weekly|weekdays)" + END],
        ["recurrence", "\\b(?:on\\s+)?((?:mon|tues|wednes|thurs|fri|satur|sun)days(?:\\s*(?:/|,|&|and)\\s*(?:mon|tues|wednes|thurs|fri|satur|sun)days)*)" + END],
        ["recurrence", "\\b(" + WD + "(?:\\s*/\\s*" + WD + ")+)" + END],
        ["soon", "\\bin\\s+(half\\s+an|an?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\\d{1,3})\\s*" + UNIT + END],
        ["duration", "\\b(?:for\\s+)?(an?|one)\\s+hour\\s+and\\s+a\\s+half" + END],
        ["duration", "\\b(?:for\\s+)?(half\\s+an\\s+hour|a\\s+half\\s+hour|half\\s+hour)" + END],
        ["duration", "\\b(?:for\\s+)?(\\d+)h(\\d{1,2})m?" + END],
        ["duration", "\\b(?:for\\s+)?\\d+(?:\\.\\d+)?\\s*(?:-|–|to)\\s*(\\d+(?:\\.\\d+)?)\\s*" + UNIT + END],
        ["duration", "\\b(?:for\\s+)?(\\d+(?:\\.\\d+)?)\\s*(h|hr|hrs|hour|hours)(?:\\s*(?:and\\s+)?(\\d+)\\s*(m|min|mins|minute|minutes))?" + END],
        ["duration", "\\b(?:for\\s+)?(\\d+)\\s*(m|min|mins|minute|minutes)" + END],
        ["duration", "\\b(?:for\\s+)?(a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\\s+(hours?|minutes?|mins?)" + END],
        ["range", "\\b(?:(?:from|at)\\s+)?(\\d{1,2})(?::([0-5]\\d))?\\s*" + MER + "?\\s*(?:-|–|to|until|till)\\s*(\\d{1,2})(?::([0-5]\\d))?\\s*" + MER + "?" + STOP],
        ["time", "\\b" + AT + "(\\d{1,2})(?::([0-5]\\d))?\\s*" + MER + STOP],
        ["time", "\\b" + AT + "(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)" +
            "(?:\\s+(o'?clock|fifteen|thirty|forty[\\s-]five))?\\s*" + MER + STOP],
        ["time", "\\b" + AT + HOURW + "\\s+(o['’]?clock)()" + END],
        ["time", "\\bat\\s+(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\\s+(fifteen|thirty|forty[\\s-]five)()" + END],
        ["time", "\\b" + AT + "([01]?\\d|2[0-3]):([0-5]\\d)()" + END],
        ["time", "\\b" + AT + "(noon|midnight)" + END],
        ["date", "\\b" + PRE + "(\\d{4})-(\\d{1,2})-(\\d{1,2})" + END],
        ["date", "\\b" + PRE + "(day after tomorrow|overmorrow)" + END],
        ["date", "\\b" + PRE + "(this\\s+(morning|afternoon|evening)|today|tonight)" + END],
        ["date", "\\b" + PRE + "(tomorrow|tmrw|tmr)" + PART + END],
        ["date", "\\b" + PRE + "in\\s+" + NUMW + "\\s+(days?|weeks?)" + END],
        ["date", "\\b" + PRE + "(?:end of (this |next |current )?(month|week)|(eow|eom))" + END],
        ["date", "\\b" + PRE + "next week" + END],
        ["date", "\\b" + PRE + "(this|next|the)\\s+weekend" + END],
        ["date", "\\b" + PRE + "(?:" + WD + "\\s+(?:of\\s+|in\\s+)?)?week\\s+(\\d{1,2})(?:,?\\s+" + WD + ")?" + END],
        ["date", "\\b" + PRE + DAY + ",?\\s+(?:the\\s+)?(\\d{1,2})(?:st|nd|rd|th)" + END],
        ["date", "\\b" + PRE + "(this coming |this |next |coming )?" + DAY + PART + END, /other $/i],
        ["date", "\\b" + PRE + MON + "\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?(?:,?\\s+(\\d{4}))?" + END],
        ["date", "\\b" + PRE + "(\\d{1,2})(?:st|nd|rd|th)?\\s+" + MON + "\\.?(?:,?\\s+(\\d{4}))?" + END],
        ["date", "\\b" + PRE + "(\\d{1,2})/(\\d{1,2})(?:/(\\d{2}|\\d{4}))?" + END + "(?!\\s*(?:of|pages?|hours?|cups?|way|done)\\b)"],
        ["part", "\\bin\\s+the\\s+(morning|afternoon|evening)" + END],
        ["priority", "\\b(high|medium|low)\\s+priority" + END],
        ["priority", "\\bp([1-3])" + END + "(?![-–]\\d)"],
        ["priority", "\\b(not urgent|urgent|asap|non-?essential)" + END],
        ["priority", "(!{1,3})(?=\\s|$)", /\S$/],
        ["tag", "([#!@])([A-Za-z][\\w-]*)", /[^\s(]$/],
        // These could be anything in the middle of a sentence. They count where nothing of the title follows.
        ["last time", "\\b(?:at|by|before|until|till|til)\\s+" + HOURW + "()()" + END],
        ["last date", "\\b(?:due|by|on|before)\\s+the\\s+(\\d{1,2})(?:st|nd|rd|th)" + END],
        ["last priority", "\\b(important|critical)" + END]
    ].map(function (p) {                                // [kind, pattern, what may not stand before it]
        return [p[0], new RegExp(p[1], "gi"), p[2] || (/time$/.test(p[0]) ? /after $/i : null)];             // what is to happen after 5 isn't due at 5
    });

    /* After "at 4" one of these may follow: "at 4 with Sam" is a time, "at 4 degrees" isn't. */
    var GOES_ON = /^(?:with|in|on|for|and|to|near|sharp|then)\b/i;
    var A_NAME = /\b(?:USA|Physics|Psychology|History)\s$/;              // ... Today
    var TEST_WORDS = /^\s+(?:prep|practice|test|exam|math|vocab|vocabulary|words|scores?|tutor|tutoring|registration|sections?|book)\b/i;
    /* Dictation disfluencies at the start of a transcript ("um, add a lab report ..."). */
    var LEAD_FILLERS = /^(?:(?:u+m+|u+h+m*|e+r+m+|h+m+)\b[\s,.;:-]*)+/i;
    /* Spoken minutes after a spelled-out hour ("five thirty pm"). */
    var MINUTE_WORDS = { "oclock": 0, "o'clock": 0, "o’clock": 0, fifteen: 15, thirty: 30, "forty five": 45 };
    var LEAD_IMPERATIVE = new RegExp("^(?:please\\s+)?(?:add(?:\\s+(?:a|an|the))?(?:\\s+(?:new\\s+)?task)?|(?:create|make)(?:\\s+(?:a|the))?\\s+(?:new\\s+)?task|new\\s+task" +
        "|remind\\s+me\\s+to|don['’]?t\\s+forget\\s+to|i\\s+(?:need|have)\\s+to)(?:\\s+|:|$)", "i");
    var LEAD = /^(?:due|by|on|at|for|before|and|every|of|to)\s+/i;
    var TRAIL = /\s+(?:due|by|on|at|for|before|and|every)$/i;
    var ONLY = /^(?:due|by|on|at|for|before|and|every)$/i;
    var LONELY = /(^|\s)(?:[.,;:]+|\(\s*\))(?=\s|$)/g;                   // what is left of "Wed." and "(fri)"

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
    function hhmm(minutes) { return String(Math.floor(minutes / 60)).padStart(2, "0") + ":" + String(minutes % 60).padStart(2, "0"); }
    function yearFor(month, day, threshold) {
        var y = threshold.getUTCFullYear();
        for (var i = 0; i < 2; i++) {
            var c = D(y + i, month, day);
            if (c && c >= threshold) return c;
        }
        return null;
    }
    /** The next 8th, or the next Friday the 8th. */
    function nextDay(number, today, wanted) {
        for (var i = 0; i < 13; i++) {
            var first = addMonths(today, i), d = D(first.getUTCFullYear(), first.getUTCMonth() + 1, number);
            if (d && d >= today && (wanted === null || weekday(d) === wanted)) return d;
        }
        return null;
    }
    function lowerGroups(m) { return m.slice(1).map(function (g) { return typeof g === "string" ? g.toLowerCase() : g; }); }
    function full(rx, s) { var m = new RegExp("^(?:" + rx + ")$", "i").exec(s); return m; }

    /** "SAT prep", "SUN", "study for the sat", "the sun", "USA Today": no dates. */
    function isAWord(text, m) {
        var words = m[0].match(/[A-Za-z]+/g) || [];
        if (words.some(function (w) { return WEEKDAYS[w.toLowerCase()] !== undefined && /^[A-Z]{3,}$/.test(w); })) return true;
        var before = text.slice(0, m.index), after = text.slice(m.index + m[0].length), said = m[0].toLowerCase();
        if ((said === "sat" || said === "sun") && /\b(?:the|my)\s+$/i.test(before)) return true;
        return (said === "sat" && TEST_WORDS.test(after)) || (m[0] === "Today" && A_NAME.test(before));
    }

    function resolveDate(text, today, semester) {
        var body = text.toLowerCase().replace(/^(?:due|by|on|before)\s+(?:the\s+(?=\d))?/, ""), mm;
        if ((mm = full("(\\d{4})-(\\d{1,2})-(\\d{1,2})", body))) return [D(+mm[1], +mm[2], +mm[3]), null];
        if (body === "day after tomorrow" || body === "overmorrow") return [add(today, 2), null];
        if (body === "today" || body === "tonight" || body === "this") return [today, null];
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
        if ((mm = full("(this|next|the)\\s+weekend", body))) return [add(monday(today), mm[1] === "next" ? 13 : 6), null];
        if ((mm = full("(?:" + WD + "\\s+(?:of\\s+|in\\s+)?)?week\\s+(\\d{1,2})(?:,?\\s+" + WD + ")?", body))) {
            var week = parseInt(mm[2], 10);
            if (!semester) return [null, "“week " + week + "” needs your semester start date (Syllabix AI → Rebalance week → Scheduling preferences)."];
            if (week < 1 || week > 30) return [null, null];
            var wd = mm[1] || mm[3];
            return [add(monday(semester), (week - 1) * 7 + (wd ? WEEKDAYS[wd.toLowerCase()] : 4)), null];
        }
        if ((mm = full("(?:" + WD + "\\.?,?\\s+(?:the\\s+)?)?(\\d{1,2})(?:st|nd|rd|th)", body))) {
            return [nextDay(+mm[2], today, mm[1] ? WEEKDAYS[mm[1]] : null), null];
        }
        if ((mm = full("(this coming |this |next |coming )?" + WD + "\\.?", body))) {
            var w = WEEKDAYS[mm[2].toLowerCase()];
            if ((mm[1] || "").trim() === "next") return [add(monday(today), 7 + w), null];
            return [add(today, ((w - weekday(today)) % 7 + 7) % 7), null];
        }
        var month, day, year;
        if ((mm = full(MON + "\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?(?:,?\\s+(\\d{4}))?", body))) {
            month = MONTHS[mm[1].toLowerCase()]; day = +mm[2]; year = mm[3];
        } else if ((mm = full("(\\d{1,2})(?:st|nd|rd|th)?\\s+" + MON + "\\.?(?:,?\\s+(\\d{4}))?", body))) {
            month = MONTHS[mm[2].toLowerCase()]; day = +mm[1]; year = mm[3];
        } else {
            mm = full("(\\d{1,2})/(\\d{1,2})(?:/(\\d{2}|\\d{4}))?", body);
            month = +mm[1]; day = +mm[2]; year = mm[3];
            if (year && year.length === 2) year = "20" + year;
        }
        return [year ? D(+year, month, day) : yearFor(month, day, add(today, -7)), null];            // (written down a few days late)
    }

    /** A time without AM or PM, as students mean it: 7 to 11 is in the morning, 12 to 6 in the afternoon, and 11:59 is the end of the
     *  day. `part`: the part of the day that the text names, if any. */
    function guess(hour, minute, part) {
        if (part === "morning") return hour % 12 * 60 + minute;
        if (part === "night" && hour === 12) return DAY_MINUTES - 1;
        var late = hour < 7 || (part && hour < 12) || (hour === 11 && minute === 59);
        return (late ? hour + 12 : hour) * 60 + minute;
    }
    /** The minutes of the day that "3:30" can stand for: one, or one in the morning and one in the afternoon. */
    function times(hour, minute, meridiem) {
        var h = +hour, m = +(minute || 0);
        if (meridiem) return h >= 1 && h <= 12 ? [(h % 12 + (/^p/i.test(meridiem) ? 12 : 0)) * 60 + m] : [];
        if (h > 12 || h === 0 || (hour.length === 2 && hour.charAt(0) === "0")) return h < 24 ? [h * 60 + m] : [];           // a 24-hour clock
        return [h % 12 * 60 + m, (h % 12 + 12) * 60 + m];
    }
    /** Minutes since midnight, or null. */
    function resolveTime(m, part) {
        var g = lowerGroups(m);
        if (g[0] === "noon") return 12 * 60;
        if (g[0] === "midnight") return DAY_MINUTES - 1;
        var hour = /^\d+$/.test(g[0]) ? g[0] : String(NUMBER_WORDS[g[0]]), minute = g[1] || "0";
        minute = /^\d+$/.test(minute) ? +minute : MINUTE_WORDS[minute.replace(/[\s-]+/g, " ")];
        var canBe = times(hour, minute, g[2]);
        return canBe.length === 2 ? guess(+hour, minute, part) : canBe.length ? canBe[0] : null;
    }
    /** [start, minutes] of "3-4pm", "9am to 5pm" or "3:30-4:30". null for "3-4", which may be chapters. */
    function resolveRange(m, part) {
        if (!(m[3] || m[6] || (m[2] && m[5]))) return null;
        var first = times(m[1], m[2], m[3]), second = times(m[4], m[5], m[6]), start;
        if (!first.length || !second.length) return null;
        if (first.length === 1) start = first[0];
        else if (m[6]) {                                // the later one that is over by then: 11-1pm, 3-4pm
            var before = first.filter(function (t) { return t < second[0]; });
            start = Math.max.apply(null, before.length ? before : first);
        } else start = guess(+m[1], +m[2], part);
        var after = second.filter(function (t) { return t > start; });
        var minutes = (Math.min.apply(null, after.length ? after : second) - start + DAY_MINUTES) % DAY_MINUTES;
        return minutes > 0 && minutes <= 16 * 60 ? [start, minutes] : null;
    }

    function resolveDuration(m) {
        var text = m[0].toLowerCase(), g = lowerGroups(m);
        if (text.indexOf("and a half") >= 0) return 90;
        if (text.indexOf("half") >= 0) return 30;
        if (/\d+h\d/.test(text)) return parseInt(g[0], 10) * 60 + parseInt(g[1], 10);
        if (g[0] && /^\d+(?:\.\d+)?$/.test(g[0])) {
            if (g[1].charAt(0) === "h") return Math.floor(parseFloat(g[0]) * 60 + (g.length > 2 && g[2] ? parseInt(g[2], 10) : 0) + 0.5);
            return parseInt(g[0], 10);
        }
        var n = NUMBER_WORDS[g[0]];
        return g[1].indexOf("hour") === 0 ? n * 60 : n;
    }

    function recurrenceOf(m) {
        var body = m[0].toLowerCase().replace(/^(?:every|on)\s+/, "");
        if (body === "day" || body === "daily") return "daily";
        if (body === "weekday" || body === "weekdays") return "weekly:mon,tue,wed,thu,fri";
        if (body === "week" || body === "weekly") return "weekly";
        var days = [];
        body.match(new RegExp(WD, "g")).forEach(function (w) { var d = WEEKDAYS[w]; if (days.indexOf(d) < 0) days.push(d); });
        return "weekly:" + days.sort().map(function (d) { return DAY_KEYS[d]; }).join(",");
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

    function all(rx, text, notAfter) {
        var out = [], m;
        rx.lastIndex = 0;
        while ((m = rx.exec(text)) !== null) {
            if (notAfter && notAfter.test(text.slice(0, m.index))) rx.lastIndex = m.index + 1;
            else out.push(m);
        }
        return out;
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

        var letters = text.split(""), used = [], quoted = [], dateValue = null, timeValue = null, mayBeNextWeek = false;
        var ofDay = null;                               // [start, end, minutes] of "morning" and the like
        function rest() { return letters.map(function (c, i) { return used[i] ? " " : quoted[i] ? "\x01" : c; }).join(""); }
        function use(start, end) { for (var i = start; i < end; i++) used[i] = true; }
        function consume(start, end, kind, value) {
            use(start, end);
            out.spans.push({ start: start, end: end, kind: kind, text: text.slice(start, end), value: value });
        }
        function nothingFollows(m, but) {
            var after = rest().slice(m.index + m[0].length).trimStart();
            return !after || ",.;:!?)".indexOf(after.charAt(0)) >= 0 || !!(but && but.test(after));
        }

        all(AFTER, text).forEach(function (m) {
            var title = m[1].trim();
            if (title) { out.depends_on.push({ title: title, id: resolveDep(title, tasks) }); consume(m.index, m.index + m[0].length, "depends", title); }
        });
        all(QUOTED, text).forEach(function (m) { for (var i = m.index; i < m.index + m[0].length; i++) quoted[i] = true; });
        var part = /\b(?:(morning|afternoon|evening)|(?:to)?(night))\b/i.exec(rest());
        part = part && (part[1] || part[2]).toLowerCase();

        PATTERNS.forEach(function (p) {
            var kind = p[0];
            all(p[1], rest(), p[2]).forEach(function (m) {
                var start = m.index, end = start + m[0].length, value, i;
                for (i = start; i < end; i++) if (used[i]) return;       // overlaps something already used
                if (kind === "recurrence" && out.recurrence === null) {
                    out.recurrence = recurrenceOf(m);
                    consume(start, end, kind, out.recurrence);
                } else if (kind === "soon" && timeValue === null) {
                    var count = m[1].toLowerCase(), later = nowMinutes + (count.indexOf("half") === 0 ? 30 : num(count) * (/^h/i.test(m[2]) ? 60 : 1));
                    timeValue = later % DAY_MINUTES;
                    dateValue = add(today, Math.floor(later / DAY_MINUTES));
                    consume(start, end, "time", hhmm(timeValue));
                } else if (kind === "duration" && out.estimated_minutes === null) {
                    value = resolveDuration(m);
                    if (value && value >= 1 && value <= 1440) { out.estimated_minutes = value; consume(start, end, kind, value); }
                } else if (kind === "range" && timeValue === null) {
                    value = resolveRange(m, part);
                    if (value) {
                        timeValue = value[0];
                        out.estimated_minutes = out.estimated_minutes || value[1];
                        consume(start, end, kind, hhmm(value[0]) + "-" + hhmm((value[0] + value[1]) % DAY_MINUTES));
                    }
                } else if ((kind === "time" || kind === "last time") && timeValue === null) {
                    if (kind === "last time" && !nothingFollows(m, GOES_ON)) return;
                    value = resolveTime(m, part);
                    if (value !== null) { timeValue = value; consume(start, end, "time", hhmm(value)); }
                } else if (kind === "part" && ofDay === null) {
                    ofDay = [start, end, PART_TIMES[m[1].toLowerCase()]];
                    use(start, end);
                } else if ((kind === "date" || kind === "last date") && dateValue === null) {
                    if (isAWord(text, m) || (kind === "last date" && !nothingFollows(m, GOES_ON))) return;
                    var tail = /\s+(morning|afternoon|evening|night)$/i.exec(m[0]), split = tail ? start + tail.index : end;
                    var r = resolveDate(text.slice(start, split), today, semester);
                    if (r[1] && out.warnings.indexOf(r[1]) < 0) out.warnings.push(r[1]);
                    if (!r[0]) return;
                    dateValue = r[0];
                    mayBeNextWeek = +dateValue === +today && WEEKDAYS[m[0].toLowerCase().replace(/\.+$/, "").split(/\s+/).pop()] !== undefined;
                    consume(start, split, "date", iso(dateValue));
                    if (tail) {
                        ofDay = ofDay || [split, end, PART_TIMES[tail[1].toLowerCase()]];
                        use(split, end);
                    }
                } else if ((kind === "priority" || kind === "last priority") && out.priority === null) {
                    if (kind === "last priority" && !nothingFollows(m)) return;
                    var g = m[1].toLowerCase();
                    out.priority = /^\d$/.test(g) ? +g : g.charAt(0) === "!" ? 1 : PRIORITY_WORDS[g];
                    consume(start, end, "priority", out.priority);
                } else if (kind === "tag") {
                    var tag = m[1] + m[2];
                    out.tags.push(tag);
                    if (out.subject === null) out.subject = subjectOf(tag, courses);
                    consume(start, end, kind, tag);
                }
            });
        });

        if (ofDay && timeValue === null) {              // ("monday morning at 8" has a time)
            timeValue = ofDay[2];
            consume(ofDay[0], ofDay[1], "time", hhmm(timeValue));
        }
        if (out.recurrence === "weekly") out.recurrence = "weekly:" + DAY_KEYS[weekday(dateValue || today)];
        var passed = timeValue !== null && timeValue <= nowMinutes;
        if (!dateValue && (timeValue !== null || out.recurrence)) {
            // A time alone means today, or tomorrow once that time has passed; a recurrence starts
            // at its first matching day from there.
            var from = passed ? add(today, 1) : today;
            dateValue = out.recurrence ? nextOccurrence(out.recurrence, from) : from;
        } else if (mayBeNextWeek && passed) {
            dateValue = add(dateValue, 7);
            out.spans.forEach(function (s) { if (s.kind === "date") s.value = iso(dateValue); });
        }
        out.due_date = dateValue ? iso(dateValue) : null;
        out.due_time = timeValue === null ? null : hhmm(timeValue);

        var title = letters.map(function (c, i) { return used[i] ? " " : c; }).join("").replace(/\s+/g, " ").trim();
        title = title.replace(LONELY, "$1").replace(/\s+/g, " ").trim().replace(LEAD_FILLERS, "").replace(LEAD_IMPERATIVE, "");
        for (var i = 0; i < 3; i++) {
            title = title.replace(LEAD, "").replace(TRAIL, "").replace(ONLY, "").trim().replace(/^[\s,;:-]+|[\s,;:-]+$/g, "");
        }
        out.title = title;
        out.spans.sort(function (a, b) { return a.start - b.start; });
        return out;
    }

    return { parse: parse, nextOccurrence: function (rec, isoDate) { return iso(nextOccurrence(rec, fromIso(isoDate))); } };
}));
