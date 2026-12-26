/* /calendar workspace.
 *
 * Views      Day / Week / Month / Agenda, overlap lanes, click or drag to create, drag to move, inline editor.
 * Rail       connected calendars with visibility switches, sync status, Sync now.
 * Inspector  PostgreSQL-computed stats (/api/calendar/stats), sync health, connect + feed controls.
 * Keys       T today . <- -> navigate . D W M A switch view . N new event . Esc close.
 *
 * Time is always computed in the STUDENT'S saved timezone (data-tz), never the browser's, so the
 * calendar agrees with the planner, the dashboard and the emails.
 * Pure helpers are exposed on window.SPCal for unit tests.
 */
(function () {
    "use strict";

    var ws = document.getElementById("workspace");
    if (!ws) return;
    var DEMO = ws.getAttribute("data-demo") === "true";        // a guest has no calendars to connect (backend/demo.py)
    var $ = function (s, r) { return (r || document).querySelector(s); };
    var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };

    var TZ = ws.getAttribute("data-tz") || "UTC";
    var WEEK_START = ws.getAttribute("data-week-start") === "monday" ? 1 : 0;
    var H24 = ws.getAttribute("data-time-format") === "24h";
    var PREFS = window.APP_PREFS || {};                         // what a new task starts with (Settings → Planner defaults)
    var TEXT = window.SPText;                                   // durations and times, the same on every page (prefs.js)
    var HOUR_PX = 56;
    var MIN_SNAP = 15;
    var MIN_PX = 20;                                            // no event is drawn smaller
    var VIEWS = ["day", "week", "month", "agenda"];
    var PROVIDER_NAMES = { local: "Syllabix", google: "Google Calendar", microsoft: "Outlook", apple: "iCloud", ics: ".ics" };

    /* ===================================================================== utils */
    function esc(value) {
        return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
            return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
        });
    }
    function pad(n) { return (n < 10 ? "0" : "") + n; }
    function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { /* private mode */ } return null; }
    function csrf() { var m = $('meta[name="csrf-token"]'); return m ? m.content : ""; }

    /* ------------------------------------------------------- timezone arithmetic */
    var PARTS = new Intl.DateTimeFormat("en-US", { timeZone: TZ, hourCycle: "h23", year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric" });
    function parts(ms) {
        var o = {};
        PARTS.formatToParts(new Date(ms)).forEach(function (p) { o[p.type] = parseInt(p.value, 10); });
        return { y: o.year, m: o.month, d: o.day, h: o.hour % 24, mi: o.minute, s: o.second };
    }
    function offsetMs(ms) {
        var p = parts(ms);
        return Date.UTC(p.y, p.m - 1, p.d, p.h, p.mi, p.s) - Math.floor(ms / 1000) * 1000;
    }
    /** Wall-clock time in TZ -> epoch ms (DST-safe: re-checks the offset at the result). */
    function zonedToMs(y, m, d, h, mi) {
        var guess = Date.UTC(y, m - 1, d, h || 0, mi || 0);
        var ms = guess - offsetMs(guess);
        return guess - offsetMs(ms);
    }
    function keyOf(ms) { var p = parts(ms); return p.y + "-" + pad(p.m) + "-" + pad(p.d); }
    function keyParts(key) { var a = key.split("-"); return [parseInt(a[0], 10), parseInt(a[1], 10), parseInt(a[2], 10)]; }
    function addDays(key, n) { var k = keyParts(key); var d = new Date(Date.UTC(k[0], k[1] - 1, k[2] + n)); return d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()); }
    function dowOf(key) { var k = keyParts(key); return new Date(Date.UTC(k[0], k[1] - 1, k[2])).getUTCDay(); }
    function dayStartMs(key) { var k = keyParts(key); return zonedToMs(k[0], k[1], k[2], 0, 0); }
    function weekStartKey(key) { return addDays(key, -((dowOf(key) - WEEK_START + 7) % 7)); }
    function monthFirst(key) { var k = keyParts(key); return k[0] + "-" + pad(k[1]) + "-01"; }
    function todayKey() { return keyOf(Date.now()); }
    function utcDateLabel(key, opts) { var k = keyParts(key); return new Date(Date.UTC(k[0], k[1] - 1, k[2])).toLocaleDateString("en-US", Object.assign({ timeZone: "UTC" }, opts)); }
    function timeLabel(ms) { return new Intl.DateTimeFormat("en-US", { timeZone: TZ, hour: "numeric", minute: "2-digit", hour12: !H24 }).format(new Date(ms)); }
    function shortDay(ms) { return utcDateLabel(keyOf(ms), { weekday: "short" }); }
    function hourLabel(h) { return H24 ? pad(h) + ":00" : ((h % 12) || 12) + (h < 12 ? " AM" : " PM"); }
    function hhmm(ms) { var p = parts(ms); return pad(p.h) + ":" + pad(p.mi); }
    function ago(iso) {
        if (!iso) return "never";
        var s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
        if (s < 60) return "just now";
        if (s < 3600) return Math.floor(s / 60) + "m ago";
        if (s < 86400) return Math.floor(s / 3600) + "h ago";
        return Math.floor(s / 86400) + "d ago";
    }

    /* ----------------------------------------------------------- overlap lanes */
    /** Side-by-side layout: items [{start,end}] -> adds lane/lanes. Pure, in-place. `least`: what even the shortest one takes up. */
    function layoutLanes(items, least) {
        function drawnUntil(it) { return Math.max(it.end, it.start + (least || 0)); }
        var sorted = items.slice().sort(function (a, b) { return a.start - b.start || a.end - b.end; });
        var cluster = [], clusterEnd = -Infinity;
        function flush() {
            var lanes = [];
            cluster.forEach(function (it) {
                var placed = false;
                for (var i = 0; i < lanes.length; i++) { if (lanes[i] <= it.start) { it.lane = i; lanes[i] = drawnUntil(it); placed = true; break; } }
                if (!placed) { it.lane = lanes.length; lanes.push(drawnUntil(it)); }
            });
            cluster.forEach(function (it) { it.lanes = lanes.length; });
            cluster = []; clusterEnd = -Infinity;
        }
        sorted.forEach(function (it) {
            if (cluster.length && it.start >= clusterEnd) flush();
            cluster.push(it); clusterEnd = Math.max(clusterEnd, drawnUntil(it));
        });
        if (cluster.length) flush();
        return items;
    }

    /* =================================================================== network */
    async function api(method, url, body, isForm) {
        var headers = { "X-CSRF-Token": csrf(), "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" };
        var opts = { method: method, credentials: "same-origin", headers: headers };
        if (body !== undefined && body !== null) {
            if (isForm) opts.body = body; else { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
        }
        var res;
        try { res = await fetch(url, opts); }
        catch (e) { return { ok: false, status: 0, data: { error: "Couldn’t reach the server. Check your connection and try again." } }; }
        var data = {};
        try { data = await res.json(); } catch (e) { /* non-JSON */ }
        return { ok: res.ok, status: res.status, data: data };
    }

    /* ===================================================================== state */
    var saved = store("sp_cal_view");
    var filters = { local: true, sample: true, tasks: true };
    try { Object.assign(filters, JSON.parse(store("sp_cal_filters") || "{}")); } catch (e) { /* ignore */ }
    var state = {
        view: VIEWS.indexOf(saved) >= 0 ? saved : "week",
        cursor: ws.getAttribute("data-today") || todayKey(),
        events: [], connections: [], providers: [], stats: null, sub: null, copied: null, refreshing: false, removing: null,
        token: 0, loaded: false
    };

    /* ============================================================ normalisation */
    function normalise(item) {
        var task = item.entity_type === "task";
        var allDay = !!item.is_all_day;
        var ev = {
            id: item.id, kind: task ? "task" : "event", title: item.title || "(No title)", allDay: allDay,
            description: item.description || "", location: item.location || "", category: item.category || "",
            provider: item.provider || "local", connectionId: item.connection_id || null,
            sync: item.sync_status || "local", note: item.conflict_note || "", error: item.sync_error || "",
            sample: !!item.is_sample, readOnly: !!item.read_only, done: !!item.completed, why: item.why || null, raw: item
        };
        if (allDay) {
            ev.startKey = String(item.start_time).slice(0, 10);
            ev.endKey = String(item.end_time).slice(0, 10);
            if (ev.endKey <= ev.startKey) ev.endKey = addDays(ev.startKey, 1);
            ev.start = dayStartMs(ev.startKey); ev.end = dayStartMs(ev.endKey);
        } else {
            ev.start = Date.parse(item.start_time); ev.end = Date.parse(item.end_time);
            if (!(ev.end > ev.start)) ev.end = ev.start + 30 * 60000;
            ev.startKey = keyOf(ev.start);
        }
        if (task && !allDay) { var d = keyParts(item.due_date), t = item.due_time.split(":"); ev.due = zonedToMs(d[0], d[1], d[2], +t[0], +t[1]); }
        return ev;
    }
    /** Where a deadline is shown, as the server does it (calendar_sync._deadline_mark): any time that day is a line at the top of the day,
     *  a time of its own a mark that ends then. */
    function deadline(date, time) {
        if (!time || time === "23:59") return { is_all_day: 1, start_time: date, end_time: addDays(date, 1) };
        var d = keyParts(date), t = time.split(":"), due = zonedToMs(d[0], d[1], d[2], +t[0], +t[1]), from = Math.max(dayStartMs(date), due - 30 * 60000);
        return { is_all_day: 0, start_time: new Date(from).toISOString(), end_time: new Date(from === due ? due + 30 * 60000 : due).toISOString() };
    }
    /** "9:00 AM – 9:50 AM", also over one night ("10:00 PM – 6:00 AM"), and with the days if it lasts longer. */
    function whenLabel(ev) {
        if (ev.kind === "task") return ev.allDay ? "Due" : "Due " + timeLabel(ev.due);
        if (ev.allDay) return "All day";
        var days = ev.end - dayStartMs(addDays(ev.startKey, 1)) > 12 * 3600000;
        return (days ? shortDay(ev.start) + " " : "") + timeLabel(ev.start) + " – " + (days ? shortDay(ev.end) + " " : "") + timeLabel(ev.end);
    }
    /** The same for one of its days: what went on since the day before is there "until 6:00 AM". */
    function dayLabel(ev, seg, key) {
        if (ev.allDay || ev.kind === "task" || (ev.start >= seg.start && ev.end <= seg.end)) return whenLabel(ev);
        if (ev.start < seg.start && ev.end > seg.end) return "All day";
        return ev.start < seg.start ? "Until " + timeLabel(ev.end) : "From " + timeLabel(ev.start);
    }
    function providerClass(ev) { return ev.sample ? "p-sample" : "p-" + ev.provider; }
    function connectionFor(ev) { return state.connections.filter(function (c) { return c.id === ev.connectionId; })[0]; }
    function isVisible(ev) {
        if (ev.kind === "task") return filters.tasks;
        if (ev.sample) return filters.sample;
        if (ev.connectionId) { var c = connectionFor(ev); return c ? c.visible : true; }
        return filters.local;
    }
    /** The slice of an event that falls on one local day (multi-day timed events split by day). */
    function segment(ev, key) {
        if (ev.allDay) return (ev.startKey <= key && key < ev.endKey) ? { start: dayStartMs(key), end: dayStartMs(addDays(key, 1)), allDay: true } : null;
        var ds = dayStartMs(key), de = dayStartMs(addDays(key, 1));
        var s = Math.max(ev.start, ds), e = Math.min(ev.end, de);
        return e > s ? { start: s, end: e, allDay: false } : null;
    }
    function eventsOn(key) {
        return state.events.filter(isVisible).map(function (ev) { var seg = segment(ev, key); return seg ? { ev: ev, seg: seg } : null; }).filter(Boolean);
    }

    /* ================================================================ rendering */
    var view = $("#calView");

    /* Why a study block is where it is (backend/trust.py). Narrow columns only have room for the icon. */
    function whyTitle(ev) { return "Why here? " + ev.why.facts.join(" · "); }
    function whyLine(ev) {
        return ev.why ? '<span class="why why-' + ev.why.kind + '" title="' + esc(whyTitle(ev)) + '"><svg class="ic" aria-hidden="true"><use href="#i-' + ev.why.icon + '"/></svg><span>' + esc(ev.why.text) + "</span></span>" : "";
    }
    function badgesFor(ev, compact, whyBeside) {
        var out = [];
        if (ev.sample) out.push('<span class="badge badge-sample">Sample</span>');
        if (ev.sync === "conflict") out.push('<span class="badge badge-conflict" title="' + esc(ev.note) + '"><svg class="ic" aria-hidden="true"><use href="#i-triangle-alert"/></svg>Conflict</span>');
        else if (ev.sync === "error") out.push('<span class="badge badge-error" title="' + esc(ev.error) + '">Sync error</span>');
        else if (ev.sync === "pending") out.push('<span class="badge badge-pending">Syncing</span>');
        if (ev.why && compact && !whyBeside) out.push('<span class="badge badge-why" title="' + esc(whyTitle(ev)) + '"><svg class="ic" aria-hidden="true"><use href="#i-' + ev.why.icon + '"/></svg></span>');
        if (ev.readOnly && !compact) out.push('<span class="badge" title="Read-only calendar"><svg class="ic" aria-hidden="true"><use href="#i-lock"/></svg></span>');
        return out.length ? '<span class="ev-badges">' + out.join("") + "</span>" : "";
    }
    function evLabel(ev) {
        return ev.title + ", " + whenLabel(ev).replace(" – ", " to ") + (ev.sample ? ", sample" : "") + (ev.kind === "task" ? ", task" : "") + (ev.done ? ", done" : "") +
            ", " + (PROVIDER_NAMES[ev.provider] || "") + (ev.why ? ". Why here: " + ev.why.text : "");
    }
    function classes(ev) { return providerClass(ev) + (ev.kind === "task" ? " is-task" : "") + (ev.sample ? " is-sample" : "") + (ev.done ? " is-done" : ""); }
    function identity(ev) { return ' data-id="' + ev.id + '" data-kind="' + ev.kind + '" aria-label="' + esc(evLabel(ev)) + '"'; }
    function chip(ev, key) {
        var time = ev.allDay || ev.startKey < key ? "" : timeLabel(ev.due || ev.start).replace(":00", "").replace(" ", "").toLowerCase();
        return '<button type="button" class="mo-chip ' + classes(ev) + '"' + identity(ev) + ">" + (time ? '<span class="t">' + esc(time) + "</span>" : "") + '<span class="n">' + esc(ev.title) + "</span></button>";
    }

    function rangeKeys() {
        var c = state.cursor;
        if (state.view === "day") return { from: c, to: addDays(c, 1) };
        if (state.view === "week") { var w = weekStartKey(c); return { from: w, to: addDays(w, 7) }; }
        if (state.view === "month") { var g = weekStartKey(monthFirst(c)); return { from: g, to: addDays(g, 42) }; }
        return { from: c, to: addDays(c, 30) };
    }
    function rangeLabel() {
        var c = state.cursor, r = rangeKeys();
        if (state.view === "day") return utcDateLabel(c, { weekday: "long", month: "short", day: "numeric", year: "numeric" });
        if (state.view === "month") return utcDateLabel(c, { month: "long", year: "numeric" });
        if (state.view === "agenda" && c === todayKey()) return "Next 30 days";
        var last = addDays(r.to, -1), a = keyParts(r.from), b = keyParts(last);
        var left = utcDateLabel(r.from, { month: "short", day: "numeric" });
        // Same month: "Dec 20 – 26, 2026". (Asking Intl for day+year alone yields "2026 (day: 26)".)
        if (a[1] === b[1]) return left + " – " + b[2] + ", " + b[0];
        return left + " – " + utcDateLabel(last, { month: "short", day: "numeric", year: "numeric" });
    }

    /** Where a moment is in the column of a day: by the clock on the wall, like the labels beside it. Not by the hours since
     *  midnight, because a day on which the clocks change has 23 or 25 of them (or, in some countries, no midnight). */
    function hourOf(ms, key) { var day = keyOf(ms), p = parts(ms); return day < key ? 0 : day > key ? 24 : p.h + p.mi / 60; }

    function renderTimeGrid(days) {
        var today = todayKey(), n = days.length;
        var head = '<div class="wk-head"><div class="wk-cols" style="--days:' + n + '"><div></div>' + days.map(function (k) {
            var tag = n > 1 ? "button" : "div";
            return "<" + tag + ' class="wk-dayhead' + (k === today ? " is-today" : "") + '"' + (n > 1 ? ' type="button" data-goto="' + k + '" aria-label="' + esc(utcDateLabel(k, { weekday: "long", month: "long", day: "numeric" })) + '"' : "") + '><span class="dow">' + utcDateLabel(k, { weekday: "short" }) + '</span><span class="num">' + keyParts(k)[2] + "</span></" + tag + ">";
        }).join("") + "</div>";
        var allDayAny = false;
        var allday = '<div class="wk-allday" style="--days:' + n + '"><div class="wk-allday-label">All day</div>' + days.map(function (k) {
            var items = eventsOn(k).filter(function (x) { return x.seg.allDay; });
            if (items.length) allDayAny = true;
            return '<div class="wk-allday-cell">' + items.map(function (x) {
                return '<button type="button" class="ev ' + classes(x.ev) + '"' + identity(x.ev) + '><span class="ev-title">' + esc(x.ev.title) + "</span>" + badgesFor(x.ev, true) + "</button>";
            }).join("") + "</div>";
        }).join("") + "</div>";
        head += (allDayAny ? allday : "") + "</div>";

        var gutter = '<div class="wk-gutter">' + Array.apply(null, Array(24)).map(function (_, h) { return h === 0 ? "" : '<span style="top:' + h * HOUR_PX + 'px">' + hourLabel(h) + "</span>"; }).join("") + "</div>";
        var nowMs = Date.now();
        var cols = days.map(function (k) {
            var items = eventsOn(k).filter(function (x) { return !x.seg.allDay; }).map(function (x) {
                return { ev: x.ev, start: hourOf(x.seg.start, k), end: hourOf(x.seg.end, k) };
            });
            layoutLanes(items, (MIN_PX + 2) / HOUR_PX);
            var html = items.map(function (it) {
                var top = it.start * HOUR_PX;
                var height = Math.max((it.end - it.start) * HOUR_PX - 2, MIN_PX);
                var ev = it.ev, time = whenLabel(ev);
                return '<button type="button" class="ev ' + classes(ev) + (height > 5 * HOUR_PX ? " is-long" : "") + '"' + identity(ev) + ' style="top:' + top.toFixed(1) + "px;height:" + height.toFixed(1) + "px;left:calc(" + (it.lane / it.lanes * 100).toFixed(2) + "% + 2px);width:calc(" + (100 / it.lanes).toFixed(2) + '% - 4px)">' +
                    '<span class="ev-title">' + esc(ev.title) + "</span>" + (height >= 34 ? '<span class="ev-time">' + esc(time) + badgesFor(ev, n > 1 || height < 52, n === 1) + (n === 1 ? whyLine(ev) : "") + "</span>"
                        : n === 1 ? whyLine(ev) : "") + "</button>";
            }).join("");
            var now = (k === today) ? '<div class="wk-now" style="top:' + (hourOf(nowMs, k) * HOUR_PX).toFixed(1) + 'px" aria-hidden="true"></div>' : "";
            return '<div class="wk-col' + (k === today ? " is-today" : "") + '" data-day="' + k + '">' + html + now + "</div>";
        }).join("");
        return '<div class="wk' + (n === 1 ? " is-day" : "") + '">' + head + '<div class="wk-body" style="--days:' + n + '">' + gutter + cols + "</div></div>";
    }

    function renderMonth() {
        var r = rangeKeys(), today = todayKey(), month = keyParts(state.cursor)[1];
        var dows = [];
        for (var i = 0; i < 7; i++) dows.push("<div>" + utcDateLabel(addDays(r.from, i), { weekday: "short" }) + "</div>");
        var cells = [];
        for (var d = 0; d < 42; d++) {
            var k = addDays(r.from, d);
            var items = eventsOn(k).sort(function (a, b) { return (b.seg.allDay - a.seg.allDay) || (a.seg.start - b.seg.start); });
            var shown = items.slice(0, 3), more = items.length - shown.length;
            cells.push('<div class="mo-cell' + (keyParts(k)[1] !== month ? " is-dim" : "") + (k === today ? " is-today" : "") + '" data-day="' + k + '"><span class="mo-num">' + keyParts(k)[2] + "</span>" +
                shown.map(function (x) { return chip(x.ev, k); }).join("") + (more > 0 ? '<button type="button" class="mo-more" data-goto-day="' + k + '" aria-label="' + more + " more on " + esc(utcDateLabel(k, { month: "long", day: "numeric" })) + '">+' + more + "<span> more</span></button>" : "") + "</div>");
        }
        return '<div class="mo"><div class="mo-head">' + dows.join("") + '</div><div class="mo-grid">' + cells.join("") + "</div></div>";
    }

    function renderAgenda() {
        var r = rangeKeys(), today = todayKey(), html = "";
        for (var d = 0; d < 30; d++) {
            var k = addDays(r.from, d);
            var items = eventsOn(k).sort(function (a, b) { return (b.seg.allDay - a.seg.allDay) || (a.seg.start - b.seg.start); });
            if (!items.length) continue;
            html += '<section class="ag-day' + (k === today ? " is-today" : "") + '"><div class="ag-date"><div class="dow">' + utcDateLabel(k, { weekday: "short" }) + ", " + utcDateLabel(k, { month: "short" }) + '</div><div class="num">' + keyParts(k)[2] + '</div></div><div class="ag-items">' +
                items.map(function (x) {
                    var ev = x.ev, time = dayLabel(ev, x.seg, k);
                    var sub = [ev.location, PROVIDER_NAMES[ev.provider] || "", ev.kind === "task" ? "Task" : ""].filter(Boolean).join(" · ");
                    return '<button type="button" class="ag-item ' + classes(ev) + '"' + identity(ev) + '><span class="ag-time">' + esc(time) + '</span><span class="ag-main"><span class="ag-title">' + esc(ev.title) + '</span><span class="ag-sub">' + esc(sub) + "</span>" + whyLine(ev) + "</span>" + badgesFor(ev) + "</button>";
                }).join("") + "</div></section>";
        }
        return '<div class="ag">' + (html || '<div class="ag-empty"><svg class="ic" aria-hidden="true"><use href="#i-calendar-check"/></svg><p>Nothing scheduled in ' + (state.cursor === today ? "the next" : "these") + " 30 days.</p></div>") + "</div>";
    }

    /** What has the keyboard focus, in a way that finds it again after everything was drawn anew. */
    function focused() {
        var at = document.activeElement;
        if (!at || at === view || !view.contains(at)) return null;
        var names = ["data-id", "data-kind", "data-goto", "data-goto-day"].filter(function (n) { return at.hasAttribute(n); });
        var day = at.closest("[data-day]"), same = names.map(function (n) { return "[" + n + '="' + at.getAttribute(n) + '"]'; }).join("");
        return same ? (day ? ['[data-day="' + day.getAttribute("data-day") + '"] ' + same, same] : [same]) : null;
    }

    function renderView(keepScroll) {
        if (held && held.on) return;                             // what is being dragged stays in the hand; letting go draws everything
        var scroll = view.scrollTop, left = view.scrollLeft, focus = focused();
        var html;
        if (state.view === "month") html = renderMonth();
        else if (state.view === "agenda") html = renderAgenda();
        else if (state.view === "day") html = renderTimeGrid([state.cursor]);
        else { var w = weekStartKey(state.cursor); html = renderTimeGrid([0, 1, 2, 3, 4, 5, 6].map(function (i) { return addDays(w, i); })); }
        view.innerHTML = html;
        $("#calRange").textContent = rangeLabel();
        $$(".cal-views [data-view]").forEach(function (b) { b.setAttribute("aria-selected", String(b.getAttribute("data-view") === state.view)); });
        var head = $(".wk-head", view), today = $(".wk-col.is-today", view);
        if (head) view.style.setProperty("--head", head.offsetHeight + "px");       // below it stays the name of an event that is longer than the page
        if (keepScroll) { view.scrollTop = scroll; view.scrollLeft = left; }
        else if (state.view === "week" || state.view === "day") {
            view.scrollTop = Math.max(0, (parts(Date.now()).h - 1.5) * HOUR_PX);
            view.scrollLeft = today && view.scrollWidth > view.clientWidth ? today.offsetLeft - $(".wk-gutter", view).offsetWidth - 8 : 0;      // on a phone only some days have room
        }
        else view.scrollTop = 0;
        if (focus) {                                             // a refresh in the background must not throw anybody back to the top of the page
            var again = focus.map(function (s) { return $(s, view); }).filter(Boolean)[0] || view;
            again.focus({ preventScroll: true });
        }
    }

    /* ============================================================ data loading */
    var loaded = [], changes = [];                               // what the server said, and what was changed since (see change)
    function showEvents(keepScroll) {
        state.events = changes.reduce(function (events, show) { return show(events); }, loaded);
        renderView(keepScroll);
    }
    async function loadEvents(keepScroll) {
        var token = ++state.token, r = rangeKeys();
        var res = await api("GET", "/api/calendar/feed?start=" + encodeURIComponent(new Date(dayStartMs(addDays(r.from, -1))).toISOString()) + "&end=" + encodeURIComponent(new Date(dayStartMs(addDays(r.to, 1))).toISOString()));
        if (token !== state.token) return;                       // a newer navigation superseded this one
        if (!res.ok) { alertBar("error", "We couldn’t load your calendar. " + esc(res.data.error || ""), "load"); return; }
        clearAlert("load");
        loaded = (res.data.feed || []).map(normalise);
        state.loaded = true;
        showEvents(keepScroll);
        renderRail();
    }
    async function loadConnections() {
        var res = await api("GET", "/api/calendar/connections");
        if (!res.ok) return;
        state.connections = res.data.connections || []; state.providers = res.data.providers || []; state.refreshing = !!res.data.refreshing;
        renderRail(); renderConnectPanel(); renderAlerts();
        if (state.refreshing) setTimeout(function () { refreshAll(true); }, 4500);
    }
    async function loadStats() {
        var res = await api("GET", "/api/calendar/stats");
        if (!res.ok) { $("#inspStats").innerHTML = '<section class="insp-section"><p class="insp-note">Stats are unavailable right now.</p></section>'; return; }
        state.stats = res.data; renderStats(); renderSyncHealth();
    }
    async function loadSubscription() {
        var res = await api("GET", "/api/calendar/subscription");
        if (res.ok) { state.sub = res.data; renderConnectPanel(); }
    }
    function refreshAll(keepScroll) { return Promise.all([loadEvents(keepScroll), loadConnections(), loadStats()]); }

    /* ================================================================ alerts */
    var alerts = {};
    function alertBar(kind, html, key, action) { alerts[key] = { kind: kind, html: html, action: action }; renderAlerts(); }
    function clearAlert(key) { if (alerts[key]) { delete alerts[key]; renderAlerts(); } }
    function renderAlerts() {
        var all = Object.keys(alerts).map(function (k) { return [k, alerts[k]]; });
        state.connections.forEach(function (c) {
            if (c.status === "needs_reauth") all.push(["conn-" + c.id, { kind: "error", html: "<strong>" + esc(c.name) + "</strong> needs to be reconnected. " + esc(c.last_error || ""), action: { label: "Reconnect", connect: c.provider } }]);
            else if (c.status === "error" && c.last_error) all.push(["conn-" + c.id, { kind: "warn", html: "<strong>" + esc(c.name) + "</strong> couldn’t sync: " + esc(c.last_error), action: { label: "Retry", sync: c.id } }]);
            else if (!c.can_write && (c.provider === "google" || c.provider === "microsoft")) all.push(["conn-" + c.id, { kind: "warn", html: "<strong>" + esc(c.name) + "</strong> is connected read-only, so new and edited events can’t be sent to it.", action: { label: "Reconnect with edit access", connect: c.provider } }]);
        });
        var box = $("#calAlerts");
        box.innerHTML = all.map(function (a) {
            var x = a[1], dismissible = a[0].indexOf("conn-") !== 0;
            return '<div class="cal-alert is-' + x.kind + '" data-alert="' + esc(a[0]) + '"><span class="grow">' + x.html + "</span>" +
                (x.action ? '<button type="button" class="btn btn-ghost btn-sm" data-alert-action="' + esc(a[0]) + '">' + esc(x.action.label) + "</button>" : "") +
                (dismissible ? '<button type="button" class="icon-btn icon-btn-sm" data-alert-dismiss="' + esc(a[0]) + '" aria-label="Dismiss"><svg class="ic ic-sm" aria-hidden="true"><use href="#i-x"/></svg></button>' : "") + "</div>";
        }).join("");
        box._map = all;
    }

    /* ==================================================================== rail */
    function renderRail() {
        var list = $("#calList");
        var counts = { local: 0, sample: 0, task: 0 }, r = rangeKeys(), from = dayStartMs(r.from), to = dayStartMs(r.to);
        state.events.forEach(function (e) { if (e.start >= to || e.end <= from) return; if (e.kind === "task") counts.task++; else if (e.sample) counts.sample++; else if (!e.connectionId) counts.local++; });
        function sw(on, label, attrs) { return '<button type="button" class="cal-switch" role="switch" aria-checked="' + on + '" aria-label="' + esc(label) + '" ' + attrs + "></button>"; }
        var rows = [];
        rows.push('<li class="cal-row p-local"><span class="dot"></span><span class="cal-row-main rail-label"><span class="cal-row-name">Syllabix</span><span class="cal-row-sub">' + counts.local + " in view</span></span>" + sw(filters.local, "Show Syllabix events", 'data-filter="local"') + "</li>");
        rows.push('<li class="cal-row p-detached"><span class="dot"></span><span class="cal-row-main rail-label"><span class="cal-row-name">Tasks</span><span class="cal-row-sub">' + counts.task + " due in view</span></span>" + sw(filters.tasks, "Show task deadlines", 'data-filter="tasks"') + "</li>");
        if (counts.sample) rows.push('<li class="cal-row p-sample"><span class="dot"></span><span class="cal-row-main rail-label"><span class="cal-row-name">Sample data</span><span class="cal-row-sub">' + counts.sample + " in view</span></span>" + sw(filters.sample, "Show sample events", 'data-filter="sample"') + "</li>");
        state.connections.forEach(function (c) {
            var sub, cls = "";
            if (c.status === "needs_reauth") { sub = "Reconnect needed"; cls = "is-error"; }
            else if (c.status === "error") { sub = "Error"; cls = "is-error"; }
            else sub = syncedLabel(c);
            rows.push('<li class="cal-row p-' + esc(c.provider) + '" data-conn="' + c.id + '" title="' + esc(c.last_error || c.account || "") + '"><span class="dot"></span><span class="cal-row-main rail-label"><span class="cal-row-name">' + esc(c.name) + '</span><span class="cal-row-sub ' + cls + '" data-sub>' + esc(sub) + "</span></span>" +
                (c.needs_reauth ? '<button type="button" class="cal-reconnect rail-label" data-connect="' + esc(c.provider) + '">Reconnect</button>' : sw(c.visible, "Show " + c.name, 'data-conn-visible="' + c.id + '"')) + "</li>");
        });
        var have = {}; state.connections.forEach(function (c) { have[c.provider] = true; });
        state.providers.forEach(function (provider) {
            var p = provider.id;
            if (have[p] || p === "ics" || !provider.configured || DEMO) return;
            rows.push('<li class="cal-row p-' + p + ' is-idle"><span class="dot"></span><button type="button" class="cal-row-main rail-label" style="background:none;border:0;padding:0;text-align:left" data-add="' + p + '"><span class="cal-row-name">' + esc(PROVIDER_NAMES[p]) + '</span><span class="cal-row-sub">Not connected</span></button></li>');
        });
        list.innerHTML = rows.join("");
    }
    function syncedLabel(c) { return (c.is_file ? "Imported " : "Synced ") + ago(c.last_synced_at) + (c.account ? " · " + c.account : ""); }
    function tickRail() {
        $$("[data-conn]").forEach(function (row) {
            var c = state.connections.filter(function (x) { return x.id === +row.getAttribute("data-conn"); })[0], s = $("[data-sub]", row);
            if (c && s && c.status === "connected") s.textContent = syncedLabel(c);
        });
    }

    var syncing = false;
    async function syncAll() {
        if (syncing) return; syncing = true;
        var btn = $("#syncAllBtn"), status = $("#syncStatus");
        btn.disabled = true; btn.querySelector("svg").classList.add("spin"); status.classList.remove("is-error"); status.textContent = "Syncing…";
        var res = await api("POST", "/api/calendar/sync", {});
        btn.disabled = false; btn.querySelector("svg").classList.remove("spin"); syncing = false;
        if (!res.ok) { status.classList.add("is-error"); status.textContent = res.data.error || "Sync failed."; return; }
        var r = res.data.results || [], failed = r.filter(function (x) { return x.status !== "ok"; });
        function sum(key) { return r.reduce(function (n, x) { return n + x[key]; }, 0); }
        if (!r.length) status.textContent = state.connections.length ? "Imported files stay as they are." : "No calendars connected yet.";
        else if (failed.length) { status.classList.add("is-error"); status.textContent = failed.length + " of " + r.length + " couldn’t sync. See the alerts above."; }
        else status.textContent = "Up to date · " + sum("pulled") + " in, " + sum("pushed") + " out" + (sum("conflicts") ? " · " + sum("conflicts") + " conflict" + (sum("conflicts") > 1 ? "s" : "") : "");
        await refreshAll(true);
    }

    /* =============================================================== inspector */
    function renderStats() {
        var s = state.stats, el = $("#inspStats");
        if (!s) return;
        var w = s.week, max = Math.max(w.scheduled_hours, w.last_week_hours, 1);
        var delta = w.delta_pct == null ? "" : '<span class="trend ' + (w.delta_pct >= 0 ? "is-up" : "is-down") + '">' + (w.delta_pct > 0 ? "+" : "") + w.delta_pct + '% <span class="sr-only">versus last week</span></span>';
        var p = s.next_72h.pressure;
        el.innerHTML =
            '<section class="insp-section" data-stat="week"><div class="insp-title"><h3>Scheduled this week</h3>' + delta + '</div><div class="stat-row"><span class="stat-big">' + w.scheduled_hours + '<small> h</small></span><span class="muted">' + w.events + " event" + (w.events === 1 ? "" : "s") + "</span></div>" +
            '<div class="cmp"><div class="cmp-row"><span>This week</span><span class="meter"><span style="width:' + (w.scheduled_hours / max * 100).toFixed(0) + '%"></span></span><span class="val">' + w.scheduled_hours + ' h</span></div><div class="cmp-row"><span>Last week</span><span class="meter"><span style="width:' + (w.last_week_hours / max * 100).toFixed(0) + '%;opacity:.55"></span></span><span class="val">' + w.last_week_hours + " h</span></div></div></section>" +
            '<section class="insp-section" data-stat="shape"><div class="insp-title"><h3>This week’s shape</h3></div>' +
            '<p class="insp-note">' + (s.busiest_day ? "Busiest: <strong>" + esc(s.busiest_day.weekday) + "</strong> with " + s.busiest_day.hours + " h scheduled." : "Nothing scheduled yet this week.") + "</p>" +
            '<div class="insp-title"><span class="insp-note">Overlapping events</span><span class="chip ' + (s.overlap_conflicts ? "chip-tight" : "chip-light") + '" data-stat="overlaps">' + (s.overlap_conflicts ? s.overlap_conflicts + " to resolve" : "None") + "</span></div></section>" +
            '<section class="insp-section" data-stat="focus"><div class="insp-title"><h3>Free focus windows</h3><span class="muted">' + s.focus_free_hours + " h free</span></div>" +
            (s.focus_windows.length ? '<ul class="win-list">' + s.focus_windows.map(function (f, i) { return '<li><button type="button" class="win-btn" data-window="' + i + '" title="Block this time"><span class="win-when">' + esc(f.weekday) + " " + esc(f.start) + " – " + esc(f.end) + '</span><span class="win-len">' + TEXT.duration(f.minutes) + "</span></button></li>"; }).join("") + "</ul>" : '<p class="insp-note">No open gaps of 45 minutes or more in the next 3 days.</p>') + "</section>" +
            '<section class="insp-section" data-stat="load"><div class="insp-title"><h3>Next 72 hours</h3>' + (p ? '<span class="chip chip-' + p.level + '">' + esc(p.label) + "</span>" : "") + '</div><div class="stat-row"><span class="stat-big">' + s.next_72h.scheduled_hours + '<small> h</small></span><span class="muted">' + s.next_72h.events + " scheduled</span></div>" +
            (p ? '<div class="meter meter-' + p.level + '" role="img" aria-label="' + p.pct + ' percent of free time committed"><span style="width:' + Math.min(p.pct, 100) + '%"></span></div><p class="insp-note">' + p.task_count + " deadline" + (p.task_count === 1 ? "" : "s") + " · " + p.work_hours + " h of work vs " + p.capacity_hours + " h free</p>" : "") + "</section>";
    }

    function renderSyncHealth() {
        var s = state.stats; if (!s) return;
        var sy = s.sync, label = { healthy: "Healthy", attention: "Needs attention", none: "Not connected" }[sy.state];
        var chip = { healthy: "chip-light", attention: "chip-over", none: "chip-soon" }[sy.state];
        $("#inspSync").innerHTML = '<section class="insp-section" data-stat="sync"><div class="insp-title"><h3>Sync health</h3><span class="chip ' + chip + '">' + label + "</span></div>" +
            '<p class="insp-note">' + sy.connections + " connected · " + sy.pending + " waiting to send · " + sy.errors + " with errors · " + sy.sync_conflicts + " sync conflict" + (sy.sync_conflicts === 1 ? "" : "s") + "</p>" +
            (sy.history.length ? '<ul class="hist-list">' + sy.history.slice(0, 5).map(function (h) {
                var what = h.status === "error" ? (h.error || "Failed") : "in " + h.pulled + " · out " + h.pushed + (h.deleted ? " · removed " + h.deleted : "") + (h.conflicts ? " · " + h.conflicts + " conflict" : "");
                return '<li><span class="when">' + esc(ago(h.at)) + '</span><span class="what ' + (h.status === "error" ? "is-error" : "") + '" title="' + esc(what) + '">' + esc((PROVIDER_NAMES[h.provider] || h.provider) + ": " + what) + "</span></li>";
            }).join("") + "</ul>" : '<p class="insp-note">No syncs yet.</p>') + "</section>";
    }

    /* A refresh in the background replaces the button at any moment, so what was copied is remembered here and not on it. */
    function copyLabel() { return state.copied === state.sub.url ? " Copied" : " Copy"; }
    function sayCopied(url) { state.copied = url; var b = $('[data-action="copy-feed"]'); if (b) b.lastChild.textContent = copyLabel(); }
    function renderConnectPanel() {
        var el = $("#inspConnect"); if (!el) return;
        var files = '<a class="btn btn-ghost btn-block" href="/calendar/export.ics" download><svg class="ic" aria-hidden="true"><use href="#i-download"/></svg> Download .ics</a><p class="insp-note">Your events, study blocks and open deadlines, once. Your <a class="link" href="/planner/export?format=csv" download>tasks as a table (.csv)</a>.</p></section>';
        if (DEMO) {
            el.innerHTML = '<section class="insp-section" data-stat="connect"><div class="insp-title"><h3>Calendars</h3></div><p class="insp-note">Google, Outlook, iCloud and .ics links can be connected with an account of your own. <a class="link" href="/signup">Create one for free</a>.</p></section>' +
                '<section class="insp-section" data-stat="export"><div class="insp-title"><h3>Export</h3></div>' + files;
            return;
        }
        var writable = state.connections.filter(function (c) { return c.can_write; });
        var target = state.connections.filter(function (c) { return c.is_default_target; })[0];
        var provs = state.providers.filter(function (p) { return p.id !== "ics"; }).map(function (p) {
            var off = !p.configured;
            return '<button type="button" class="prov-btn p-' + p.id + '" data-add="' + p.id + '"' + (off ? " disabled" : "") + ' title="' + esc(p.setup_hint || "") + '"><span class="dot"></span><span class="grow">' + esc(p.label) + (off ? "<br><small>" + esc(p.setup_hint) + "</small>" : "") + "</span></button>";
        }).join("");
        var sub = state.sub;
        var feed = sub && sub.enabled
            ? '<div class="copy-row"><input id="feedUrl" readonly value="' + esc(sub.url) + '" aria-label="Private calendar link"><button type="button" class="btn btn-ghost btn-sm" data-action="copy-feed"><svg class="ic ic-sm" aria-hidden="true"><use href="#i-copy"/></svg>' + copyLabel() + '</button></div>' +
              '<p class="insp-note">Paste this into Apple Calendar, Google Calendar or Outlook (“subscribe from URL”). It’s read-only and private to you. <button type="button" class="link link-btn" data-action="regen-feed">Create a new link</button> (the old one stops working) · <button type="button" class="link link-btn" data-action="disable-feed">Turn off</button></p>'
            : '<button type="button" class="btn btn-ghost btn-block" data-action="enable-feed"><svg class="ic" aria-hidden="true"><use href="#i-rss"/></svg> Create a private subscription link</button>';
        var mine = state.connections.map(function (c) {
            return '<li class="p-' + esc(c.provider) + '"><span class="dot"></span><span class="grow"><strong>' + esc(c.name) + "</strong>" + (c.account ? "<br>" + esc(c.account) : "") + "</span>" +
                (state.removing === c.id ? '<button type="button" class="btn btn-ghost btn-sm" data-keep>Keep</button><button type="button" class="btn btn-ghost btn-sm btn-danger-ghost" data-remove-now="' + c.id + '">Remove</button>'
                    : '<button type="button" class="btn btn-ghost btn-sm" data-remove="' + c.id + '" aria-label="Remove ' + esc(c.name) + '">Remove</button>') +
                (state.removing === c.id ? '<p class="insp-note">' + (c.can_write ? "What came from it goes from Syllabix, what you made here stays." : "Its events go from Syllabix.") + (c.is_file ? "" : " In " + esc(c.provider_label) + " nothing changes.") + "</p>" : "") + "</li>";
        }).join("");
        el.innerHTML = '<section class="insp-section" data-stat="connect"><div class="insp-title"><h3>Calendars</h3></div>' + (mine ? '<ul class="conn-list">' + mine + "</ul>" : "") +
            '<div class="field-row"><label class="f-label" style="margin:0" for="targetSelect">New events go to</label><select id="targetSelect" class="f-select"><option value="">Syllabix only</option>' +
            writable.map(function (c) { return '<option value="' + c.id + '"' + (target && target.id === c.id ? " selected" : "") + ">" + esc(c.name + (c.account ? " (" + c.account + ")" : "")) + "</option>"; }).join("") + "</select>" +
            '<p class="insp-note">Edits and deletes sync both ways. Sample events never leave Syllabix.</p></div><div class="prov-list">' + provs + '<button type="button" class="prov-btn p-ics" data-add="ics"><span class="dot"></span><span class="grow">Import or subscribe (.ics)</span></button></div></section>' +
            '<section class="insp-section" data-stat="export"><div class="insp-title"><h3>Subscribe &amp; export</h3></div>' + feed + files;
    }

    /* ================================================================== modals */
    var openModal = null, returnFocus = null;
    function showModal(el) {
        returnFocus = document.activeElement; openModal = el; el.hidden = false; document.body.classList.add("ob-lock"); ws.setAttribute("inert", "");
        var first = $("input:not([type=hidden]):not([disabled]), select, textarea, button.cn-card:not([disabled])", el) || $(".cal-dialog", el);
        setTimeout(function () { first.focus(); }, 0);
    }
    function hideModal(el) {
        el.hidden = true; if (openModal === el) openModal = null; document.body.classList.remove("ob-lock"); ws.removeAttribute("inert");
        if (returnFocus && returnFocus.focus) returnFocus.focus();
    }
    document.addEventListener("keydown", function (e) {
        if (!openModal) return;
        if (e.key === "Escape") { hideModal(openModal); return; }
        if (e.key !== "Tab") return;
        var f = $$("button:not([disabled]):not([hidden]), input:not([disabled]):not([type=hidden]), select, textarea", openModal);
        if (!f.length) return;
        var first = f[0], last = f[f.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    });
    $$(".cal-modal").forEach(function (m) {
        m.addEventListener("mousedown", function (e) { if (e.target === m) hideModal(m); });
        $$("[data-close]", m).forEach(function (b) { b.addEventListener("click", function () { hideModal(m); }); });
    });

    /* ------------------------------------------------------------ event editor */
    var editor = { item: null, kind: "event", times: {} };
    var evModal = $("#eventModal");
    function setKind(kind) {
        editor.times[editor.kind] = $("#evStart").value;                     // when an event starts and when a task is due are two things
        editor.kind = kind;
        if (kind in editor.times) $("#evStart").value = editor.times[kind];
        if (!editor.item) $("#evTitleHead").textContent = "New " + kind;
        $("#evDateLabel").textContent = kind === "task" ? "Due date" : "Start date";
        $("#evStartLabel").textContent = kind === "task" ? "Due time" : "Start time";
        $$("#evKind [data-kind]").forEach(function (b) { b.setAttribute("aria-selected", String(b.getAttribute("data-kind") === kind)); });
        $$("[data-event-only]", evModal).forEach(function (n) { n.hidden = kind !== "event"; });
        $$("[data-task-only]", evModal).forEach(function (n) { n.hidden = kind !== "task"; });
        syncAllDay();
    }
    function syncAllDay() { var all = $("#evAllDay").checked && editor.kind === "event"; $$("[data-timed]", evModal).forEach(function (n) { n.hidden = all; }); }
    function evError(msg) { var n = $("#evError"); n.textContent = msg || ""; n.hidden = !msg; }
    /* The end goes along when the start is moved. An end before the start on the same day is one after midnight. */
    function endMinutes() { return dayMinutes($("#evEndDate").value, $("#evEnd").value) - dayMinutes($("#evDate").value, $("#evStart").value); }
    function dayMinutes(date, time) { var d = keyParts(date), t = (time || "0:0").split(":"); return Date.UTC(d[0], d[1] - 1, d[2]) / 60000 + (+t[0]) * 60 + (+t[1]); }
    function startMoved() {
        var date = $("#evDate").value, time = $("#evStart").value;
        if (editor.kind !== "event" || !date || (!time && !$("#evAllDay").checked) || !(editor.length >= 0)) return;
        var end = dayMinutes(date, time) + editor.length, day = new Date(Math.floor(end / 1440) * 86400000).toISOString().slice(0, 10), m = ((end % 1440) + 1440) % 1440;
        $("#evEndDate").value = day;
        if (!$("#evAllDay").checked) $("#evEnd").value = pad(Math.floor(m / 60)) + ":" + pad(m % 60);
    }
    function endMoved(e) {
        if (!$("#evEndDate").value || !$("#evDate").value) return;
        if (e.target.id === "evEnd" && !$("#evAllDay").checked) {
            var same = $("#evEndDate").value === $("#evDate").value, next = $("#evEndDate").value === addDays($("#evDate").value, 1);
            if (same && $("#evEnd").value && $("#evEnd").value <= $("#evStart").value) { $("#evEndDate").value = addDays($("#evDate").value, 1); editor.overnight = true; }
            else if (next && editor.overnight && $("#evEnd").value > $("#evStart").value) { $("#evEndDate").value = $("#evDate").value; editor.overnight = false; }
        }
        editor.length = endMinutes();
    }
    function roundedNow() { var ms = Date.now(); return Math.ceil(ms / (MIN_SNAP * 60000)) * MIN_SNAP * 60000; }

    function openEditor(opts) {
        var item = opts.item || null; editor.item = item; editor.times = {}; editor.overnight = false; evError("");
        var isTask = opts.kind === "task" || (item && item.kind === "task");
        $("#evKind").hidden = !!item;                                        // the type is fixed once saved
        setKind(isTask ? "task" : "event");
        editor.times = {};
        if (item) $("#evTitleHead").textContent = isTask ? "Task" : "Event";
        $("#evTitle").value = item ? item.title : (opts.title || "");
        var banner = $("#evBanner"), meta = $("#evMeta"); banner.hidden = true; banner.className = "cal-note"; meta.textContent = "";
        $("#evWhy").hidden = !(item && item.why); $("#evWhy").innerHTML = item ? whyLine(item) : "";
        var readOnly = !!(item && item.readOnly && item.kind === "event");
        if (item) {
            $("#evDate").value = isTask ? item.raw.due_date : item.startKey;
            $("#evAllDay").checked = !isTask && item.allDay;
            $("#evEndDate").value = item.allDay ? addDays(item.endKey, -1) : keyOf(item.end);         // whole days: the last one that belongs to it
            $("#evStart").value = isTask ? item.raw.due_time || "23:59" : item.allDay ? "09:00" : hhmm(item.start);
            $("#evEnd").value = item.allDay ? "10:00" : hhmm(item.end);
            $("#evLocation").value = item.location; $("#evDesc").value = item.kind === "event" ? item.description : "";
            if (isTask) { $("#tkSubject").value = item.raw.subject || ""; $("#tkMinutes").value = item.raw.estimated_minutes || 30; $("#tkPriority").value = String(item.raw.priority || 2); }
            if (item.sync === "conflict") { banner.className = "cal-note is-warn"; banner.innerHTML = "<strong>Sync conflict.</strong> " + esc(item.note || "A newer change replaced your edit.") + ' <button type="button" class="link link-btn" id="evDismiss">Dismiss</button>'; banner.hidden = false; }
            else if (item.sync === "error") { banner.className = "cal-note is-warn"; banner.innerHTML = "<strong>Couldn’t sync this event.</strong> " + esc(item.error || ""); banner.hidden = false; }
            else if (readOnly) { banner.textContent = "This event comes from a read-only calendar, so it can’t be edited here. You can hide it by deleting it."; banner.hidden = false; }
            var c = connectionFor(item);
            meta.textContent = item.sample ? "Sample event: it stays on Syllabix and is never sent to your real calendars." : (c ? "From " + c.name : (item.kind === "event" ? "Syllabix event" : "Task deadline"));
        } else {
            var base = opts.start != null ? opts.start : roundedNow(), shown = rangeKeys(), now = keyOf(base);
            if (opts.start == null && !(shown.from <= now && now < shown.to)) { var c = keyParts(state.cursor), p = parts(base); base = zonedToMs(c[0], c[1], c[2], p.h, p.mi); }       // another week is open: there
            var end = opts.end != null ? opts.end : base + 3600000;
            $("#evDate").value = opts.date || keyOf(base); $("#evAllDay").checked = !!opts.allDay; $("#evEndDate").value = keyOf(end);
            $("#evStart").value = hhmm(base); $("#evEnd").value = hhmm(end);
            editor.times = { event: hhmm(base), task: opts.at ? hhmm(base) : (PREFS.default_due_time || "23:59").slice(0, 5) };         // a place in the day that was pointed at counts for both
            if (isTask) $("#evStart").value = editor.times.task;
            $("#evLocation").value = ""; $("#evDesc").value = ""; $("#tkSubject").value = "";
            $("#tkMinutes").value = PREFS.default_task_minutes || 30; $("#tkPriority").value = String(PREFS.default_priority || 2);
        }
        editor.length = endMinutes();
        syncAllDay();
        $$("#evForm input, #evForm textarea, #evForm select").forEach(function (n) { n.disabled = readOnly; });
        $("#evSave").hidden = readOnly; $("#evDelete").hidden = !item;
        var tog = $("#evToggle"); tog.hidden = !(item && item.kind === "task"); if (item && item.kind === "task") $("span", tog).textContent = item.done ? "Mark not done" : "Mark done";
        showModal(evModal);
    }

    /* A change shows at once. If it is refused, the calendar is as before and says why. They are sent one by one. */
    var line = Promise.resolve();
    async function change(show, failed, url, body) {
        changes.push(show);
        showEvents(true);
        var saved = line.then(function () { return typeof body === "function" ? body() : body; }).then(function (sent) {
            return sent ? api("POST", url, sent) : { ok: false, skipped: true };
        });
        line = saved.catch(function () { /* whatever goes wrong with one, the next one is sent */ });
        var res = await saved;
        changes.splice(changes.indexOf(show), 1);
        if (res.ok) loaded = show(loaded);
        else if (!res.skipped) window.SPToast.error(failed + ": " + (res.data.error || "the server answered with error " + res.status + "."));
        showEvents(true);
        loadEvents(true); loadStats();                                       // (an answer that is under way doesn't know of this)
        return res;
    }
    function same(item) { return function (ev) { return ev.kind === item.kind && ev.id === item.id; }; }
    async function undoable(item, text, show, failed, url, body) {
        var first, back = item.kind === "task" ? "/planner/undo" : "/api/calendar/events/restore/" + item.id;
        var toast = window.SPToast.show(text, { undo: function () {
            change(function (events) { return events.filter(function (ev) { return !same(item)(ev); }).concat([item]); }, "Couldn’t undo that", back,
                   function () { return first.then(function (r) { return r.ok ? r.data.undo || {} : null; }); });
        } });
        first = change(show, failed, url, body);
        if (!(await first).ok) toast.close();
    }
    function taskFields(title, date) {
        return { title: title, due_date: date, due_time: $("#evStart").value || null, estimated_minutes: parseInt($("#tkMinutes").value, 10) || 30, subject: $("#tkSubject").value.trim(), priority: parseInt($("#tkPriority").value, 10) || 2 };
    }
    async function saveTask(title, date) {
        var task = editor.item, body = taskFields(title, date);
        var moved = normalise(Object.assign({}, task.raw, body, deadline(date, body.due_time)));
        hideModal(evModal);
        var res = await change(function (events) { return events.map(function (ev) { return same(task)(ev) ? moved : ev; }); }, "Couldn’t save “" + title + "”", "/planner/update/" + task.id, body);
        if (!res.ok && !openModal && editor.item === task) { showModal(evModal); evError(res.data.error || "Couldn’t save that. Please try again."); }        // with everything that was typed
    }
    async function saveEditor(e) {
        e.preventDefault();
        var title = $("#evTitle").value.trim(), date = $("#evDate").value;
        if (!title) return evError("Give it a title.");
        if (!date) return evError("Pick a date.");
        if (editor.kind === "task" && editor.item) return saveTask(title, date);
        var btn = $("#evSave"); btn.disabled = true; var res;
        if (editor.kind === "task") {
            var body = taskFields(title, date);
            res = await api("POST", "/planner/add", body);
        } else {
            var allDay = $("#evAllDay").checked, start = $("#evStart").value, end = $("#evEnd").value, last = $("#evEndDate").value;
            if (!allDay && (!start || !end)) { btn.disabled = false; return evError("Set a start and end time."); }
            if (!last) { btn.disabled = false; return evError("Pick the day it ends."); }
            if (last < date || (!allDay && last === date && end <= start)) { btn.disabled = false; return evError("The end has to be after the start."); }
            var payload = { title: title, location: $("#evLocation").value.trim(), description: $("#evDesc").value.trim(), is_all_day: allDay,
                start_time: allDay ? date : date + "T" + start, end_time: allDay ? addDays(last, 1) : last + "T" + end };
            res = await api("POST", editor.item ? "/api/calendar/events/update/" + editor.item.id : "/api/calendar/events/add", payload);
        }
        btn.disabled = false;
        if (!res.ok) return evError(res.data.error || "Couldn’t save that. Please try again.");
        hideModal(evModal);
        await Promise.all([loadEvents(true), loadStats()]); setTimeout(loadConnections, 1500);
    }
    function deleteEditor() {                                                // no question first: it can be undone
        var it = editor.item, url = it.kind === "task" ? "/planner/delete/" : "/api/calendar/events/delete/";
        hideModal(evModal);
        undoable(it, "Deleted “" + it.title + "”.", function (events) { return events.filter(function (ev) { return !same(it)(ev); }); }, "Couldn’t delete “" + it.title + "”", url + it.id, {})
            .then(function () { if (it.kind === "event") setTimeout(loadConnections, 1500); });         // another calendar may have refused it
    }
    $("#evForm").addEventListener("submit", saveEditor);
    $("#evDelete").addEventListener("click", deleteEditor);
    $("#evAllDay").addEventListener("change", function () { syncAllDay(); editor.length = endMinutes(); });
    ["evDate", "evStart"].forEach(function (id) { $("#" + id).addEventListener("change", startMoved); });
    ["evEndDate", "evEnd"].forEach(function (id) { $("#" + id).addEventListener("change", endMoved); });
    $$("#evKind [data-kind]").forEach(function (b) { b.addEventListener("click", function () { if (!editor.item) setKind(b.getAttribute("data-kind")); }); });
    $("#evToggle").addEventListener("click", function () {
        var it = editor.item, done = !it.done, failed = "Couldn’t " + (done ? "complete" : "reopen") + " “" + it.title + "”", url = "/planner/toggle/" + it.id;
        function show(events) { return events.map(function (ev) { return same(it)(ev) ? Object.assign({}, ev, { done: done }) : ev; }); }
        hideModal(evModal);
        if (done) undoable(it, "Done: “" + it.title + "”", show, failed, url, { completed: true });
        else change(show, failed, url, { completed: false });
    });
    evModal.addEventListener("click", async function (e) {
        if (e.target.id === "evDismiss") { await api("POST", "/api/calendar/events/" + editor.item.id + "/dismiss-conflict", {}); hideModal(evModal); loadEvents(true); }
    });

    /* ------------------------------------------------------------ connect dialog */
    var cnModal = $("#connectModal");
    function showConnectStep(step) {
        $("#cnChoose").hidden = step !== "choose"; $("#cnApple").hidden = step !== "apple"; $("#cnIcs").hidden = step !== "ics";
        $("#cnTitle").textContent = { choose: "Add a calendar", apple: "Apple iCloud", ics: "Import .ics" }[step];
    }
    function renderChoose() {
        var provs = state.providers.length ? state.providers : [{ id: "google", label: "Google Calendar", configured: true }, { id: "microsoft", label: "Microsoft Outlook", configured: false, setup_hint: "" }, { id: "apple", label: "Apple iCloud", configured: true }, { id: "ics", label: ".ics calendar", configured: true }];
        var blurbs = { google: "Two-way sync. New and edited events go to Google, and changes there come back.", microsoft: "Outlook / Microsoft 365 with two-way sync.", apple: "iCloud calendars via an app-specific password. Two-way sync.", ics: "No account needed: import a file or link from Canvas, your university or any calendar app." };
        $("#cnChoose").innerHTML = provs.map(function (p) {
            return '<button type="button" class="cn-card p-' + p.id + '" data-pick="' + p.id + '"' + (p.configured ? "" : " disabled") + '><strong><span class="dot"></span> ' + esc(p.label) + "</strong><span>" + esc(blurbs[p.id] || "") + "</span>" + (p.configured ? "" : '<span class="hint">' + esc(p.setup_hint || "Not set up on this server.") + "</span>") + "</button>";
        }).join("");
    }
    function openConnect(provider) {
        if (provider === "google") { window.location.href = "/api/calendar/google/connect"; return; }
        if (provider === "microsoft") { window.location.href = "/api/calendar/microsoft/connect"; return; }
        renderChoose(); showConnectStep(provider === "apple" || provider === "ics" ? provider : "choose");
        $("#apError").hidden = true; $("#icsError").hidden = true; $("#icsResult").hidden = true;
        if (openModal !== cnModal) showModal(cnModal);
    }
    cnModal.addEventListener("click", function (e) {
        var pick = e.target.closest("[data-pick]");
        if (pick) { var id = pick.getAttribute("data-pick"); if (id === "apple" || id === "ics") showConnectStep(id); else openConnect(id); }
        if (e.target.closest("[data-back]")) showConnectStep("choose");
    });
    $("#appleForm").addEventListener("submit", async function (e) {
        e.preventDefault();
        var id = $("#apAppleId").value.trim(), pw = $("#apPassword").value.trim(), err = $("#apError"), btn = $("#apSubmit");
        err.hidden = true;
        if (!id || !pw) { err.textContent = "Enter the email of your Apple Account and an app-specific password."; err.hidden = false; return; }
        btn.disabled = true; btn.textContent = "Connecting…";
        var res = await api("POST", "/api/calendar/apple/connect", { apple_id: id, app_password: pw });
        btn.disabled = false; btn.textContent = "Connect iCloud";
        $("#apPassword").value = "";                                  // never keep it in the page longer than needed
        if (!res.ok) { err.textContent = res.data.error || "Couldn’t connect to iCloud."; err.hidden = false; return; }
        hideModal(cnModal); alertBar("ok", "<strong>iCloud connected.</strong> Your first sync is running.", "apple"); setTimeout(function () { clearAlert("apple"); }, 8000);
        $("#apAppleId").value = ""; await loadConnections(); setTimeout(function () { refreshAll(true); }, 3000);
    });
    var icsMode = "file";
    $$("#icsMode [data-mode]").forEach(function (b) {
        b.addEventListener("click", function () {
            icsMode = b.getAttribute("data-mode");
            $$("#icsMode [data-mode]").forEach(function (x) { x.setAttribute("aria-selected", String(x === b)); });
            $$("[data-mode-panel]", cnModal).forEach(function (p) { p.hidden = p.getAttribute("data-mode-panel") !== icsMode; });
        });
    });
    $("#icsForm").addEventListener("submit", async function (e) {
        e.preventDefault();
        var err = $("#icsError"), out = $("#icsResult"), btn = $("#icsSubmit"); err.hidden = true; out.hidden = true;
        var res;
        if (icsMode === "file") {
            var f = $("#icsFile").files[0]; if (!f) { err.textContent = "Choose an .ics file first."; err.hidden = false; return; }
            var form = new FormData(); form.append("file", f);
            btn.disabled = true; res = await api("POST", "/api/calendar/ics/import", form, true);
        } else if (icsMode === "url") {
            var url = $("#icsUrl").value.trim(); if (!url) { err.textContent = "Paste the calendar link."; err.hidden = false; return; }
            btn.disabled = true; res = await api("POST", "/api/calendar/ics/import", { url: url, subscribe: $("#icsSubscribe").checked, name: $("#icsName").value.trim() });
        } else {
            var text = $("#icsText").value.trim(); if (!text) { err.textContent = "Paste the calendar text first."; err.hidden = false; return; }
            btn.disabled = true; res = await api("POST", "/api/calendar/ics/import", { text: text });
        }
        btn.disabled = false;
        if (!res.ok) { err.textContent = res.data.error || "Couldn’t import that calendar."; err.hidden = false; return; }
        var r = res.data.result || {};
        if (!r.total && !r.subscribed) { err.textContent = "There are no events in it for the last year or the next two."; err.hidden = false; return; }
        out.textContent = !r.subscribed ? "Done: " + r.created + " added, " + r.updated + " updated, " + r.unchanged + " already there" + (r.skipped ? ", " + r.skipped + " skipped" : "") + "."
            : (r.total ? "Done: " + r.total + (r.total === 1 ? " event" : " events") + " added." : "Nothing new in it right now.") + " It stays in sync by itself.";
        out.className = "cal-note is-ok"; out.hidden = false;
        await refreshAll(true);
    });

    /* ============================================================ interactions */
    function go(delta) {
        var c = state.cursor;
        if (state.view === "day") c = addDays(c, delta);
        else if (state.view === "week") c = addDays(c, 7 * delta);
        else if (state.view === "month") { var k = keyParts(c); var d = new Date(Date.UTC(k[0], k[1] - 1 + delta, 1)); c = d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-01"; }
        else c = addDays(c, 30 * delta);
        state.cursor = c; renderView(); loadEvents(true);
    }
    function setView(v) { if (VIEWS.indexOf(v) < 0 || v === state.view) return; state.view = v; store("sp_cal_view", v); renderView(); loadEvents(true); }
    function goToday() { state.cursor = todayKey(); renderView(); loadEvents(); }
    $("#calPrev").addEventListener("click", function () { go(-1); });
    $("#calNext").addEventListener("click", function () { go(1); });
    $("#calToday").addEventListener("click", goToday);
    $$(".cal-views [data-view]").forEach(function (b) { b.addEventListener("click", function () { setView(b.getAttribute("data-view")); }); });
    $("#newEventBtn").addEventListener("click", function () { openEditor({}); });
    $("#syncAllBtn").addEventListener("click", syncAll);
    $("#addCalendarBtn").addEventListener("click", function () { openConnect("choose"); });

    function findItem(id, kind) { return state.events.filter(function (e) { return e.id === id && e.kind === kind; })[0]; }
    view.addEventListener("click", function (e) {
        var more = e.target.closest("[data-goto-day]"); if (more) { state.cursor = more.getAttribute("data-goto-day"); state.view = "day"; store("sp_cal_view", "day"); renderView(); loadEvents(true); return; }
        var goto = e.target.closest("[data-goto]"); if (goto) { state.cursor = goto.getAttribute("data-goto"); state.view = "day"; store("sp_cal_view", "day"); renderView(); loadEvents(true); return; }
        var item = e.target.closest("[data-id]");
        if (item) { var it = findItem(+item.getAttribute("data-id"), item.getAttribute("data-kind")); if (it) openEditor({ item: it }); return; }
        var cell = e.target.closest(".mo-cell");
        if (cell) { var day = cell.getAttribute("data-day"), k = keyParts(day), base = zonedToMs(k[0], k[1], k[2], 9, 0); openEditor({ date: day, start: base, end: base + 3600000 }); }
    });

    /* drag (or click) on an empty column to create */
    var drag = null;
    function minuteAt(col, clientY) {
        var rect = col.getBoundingClientRect(), y = clientY - rect.top;
        return Math.max(0, Math.min(24 * 60, Math.round(y / HOUR_PX * 60 / MIN_SNAP) * MIN_SNAP));
    }
    view.addEventListener("mousedown", function (e) {
        var col = e.target.closest(".wk-col"); if (!col || e.target.closest(".ev") || e.button !== 0) return;
        var m = minuteAt(col, e.clientY); drag = { col: col, from: m, to: m, moved: false, ghost: null };
        e.preventDefault();
    });
    document.addEventListener("mousemove", function (e) {
        if (!drag) return;
        var m = minuteAt(drag.col, e.clientY); if (m === drag.to) return; drag.to = m; drag.moved = true;
        var a = Math.min(drag.from, drag.to), b = Math.max(drag.from, drag.to, a + MIN_SNAP);
        if (!drag.ghost) { drag.ghost = document.createElement("div"); drag.ghost.className = "wk-ghost"; drag.col.appendChild(drag.ghost); }
        drag.ghost.style.top = (a / 60 * HOUR_PX) + "px"; drag.ghost.style.height = ((b - a) / 60 * HOUR_PX) + "px";
        drag.ghost.textContent = TEXT.clock(a) + " – " + TEXT.clock(b);
    });
    document.addEventListener("mouseup", function () {
        if (!drag) return;
        var d = drag; drag = null; if (d.ghost) d.ghost.remove();
        var day = d.col.getAttribute("data-day"), a = Math.min(d.from, d.to), b = d.moved ? Math.max(d.from, d.to) : a + 60;
        if (b <= a) b = a + MIN_SNAP;
        var k = keyParts(day), cap = Math.min(b, 1439);
        var startMs = zonedToMs(k[0], k[1], k[2], Math.floor(a / 60), a % 60), endMs = zonedToMs(k[0], k[1], k[2], Math.floor(cap / 60), cap % 60);
        openEditor({ date: day, start: startMs, end: Math.max(endMs, startMs + MIN_SNAP * 60000), at: true });
    });

    /* Drag an event to another time. It only lands where nothing else is. Deadlines, whole days and read-only calendars stay put.
       A finger has to rest on it first: otherwise the page is scrolled. */
    var held = null, HOLD_MS = 350, STILL_PX = 6, EDGE_PX = 40;
    function movedBy(ev, days, minutes) {
        var p = parts(ev.start), k = keyParts(addDays(ev.startKey, days)), m = Math.max(0, Math.min(1440 - MIN_SNAP, p.h * 60 + p.mi + minutes));
        var start = zonedToMs(k[0], k[1], k[2], Math.floor(m / 60), m % 60);
        return Object.assign({}, ev, { start: start, end: start + ev.end - ev.start, startKey: keyOf(start), why: null });
    }
    /** What an event would overlap with, counted as in the statistics: not whole days, not hidden calendars. */
    function inTheWayOf(ev) {
        return state.events.filter(function (other) {
            return other.kind === "event" && !other.allDay && !same(ev)(other) && (!other.connectionId || isVisible(other)) && other.start < ev.end && other.end > ev.start;
        })[0];
    }
    function pickUp() {
        held.on = true; held.ghost = document.createElement("div");
        view.classList.add("is-dragging");
        $$('.ev[data-kind="event"][data-id="' + held.item.id + '"]', view).forEach(function (n) { n.classList.add("is-held"); });
        showWhere(); scrollAtEdge();
    }
    function showWhere() {
        var cols = $$(".wk-col", view), col = cols.filter(function (c) { return c.getBoundingClientRect().right > held.x; })[0] || cols[cols.length - 1], day = col.getAttribute("data-day");
        var minutes = Math.round((held.y - col.getBoundingClientRect().top - held.top) / HOUR_PX * 60 / MIN_SNAP) * MIN_SNAP;
        var to = held.to = movedBy(held.item, (dayMinutes(day) - dayMinutes(held.day)) / 1440, minutes), taken = held.taken = inTheWayOf(to);
        if (!segment(to, day)) day = to.startKey;                // one that goes on after midnight was taken by its end
        var part = segment(to, day), at = $('.wk-col[data-day="' + day + '"]', view), top = hourOf(part.start, day) * HOUR_PX;
        held.ghost.className = "wk-ghost" + (taken ? " is-taken" : "");
        held.ghost.style.top = top + "px"; held.ghost.style.height = Math.max(hourOf(part.end, day) * HOUR_PX - top, MIN_PX) + "px";
        held.ghost.textContent = (taken ? "Not free: " : "") + whenLabel(to);
        if (at) at.appendChild(held.ghost); else held.ghost.remove();
    }
    function scrollAtEdge() {
        if (!held || !held.on) return;
        var r = view.getBoundingClientRect(), top = r.top + $(".wk-head", view).offsetHeight, left = r.left + $(".wk-gutter", view).offsetWidth, was = view.scrollTop + view.scrollLeft;
        view.scrollTop += held.y > r.bottom - EDGE_PX ? 6 : held.y < top + EDGE_PX ? -6 : 0;
        view.scrollLeft += held.x > r.right - EDGE_PX ? 6 : held.x < left + EDGE_PX ? -6 : 0;
        if (view.scrollTop + view.scrollLeft !== was) showWhere();
        requestAnimationFrame(scrollAtEdge);
    }
    function letGo(there) {
        var h = held; held = null;
        if (!h) return;
        clearTimeout(h.timer);
        if (!h.on) return;
        view.classList.remove("is-dragging");
        renderView(true);
        if (!there || h.to.start === h.item.start) return;
        if (h.taken) window.SPToast.show("“" + h.item.title + "” stays where it was: “" + h.taken.title + "” is at that time.");
        else moveEvent(h.item, h.to);
    }
    async function moveEvent(from, to) {
        async function put(ev) {
            var res = await change(function (events) { return events.map(function (x) { return same(ev)(x) ? ev : x; }); }, "Couldn’t move “" + ev.title + "”", "/api/calendar/events/update/" + ev.id,
                                   { title: ev.title, start_time: keyOf(ev.start) + "T" + hhmm(ev.start), end_time: keyOf(ev.end) + "T" + hhmm(ev.end) });
            setTimeout(loadConnections, 1500);                   // another calendar may have refused it
            return res.ok;
        }
        var toast = window.SPToast.show("Moved “" + to.title + "” to " + shortDay(to.start) + " " + timeLabel(to.start) + ".", { undo: function () { put(from); } });
        if (!(await put(to))) toast.close();
    }
    view.addEventListener("pointerdown", function (e) {
        var block = e.target.closest(".wk-col .ev"), item = block && findItem(+block.getAttribute("data-id"), block.getAttribute("data-kind"));
        if (held || !item || item.kind === "task" || item.readOnly || e.button !== 0 || !e.isPrimary) return;
        var col = block.closest(".wk-col"), finger = e.pointerType !== "mouse";
        held = { item: item, day: col.getAttribute("data-day"), top: e.clientY - col.getBoundingClientRect().top, x: e.clientX, y: e.clientY, fromX: e.clientX, fromY: e.clientY,
                 pointer: e.pointerId, finger: finger, timer: finger ? setTimeout(pickUp, HOLD_MS) : null, on: false };
    });
    document.addEventListener("pointermove", function (e) {
        if (!held || e.pointerId !== held.pointer) return;
        if (!e.buttons) return letGo(false);                     // let go where nobody saw it, for example over a menu of the browser
        held.x = e.clientX; held.y = e.clientY;
        if (held.on) return showWhere();
        if (Math.abs(held.x - held.fromX) < STILL_PX && Math.abs(held.y - held.fromY) < STILL_PX) return;
        if (held.finger) letGo(false); else pickUp();
    });
    document.addEventListener("pointerup", function (e) { if (held && e.pointerId === held.pointer) letGo(true); });
    document.addEventListener("pointercancel", function (e) { if (held && e.pointerId === held.pointer) letGo(false); });
    view.addEventListener("touchmove", function (e) { if (held && held.on) e.preventDefault(); }, { passive: false });
    view.addEventListener("contextmenu", function (e) { if (held && held.finger) e.preventDefault(); });

    /* rail + inspector + alerts: one delegated handler each */
    $("#calList").addEventListener("click", async function (e) {
        var f = e.target.closest("[data-filter]");
        if (f) { var key = f.getAttribute("data-filter"); filters[key] = !filters[key]; store("sp_cal_filters", JSON.stringify(filters)); renderRail(); renderView(true); return; }
        var v = e.target.closest("[data-conn-visible]");
        if (v) {
            var id = +v.getAttribute("data-conn-visible"), c = state.connections.filter(function (x) { return x.id === id; })[0]; if (!c) return;
            c.visible = !c.visible; renderRail(); renderView(true);
            var res = await api("PATCH", "/api/calendar/connections/" + id, { visible: c.visible });
            if (!res.ok) { c.visible = !c.visible; renderRail(); renderView(true); } else loadStats();
            return;
        }
        var rc = e.target.closest("[data-connect]"); if (rc) { openConnect(rc.getAttribute("data-connect")); return; }
        var add = e.target.closest("[data-add]"); if (add) openConnect(add.getAttribute("data-add"));
    });
    $("#inspector").addEventListener("click", async function (e) {
        var add = e.target.closest("[data-add]"); if (add) { openConnect(add.getAttribute("data-add")); return; }
        var gone = e.target.closest("[data-remove], [data-keep], [data-remove-now]");
        if (gone) { askOrRemove(gone); return; }
        var w = e.target.closest("[data-window]");
        if (w && state.stats) {
            var f = state.stats.focus_windows[+w.getAttribute("data-window")], k = keyParts(f.date), mins = f.start_min;
            var s = zonedToMs(k[0], k[1], k[2], Math.floor(mins / 60), mins % 60);
            openEditor({ date: f.date, start: s, end: s + Math.min(f.minutes, 90) * 60000, title: "Focus block" }); return;
        }
        var act = e.target.closest("[data-action]"); if (!act) return;
        var a = act.getAttribute("data-action");
        if (a === "enable-feed") { var r1 = await api("POST", "/api/calendar/subscription/enable", {}); if (r1.ok) { state.sub = r1.data; renderConnectPanel(); } }
        if (a === "regen-feed") { var r2 = await api("POST", "/api/calendar/subscription/regenerate", {}); if (r2.ok) { state.sub = r2.data; renderConnectPanel(); } }
        if (a === "disable-feed") { var r3 = await api("POST", "/api/calendar/subscription/disable", {}); if (r3.ok) { state.sub = { enabled: false }; renderConnectPanel(); } }
        if (a === "copy-feed") {
            var input = $("#feedUrl");
            try { await navigator.clipboard.writeText(input.value); } catch (err) { input.select(); if (document.execCommand) document.execCommand("copy"); }
            sayCopied(input.value); setTimeout(function () { sayCopied(null); }, 1800);
        }
    });
    /* Removing a calendar can't be undone (its sign-in is gone), so there is a second button. */
    async function askOrRemove(button) {
        var id = +(button.getAttribute("data-remove") || button.getAttribute("data-remove-now") || 0), was = state.removing;
        if (button.hasAttribute("data-remove-now")) {
            var c = state.connections.filter(function (x) { return x.id === id; })[0];
            button.disabled = true;
            var res = await api("DELETE", "/api/calendar/connections/" + id);
            state.removing = null;
            if (res.ok) { state.connections = res.data.connections; window.SPToast.show("Removed “" + c.name + "”."); refreshAll(true); }
            else window.SPToast.error("Couldn’t remove “" + c.name + "”: " + (res.data.error || "please try again."));
            renderRail(); renderConnectPanel(); renderAlerts();
            $("#inspector").focus({ preventScroll: true });
            return;
        }
        state.removing = button.hasAttribute("data-keep") ? null : id;
        renderConnectPanel();
        ($(state.removing ? "[data-keep]" : '[data-remove="' + was + '"]') || $("#inspector")).focus();
    }
    $("#inspector").addEventListener("change", async function (e) {
        if (e.target.id !== "targetSelect") return;
        var value = e.target.value ? parseInt(e.target.value, 10) : null;
        var res = await api("POST", "/api/calendar/default-target", { connection_id: value });
        if (res.ok) { state.connections = res.data.connections; renderRail(); renderConnectPanel(); }
        else alertBar("error", esc(res.data.error || "Couldn’t change that."), "target");
    });
    $("#calAlerts").addEventListener("click", function (e) {
        var d = e.target.closest("[data-alert-dismiss]"); if (d) { clearAlert(d.getAttribute("data-alert-dismiss")); return; }
        var a = e.target.closest("[data-alert-action]"); if (!a) return;
        var entry = ($("#calAlerts")._map || []).filter(function (x) { return x[0] === a.getAttribute("data-alert-action"); })[0]; if (!entry) return;
        var act = entry[1].action;
        if (act.connect) openConnect(act.connect);
        else if (act.sync) api("POST", "/api/calendar/connections/" + act.sync + "/sync", {}).then(function () { refreshAll(true); });
    });

    /* keyboard */
    document.addEventListener("keydown", function (e) {
        if (held && held.on) { if (e.key === "Escape") letGo(false); return; }
        if (openModal || e.metaKey || e.ctrlKey || e.altKey) return;
        var t = e.target; if (t && (/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName) || t.isContentEditable)) return;
        var k = e.key;
        if (k === "t" || k === "T") goToday();
        else if (k === "ArrowLeft") { e.preventDefault(); go(-1); }
        else if (k === "ArrowRight") { e.preventDefault(); go(1); }
        else if (k === "d" || k === "D") setView("day");
        else if (k === "w" || k === "W") setView("week");
        else if (k === "m" || k === "M") setView("month");
        else if (k === "a" || k === "A") setView("agenda");
        else if (k === "n" || k === "N") { e.preventDefault(); openEditor({}); }
    });

    /* ================================================================== boot */
    var toCalendars = false;
    (function consumeRedirectParams() {
        var q = new URLSearchParams(window.location.search), changed = false;
        function take(name) { if (q.has(name)) { q.delete(name); changed = true; return true; } return false; }
        if (take("gcal_connected")) alertBar("ok", "<strong>Google Calendar connected.</strong> Your first sync is running.", "oauth");
        if (take("gcal_readonly")) alertBar("warn", "<strong>Google is connected read-only.</strong> You didn’t allow editing, so Syllabix can import events but not send them. Reconnect and keep “View and edit events” ticked.", "oauth-ro", { label: "Reconnect", connect: "google" });
        if (take("gcal_error")) alertBar("error", "Google Calendar couldn’t be connected. Please try again.", "oauth-err");
        if (take("outlook_connected")) alertBar("ok", "<strong>Outlook connected.</strong> Your first sync is running.", "oauth");
        toCalendars = take("calendars");            // from the settings: to where calendars are added and removed
        if (take("outlook_error")) alertBar("error", "Outlook couldn’t be connected. Please try again.", "oauth-err");
        if (take("calendar_error")) alertBar("error", "Calendars can’t be connected here at the moment. Please try again later.", "oauth-err");
        if (changed && window.history.replaceState) window.history.replaceState({}, "", window.location.pathname + (q.toString() ? "?" + q : ""));
    })();

    renderView();
    var loaded = Promise.all([refreshAll(false), loadSubscription()]);
    if (toCalendars) {
        window.SPShell.openInspector();
        loaded.then(function () { $("#inspConnect").scrollIntoView({ block: "start" }); });
    }
    setInterval(tickRail, 30000);

    window.SPCal = { zonedToMs: zonedToMs, keyOf: keyOf, addDays: addDays, weekStartKey: weekStartKey, dayStartMs: dayStartMs, layoutLanes: layoutLanes, normalise: normalise, ago: ago, state: state, setView: setView, go: go, openEditor: openEditor, parts: parts };
})();


