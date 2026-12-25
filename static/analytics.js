/* Syllabix Analytics: Progress, Velocity & Mastery Hub.
   Data: GET /api/analytics/summary (range + course filters) and GET /api/achievements.
   Charts are inline SVG / HTML styled by theme tokens in analytics.css, so all four themes
   recolour them without any JavaScript. */
(function () {
    "use strict";

    var RANGE_KEY = "sp_an_range", COURSE_KEY = "sp_an_course", SIDE_KEY = "sp_an_side";
    var COURSE_COLORS = ["var(--accent-primary)", "var(--success)", "var(--warning)", "var(--danger)",
                         "var(--priority-low)", "var(--accent-text)", "var(--priority-medium)", "var(--text-secondary)"];
    var SVGNS = "http://www.w3.org/2000/svg";
    var csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
    var state = { range: "7d", course: "", summary: null, badges: null, inflight: null };

    function $(id) { return document.getElementById(id); }
    function el(tag, attrs) {
        var node = document.createElement(tag);
        Object.keys(attrs || {}).forEach(function (k) {
            var v = attrs[k];
            if (v === null || v === undefined || v === false) return;
            if (k === "class") node.className = v;
            else if (k === "text") node.textContent = v;
            else if (k === "style") node.setAttribute("style", v);
            else if (k.indexOf("on") === 0) node.addEventListener(k.slice(2), v);
            else node.setAttribute(k, v === true ? "" : v);
        });
        for (var i = 2; i < arguments.length; i++) {
            var c = arguments[i];
            if (c === null || c === undefined || c === false) continue;
            (Array.isArray(c) ? c : [c]).forEach(function (x) { if (x !== null && x !== undefined) node.append(x); });
        }
        return node;
    }
    function svg(tag, attrs) {
        var node = document.createElementNS(SVGNS, tag);
        Object.keys(attrs || {}).forEach(function (k) { if (attrs[k] !== null && attrs[k] !== undefined) node.setAttribute(k, attrs[k]); });
        return node;
    }
    function icon(name) {
        var s = svg("svg", { class: "ic", "aria-hidden": "true" });
        s.appendChild(svg("use", { href: "#i-" + name }));
        return s;
    }
    function store(key, value) {
        try { if (value === undefined) return localStorage.getItem(key); localStorage.setItem(key, value); } catch (e) { return null; }
        return value;
    }
    function courseColor(name) {
        var h = 0, s = String(name || "").toLowerCase();
        for (var i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
        return COURSE_COLORS[h % COURSE_COLORS.length];
    }
    function hours(min) {
        min = Math.round(min || 0);
        if (min < 60) return min + "m";
        var h = min / 60;
        return (h >= 10 ? h.toFixed(0) : h.toFixed(1).replace(/\.0$/, "")) + "h";
    }
    function hm(min) {
        min = Math.round(min || 0);
        if (min < 60) return min + " min";
        var h = Math.floor(min / 60), m = min % 60;
        return h + "h" + (m ? " " + String(m).padStart(2, "0") + "m" : "");
    }
    function parseDay(iso) { var p = iso.split("-"); return new Date(+p[0], +p[1] - 1, +p[2]); }
    function dayLabel(iso, opts) { return parseDay(iso).toLocaleDateString(undefined, opts || { weekday: "short", month: "short", day: "numeric" }); }
    function plural(n, w) { return n + " " + w + (n === 1 ? "" : "s"); }

    async function getJSON(url, signal) {
        var res = await fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" }, signal: signal });
        var data = {};
        try { data = await res.json(); } catch (e) { /* non-JSON */ }
        if (!res.ok) throw new Error(data.error || "Request failed (" + res.status + ")");
        return data;
    }
    function postJSON(url, body) {
        return fetch(url, { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf,
                                                      "X-Requested-With": "XMLHttpRequest" }, body: JSON.stringify(body) });
    }

    // ------------------------------------------------------------------ tooltip
    var tip = $("anTip");
    function showTip(text, x, y) {
        tip.textContent = text;
        tip.hidden = false;
        var r = tip.getBoundingClientRect();
        var left = Math.min(window.innerWidth - r.width - 8, Math.max(8, x - r.width / 2));
        var top = y - r.height - 12 < 8 ? y + 16 : y - r.height - 12;
        tip.style.left = left + "px";
        tip.style.top = top + "px";
    }
    function hideTip() { tip.hidden = true; }

    // ------------------------------------------------------------------ filters
    function setRange(range, opts) {
        state.range = range;
        store(RANGE_KEY, range);
        document.querySelectorAll(".an-range-btn").forEach(function (b) { b.setAttribute("aria-checked", String(b.dataset.range === range)); });
        $("anHub").dataset.range = range;
        if (!opts || !opts.silent) loadSummary();
    }
    function setCourse(course, opts) {
        state.course = course || "";
        store(COURSE_KEY, state.course);
        $("anHub").dataset.course = state.course;
        document.querySelectorAll(".an-course").forEach(function (b) {
            var on = b.dataset.course === state.course;
            b.classList.toggle("is-active", on);
            b.setAttribute("aria-pressed", String(on));
        });
        var sel = $("anCourseSelect");
        if (sel) sel.value = state.course;
        if (!opts || !opts.silent) loadSummary();
    }
    function query(extra) {
        var q = "range=" + encodeURIComponent(state.range) + (state.course ? "&course=" + encodeURIComponent(state.course) : "");
        return extra ? q + "&" + extra : q;
    }
    function syncUrl() {
        try {
            var url = new URL(location.href);
            url.searchParams.set("range", state.range);
            if (state.course) url.searchParams.set("course", state.course); else url.searchParams.delete("course");
            history.replaceState(null, "", url);
        } catch (e) { /* old browser */ }
        $("anExportCsv").href = "/api/analytics/export?format=csv&" + query();
        $("anExportJson").href = "/api/analytics/export?format=json&" + query();
    }

    async function loadSummary() {
        if (state.inflight) state.inflight.abort();
        var ctl = new AbortController();
        state.inflight = ctl;
        $("anHub").classList.add("is-loading");
        syncUrl();
        try {
            var data = await getJSON("/api/analytics/summary?" + query(), ctl.signal);
            state.summary = data;
            render(data);
        } catch (e) {
            if (e.name === "AbortError") return;
            $("anContext").textContent = e.message || "Couldn't load your analytics.";
            $("anContext").classList.add("is-error");
        } finally {
            if (state.inflight === ctl) { state.inflight = null; $("anHub").classList.remove("is-loading"); }
        }
    }

    function render(d) {
        if (d.course !== (state.course || null) && !d.course) setCourse("", { silent: true });
        $("anContext").classList.remove("is-error");
        var courseName = d.course ? "#" + ((d.courses.find(function (c) { return c.key === d.course; }) || {}).name || d.course) : "All courses";
        $("anContext").textContent = d.range.label + " · " + courseName + " · " +
            dayLabel(d.range.start, { month: "short", day: "numeric" }) + " – " + dayLabel(d.range.end, { month: "short", day: "numeric" });
        $("anStarter").hidden = !d.new_account;
        renderCourses(d.courses);
        renderKpis(d.kpis);
        renderHeat(d.heatmap);
        renderWeek(d.heatmap);
        renderEnergy(d.energy);
        renderCalibration(d.calibration);
        renderRetention(d.retention);
        renderGoal(d.goal);
        renderWins(d.wins);
    }

    function renderCourses(courses) {
        var list = $("anCourses"), sel = $("anCourseSelect");
        var items = [el("li", {}, el("button", { type: "button", class: "an-course", "data-course": "", "aria-pressed": "false" },
            el("span", { class: "an-course-dot is-all", "aria-hidden": "true" }), el("span", { class: "an-course-name", text: "All courses" })))];
        var opts = [el("option", { value: "", text: "All courses" })];
        courses.forEach(function (c) {
            items.push(el("li", {}, el("button", { type: "button", class: "an-course", "data-course": c.key, "aria-pressed": "false",
                                                  title: hm(c.focus_minutes) + " focused · " + plural(c.tasks, "task") },
                el("span", { class: "an-course-dot", style: "--course:" + courseColor(c.name), "aria-hidden": "true" }),
                el("span", { class: "an-course-name", text: "#" + c.name }),
                el("span", { class: "an-course-meta", text: c.focus_minutes ? hours(c.focus_minutes) : "" }))));
            opts.push(el("option", { value: c.key, text: "#" + c.name }));
        });
        list.replaceChildren.apply(list, items);
        sel.replaceChildren.apply(sel, opts);
        list.querySelectorAll(".an-course").forEach(function (b) { b.addEventListener("click", function () { setCourse(b.dataset.course); }); });
        setCourse(state.course, { silent: true });
    }

    // ------------------------------------------------------------------ KPIs
    function delta(node, value, unit, label) {
        node.replaceChildren();
        if (value === null || value === undefined) return false;
        var cls = value > 0 ? "is-up" : value < 0 ? "is-down" : "is-flat";
        var sign = value > 0 ? "+" : value < 0 ? "−" : "±";
        node.append(el("span", { class: "an-delta " + cls, text: sign + Math.abs(value) + unit }), " " + (label || ""));
        return true;
    }
    function renderKpis(k) {
        var f = k.focus;
        $("kpiFocus").textContent = f.minutes >= 60 ? f.hours + "h" : f.minutes + "m";
        var sub = $("kpiFocusSub");
        if (!delta(sub, f.delta_pct, "%", k.compare_label)) {
            sub.textContent = f.minutes && f.previous_minutes === 0 ? "A fresh start this period: nice." :
                f.sessions ? plural(f.sessions, "session") : "Your first session lights this up.";
        }

        var s = k.streak, grace = $("kpiGrace");
        $("kpiStreak").textContent = plural(s.current, "day");
        var ss = $("kpiStreakSub");
        if (s.status === "broken" && s.best) ss.textContent = "Fresh start. Your best is " + plural(s.best, "day") + ".";
        else if (s.status === "pending") ss.textContent = "Best " + s.best + " · study today to make it " + (s.current + 1);
        else if (s.status === "none") ss.textContent = "One session starts your streak.";
        else ss.textContent = "Best " + plural(s.best, "day");
        grace.hidden = s.status === "none" || s.status === "broken";
        var gtext = grace.querySelector("span");
        grace.classList.toggle("is-used", !s.grace_available && s.status !== "grace");
        grace.classList.toggle("is-covering", s.status === "grace");
        if (s.status === "grace") gtext.textContent = "Grace day covering yesterday";
        else if (s.grace_available) gtext.textContent = "Grace day ready";
        else gtext.textContent = "Grace day back " + dayLabel(s.next_grace, { weekday: "short" });
        grace.title = "One missed day per week won't break your streak.";

        var o = k.on_time;
        $("kpiOnTime").textContent = o.rate === null ? "—" : o.rate + "%";
        var os = $("kpiOnTimeSub");
        if (o.total) {
            os.replaceChildren(o.on_time + " of " + plural(o.total, "task") + " on time");
            if (o.delta_pts !== null && o.delta_pts !== undefined) { os.append(" · "); os.append(el("span", { class: "an-delta " + (o.delta_pts >= 0 ? "is-up" : "is-down"), text: (o.delta_pts >= 0 ? "+" : "−") + Math.abs(o.delta_pts) + " pts" })); }
        } else os.textContent = "No dated tasks finished in this range yet.";

        var a = k.accuracy;
        $("kpiAccuracy").textContent = a.raw === null ? "—" : a.raw + "%";
        var as = $("kpiAccuracySub");
        if (a.tasks) {
            as.textContent = a.calibrated !== null && a.calibrated !== a.raw
                ? a.calibrated + "% with Syllabix's calibration · " + plural(a.tasks, "task")
                : "Across " + plural(a.tasks, "finished task");
        } else as.textContent = "Finish a task you focused on to see this.";
    }

    // ------------------------------------------------------------------ heatmap
    function renderHeat(h) {
        var box = $("anHeat");
        var left = 30, top = 18, gap = 4;
        var avail = Math.max(240, (box.clientWidth || 600) - 4);
        var cell = Math.max(12, Math.min(30, Math.floor((avail - left) / h.weeks) - gap)), step = cell + gap;
        var W = left + h.weeks * step, H = top + 7 * step;
        var root = svg("svg", { viewBox: "0 0 " + W + " " + H, width: W, height: H, class: "an-heat-svg", role: "img",
                                "aria-label": h.empty ? "No focus days yet in the last 12 weeks" :
                                    h.active_days + " focus days in the last 12 weeks, " + hm(h.total_minutes) + " in total" });
        var dayNames = h.week_starts_monday ? ["Mon", "", "Wed", "", "Fri", "", ""] : ["", "Mon", "", "Wed", "", "Fri", ""];
        dayNames.forEach(function (n, i) {
            if (!n) return;
            var t = svg("text", { x: 0, y: top + i * step + cell / 2 + 4, class: "an-heat-lbl" });
            t.textContent = n;
            root.appendChild(t);
        });
        var lastMonth = null;
        h.cells.forEach(function (c, i) {
            var col = Math.floor(i / 7), row = i % 7;
            if (row === 0) {
                var m = parseDay(c.date).getMonth();
                if (m !== lastMonth) {
                    var t = svg("text", { x: left + col * step, y: 11, class: "an-heat-lbl" });
                    t.textContent = parseDay(c.date).toLocaleDateString(undefined, { month: "short" });
                    if (lastMonth !== null || col === 0) root.appendChild(t);
                    lastMonth = m;
                }
            }
            var r = svg("rect", { x: left + col * step, y: top + row * step, width: cell, height: cell, rx: Math.round(cell / 5),
                                  class: "an-hcell lv" + c.level + (c.future ? " is-future" : "") });
            if (!c.future) {
                var label = dayLabel(c.date) + " · " + (c.minutes ? hm(c.minutes) + " focus" : "No focus") +
                    (c.tasks ? " · " + plural(c.tasks, "task") + " completed" : "");
                var title = svg("title", {});
                title.textContent = label;
                r.appendChild(title);
                r.addEventListener("mousemove", function (e) { showTip(label, e.clientX, e.clientY); });
                r.addEventListener("mouseleave", hideTip);
            }
            root.appendChild(r);
        });
        box.replaceChildren(root);
        var best = 0, run = 0, bestDay = null, past = 0;
        h.cells.forEach(function (c) {
            if (c.future) return;
            past++;
            run = c.minutes > 0 ? run + 1 : 0;
            best = Math.max(best, run);
            if (c.minutes > 0 && (!bestDay || c.minutes > bestDay.minutes)) bestDay = c;
        });
        $("anHeatMeta").textContent = h.empty ? "Your first focus day shows up here." : "Last 12 weeks";
        var stats = [["Active days", h.active_days + " of " + past], ["Focus time", hm(h.total_minutes)],
                     ["Longest run", plural(best, "day")], ["Best day", bestDay ? dayLabel(bestDay.date, { month: "short", day: "numeric" }) + " · " + hm(bestDay.minutes) : "Still to come"]];
        $("anHeatStats").replaceChildren.apply($("anHeatStats"), stats.map(function (p) {
            return el("div", { class: "an-hstat" }, el("dt", { text: p[0] }), el("dd", { text: p[1] }));
        }));
    }

    // ------------------------------------------------------------------ the last 7 days
    /* The heatmap knows all days, but not at a glance how long each one was. */
    function renderWeek(h) {
        var days = h.cells.filter(function (c) { return !c.future; }).slice(-7), box = $("anWeek");
        var total = days.reduce(function (sum, c) { return sum + c.minutes; }, 0), most = Math.max.apply(null, days.map(function (c) { return c.minutes; }));
        $("anWeekMeta").textContent = total ? hm(total / 7) + " a day" : "Nothing yet";
        box.setAttribute("aria-label", "Focus per day: " + days.map(function (c) { return dayLabel(c.date, { weekday: "long" }) + " " + hm(c.minutes); }).join(", "));
        box.replaceChildren.apply(box, days.map(function (c, i) {
            return el("div", { class: "an-wday" + (i === 6 ? " is-today" : "") },
                el("span", { class: "an-wmin", text: String(c.minutes) }),
                el("span", { class: "an-wbar", style: "height:" + (most ? c.minutes / most * 100 : 0) + "%" }),
                el("span", { class: "an-wname", text: i === 6 ? "Today" : dayLabel(c.date, { weekday: "short" }) }));
        }));
    }

    // ------------------------------------------------------------------ energy
    function renderEnergy(e) {
        var box = $("anEnergy");
        var W = Math.max(260, box.clientWidth || 480), H = 180, base = 150, bw = W / 24;
        var root = svg("svg", { viewBox: "0 0 " + W + " " + H, width: W, height: H, class: "an-energy-svg", role: "img",
                                "aria-label": e.peak ? "Peak focus window " + e.peak.label : "Not enough sessions yet for an energy curve" });
        if (e.peak) {
            root.appendChild(svg("rect", { x: e.peak.start * bw, y: 6, width: (e.peak.end - e.peak.start) * bw, height: base - 6,
                                           rx: 6, class: "an-peak-band" }));
        }
        e.hours.forEach(function (h) {
            var has = h.efficiency !== null && h.efficiency !== undefined;
            var v = has ? Math.max(0.06, h.efficiency) : 0;
            var bh = has ? v * (base - 18) : 3;
            var inPeak = e.peak && h.hour >= e.peak.start && h.hour < e.peak.end;
            root.appendChild(svg("rect", { x: h.hour * bw + 2, y: base - bh, width: bw - 4, height: bh, rx: 3,
                                           class: "an-ebar" + (has ? "" : " is-empty") + (inPeak ? " is-peak" : "") }));
            var hit = svg("rect", { x: h.hour * bw, y: 0, width: bw, height: base, class: "an-ehit" });
            var label = h.label + " · " + (has ? Math.round(h.efficiency * 100) + "% focus quality · " + plural(h.sessions, "session") +
                (h.minutes ? " · " + hm(h.minutes) : "") : "no sessions yet");
            hit.addEventListener("mousemove", function (ev) { showTip(label, ev.clientX, ev.clientY); });
            hit.addEventListener("mouseleave", hideTip);
            root.appendChild(hit);
        });
        root.appendChild(svg("line", { x1: 0, x2: W, y1: base + 0.5, y2: base + 0.5, class: "an-axis" }));
        [[0, "12a"], [6, "6a"], [12, "12p"], [18, "6p"], [23, "11p"]].forEach(function (p) {
            var edge = p[0] === 0 ? "start" : p[0] === 23 ? "end" : "middle";        // on a phone the outer ones are wider than their bar
            var t = svg("text", { x: { start: 0, middle: p[0] * bw + bw / 2, end: W }[edge], y: base + 20, class: "an-axis-lbl", "text-anchor": edge });
            t.textContent = p[1];
            root.appendChild(t);
        });
        var children = [root];
        if (!e.ready) {
            box.classList.add("is-empty");
            children.push(el("p", { class: "an-empty", text: "Finish " + plural(Math.max(1, 3 - e.sessions), "more focus session") +
                " and your best hours start to show here." }));
        } else {
            box.classList.remove("is-empty");
            children.push(el("p", { class: "an-caption", text: "Taller bars: more of your sessions started then were finished without pausing or abandoning." }));
        }
        box.replaceChildren.apply(box, children);
        var peak = $("anPeak");
        peak.replaceChildren();
        if (e.peak) peak.append("Peak window ", el("strong", { text: e.peak.label }));
        else peak.textContent = e.ready ? "" : "Learning your rhythm";
    }

    // ------------------------------------------------------------------ calibration
    function renderCalibration(c) {
        var box = $("anCal"), ins = $("anInsights");
        if (c.empty) {
            box.replaceChildren(el("p", { class: "an-empty", text: "Focus on a task with an estimate to see how long things really take you." }));
            ins.replaceChildren();
            return;
        }
        var max = Math.max.apply(null, c.courses.map(function (r) { return Math.max(r.estimate_minutes, r.actual_minutes, r.focus_minutes); }).concat([1]));
        box.replaceChildren.apply(box, c.courses.map(function (r) {
            var actual = r.actual_minutes || r.focus_minutes;
            var ratio = r.ratio ? r.ratio.toFixed(2).replace(/0$/, "") + "×" : "";
            return el("div", { class: "an-cal-row" },
                el("div", { class: "an-cal-name" },
                    el("span", { class: "an-course-dot", style: "--course:" + courseColor(r.name), "aria-hidden": "true" }),
                    el("span", { class: "an-cal-title", text: "#" + r.name }),
                    ratio ? el("span", { class: "an-cal-ratio" + (r.ratio > 1.1 ? " is-long" : r.ratio < 0.9 ? " is-short" : ""), text: ratio,
                                         title: "Actual focus ÷ your estimate" }) : null),
                el("div", { class: "an-cal-bars" },
                    r.estimate_minutes ? el("div", { class: "an-cal-line" },
                        el("div", { class: "an-cal-track" }, el("div", { class: "an-cal-bar is-est", style: "width:" + Math.max(2, r.estimate_minutes / max * 100) + "%" })),
                        el("span", { class: "an-cal-val", text: hours(r.estimate_minutes) + " est" })) : null,
                    el("div", { class: "an-cal-line" },
                        el("div", { class: "an-cal-track" }, el("div", { class: "an-cal-bar is-act", style: "width:" + Math.max(2, actual / max * 100) + "%;--course:" + courseColor(r.name) })),
                        el("span", { class: "an-cal-val", text: hours(actual) + " actual" }))));
        }));
        var items = c.insights.length ? c.insights : ["Syllabix learns each course's pace once you've finished two tasks in it with focus time."];
        ins.replaceChildren.apply(ins, items.map(function (t) { return el("li", {}, icon("sparkles"), el("span", { text: t })); }));
    }

    // ------------------------------------------------------------------ retention
    function renderRetention(r) {
        var card = $("anRetention");
        card.hidden = r.empty;
        if (r.empty) return;
        $("anRetMeta").textContent = (r.average !== null ? "Average " + r.average + "% · " : "") + "weakest first";
        $("anRetList").replaceChildren.apply($("anRetList"), r.units.map(function (u) {
            var pct = u.retention;
            return el("li", { class: "an-ret-row" },
                el("div", { class: "an-ret-head" },
                    el("span", { class: "an-ret-title", text: u.title }),
                    u.course ? el("span", { class: "an-ret-course", text: "#" + u.course }) : null,
                    el("span", { class: "an-ret-val", text: pct === null ? "Not reviewed yet" : pct + "%" })),
                el("div", { class: "an-ret-track" }, el("div", { class: "an-ret-fill is-" + (u.level || "new"), style: "width:" + (pct === null ? 0 : pct) + "%" })),
                el("p", { class: "an-ret-next", text: (u.next_label === "due now" ? "Review due now" : "Next review " + u.next_label) +
                    (u.reps ? " · " + plural(u.reps, "review") + " so far" : "") }));
        }));
    }

    // ------------------------------------------------------------------ right rail
    function renderGoal(g) {
        $("anGoalBar").style.strokeDasharray = g.percent + " 100";
        $("anGoalBar").style.opacity = g.percent > 0 ? "1" : "0";      // a round cap would draw a dot at 0%
        $("anGoalBar").classList.toggle("is-done", g.status === "reached");
        $("anGoalPct").textContent = g.percent + "%";
        $("anGoalOf").textContent = hours(g.done_minutes) + " of " + hours(g.target_minutes);
        $("anGoalText").textContent = g.text;
    }

    function renderWins(w) {
        var list = $("anWins");
        list.classList.toggle("is-starter", !!w.starter);
        list.replaceChildren.apply(list, w.items.map(function (t) {
            return el("li", {}, icon(w.starter ? "sprout" : "circle-check"), el("span", { text: t }));
        }));
    }

    function badgeRow(b) {
        var tiers = b.track === "streak" ? el("span", { class: "an-tier", text: ["I", "II", "III"][b.tier - 1] || "" }) : null;
        var row = el("li", { class: "an-badge" + (b.unlocked ? " is-unlocked" : "") + (b.new ? " is-new" : ""), "data-badge": b.id },
            el("span", { class: "an-badge-ic" }, icon(b.unlocked ? b.icon : b.icon)),
            el("div", { class: "an-badge-body" },
                el("p", { class: "an-badge-name" }, el("span", { text: b.name }), tiers),
                el("p", { class: "an-badge-desc", text: b.unlocked ? b.desc : b.hint }),
                !b.unlocked && b.current > 0 ? el("div", { class: "an-micro", role: "progressbar", "aria-valuemin": "0",
                                                           "aria-valuemax": String(b.target), "aria-valuenow": String(b.current),
                                                           "aria-label": b.name + " progress" },
                    el("div", { class: "an-micro-fill", style: "width:" + Math.round(b.progress * 100) + "%" })) : null),
            el("span", { class: "an-badge-state", text: b.unlocked ? "" : b.progress_label }));
        row.title = b.desc;
        return row;
    }

    function renderBadges(a) {
        state.badges = a;
        $("anBadgeCount").textContent = a.unlocked + " / " + a.total;
        var next = $("anNext");
        if (a.next) {
            var b = a.next;
            next.hidden = false;
            next.replaceChildren(
                el("p", { class: "an-next-k", text: "Next closest" }),
                el("div", { class: "an-next-row" },
                    el("span", { class: "an-badge-ic" }, icon(b.icon)),
                    el("div", { class: "an-next-body" },
                        el("p", { class: "an-next-name", text: b.name }),
                        el("p", { class: "an-next-hint", text: b.hint }))),
                el("div", { class: "an-next-bar", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": String(b.target),
                            "aria-valuenow": String(b.current), "aria-label": b.name + " progress" },
                    el("div", { class: "an-next-fill", style: "width:" + Math.max(2, Math.round(b.progress * 100)) + "%" })),
                el("p", { class: "an-next-label", text: b.progress_label }));
        } else {
            next.hidden = false;
            next.replaceChildren(el("p", { class: "an-next-k", text: "Every badge unlocked" }),
                                 el("p", { class: "an-next-hint", text: "That's all twelve. Keep the grid lit for yourself." }));
        }
        var groups = a.categories.map(function (cat) {
            var badges = a.badges.filter(function (b) { return b.category === cat.key; })
                .sort(function (x, y) { return (y.unlocked - x.unlocked) || (y.progress - x.progress) || (x.order - y.order); });
            return el("div", { class: "an-bgroup" },
                el("p", { class: "an-bgroup-h" }, el("span", { text: cat.label }), el("span", { class: "an-bgroup-n", text: cat.unlocked + "/" + cat.total })),
                el("ul", { class: "an-blist" }, badges.map(badgeRow)));
        });
        $("anBadgeGroups").replaceChildren.apply($("anBadgeGroups"), groups);
        var classic = $("anClassic");
        classic.hidden = !a.classic_unlocked;
        classic.textContent = "You also hold " + plural(a.classic_unlocked, "classic badge") + " from earlier milestones.";
        if (a.new && a.new.length) celebrate(a.new);
    }

    var toastTimer = null;
    function celebrate(badges) {
        var toast = $("anToast"), first = badges[0];
        toast.replaceChildren(el("span", { class: "an-badge-ic" }, icon(first.icon)),
            el("div", {}, el("p", { class: "an-toast-k", text: badges.length > 1 ? plural(badges.length, "badge") + " unlocked" : "Badge unlocked" }),
                el("p", { class: "an-toast-name", text: badges.map(function (b) { return b.name; }).slice(0, 3).join(" · ") +
                    (badges.length > 3 ? " +" + (badges.length - 3) : "") })));
        toast.hidden = false;
        requestAnimationFrame(function () { toast.classList.add("is-in"); });
        clearTimeout(toastTimer);
        toastTimer = setTimeout(function () {
            toast.classList.remove("is-in");
            setTimeout(function () { toast.hidden = true; }, 300);
        }, 6000);
        postJSON("/api/achievements/seen", { ids: badges.map(function (b) { return b.id; }) }).catch(function () {});
    }

    async function loadBadges() {
        try {
            renderBadges(await getJSON("/api/achievements"));
        } catch (e) {
            $("anBadgeGroups").replaceChildren(el("p", { class: "an-empty", text: e.message || "Couldn't load your badges." }));
        }
    }

    // ------------------------------------------------------------------ export
    function setExportMenu(open) {
        $("anExportMenu").hidden = !open;
        $("anExportBtn").setAttribute("aria-expanded", String(open));
    }
    async function copyWeek() {
        var d = state.summary;
        try {
            if (!d || d.range.key !== "7d" || d.course) d = await getJSON("/api/analytics/summary?range=7d");
        } catch (e) { toast("Couldn't build the weekly summary."); return; }
        var k = d.kpis, lines = [
            "Syllabix study week · " + dayLabel(d.range.start, { month: "short", day: "numeric" }) + " – " + dayLabel(d.range.end, { month: "short", day: "numeric" }),
            "Focus: " + hm(k.focus.minutes) + " across " + plural(k.focus.sessions, "session") +
                (k.focus.delta_pct !== null && k.focus.delta_pct !== undefined ? " (" + (k.focus.delta_pct >= 0 ? "+" : "") + k.focus.delta_pct + "% vs the week before)" : ""),
            "Streak: " + plural(k.streak.current, "day") + " (best " + k.streak.best + ")",
            "On time: " + (k.on_time.total ? k.on_time.on_time + " of " + plural(k.on_time.total, "task") : "no dated tasks finished"),
            "Estimate accuracy: " + (k.accuracy.raw === null ? "not enough data yet" : k.accuracy.raw + "%" + (k.accuracy.calibrated !== null ? " (" + k.accuracy.calibrated + "% calibrated)" : "")),
            "Weekly goal: " + d.goal.percent + "% of " + hours(d.goal.target_minutes)
        ];
        if (!d.wins.starter) d.wins.items.forEach(function (w) { lines.push("• " + w); });
        var text = lines.join("\n");
        try {
            await navigator.clipboard.writeText(text);
        } catch (e) {
            var ta = el("textarea", { class: "sr-only" });
            ta.value = text;
            document.body.appendChild(ta);
            ta.select();
            try { document.execCommand("copy"); } catch (err) { /* ignore */ }
            ta.remove();
        }
        toast("Weekly stats copied to your clipboard.");
    }
    function toast(text) {
        var t = $("anToast");
        t.replaceChildren(el("span", { class: "an-badge-ic" }, icon("copy")), el("p", { class: "an-toast-name", text: text }));
        t.hidden = false;
        requestAnimationFrame(function () { t.classList.add("is-in"); });
        clearTimeout(toastTimer);
        toastTimer = setTimeout(function () { t.classList.remove("is-in"); setTimeout(function () { t.hidden = true; }, 300); }, 3500);
    }

    // ------------------------------------------------------------------ boot
    function setSide(open) {
        $("anSide").classList.toggle("is-collapsed", !open);
        $("anSideToggle").setAttribute("aria-expanded", String(open));
        store(SIDE_KEY, open ? "open" : "closed");
    }

    document.addEventListener("DOMContentLoaded", function () {
        var params = new URLSearchParams(location.search);
        var range = params.get("range") || store(RANGE_KEY) || "7d";
        if (["7d", "30d", "term", "all"].indexOf(range) < 0) range = "7d";
        setRange(range, { silent: true });
        state.course = params.get("course") || store(COURSE_KEY) || "";
        document.querySelectorAll(".an-range-btn").forEach(function (b) { b.addEventListener("click", function () { setRange(b.dataset.range); }); });
        $("anCourseSelect").addEventListener("change", function (e) { setCourse(e.target.value); });
        $("anExportBtn").addEventListener("click", function () { setExportMenu($("anExportMenu").hidden); });
        $("anCopyWeek").addEventListener("click", function () { setExportMenu(false); copyWeek(); });
        document.querySelectorAll("#anExportMenu a").forEach(function (a) { a.addEventListener("click", function () { setExportMenu(false); }); });
        document.addEventListener("click", function (e) {
            var path = e.composedPath ? e.composedPath() : [];
            if (!$("anExportMenu").hidden && !path.some(function (n) { return n.classList && n.classList.contains("an-export"); })) setExportMenu(false);
        });
        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape" && !$("anExportMenu").hidden) { setExportMenu(false); $("anExportBtn").focus(); }
        });
        $("anSideToggle").addEventListener("click", function () { setSide($("anSide").classList.contains("is-collapsed")); });
        if (store(SIDE_KEY) === "closed") setSide(false);
        window.addEventListener("scroll", hideTip, { passive: true });
        if (window.ResizeObserver) {
            var lastW = {};
            var ro = new ResizeObserver(function (entries) {
                entries.forEach(function (en) {
                    var w = Math.round(en.contentRect.width);
                    if (!state.summary || Math.abs((lastW[en.target.id] || 0) - w) < 8) return;
                    lastW[en.target.id] = w;
                    if (en.target.id === "anHeat") renderHeat(state.summary.heatmap);
                    else renderEnergy(state.summary.energy);
                });
            });
            ro.observe($("anHeat"));
            ro.observe($("anEnergy"));
        }
        loadSummary();
        loadBadges();
    });
})();
