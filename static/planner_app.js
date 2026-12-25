/* Syllabix Planner workspace (3-pane): smart views + filters (rail), one-line task rows with
 * micro-badges and drag-and-drop (center), slide-over inspector (right), the batch bar and the
 * unified search / quick-add / voice bar. All user text is rendered with textContent.
 */
(function () {
    "use strict";

    var dataEl = document.getElementById("planner-data");
    var ws = document.getElementById("workspace");
    if (!dataEl || !ws) return;
    var data = JSON.parse(dataEl.textContent);
    var loadedAt = Date.now();
    var prefs = window.APP_PREFS || {};

    var $ = function (s, r) { return (r || document).querySelector(s); };
    var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
    var list = $("#plList"), input = $("#plInput"), chipsEl = $("#plChips"), statusEl = $("#plStatus");
    var inspBody = $("#plInspBody"), ruleBox = $("#plRuleBox");

    var CAN_DRAG = window.matchMedia("(hover: hover) and (pointer: fine)").matches;   // HTML5 drag-and-drop needs a mouse
    var VIEWS = { today: "Today", next7: "Next 7 days", blocked: "Blocked / waiting", active: "All active", completed: "Completed" };
    var SORTS = { mcts: "MCTS order", due: "Due date", priority: "Priority" };
    var state = {
        view: store("sp_planner_view") in VIEWS ? store("sp_planner_view") : prefs.demo ? "next7" : "today",      // a guest comes to see a week, also at 11 PM
        sort: store("sp_planner_sort") in SORTS ? store("sp_planner_sort") : "mcts",
        allRules: [], risk: null,
        filters: { priority: new Set(), course: new Set(), rule: new Set() },
        query: "", parsed: null, aiParsed: null, aiText: "",
        selectedId: null, details: null, draft: null, saved: null,
        rules: [], rulesByTask: {}, rulesLoaded: false,
        dragId: null, showWaiting: false
    };

    function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { /* private mode */ } return null; }

    /* ------------------------------------------------------------------ DOM + HTTP helpers */
    function el(tag, attrs) {
        var node = document.createElement(tag);
        Object.keys(attrs || {}).forEach(function (k) {
            var v = attrs[k];
            if (v === undefined || v === null || v === false) return;
            if (k === "class") node.className = v;
            else if (k === "text") node.textContent = v;
            else if (k.slice(0, 2) === "on") node.addEventListener(k.slice(2), v);
            else if (k === "dataset") Object.keys(v).forEach(function (d) { node.dataset[d] = v[d]; });
            else node.setAttribute(k, v === true ? "" : v);
        });
        for (var i = 2; i < arguments.length; i++) {
            [].concat(arguments[i]).forEach(function (c) {
                if (c === null || c === undefined || c === false) return;
                node.appendChild(typeof c === "string" || typeof c === "number" ? document.createTextNode(String(c)) : c);
            });
        }
        return node;
    }
    function icon(name, cls) {
        var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("class", cls || "ic ic-sm"); svg.setAttribute("aria-hidden", "true"); svg.setAttribute("focusable", "false");
        var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
        use.setAttribute("href", "#i-" + name); svg.appendChild(use);
        return svg;
    }
    /** fetch JSON; resolves {ok, status, data} and never throws for HTTP errors. */
    function request(url, method, body) {
        var opts = { method: method || "GET", credentials: "same-origin",
            headers: { "Accept": "application/json", "X-Requested-With": "XMLHttpRequest" } };
        if (body !== undefined) {
            opts.headers["Content-Type"] = "application/json";
            opts.headers["X-CSRF-Token"] = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
            opts.body = JSON.stringify(body);
        }
        return fetch(url, opts).then(function (res) {
            return res.json().catch(function () { return {}; }).then(function (d) { return { ok: res.ok, status: res.status, data: d }; });
        }, function () {
            return { ok: false, status: 0, data: { error: "Couldn’t reach Syllabix. Check your connection and try again." } };
        });
    }
    var statusTimer = null;
    function status(text, kind) {
        clearTimeout(statusTimer);
        statusEl.textContent = text || "";
        statusEl.className = "pl-status" + (kind ? " is-" + kind : "");
        if (text && kind === "success") statusTimer = setTimeout(function () { status(""); }, 6000);
    }

    /* ------------------------------------------------------------------ formatting */
    function isoToDate(iso) { var p = iso.split("-").map(Number); return new Date(Date.UTC(p[0], p[1] - 1, p[2], 12)); }
    function dayDiff(iso) { return Math.round((isoToDate(iso) - isoToDate(data.today)) / 86400000); }
    function fmtDay(iso, long) {
        var diff = dayDiff(iso), d = isoToDate(iso);
        if (diff === 0) return "Today";
        if (diff === 1) return "Tomorrow";
        if (diff === -1) return "Yesterday";
        if (diff > 1 && diff < 7) return d.toLocaleDateString(undefined, { weekday: long ? "long" : "short", timeZone: "UTC" });
        return d.toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC",
            year: d.getUTCFullYear() !== isoToDate(data.today).getUTCFullYear() ? "numeric" : undefined });
    }
    function fmtTime(hhmm) {
        if (!hhmm) return "";
        var p = hhmm.split(":").map(Number);
        if (prefs.time_format === "24h") return hhmm.slice(0, 5);
        var h = p[0] % 12 || 12;
        return h + (p[1] ? ":" + String(p[1]).padStart(2, "0") : "") + (p[0] < 12 ? " AM" : " PM");
    }
    function fmtMinutes(m) {
        m = Math.round(m || 0);
        if (m < 60) return m + " min";
        var h = Math.floor(m / 60), r = m % 60;
        return h + " h" + (r ? " " + r + " m" : "");
    }
    function fmtHours(m) { var h = m / 60; return (Math.round(h * 10) / 10).toString(); }
    function fmtRecurrence(rec) {
        if (!rec) return "";
        if (rec === "daily") return "Every day";
        var days = rec.replace("weekly:", "").split(",");
        if (days.join(",") === "mon,tue,wed,thu,fri") return "Every weekday";
        return "Every " + days.map(function (d) { return d.charAt(0).toUpperCase() + d.slice(1); }).join(", ");
    }
    function quoted(text) { return "“" + text + "”"; }
    function plural(n, what) { return n + " " + what + (n === 1 ? "" : "s"); }
    function nowMinutes() { return data.now_minutes + Math.floor((Date.now() - loadedAt) / 60000); }

    /* ------------------------------------------------------------------ changes show at once
     * `server` is what the server last said. Each change made since is an entry of `pending` that repeats itself on a copy
     * of it, so taking one back (it was refused) leaves no trace of it and keeps all the others. A change is dropped once
     * an answer that was asked for after it was saved has come in. They are sent one by one, in the order they were made. */
    var server = { view: data, details: null }, pending = [], line = Promise.resolve(), asked = 0, answered = 0;
    function copy(x) { return JSON.parse(JSON.stringify(x)); }

    function project() {
        data = copy(server.view);
        state.details = copy(server.details);
        pending.forEach(function (c) { c.apply(); });
        if (pending.length) relink();
        render();
        if (!state.selectedId) return;
        var t = byId(state.selectedId);
        if (t) renderInspector(t, state.details && state.details.task.id === t.id ? state.details : null);
        else { var inside = $("#inspector").contains(document.activeElement); closeInspector(); if (inside) list.focus(); }
    }
    /* Shows a change and sends it. `apply` works on `data` (and `state.details`) and may run any number of times. `body` may
       be a function (of what was saved before), which gives null if there is nothing left to send. Resolves with the answer. */
    function change(apply, url, body) {
        var c = { apply: apply, savedAt: Infinity };
        pending.push(c);
        project();
        var saved = line.then(function () { return typeof body === "function" ? body() : body; }).then(function (sent) {
            return sent ? request(url, "POST", sent) : { ok: false, skipped: true, data: {} };
        }).then(function (res) {
            if (res.ok) c.savedAt = asked;
            else { pending.splice(pending.indexOf(c), 1); project(); }
            return res;
        });
        line = saved.catch(function () { /* whatever goes wrong with one, the next one is sent */ });
        return saved;
    }
    /* A change that can be taken back for five seconds. The server says what exactly has to be undone. */
    async function undoable(text, apply, restore, what, url, body) {
        var first, takenBack = false;
        var toast = window.SPToast.show(text, { undo: async function () {
            takenBack = true;
            var res = await change(restore, "/planner/undo", function () { return first.then(function (r) { return r.ok ? r.data.undo : null; }); });
            if (res.ok) status("Restored " + what + ".", "success");
            else if (!res.skipped) refused("Couldn’t undo that", res);
            settled();
        } });
        first = change(apply, url, body);
        var res = await first;
        if (!res.ok && !takenBack) { toast.close(); refused("Couldn’t save that", res); }
        settled();
        return res;
    }
    function refused(what, res, opts) {
        window.SPToast.error(what + ": " + (res.data.error || "the server answered with error " + res.status + "."), opts);
    }
    function settled() { refresh(true); loadRuleInsights(); }

    function setDone(id, done, subtasksDone) {
        data.all_tasks.forEach(function (x) { if (x.id === id) x.completed = done; });
        var t = byId(id);
        if (t) { t.completed = done; t.subtask_done = subtasksDone === undefined ? (done ? t.subtask_total : 0) : subtasksDone; }
    }
    function drop(ids) {
        ["tasks", "all_tasks"].forEach(function (k) { data[k] = data[k].filter(function (x) { return ids.indexOf(x.id) < 0; }); });
    }
    /* What waits for what, after some tasks were finished, reopened or deleted. */
    function relink() {
        var known = {};
        data.all_tasks.forEach(function (x) { known[x.id] = x; });
        data.tasks.forEach(function (t) {
            t.depends_on = t.depends_on.filter(function (d) { return known[d.id]; });
            t.depends_on.forEach(function (d) { d.completed = known[d.id].completed; });
            t.blocked_by = t.depends_on.filter(function (d) { return !d.completed; });
        });
    }

    /* ------------------------------------------------------------------ data access */
    function byId(id) { id = Number(id); return data.tasks.filter(function (t) { return t.id === id; })[0] || null; }
    function openTasks() { return data.tasks.filter(function (t) { return !t.completed; }); }
    /* Sort keys. Manual (drag-and-drop) order is the first tie-break in every mode, so dragging
       always sticks among rows the chosen key considers equal. */
    function kManual(t) { return t.sort_order == null ? 1e9 : t.sort_order; }
    function kPriority(t) { return t.priority; }
    function kDue(t) { return (t.due_date || "9999") + " " + (t.due_time || "99"); }
    function kSlot(t) { return t.next_block && !t.completed ? t.next_block.start : "9999"; }
    var SORT_KEYS = { mcts: [kSlot, kManual, kPriority, kDue], due: [kDue, kManual, kPriority], priority: [kPriority, kManual, kDue] };
    function cmp(a, b) {
        var keys = SORT_KEYS[state.sort] || SORT_KEYS.mcts;
        for (var i = 0; i < keys.length; i++) {
            var x = keys[i](a), y = keys[i](b);
            if (x !== y) return x < y ? -1 : 1;
        }
        return (a.id < 0 ? 1e12 - a.id : a.id) - (b.id < 0 ? 1e12 - b.id : b.id);         // (not saved yet: the newest)
    }

    /* Tasks that are late for days wait behind one line above the list; backend/overdue.py says which ones. One that has
       been planned, moved or finished meanwhile doesn't wait any more. */
    function waitingTasks() {
        return openTasks().filter(function (t) { return data.waiting.indexOf(t.id) >= 0 && t.due_date && t.due_date < data.today && !t.next_block; });
    }

    function groupsFor(view) {
        var open = openTasks(), today = data.today;
        if (view === "today") {
            var waiting = waitingTasks(), mine = open.filter(function (t) {
                if (t.next_block && (t.next_block.date === today || t.due_date < today)) return t.next_block.date === today;       // late and planned: on that day
                return t.due_date && t.due_date <= today && waiting.indexOf(t) < 0;
            });
            return [
                { key: "scheduled", label: "Scheduled", hint: "Study blocks placed for today",
                  tasks: mine.filter(function (t) { return t.next_block && t.next_block.date === today; }) },
                { key: "unscheduled", label: "Unscheduled", hint: "Due today or a little late, no study block today",
                  tasks: mine.filter(function (t) { return !(t.next_block && t.next_block.date === today); }) }
            ].concat(state.showWaiting || state.query || anyFilter() ? [{ key: "waiting", label: "From earlier", hint: "Take one, or let Rescue my week find time for them", tasks: waiting }] : []);
        }
        if (view === "next7") {
            return data.days.map(function (d) {
                return { key: d.date, label: d.label, dropDue: d.date, keepEmpty: true,
                         load: { minutes: d.scheduled_minutes, capacity: d.capacity_minutes },
                         tasks: open.filter(function (t) { return t.due_date === d.date; }) };
            });
        }
        if (view === "blocked") {
            return [{ key: "blocked", label: "Waiting on prerequisites", hint: "Unlocks when the tasks it depends on are done",
                      tasks: open.filter(function (t) { return t.blocked_by.length; }) }];
        }
        if (view === "active") {
            return [1, 2, 3].map(function (p) {
                return { key: "p" + p, label: ["High", "Medium", "Low"][p - 1] + " priority · P" + p, dropPriority: p, keepEmpty: true,
                         tasks: open.filter(function (t) { return t.priority === p; }) };
            });
        }
        return [{ key: "done", label: "Completed", tasks: data.tasks.filter(function (t) { return t.completed; }) }];
    }

    /* The tasks of a view, without those that wait behind the line. The number on its tab and the line above the list both
       come from here, so they can't tell two different stories. */
    function tasksOf(view) {
        return groupsFor(view).reduce(function (all, g) { return g.key === "waiting" ? all : all.concat(g.tasks); }, []);
    }

    function matches(t) {
        var f = state.filters;
        if (f.priority.size && !f.priority.has(String(t.priority))) return false;
        if (f.course.size && !f.course.has(t.subject)) return false;
        if (f.rule.size) {
            var names = (state.rulesByTask[t.id] || []).map(function (r) { return r.rule; });
            if (!names.some(function (n) { return f.rule.has(n); })) return false;
        }
        if (state.query) {
            var hay = (t.title + " " + t.subject + " " + t.notes).toLowerCase();
            return state.query.toLowerCase().split(/\s+/).filter(Boolean).every(function (w) { return hay.indexOf(w) >= 0; });
        }
        return true;
    }

    /* ------------------------------------------------------------------ rows */
    function ring(done, total) {
        var pct = total ? Math.round(done / total * 100) : 0;
        return el("span", { class: "pl-ring" + (done === total ? " is-done" : ""), style: "--p:" + pct,
                            title: done + " of " + total + " subtasks done" }, el("span", { class: "pl-ring-dot" }), done + "/" + total);
    }
    function ruleBadge(t) {
        var findings = state.rulesByTask[t.id] || [];
        if (!findings.length) return null;
        var hard = findings.filter(function (f) { return f.kind === "hard"; }).length;
        var names = findings.map(function (f) { return f.rule; }).filter(function (n, i, a) { return a.indexOf(n) === i; });
        return el("button", { type: "button", class: "pl-chip pl-rulechip" + (hard ? " is-hard" : " is-soft"), "data-action": "rules",
                              title: findings.map(function (f) { return f.message || f.error || f.rule; }).join("\n"),
                              "aria-label": "Rules shaping this task: " + names.join(", ") },
                  icon("brain"), el("span", { class: "pl-rulechip-label", text: names.length === 1 ? names[0] : names.length + " rules" }));
    }
    function dueChip(t) {
        if (t.completed || !t.due_date) return null;
        var diff = dayDiff(t.due_date), overdue = diff < 0;
        var text = overdue ? "Was due " + (diff === -1 ? "yesterday" : diff > -7 ? isoToDate(t.due_date).toLocaleDateString("en-US", { weekday: "short", timeZone: "UTC" }) : fmtDay(t.due_date))
            : fmtDay(t.due_date) + (t.due_time && t.due_time !== "23:59" ? " " + fmtTime(t.due_time) : "");
        return el("span", { class: "pl-due" + (overdue ? " is-overdue" : diff === 0 ? " is-today" : ""),
                            title: "Due " + t.due_date + (t.due_time ? " " + t.due_time : "") }, text);
    }
    function whyLine(why, cls) {
        return el("span", { class: "why why-" + why.kind + (cls ? " " + cls : ""), title: "Why here? " + why.facts.join(" · ") },
                  icon(why.icon, "ic"), el("span", {}, el("span", { class: "sr-only", text: "Why here: " }), why.text));
    }
    function renderRow(t) {
        var why = t.next_block && !t.completed && t.next_block.why, age = fresh.id === t.id ? Date.now() - fresh.at : Infinity;
        var badges = el("span", { class: "pl-badges" },
            t.subtask_total ? ring(t.subtask_done, t.subtask_total) : null,
            t.next_block && !t.completed ? el("span", { class: "pl-chip pl-slot", title: "Next study block (Rebalance / MCTS): " + t.next_block.title +
                (t.next_block.count > 1 ? " · " + t.next_block.count + " blocks planned" : "") }, icon("clock"), el("span", { text: t.next_block.label })) : null,
            t.blocked_by.length && !t.completed ? el("span", { class: "pl-chip pl-lock", title: "Blocked by: " + t.blocked_by.map(function (d) { return d.title; }).join(", ") },
                icon("lock"), el("span", { text: "Blocked by: " + t.blocked_by[0].title + (t.blocked_by.length > 1 ? " +" + (t.blocked_by.length - 1) : "") })) :
            (t.depends_on.length && !t.completed ? el("span", { class: "pl-chip pl-unlock", title: "Prerequisites done: " + t.depends_on.map(function (d) { return d.title; }).join(", ") },
                icon("check"), "Unlocked") : null),
            ruleBadge(t),
            t.recurrence ? el("span", { class: "pl-chip pl-rec", title: fmtRecurrence(t.recurrence) }, icon("refresh-cw"), el("span", { class: "sr-only", text: fmtRecurrence(t.recurrence) })) : null,
            dueChip(t),
            t.subject && t.subject !== "General" ? el("span", { class: "pl-course", style: "--course:" + courseColor(t.subject) }, "#" + t.subject) : null
        );
        var row = el("li", { class: "pl-row prio-" + t.priority + (t.completed ? " is-done" : "") + (t.is_overdue && !t.completed ? " is-overdue" : "") +
                             (state.selectedId === t.id ? " is-selected" : "") + (why ? " has-why" : "") + (age < 1600 ? " is-new" : "") + (t.id < 0 ? " is-pending" : ""),
                             style: age < 1600 ? "animation-delay:-" + age + "ms" : null,        // a redraw doesn't start it again
                             draggable: t.completed || t.id < 0 ? false : "true", tabindex: "0", "data-id": t.id,
                             "aria-label": t.title + (t.completed ? ", completed" : t.id < 0 ? ", being saved" : "") },
            el("span", { class: "pl-grip", "aria-hidden": "true" }, "⋮⋮"),
            t.id < 0 ? null : el("label", { class: "pl-tick" }, el("input", { type: "checkbox", class: "task-select-cb pl-select", value: t.id,
                                                            "aria-label": "Select " + t.title, onchange: updateBatchBar })),
            el("button", { type: "button", class: "pl-check", "data-action": "toggle", "aria-pressed": String(t.completed), disabled: t.id < 0,
                           "aria-label": (t.completed ? "Mark not done: " : "Mark done: ") + t.title }, icon("check")),
            el("span", { class: "pl-title", title: t.title }, t.title),
            why ? whyLine(why, "pl-why") : null,
            badges,
            t.id < 0 ? null : el("span", { class: "pl-actions" },
                t.completed ? null : el("a", { class: "pl-focus", href: "/focus?task_id=" + t.id, "aria-label": "Start Focus: " + t.title, title: "Start a focus session for this task (tracks estimated vs actual time)" },
                    icon("play"), el("span", { text: "Start Focus" })),
                el("button", { type: "button", class: "pl-act", "data-action": "open", "aria-label": "Details for " + t.title, title: "Details" }, icon("pencil")),
                el("button", { type: "button", class: "pl-act is-danger", "data-action": "delete", "aria-label": "Delete " + t.title, title: "Delete" }, icon("trash-2")))
        );
        return row;
    }

    /* ------------------------------------------------------------------ several tasks at once */
    var batchBar = $("#batchBar");
    function ticked() { return $$(".pl-select:checked", list).map(function (box) { return Number(box.value); }); }
    function updateBatchBar() {
        var n = ticked().length;
        batchBar.hidden = !n;
        $("#selectedCount").textContent = n + " task" + (n === 1 ? "" : "s") + " selected";
        list.classList.toggle("has-selection", n > 0);
    }
    batchBar.addEventListener("click", async function (e) {
        var btn = e.target.closest("[data-batch]"), action = btn && btn.dataset.batch, ids = ticked(), what = plural(ids.length, "task"), res;
        if (!action || (action === "delete" && !confirm("Delete all selected tasks?"))) return;
        var body = { action: action, task_ids: ids };
        tick([]);
        if (action === "delete") res = await deleteTasks(ids, what, "/planner/batch", body);
        else if (action === "complete") res = await completeTasks(ids, "Done: " + what, what, "/planner/batch", body);
        else {
            res = await change(function () { ids.forEach(function (id) { var t = byId(id); if (t) { t.due_date = data.today; t.is_overdue = false; } }); }, "/planner/batch", body);
            if (res.ok) status(what + " moved to today.", "success");
            else refused("Couldn’t move " + what, res);
            settled();
        }
        if (!res.ok) tick(ids);                                     // as before, for another try
    });
    function tick(ids) {
        $$(".pl-select", list).forEach(function (box) { box.checked = ids.indexOf(Number(box.value)) >= 0; });
        updateBatchBar();
    }

    /* ------------------------------------------------------------------ list render */
    function render() {
        var groups = data.tasks.length ? groupsFor(state.view) : [], shown = 0, frag = document.createDocumentFragment();
        var cross = state.view === "next7" || state.view === "active";
        groups.forEach(function (g) {
            var rows = g.tasks.filter(matches).sort(cmp);
            if (!rows.length && !g.keepEmpty) return;
            shown += rows.length;
            var head = el("div", { class: "pl-group-head" },
                el("h3", { text: g.label }),
                el("span", { class: "pl-group-count", text: String(rows.length) }),
                g.hint ? el("span", { class: "pl-group-hint", text: g.hint }) : null);
            if (g.load) {
                var pct = g.load.capacity ? Math.min(100, Math.round(g.load.minutes / g.load.capacity * 100)) : 0;
                head.appendChild(el("span", { class: "pl-load" + (g.load.minutes > g.load.capacity ? " is-over" : pct >= 85 ? " is-high" : ""),
                                              title: fmtMinutes(g.load.minutes) + " of study blocks scheduled of your " + fmtMinutes(g.load.capacity) + " daily cap" },
                    el("span", { class: "pl-load-bar" }, el("span", { style: "width:" + pct + "%" })),
                    fmtHours(g.load.minutes) + " / " + fmtHours(g.load.capacity) + "h"));
            }
            var ul = el("ul", { class: "pl-rows", "data-group": g.key, "data-cross": cross ? "1" : "0" });
            if (g.dropDue) ul.dataset.due = g.dropDue;
            if (g.dropPriority) ul.dataset.priority = String(g.dropPriority);
            rows.forEach(function (t) { ul.appendChild(renderRow(t)); });
            if (!rows.length) ul.appendChild(el("li", { class: "pl-empty-row", text: state.view === "next7" ? "Nothing due" + (CAN_DRAG ? " — drop a task here to move its due date." : ".") : CAN_DRAG ? "Drop a task here." : "No tasks." }));
            frag.appendChild(el("section", { class: "pl-group", "data-group": g.key }, head, ul));
        });
        if (state.view === "completed" && data.archived.length && !state.query && !anyFilter()) {
            shown += data.archived.length;
            frag.appendChild(archivedGroup());
        }
        var focused = keyboardFocus();
        var keep = ticked();        // ticks survive a redraw; a task that is no longer shown is no longer selected
        list.replaceChildren(frag);
        tick(keep);
        restoreFocus(focused);
        if (!shown && !groups.some(function (g) { return g.keepEmpty; })) {
            list.appendChild(emptyState());
        } else if (!shown && (state.query || anyFilter())) {
            list.insertBefore(emptyState(), list.firstChild);
        }
        updateChrome();
    }
    function archivedGroup() {              // what the Weekly Reset put away
        return el("section", { class: "pl-group", "data-group": "archived" },
            el("div", { class: "pl-group-head" }, el("h3", { text: "Archived" }), el("span", { class: "pl-group-count", text: String(data.archived.length) }),
               el("span", { class: "pl-group-hint", text: "Out of the way, and back whenever you like" })),
            el("ul", { class: "pl-rows" }, data.archived.map(function (t) {
                return el("li", { class: "pl-archived" }, el("span", { class: "pl-title", text: t.title }),
                    t.subject && t.subject !== "General" ? el("span", { class: "pl-course", style: "--course:" + courseColor(t.subject) }, "#" + t.subject) : null,
                    el("button", { type: "button", class: "pl-linkbtn", "aria-label": "Restore " + t.title, onclick: function () { restoreArchived(t); } }, "Restore"));
            })));
    }
    async function restoreArchived(t) {
        list.focus({ preventScroll: true });
        var res = await change(function () { data.archived = data.archived.filter(function (x) { return x.id !== t.id; }); }, "/planner/restore/" + t.id, {});
        if (res.ok) status(quoted(t.title) + " is back. You’ll find it under “All active”.", "success");
        else refused("Couldn’t restore " + quoted(t.title), res);
        settled();
    }
    /* A redraw replaces every row. Whoever works with the keyboard stays where they were: on the same control of the
       same task or, if that is gone, on the task that took its place. */
    var ROW_CONTROLS = [".pl-select", ".pl-check", ".pl-rulechip", ".pl-focus", "[data-action=open]", "[data-action=delete]"];
    function keyboardFocus() {
        var a = document.activeElement, row = a && list.contains(a) && a.matches(":focus-visible") && a.closest(".pl-row");
        return row && { id: row.dataset.id, index: $$(".pl-row", list).indexOf(row),
                        control: ROW_CONTROLS.filter(function (s) { return a.matches(s); })[0] };
    }
    function restoreFocus(was) {
        if (!was) return;
        var rows = $$(".pl-row", list), same = rows.filter(function (r) { return r.dataset.id === was.id; })[0];
        var row = same || rows[Math.min(was.index, rows.length - 1)];
        ((same && was.control && $(was.control, same)) || row || list).focus();
    }
    function anyFilter() { var f = state.filters; return f.priority.size || f.course.size || f.rule.size; }
    function emptyState() {
        var is = state.query ? ["No tasks match “" + state.query + "”. Press Enter to add it."] :
            anyFilter() ? ["No tasks match these filters.", "Clear filters", function () { $("#plClearFilters").click(); }] :
            !data.tasks.length ? ["Your plan starts with one task.", "Try an example", tryExample] :
            { today: ["Nothing due today.", "See the next 7 days", function () { setView("next7"); }],
              blocked: ["Nothing is waiting. Type after “task name” to make a task wait for another."],
              completed: ["Tick off a task and it lands here."] }[state.view];
        return el("div", { class: "pl-empty" }, icon(state.query ? "search" : "circle-check", "ic ic-lg"), el("p", { text: is[0] }),
                  is[1] ? el("button", { type: "button", class: "btn btn-ghost", onclick: is[2] }, is[1]) : null);
    }
    function tryExample() {              // fills the bar, so that the chips explain it; Enter adds it
        input.value = "Read chapter 4 tomorrow 30m";
        onBarInput();
        input.focus();
    }
    function updateChrome() {
        $("#plViewTitle").textContent = VIEWS[state.view];
        $("#plSort").value = state.sort;
        $$(".pl-view").forEach(function (b) { b.setAttribute("aria-selected", String(b.dataset.view === state.view)); });
        var counts = {};
        Object.keys(VIEWS).forEach(function (v) {
            counts[v] = new Set(tasksOf(v)).size;
        });
        $$("[data-count]").forEach(function (c) { var n = counts[c.dataset.count]; c.textContent = n ? String(n) : ""; });
        var meta = "";
        if (state.view === "today") {
            var mins = tasksOf("today").reduce(function (s, t) { return s + (t.due_date && t.due_date <= data.today ? t.estimated_minutes || 0 : 0); }, 0);
            var load = data.days[0] ? data.days[0].scheduled_minutes : 0;
            meta = fmtMinutes(mins) + " of work due · " + fmtHours(load) + " / " + fmtHours(data.max_daily_minutes) + "h scheduled";
        } else if (state.view === "next7" && CAN_DRAG) {
            meta = "Drag a task onto another day to change its due date";
        } else if (state.view === "active" && CAN_DRAG) {
            meta = "Drag between groups to change priority";
        }
        $("#plViewMeta").textContent = meta;
        $("#plClearFilters").hidden = !anyFilter();
        var nf = state.filters.priority.size + state.filters.course.size + state.filters.rule.size;
        $("#plFilterCount").textContent = nf ? String(nf) : "";
        $("#plFilterBtn").classList.toggle("is-active", nf > 0);
        renderCourseChips();
        renderPulse();
        renderBanner();
    }

    /* ------------------------------------------------------------------ rail: views + filters */
    function setView(v) {
        if (!(v in VIEWS)) return;
        state.view = v;
        store("sp_planner_view", v);
        render();
    }
    $$(".pl-view").forEach(function (b) { b.addEventListener("click", function () { setView(b.dataset.view); }); });
    $("#plSort").addEventListener("change", function (e) {
        state.sort = e.target.value in SORTS ? e.target.value : "mcts";
        store("sp_planner_sort", state.sort);
        render();
    });
    var filterBtn = $("#plFilterBtn"), filterMenu = $("#plFilterMenu");
    function setFilterMenu(open) {
        filterMenu.hidden = !open;
        filterBtn.setAttribute("aria-expanded", String(open));
    }
    filterBtn.addEventListener("click", function () { setFilterMenu(filterMenu.hidden); });
    document.addEventListener("click", function (e) {
        if (!filterMenu.hidden && !e.composedPath().some(function (n) { return n.classList && n.classList.contains("pl-filter-pop"); })) setFilterMenu(false);
    });
    var exportMenu = $("#plExport");
    document.addEventListener("click", function (e) {
        if (exportMenu.open && (!exportMenu.contains(e.target) || e.target.closest("a"))) exportMenu.open = false;
    });
    $$(".pl-mod").forEach(function (d) {
        var key = "sp_planner_mod_" + d.dataset.mod;
        if (store(key) === "closed") d.open = false;
        d.addEventListener("toggle", function () { store(key, d.open ? "open" : "closed"); });
    });
    document.addEventListener("click", function (e) {
        var chip = e.target.closest(".pl-fchip");
        if (!chip) return;
        var set = state.filters[chip.dataset.filter], v = chip.dataset.value;
        if (set.has(v)) set.delete(v); else set.add(v);
        chip.setAttribute("aria-pressed", String(set.has(v)));
        render();
    });
    $("#plClearFilters").addEventListener("click", function () {
        Object.keys(state.filters).forEach(function (k) { state.filters[k].clear(); });
        $$(".pl-fchip").forEach(function (c) { c.setAttribute("aria-pressed", "false"); });
        render();
    });
    /* ------------------------------------------------------------------ rail context modules */
    var COURSE_COLORS = ["var(--accent-primary)", "var(--success)", "var(--warning)", "var(--danger)",
                         "var(--priority-low)", "var(--accent-text)", "var(--priority-medium)", "var(--text-secondary)"];
    function courseColor(name) {
        var h = 0, s = String(name || "").toLowerCase();
        for (var i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
        return COURSE_COLORS[h % COURSE_COLORS.length];
    }
    function renderCourseChips() {      // module 2: courses / workspaces (click filters the list)
        var box = $("#plCourseChips");
        box.replaceChildren();
        if (!data.courses.length) { box.appendChild(el("span", { class: "pl-empty-note", text: "No courses yet" })); return; }
        var counts = {};
        openTasks().forEach(function (t) { if (t.subject) counts[t.subject] = (counts[t.subject] || 0) + 1; });
        data.courses.forEach(function (c) {
            box.appendChild(el("button", { type: "button", class: "pl-fchip pl-course-row", "data-filter": "course", "data-value": c,
                                           "aria-pressed": String(state.filters.course.has(c)), style: "--course:" + courseColor(c) },
                el("span", { class: "pl-course-dot", "aria-hidden": "true" }), el("span", { class: "pl-course-name", text: "#" + c }),
                el("span", { class: "pl-count", text: counts[c] ? String(counts[c]) : "" })));
        });
    }
    function renderPulse() {             // module 1: today's capacity vs sustainable budget
        var box = $("#plPulse"), dot = $("#plPulseDot");
        if (!box) return;
        var today = data.days[0] ? data.days[0].scheduled_minutes : 0;
        var budget = data.sustainable_daily_minutes || Math.round(0.75 * data.max_daily_minutes);
        var spikes = state.risk ? state.risk.summary.spike_days
            : data.days.filter(function (d) { return d.scheduled_minutes > 1.3 * budget; }).length;
        var pct = budget ? Math.min(100, Math.round(today / budget * 100)) : 0;
        var level = spikes ? (today > 1.3 * budget ? "is-high" : "is-warn") : "is-ok";
        dot.className = "pl-mod-dot " + level;
        box.replaceChildren(
            el("p", { class: "pl-pulse-num" }, el("strong", { text: fmtHours(today) + "h" }), " / " + fmtHours(budget) + "h today"),
            el("span", { class: "pl-load-bar is-wide pl-pulse-bar " + level, title: fmtMinutes(today) + " of study blocks scheduled today" },
                el("span", { style: "width:" + pct + "%" })),
            el("p", { class: "pl-pulse-status " + level }, el("span", { class: "pl-mod-dot " + level, "aria-hidden": "true" }),
                spikes ? spikes + " overloaded day" + (spikes === 1 ? "" : "s") : "Balanced"),
            el("p", { class: "pl-empty-note", text: data.sustainable_source === "learned" ? "Budget learned from your focus history"
                                                                                        : "Default budget until you log 5 focus days" }));
    }
    function renderRuleChips() {         // module 3: active Lisp rules with on/off toggles
        var box = $("#plRuleChips");
        box.replaceChildren();
        if (!state.rulesLoaded) { box.appendChild(el("span", { class: "pl-empty-note", text: "Checking rules…" })); return; }
        var addRule = el("button", { type: "button", class: "pl-addrule", onclick: startRule }, icon("plus"), "Add rule (/rule …)");
        if (!state.allRules.length) { box.appendChild(addRule); return; }
        var affected = {};
        Object.keys(state.rulesByTask).forEach(function (tid) {
            (state.rulesByTask[tid] || []).forEach(function (f) { affected[f.rule] = (affected[f.rule] || 0) + 1; });
        });
        state.allRules.forEach(function (r) {
            box.appendChild(el("div", { class: "pl-rulerow" + (r.is_active ? "" : " is-off") },
                el("button", { type: "button", class: "pl-switch pl-switch-sm", role: "switch", "aria-checked": String(!!r.is_active),
                               "aria-label": (r.is_active ? "Turn off " : "Turn on ") + r.name, onclick: function () { toggleRule(r); } }),
                el("button", { type: "button", class: "pl-fchip pl-fchip-rule is-" + r.kind, "data-filter": "rule", "data-value": r.name,
                               "aria-pressed": String(state.filters.rule.has(r.name)), disabled: !r.is_active,
                               title: (r.kind === "hard" ? "Hard rule" : "Soft rule") + " · click to show the tasks it shapes" },
                    el("span", { class: "pl-rule-name", text: r.name }),
                    affected[r.name] ? el("span", { class: "pl-count", text: String(affected[r.name]) }) : null)));
        });
        box.appendChild(addRule);
    }
    function startRule() {
        window.SPShell.closeRail();         // first: the bar can't take the focus while the drawer is open
        input.value = "/rule ";
        onBarInput();
        input.focus();
    }
    async function toggleRule(r) {
        var res = await request("/api/rules/" + r.id, "POST", { is_active: !r.is_active });
        if (!res.ok) { status(res.data.error || "Couldn’t update the rule.", "error"); return; }
        status("Rule “" + r.name + "” is " + (r.is_active ? "off" : "on") + ". Rebalance Week will " + (r.is_active ? "ignore" : "respect") + " it.", "success");
        loadRuleInsights();
        loadRisk(true);
    }

    /* ------------------------------------------------------------------ row actions */
    list.addEventListener("click", function (e) {
        var row = e.target.closest(".pl-row");
        if (!row) return;
        var id = Number(row.dataset.id), action = (e.target.closest("[data-action]") || {}).dataset;
        action = action ? action.action : null;
        if (id < 0 || e.target.closest(".pl-tick, .pl-focus")) return;
        if (action === "toggle") { e.preventDefault(); toggleDone(id); return; }
        if (action === "delete") { e.preventDefault(); removeTask(id); return; }
        if (action === "rules") { e.preventDefault(); openInspector(id, "rules"); return; }
        openInspector(id);
    });
    list.addEventListener("keydown", function (e) {
        var row = e.target.closest(".pl-row");
        if (!row || e.target !== row) return;
        if (e.key === "Enter") { e.preventDefault(); openInspector(Number(row.dataset.id)); }
        if (e.altKey && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
            e.preventDefault();
            var sib = e.key === "ArrowUp" ? row.previousElementSibling : row.nextElementSibling;
            if (!sib || !sib.classList.contains("pl-row")) return;
            if (e.key === "ArrowUp") row.parentNode.insertBefore(row, sib); else row.parentNode.insertBefore(sib, row);
            row.focus();
            persistOrder(row.parentNode, Number(row.dataset.id), false);
        }
    });

    async function refresh(quiet) {
        var turn = ++asked, id = state.selectedId;
        var both = await Promise.all([request("/planner/view"), id ? request("/planner/task/" + id + "/details") : null]), res = both[0];
        if (turn < answered) return;                                // a newer answer is on the page already
        if (!res.ok) { if (quiet !== true) status(res.data.error || "Couldn’t refresh the planner.", "error"); return; }
        answered = turn;
        server.view = res.data;
        if (both[1] && both[1].ok && id === state.selectedId) server.details = both[1].data;
        loadedAt = Date.now();
        pending = pending.filter(function (c) { return c.savedAt >= turn; });
        project();
        loadRisk();
    }
    async function toggleDone(id) {
        var t = byId(id);
        if (!t) return;
        if (!t.completed) {
            completeTasks([id], "Done: " + quoted(t.title) + (t.recurrence ? " · next one added (" + fmtRecurrence(t.recurrence) + ")" : ""),
                          quoted(t.title), "/planner/toggle/" + id, { completed: true });
            return;
        }
        var res = await change(function () { setDone(id, false); }, "/planner/toggle/" + id, { completed: false });
        if (res.ok) status("Reopened " + quoted(t.title), "success");
        else refused("Couldn’t reopen " + quoted(t.title), res);
        settled();
    }
    function removeTask(id) {
        var t = byId(id);
        if (t) deleteTasks([id], quoted(t.title) + (t.subtask_total ? " and " + plural(t.subtask_total, "subtask") : ""), "/planner/delete/" + id, {});
    }
    function completeTasks(ids, text, what, url, body) {
        var before = ids.map(byId).filter(function (t) { return t && !t.completed; }).map(function (t) { return { id: t.id, done: t.subtask_done }; });
        return undoable(text, function () { ids.forEach(function (id) { setDone(id, true); }); },
                        function () { before.forEach(function (t) { setDone(t.id, false, t.done); }); }, what, url, body);
    }
    function deleteTasks(ids, what, url, body) {
        var gone = copy(ids.map(byId).filter(Boolean));
        return undoable("Deleted " + what + ".", function () { drop(ids); }, function () {
            drop(ids);                                              // (the server may have them back already)
            gone.forEach(function (t) { data.tasks.push(copy(t)); data.all_tasks.push({ id: t.id, title: t.title, completed: t.completed }); });
        }, what, url, body);
    }

    /* ------------------------------------------------------------------ drag and drop */
    var indicator = el("li", { class: "pl-drop-indicator", "aria-hidden": "true" });
    list.addEventListener("dragstart", function (e) {
        var row = e.target.closest && e.target.closest(".pl-row");
        if (!row) return;
        state.dragId = Number(row.dataset.id);
        state.dragFrom = row.parentNode.dataset.group;
        row.classList.add("is-dragging");
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", row.dataset.id);
    });
    list.addEventListener("dragover", function (e) {
        if (state.dragId == null) return;
        var ul = e.target.closest(".pl-rows");
        if (!ul || (ul.dataset.cross !== "1" && ul.dataset.group !== state.dragFrom)) { indicator.remove(); return; }
        e.preventDefault();
        e.dataTransfer.dropEffect = "move";
        var rows = $$(".pl-row:not(.is-dragging)", ul), before = null;
        for (var i = 0; i < rows.length; i++) {
            var box = rows[i].getBoundingClientRect();
            if (e.clientY < box.top + box.height / 2) { before = rows[i]; break; }
        }
        ul.insertBefore(indicator, before);
        $$(".pl-rows.is-target", list).forEach(function (u) { if (u !== ul) u.classList.remove("is-target"); });
        ul.classList.add("is-target");
    });
    list.addEventListener("drop", function (e) {
        if (state.dragId == null || !indicator.parentNode) return;
        e.preventDefault();
        var ul = indicator.parentNode, row = $('.pl-row[data-id="' + state.dragId + '"]', list);
        ul.insertBefore(row, indicator);
        indicator.remove();
        var empty = $(".pl-empty-row", ul);
        if (empty) empty.remove();
        persistOrder(ul, state.dragId, ul.dataset.group !== state.dragFrom);
    });
    list.addEventListener("dragend", function () {
        indicator.remove();
        $$(".is-dragging, .is-target", list).forEach(function (n) { n.classList.remove("is-dragging", "is-target"); });
        state.dragId = null;
    });

    async function persistOrder(ul, movedId, crossed) {
        var ids = $$(".pl-row", ul).map(function (r) { return Number(r.dataset.id); }).filter(function (id) { return id > 0; });
        var body = { ordered_ids: ids, moved_id: movedId }, t = byId(movedId), what = "Order saved.";
        if (crossed && ul.dataset.priority) { body.priority = Number(ul.dataset.priority); what = "Moved to P" + body.priority + "."; }
        if (crossed && ul.dataset.due) { body.due_date = ul.dataset.due; what = "Now due " + fmtDay(ul.dataset.due, true) + "."; }
        if (!crossed && state.sort === "mcts" && t && t.next_block) {
            what = "Order saved. Rows with a planned study block follow the MCTS plan in this sort; switch to Priority or Due date to arrange them freely.";
        }
        var res = await change(function () {
            ids.forEach(function (id, i) { var x = byId(id); if (x) x.sort_order = (i + 1) * 10; });
            var moved = byId(movedId);
            if (moved && body.priority) moved.priority = body.priority;
            if (moved && body.due_date) { moved.due_date = body.due_date; moved.is_overdue = false; }
        }, "/planner/reorder", body);
        if (res.ok) status(what, "success");
        else refused(crossed && t ? "Couldn’t move " + quoted(t.title) : "Couldn’t save the new order", res);
        refresh(true);
    }

    /* ------------------------------------------------------------------ inspector */
    function closeInspector() {
        state.selectedId = state.draft = state.saved = null;
        if (window.SPShell) window.SPShell.closeInspector();
        $$(".pl-row.is-selected", list).forEach(function (r) { r.classList.remove("is-selected"); });
    }
    async function openInspector(id, section, quiet) {
        var t = byId(id);
        if (!t) return;
        if (state.selectedId !== id) state.draft = state.saved = null;
        state.selectedId = id;
        $$(".pl-row", list).forEach(function (r) { r.classList.toggle("is-selected", Number(r.dataset.id) === id); });
        if (window.SPShell && !window.SPShell.isInspectorOpen()) window.SPShell.openInspector();
        if (!quiet || !state.details || state.details.task.id !== id) renderInspector(t, null);
        var drawer = $("#inspector");
        if (!quiet) drawer.focus({ preventScroll: true });          // at once: on a slow connection the focus would wait under the drawer
        var res = await request("/planner/task/" + id + "/details");
        if (state.selectedId !== id) return;
        if (!res.ok) { renderInspector(t, { error: res.data.error || "Couldn’t load the details." }); return; }
        server.details = res.data;
        project();
        if (section === "rules") { var r = $("#plInspRules"); if (r) r.scrollIntoView({ block: "start", behavior: "smooth" }); }
        if (!quiet && !drawer.contains(document.activeElement)) drawer.focus({ preventScroll: true });       // it was on a field that was just redrawn
    }

    function field(label, control, wide) {
        return el("label", { class: "pl-field" + (wide ? " is-wide" : "") }, el("span", { class: "pl-field-label", text: label }), control);
    }
    function section(title, id) {
        var s = el("section", { class: "pl-insp-sec", id: id || null }, el("h3", { class: "pl-insp-h", text: title }));
        return s;
    }

    /* What was typed and not saved yet survives a redraw, and so does the place of the cursor. */
    inspBody.addEventListener("input", function (e) {
        if (!e.target.dataset.field) return;
        state.saved = null;
        (state.draft = state.draft || {})[e.target.dataset.field] = e.target.value;
    });
    function renderInspector(t, d) {
        var draft = state.draft || {}, at = inspBody.contains(document.activeElement) && document.activeElement, field_ = at && at.dataset.field;
        var select = field_ && at.selectionStart != null ? [at.selectionStart, at.selectionEnd] : null;
        function typed(name, saved) { return name in draft ? draft[name] : saved; }
        var title = el("input", { "data-field": "title", class: "pl-insp-title", value: typed("title", t.title), maxlength: "255", "aria-label": "Title" });
        var prio = el("select", { "data-field": "priority", class: "glass-input" },
            [1, 2, 3].map(function (p) { return el("option", { value: p, selected: Number(typed("priority", t.priority)) === p, text: "P" + p + " · " + ["High", "Medium", "Low"][p - 1] }); }));
        var due = el("input", { "data-field": "due_date", type: "date", class: "glass-input", value: typed("due_date", t.due_date || "") });
        var time = el("input", { "data-field": "due_time", type: "time", class: "glass-input", value: typed("due_time", t.due_time || "") });
        var est = el("input", { "data-field": "estimated_minutes", type: "number", class: "glass-input", min: "1", max: "1440", value: typed("estimated_minutes", t.estimated_minutes || 30) });
        var course = el("input", { "data-field": "subject", class: "glass-input", value: typed("subject", t.subject || ""), maxlength: "100", list: "plCourseList" });
        var notes = el("textarea", { "data-field": "notes", class: "glass-input", rows: "4", maxlength: "5000", placeholder: "Notes, links, instructions…" });
        notes.value = typed("notes", t.notes || "");
        var said = state.saved && state.saved.id === t.id ? state.saved : { text: "", kind: "" };
        var saveState = el("span", { class: "pl-save-state" + (said.kind ? " is-" + said.kind : ""), role: "status", text: said.text });
        var save = el("button", { type: "button", "data-field": "save", class: "btn btn-primary", onclick: function () {
            saveTask(t, { title: title.value.trim(), priority: Number(prio.value), due_date: due.value || "", due_time: time.value || "",
                          estimated_minutes: Number(est.value) || 30, subject: course.value.trim(), notes: notes.value });
        } }, "Save changes");

        var actual = d && d.row ? d.row.actual_minutes : t.actual_minutes, plan = t.estimated_minutes || 0;
        var ratio = plan ? Math.min(100, Math.round(actual / plan * 100)) : 0;

        var body = [
            el("div", { class: "pl-insp-top" },
                el("button", { type: "button", "data-field": "done", class: "pl-check pl-check-lg", "aria-pressed": String(t.completed),
                               "aria-label": t.completed ? "Mark not done" : "Mark done", onclick: function () { toggleDone(t.id); } }, icon("check")),
                title),
            el("div", { class: "pl-insp-actions" },
                t.completed ? null : el("a", { class: "btn btn-primary btn-sm", href: "/focus?task_id=" + t.id }, icon("play"), "Start Focus"),
                t.recurrence ? el("span", { class: "pl-chip pl-rec" }, icon("refresh-cw"), fmtRecurrence(t.recurrence)) : null,
                t.recurrence ? el("button", { type: "button", class: "pl-linkbtn", onclick: function () { stopRepeating(t); } }, "Stop repeating") : null,
                el("button", { type: "button", class: "btn btn-ghost btn-sm pl-delete", onclick: function () { removeTask(t.id); } }, icon("trash-2"), "Delete")),
            el("div", { class: "pl-fields" }, field("Priority", prio), field("Course", course), field("Due date", due), field("Due time", time),
               field("Estimate (min)", est)),
            el("div", { class: "pl-estimate", title: "Actual time comes from completed focus sessions on this task and its subtasks." },
                el("div", { class: "pl-estimate-row" }, el("span", { text: "Estimated " + fmtMinutes(plan) }), el("span", { text: "Actual " + fmtMinutes(actual) +
                    (d && d.focus_sessions ? " · " + d.focus_sessions + " session" + (d.focus_sessions === 1 ? "" : "s") : "") })),
                el("div", { class: "pl-load-bar is-wide" + (actual > plan ? " is-over" : "") }, el("span", { style: "width:" + ratio + "%" })),
                d && d.calibration ? calibrationPill(t, d.calibration) : null),
            field("Notes", notes, true),
            el("div", { class: "pl-insp-save" }, save, saveState)
        ];

        if (d && d.error) body.push(el("p", { class: "pl-status is-error", text: d.error }));
        if (!d) body.push(el("p", { class: "pl-insp-loading", text: "Loading schedule, prerequisites and rules…" }));
        if (d && !d.error) {
            body.push(subtaskSection(t, d.task.subtasks || []));
            body.push(edgeSection(t, d.row));
            body.push(scheduleSection(d.blocks));
            body.push(rulesSection(d.rules, d.rule_warnings));
            if (d.memory) body.push(memorySection(t, d.memory));
        }
        body.push(el("datalist", { id: "plCourseList" }, data.courses.map(function (c) { return el("option", { value: c }); })));
        inspBody.replaceChildren.apply(inspBody, body);
        var again = field_ && $('[data-field="' + field_ + '"]', inspBody);
        if (again) { again.focus({ preventScroll: true }); if (select) again.setSelectionRange(select[0], select[1]); }
        else if (at) $("#inspector").focus({ preventScroll: true });          // the control is gone, but not the drawer
    }

    /* The row shows the new values right away. If they are refused it goes back, and the form keeps what was typed. */
    async function saveTask(t, fields) {
        var typed = state.draft || {};
        state.draft = null;
        state.saved = { id: t.id, text: "Saving…", kind: "" };
        var res = await change(function () {
            var row = byId(t.id);
            if (row) Object.assign(row, fields, { is_overdue: !!fields.due_date && fields.due_date < data.today });
        }, "/planner/update/" + t.id, fields);
        state.saved = res.ok ? { id: t.id, text: "Saved", kind: "ok" } : { id: t.id, text: res.data.error || "Couldn’t save.", kind: "error" };
        if (!res.ok) {
            if (state.selectedId === t.id) state.draft = Object.assign({}, fields, typed, state.draft);
            refused("Couldn’t save " + quoted(t.title), res);
        }
        project();
        settled();
    }
    async function stopRepeating(t) {
        var res = await request("/planner/recurrence/" + t.id, "POST", { recurrence: null });
        if (!res.ok) { status(res.data.error || "Couldn’t update the task.", "error"); return; }
        status("“" + t.title + "” no longer repeats.", "success");
        await refresh();
    }

    function subtaskSection(t, subs) {
        var s = section("Subtasks" + (subs.length ? " · " + subs.filter(function (x) { return x.completed; }).length + "/" + subs.length : ""));
        var ul = el("ul", { class: "pl-subs" });
        subs.forEach(function (st) {
            ul.appendChild(el("li", { class: st.completed ? "is-done" : "" },
                el("button", { type: "button", "data-field": "sub-" + st.id, class: "pl-check", "aria-pressed": String(!!st.completed), "aria-label": (st.completed ? "Reopen " : "Complete ") + st.title,
                               onclick: function () { toggleSubtask(t, st); } }, icon("check")),
                el("span", { text: st.title })));
        });
        var add = el("input", { "data-field": "subtask", class: "glass-input", placeholder: "Add a subtask and press Enter", maxlength: "255",
                                value: state.draft && state.draft.subtask, "aria-label": "Add a subtask" });
        add.addEventListener("keydown", async function (e) {
            if (e.key !== "Enter" || !add.value.trim() || add.readOnly) return;
            e.preventDefault();
            add.readOnly = true;                                    // a second Enter must not add it twice
            var res = await request("/planner/subtask/add", "POST", { parent_id: t.id, title: add.value.trim() });
            add.readOnly = false;
            if (!res.ok) { status(res.data.error || "Couldn’t add the subtask.", "error"); return; }
            add.value = "";
            if (state.draft) delete state.draft.subtask;
            await refresh();
        });
        s.appendChild(ul);
        s.appendChild(add);
        return s;
    }

    async function toggleSubtask(t, st) {
        var done = !st.completed;
        var res = await change(function () {
            var row = byId(t.id), sub = state.details && (state.details.task.subtasks || []).filter(function (x) { return x.id === st.id; })[0];
            data.all_tasks.forEach(function (x) { if (x.id === st.id) x.completed = done; });
            if (!sub || !!sub.completed === done) return;
            sub.completed = done;
            if (row) row.subtask_done += done ? 1 : -1;
        }, "/planner/toggle/" + st.id, { completed: done });
        if (!res.ok) refused("Couldn’t " + (done ? "complete " : "reopen ") + quoted(st.title), res);
        settled();
    }

    function edgeSection(t, row) {
        var s = section("Prerequisites");
        var deps = row ? row.depends_on : t.depends_on, unlocks = row ? row.unlocks : t.unlocks;
        var ul = el("ul", { class: "pl-edges" });
        deps.forEach(function (d) {
            ul.appendChild(el("li", { class: d.completed ? "is-done" : "is-open" },
                icon(d.completed ? "check" : "lock"), el("span", { text: "Depends on " + d.title }),
                el("button", { type: "button", class: "pl-x", "aria-label": "Remove prerequisite " + d.title,
                               onclick: function () { setDeps(t, deps.filter(function (x) { return x.id !== d.id; }).map(function (x) { return x.id; })); } }, "×")));
        });
        unlocks.forEach(function (u) { ul.appendChild(el("li", { class: "is-unlocks" }, icon("arrow-right"), el("span", { text: "Unlocks " + u.title }))); });
        if (!deps.length && !unlocks.length) ul.appendChild(el("li", { class: "pl-muted", text: "No prerequisites. Add one so the scheduler orders them for you." }));
        var options = data.all_tasks.filter(function (x) {
            return !x.completed && x.id !== t.id && !deps.some(function (d) { return d.id === x.id; });
        });
        var pick = el("select", { class: "glass-input", "aria-label": "Add a prerequisite" },
            el("option", { value: "", text: "Add a prerequisite…" }), options.map(function (x) { return el("option", { value: x.id, text: x.title }); }));
        pick.addEventListener("change", function () {
            if (pick.value) setDeps(t, deps.map(function (x) { return x.id; }).concat([Number(pick.value)]));
        });
        s.appendChild(ul);
        s.appendChild(pick);
        return s;
    }
    async function setDeps(t, ids) {
        var res = await request("/api/intelligence/tasks/" + t.id + "/dependencies", "POST", { depends_on: ids });
        if (!res.ok) { status(res.data.error || "Couldn’t update prerequisites.", "error"); return; }
        status("Prerequisites updated.", "success");
        await refresh();
    }

    function scheduleSection(blocks) {
        var s = section("Schedule · MCTS placement");
        if (!blocks.length) {
            s.appendChild(el("p", { class: "pl-muted" }, "No study blocks planned yet. Use ",
                el("a", { href: "/dashboard", class: "pl-link", text: "Rebalance Week" }), " to let the optimizer place them."));
            return s;
        }
        var ul = el("ul", { class: "pl-blocks" });
        blocks.forEach(function (b) {
            ul.appendChild(el("li", {},
                el("div", { class: "pl-block-head" }, icon("clock"), el("strong", { text: b.label }),
                   b.title !== byId(state.selectedId).title ? el("span", { class: "pl-muted", text: " · " + b.title }) : null),
                b.why ? whyLine(b.why) : null,
                b.reasons.length ? el("ul", { class: "pl-reasons" }, b.reasons.map(function (r) { return el("li", { text: r }); })) : null));
        });
        s.appendChild(ul);
        return s;
    }

    function rulesSection(rules, warnings) {
        var s = section("Lisp rules firing on this task", "plInspRules");
        (warnings || []).forEach(function (w) { s.appendChild(el("p", { class: "pl-status is-warn", text: w })); });
        if (!rules.length) {
            s.appendChild(el("p", { class: "pl-muted", text: state.rules.length
                ? "None of your " + state.rules.length + " active rule" + (state.rules.length === 1 ? "" : "s") + " constrain this task in the next 7 days."
                : "No active rules. Type /rule followed by a preference (e.g. /rule no math after 7pm) to add one." }));
            return s;
        }
        // One entry per rule; subtasks it also applies to are listed instead of repeated.
        var grouped = [], byKey = {};
        rules.forEach(function (r) {
            var key = r.rule + "|" + (r.message || r.error || "");
            if (byKey[key]) { byKey[key].others.push(r.task_title); return; }
            byKey[key] = Object.assign({ others: [] }, r);
            grouped.push(byKey[key]);
        });
        var ul = el("ul", { class: "pl-rule-list" });
        grouped.forEach(function (r) {
            var detail = r.error ? "Skipped: " + r.error
                : r.kind === "hard" ? "Rules out " + r.blocked + " of " + r.checked + " candidate slots"
                : "Score " + (r.delta_min === r.delta_max ? fmtDelta(r.delta_max) : fmtDelta(r.delta_min) + " to " + fmtDelta(r.delta_max)) + " across " + r.checked + " slots";
            ul.appendChild(el("li", { class: "is-" + r.kind },
                el("div", { class: "pl-rule-head" }, el("span", { class: "pl-kind", text: r.kind === "hard" ? "Hard" : "Soft" }), el("code", { text: r.rule })),
                r.task_id !== state.selectedId || r.others.length
                    ? el("p", { class: "pl-muted", text: "Applies to: " + [r.task_title].concat(r.others).join(", ") }) : null,
                r.message ? el("p", { class: "pl-rule-msg", text: r.message }) : null,
                el("p", { class: "pl-muted", text: detail })));
        });
        s.appendChild(ul);
        return s;
    }
    function fmtDelta(n) { return (n > 0 ? "+" : "") + (Math.round(n * 10) / 10); }

    document.addEventListener("shell:inspector", function (e) {
        if (!e.detail.open) { state.selectedId = null; $$(".pl-row.is-selected", list).forEach(function (r) { r.classList.remove("is-selected"); }); }
    });

    /* ------------------------------------------------------------------ rule insights (badges) */
    async function loadRuleInsights() {
        var both = await Promise.all([request("/planner/insights/rules"), request("/api/rules")]);
        var res = both[0];
        if (both[1].ok) state.allRules = both[1].data.rules || [];
        state.rulesLoaded = true;
        if (res.ok) {
            state.rules = res.data.rules || [];
            state.rulesByTask = res.data.tasks || {};
            Array.from(state.filters.rule).forEach(function (n) { if (!state.rules.some(function (r) { return r.name === n; })) state.filters.rule.delete(n); });
        }
        renderRuleChips();
        render();
    }

    /* ------------------------------------------------------------------ unified bar */
    function parseLocal(text) {
        return window.PlannerNLP.parse(text, { today: data.today, nowMinutes: nowMinutes(), semesterStart: data.semester_start,
            courses: data.courses, tasks: data.all_tasks.filter(function (t) { return !t.completed; }) });
    }
    var KIND_ICON = { date: "calendar-days", time: "clock", priority: "zap", duration: "timer", tag: "graduation-cap",
                      recurrence: "refresh-cw", depends: "lock" };
    function chipLabel(span, p) {
        switch (span.kind) {
            case "date":
                var diff = dayDiff(span.value);
                return fmtDay(span.value, true) + (diff > 1 && diff < 7 ? " · " + isoToDate(span.value).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" }) : "");
            case "time": return fmtTime(span.value);
            case "priority": return "P" + span.value;
            case "duration": return fmtMinutes(span.value);
            case "tag": return span.value === p.tags[0] && p.subject ? span.value + " → " + p.subject : span.value;
            case "recurrence": return fmtRecurrence(span.value);
            case "depends":
                var dep = p.depends_on.filter(function (d) { return d.title === span.value; })[0];
                return "After: " + span.value + (dep && dep.id ? "" : " (not found)");
        }
        return span.text;
    }
    function renderChips(p, fromAI) {
        chipsEl.replaceChildren();
        if (!input.value.trim()) return;
        if (p.mode === "rule") {
            chipsEl.appendChild(el("span", { class: "pl-pchip is-rule" }, icon("brain"), "Lisp rule compiler"));
            chipsEl.appendChild(el("span", { class: "pl-hint", text: isLisp(p.rule_text) ? "Enter to check and save this rule"
                : p.rule_text ? "Enter to compile “" + p.rule_text + "” into a rule" : "Describe a preference, e.g. /rule no math after 7pm" }));
            if (!p.rule_text) chipsEl.appendChild(el("a", { class: "pl-linkbtn", href: "/docs#rules" }, "See examples"));
            return;
        }
        if (fromAI) chipsEl.appendChild(el("span", { class: "pl-pchip is-ai" }, icon("sparkles"), "Syllabix AI"));
        chipsEl.appendChild(el("span", { class: "pl-pchip is-title" + (p.title ? "" : " is-warn"), title: "Task title" }, p.title ? p.title : "Add a title"));
        var spans = fromAI ? aiSpans(p) : p.spans;
        spans.forEach(function (s, i) {
            var unresolved = s.kind === "depends" && !(p.depends_on.filter(function (d) { return d.title === s.value; })[0] || {}).id;
            var chip = el("span", { class: "pl-pchip k-" + s.kind + (unresolved ? " is-warn" : "") }, icon(KIND_ICON[s.kind] || "check"), chipLabel(s, p));
            if (!fromAI) {
                chip.appendChild(el("button", { type: "button", class: "pl-pchip-x", "aria-label": "Remove " + chipLabel(s, p),
                                                onclick: function () { removeSpan(p.spans[i]); } }, "×"));
            }
            chipsEl.appendChild(chip);
        });
        (p.warnings || []).forEach(function (w) { chipsEl.appendChild(el("span", { class: "pl-pchip is-warn", text: w })); });
        var words = input.value.trim().split(/\s+/).length;
        if (!fromAI && data.ai_configured && words >= 5) {
            chipsEl.appendChild(el("button", { type: "button", class: "pl-pchip is-action", onclick: function () { refineWithAI(input.value.trim()); } },
                icon("sparkles"), "Refine with Syllabix AI"));
        }
    }
    function aiSpans(p) {   // chips for an AI parse (no text positions)
        var out = [];
        if (p.due_date) out.push({ kind: "date", value: p.due_date });
        if (p.due_time) out.push({ kind: "time", value: p.due_time });
        if (p.priority) out.push({ kind: "priority", value: p.priority });
        if (p.estimated_minutes) out.push({ kind: "duration", value: p.estimated_minutes });
        if (p.subject) out.push({ kind: "tag", value: "#" + p.subject });
        if (p.recurrence) out.push({ kind: "recurrence", value: p.recurrence });
        p.depends_on.forEach(function (d) { out.push({ kind: "depends", value: d.title }); });
        return out;
    }
    function removeSpan(span) {
        var v = input.value;
        input.value = (v.slice(0, span.start) + v.slice(span.end)).replace(/\s{2,}/g, " ").trim() + " ";
        onBarInput();
        input.focus();
    }
    function onBarInput() {
        if (state.aiParsed && input.value.trim() !== state.aiText) state.aiParsed = null;
        ruleBox.hidden = true;
        var text = input.value;
        var p = parseLocal(text);
        state.parsed = p;
        renderChips(state.aiParsed || p, !!state.aiParsed);
        state.query = p.mode === "rule" ? "" : p.title;
        render();
    }
    input.addEventListener("input", onBarInput);
    input.addEventListener("keydown", function (e) {
        if (e.key === "Enter") { e.preventDefault(); submitBar(); }
        if (e.key === "Escape") { input.value = ""; state.aiParsed = null; onBarInput(); status(""); }
    });
    $("#plAdd").addEventListener("click", submitBar);
    document.addEventListener("keydown", function (e) {
        if (e.key === "/" && !e.target.closest("input:not([type=checkbox]):not([type=radio]), textarea, select, [contenteditable]")) {
            e.preventDefault();
            input.focus();
        }
    });

    var sending = null;                                             // the text that is being compiled right now
    async function submitBar() {
        var text = input.value.trim();
        if (text ? text === sending : pending.some(function (c) { return c.savedAt === Infinity; })) return;        // Enter pressed twice
        sending = text;
        await submitText(text);
        if (sending === text) sending = null;
    }
    async function submitText(text) {
        if (!text) { input.focus(); status("Type a task, e.g. “Lab report fri 5pm p1 #bio 45m”.", "info"); return; }
        var local = parseLocal(text);
        if (local.mode === "rule") return compileRule(local.rule_text);
        var p = state.aiParsed && state.aiText === text ? state.aiParsed : local;
        if (!p.title) { status("Add a title — the rest of the text became dates, tags or a priority.", "error"); return; }
        var deps = p.depends_on.filter(function (d) { return d.id; }).map(function (d) { return d.id; });
        var missing = p.depends_on.filter(function (d) { return !d.id; }).map(function (d) { return d.title; });
        var payload = { title: p.title };
        ["subject", "priority", "due_date", "due_time", "estimated_minutes", "recurrence"].forEach(function (k) { if (p[k]) payload[k] = p[k]; });
        if (deps.length) payload.depends_on = deps;
        var notes = [];
        if (p.notes) notes.push(p.notes);
        if (p.tags && p.tags.length > 1) notes.push("Tags: " + p.tags.join(" "));
        if (notes.length) payload.notes = notes.join("\n");
        input.value = "";
        state.aiParsed = null;
        addTask(payload, text, p === local ? null : p, missing);
        onBarInput();
        status("");
        var row = $(".pl-row.is-new", list);
        if (row) row.scrollIntoView({ block: "nearest" });
    }
    var newId = 0, fresh = { id: 0, at: 0 };                        // the task that was added last lights up
    async function addTask(p, text, aiParsed, missing) {
        var id = --newId, all = { id: id, title: p.title, completed: false };
        var row = { id: id, title: p.title, subject: p.subject || "", priority: p.priority || prefs.default_priority || 2, due_date: p.due_date || "",
                    due_time: p.due_time || (p.due_date && prefs.default_due_time) || "", estimated_minutes: p.estimated_minutes || prefs.default_task_minutes || 0, notes: p.notes || "", completed: false, is_overdue: false, recurrence: p.recurrence || null,
                    sort_order: null, subtask_total: 0, subtask_done: 0, next_block: null, unlocks: [], actual_minutes: 0 };
        fresh = { id: id, at: Date.now() };
        var res = await change(function () {
            if (byId(id)) return;
            data.all_tasks.push(copy(all));
            data.tasks.push(Object.assign(copy(row), { id: id, blocked_by: [], depends_on: data.all_tasks.filter(function (x) { return (p.depends_on || []).indexOf(x.id) >= 0; }).map(copy) }));
        }, "/planner/quick-add", p);
        if (!res.ok) {
            var free = !input.value.trim();                         // otherwise the next task is being typed already
            refused("Couldn’t add " + quoted(p.title), res, free ? {} : { label: "Try again", run: function () { addTask(p, text, aiParsed, missing); } });
            if (free) {
                input.value = text;
                state.aiParsed = aiParsed;
                onBarInput();
            }
            refresh(true);
            return;
        }
        if (fresh.id === id) fresh.id = res.data.task.id;
        id = res.data.task.id;                                      // from now on it can be opened, ticked and moved
        var bits = [p.due_date ? fmtDay(p.due_date) + (p.due_time ? " " + fmtTime(p.due_time) : "") : null,
                    p.priority ? "P" + p.priority : null, p.estimated_minutes ? fmtMinutes(p.estimated_minutes) : null,
                    p.recurrence ? fmtRecurrence(p.recurrence) : null].filter(Boolean);
        all.id = id;
        project();
        var hidden = !$('.pl-row[data-id="' + id + '"]', list) && !state.query && !anyFilter();
        status("Added " + quoted(p.title) + (bits.length ? " · " + bits.join(" · ") : "") +
               (missing.length ? ". Couldn’t find “" + missing.join("”, “") + "”, so it was added without that prerequisite." : hidden ? ". You’ll find it under “All active”." : "."),
               missing.length ? "warn" : "success");
        settled();
    }

    async function refineWithAI(text) {
        if (!data.ai_configured) {      // no key on the server: don't even ask; the local parse stands
            status("Syllabix AI isn’t set up on this server, so the quick parser read that. Check the fields, then press Add.", "warn");
            onBarInput();
            return false;
        }
        status("Asking Syllabix AI to read that…", "info");
        var res = await request("/planner/parse/ai", "POST", { text: text });
        if (res.ok && res.data.parsed) {
            state.aiParsed = res.data.parsed;
            state.aiText = text;
            renderChips(state.aiParsed, true);
            status("Syllabix AI filled in the fields. Check them, then press Add.", "success");
            return true;
        }
        if (res.data && res.data.code === "AI_NOT_CONFIGURED") data.ai_configured = server.view.ai_configured = false;
        status((res.data && res.data.error) || "Syllabix AI couldn’t read that; the quick parser’s fields are shown.", "warn");
        onBarInput();
        return false;
    }

    function isLisp(text) { return text.charAt(0) === "("; }
    /* A finished (defrule …), e.g. from /docs: the server checks it before it saves it, no AI involved. */
    async function saveLispRule(code) {
        var res = await request("/api/rules", "POST", { lisp_code: code });
        if (!res.ok) { status(res.data.error || "Couldn’t save the rule.", "error"); return; }
        if (parseLocal(input.value).rule_text === code) input.value = "";      // otherwise the next thing is being typed already
        onBarInput();
        status("Rule “" + res.data.rule.name + "” is active. Rebalance Week will respect it.", "success");
        loadRuleInsights();
    }
    async function compileRule(text) {
        if (isLisp(text)) return saveLispRule(text);
        if (!text) { status("Describe the rule after /rule, e.g. “/rule no math after 7pm”.", "info"); return; }
        if (!data.ai_configured) { status("Compiling a rule needs Syllabix AI, and it isn’t set up on this server (OPENAI_API_KEY).", "warn"); return; }
        ruleBox.hidden = false;
        ruleBox.replaceChildren(el("p", { class: "pl-muted", text: "Compiling “" + text + "” into Common Lisp…" }));
        var res = await request("/api/rules/compile", "POST", { text: text, save: false });
        if (!res.ok) { ruleBox.replaceChildren(el("p", { class: "pl-status is-error", text: res.data.error || "Couldn’t compile that rule." })); return; }
        var cards = res.data.rules.map(function (r) {
            var saveBtn = r.valid ? el("button", { type: "button", class: "btn btn-primary btn-sm" }, "Save rule") : null;
            var card = el("div", { class: "pl-rulecard" + (r.valid ? "" : " is-invalid") },
                el("div", { class: "pl-rule-head" }, el("span", { class: "pl-kind", text: r.kind === "hard" ? "Hard" : "Soft" }), el("code", { text: r.name })),
                el("p", { text: r.summary }),
                el("pre", { class: "pl-lisp", text: r.valid ? r.compiled.canonical : r.lisp_code }),
                r.valid ? null : el("p", { class: "pl-status is-error", text: "Not saved: " + r.error }),
                saveBtn);
            if (saveBtn) saveBtn.addEventListener("click", async function () {
                saveBtn.disabled = true;
                var s = await request("/api/rules", "POST", { lisp_code: r.lisp_code, source_nl: text });
                if (!s.ok) { saveBtn.disabled = false; status(s.data.error || "Couldn’t save the rule.", "error"); return; }
                saveBtn.textContent = "Saved";
                status("Rule “" + r.name + "” is active. Rebalance Week will respect it.", "success");
                loadRuleInsights();
            });
            return card;
        });
        var unsupported = (res.data.unsupported || []).length ? el("p", { class: "pl-muted", text: "Couldn’t express: " + res.data.unsupported.join("; ") }) : null;
        ruleBox.replaceChildren.apply(ruleBox, cards.concat([unsupported,
            el("button", { type: "button", class: "pl-linkbtn", onclick: function () { ruleBox.hidden = true; } }, "Close")]));
    }

    /* ------------------------------------------------------------------ voice */
    var SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    var mic = $("#plMic"), promptBtn = $("#plPrompt"), bar = $("#plBar");
    var rec = null, holdTimer = null, held = false;
    var SUBMIT_PHRASE = /\b(add (?:the |this )?task|add it|submit)[.!]?\s*$/i;
    if (!SR) { mic.classList.add("is-unsupported"); promptBtn.classList.add("is-unsupported"); }

    function setListening(on, kind) {
        bar.classList.toggle("is-listening", on);
        bar.dataset.voice = on ? kind : "";
        mic.setAttribute("aria-pressed", String(on));
        mic.setAttribute("aria-label", on ? "Stop listening" : "Start voice dictation");
    }
    function unsupported() {
        status("Voice input isn’t supported in this browser. Try Chrome, Edge or Safari, or type instead.", "warn");
    }
    function startListening(kind) {
        if (!SR) { unsupported(); return; }
        if (rec) { rec.stop(); return; }
        var base = input.value.trim() ? input.value.trim() + " " : "", finalText = "";
        rec = new SR();
        rec.lang = prefs.language || navigator.language || "en-US";
        rec.interimResults = true;
        rec.continuous = kind === "dictate";
        rec.maxAlternatives = 1;
        rec.onresult = function (e) {
            var interim = "";
            finalText = "";
            for (var i = 0; i < e.results.length; i++) {
                if (e.results[i].isFinal) finalText += e.results[i][0].transcript;
                else interim += e.results[i][0].transcript;
            }
            if (kind === "dictate" && SUBMIT_PHRASE.test(finalText.trim())) {
                input.value = (base + finalText.trim().replace(SUBMIT_PHRASE, "")).trim();
                onBarInput();
                rec.stop();
                submitBar();
                return;
            }
            input.value = (base + finalText + interim).replace(/\s{2,}/g, " ");
            onBarInput();
        };
        rec.onerror = function (e) {
            var msg = { "not-allowed": "Microphone access is blocked. Allow it in your browser’s site settings.",
                        "service-not-allowed": "Microphone access is blocked. Allow it in your browser’s site settings.",
                        "no-speech": "Didn’t catch anything. Try again a little closer to the mic.",
                        "audio-capture": "No microphone was found.", "network": "Voice recognition needs a network connection.",
                        "aborted": "" }[e.error];
            if (msg !== "") status(msg || "Voice input stopped (" + e.error + ").", "warn");
        };
        rec.onend = function () {
            rec = null;
            setListening(false);
            if (kind === "prompt" && input.value.trim()) refineWithAI(input.value.trim());
        };
        try {
            rec.start();
            setListening(true, kind);
            status(kind === "prompt" ? "Listening… say the whole task; Syllabix AI fills in the fields when you stop."
                                     : "Listening… speak your task. Say “add task” or press Enter to save it.", "info");
            input.focus();
        } catch (err) {
            rec = null;
            status("Couldn’t start voice input: " + err.message, "warn");
        }
    }
    mic.addEventListener("pointerdown", function () {
        held = false;
        clearTimeout(holdTimer);
        holdTimer = setTimeout(function () { held = true; startListening("prompt"); }, 450);
    });
    ["pointerup", "pointerleave", "pointercancel"].forEach(function (ev) {
        mic.addEventListener(ev, function () { clearTimeout(holdTimer); if (held && rec && ev === "pointerup") rec.stop(); });
    });
    mic.addEventListener("click", function () {
        if (held) { held = false; return; }       // the hold already started prompt mode
        startListening(promptBtn.getAttribute("aria-pressed") === "true" ? "prompt" : "dictate");
    });
    promptBtn.addEventListener("click", function () {
        var on = promptBtn.getAttribute("aria-pressed") !== "true";
        promptBtn.setAttribute("aria-pressed", String(on));
        if (!SR) { unsupported(); return; }
        status(on ? "Voice prompt mode on: tap the mic and speak the whole task." : "Voice prompt mode off.", "info");
    });

    /* ------------------------------------------------------------------ Cognitive Engine v3 */
    function calibrationPill(t, c) {
        if (c.basis === "none") return el("p", { class: "pl-calib is-none", text: c.text });
        var adjusted = !c.opt_out && c.minutes !== c.estimate;
        var pill = el("div", { class: "pl-calib" + (c.opt_out ? " is-off" : ""), title: "Learned from your completed focus sessions (telemetry). " +
                               (c.opt_out ? "You chose to use your own estimate." : "Rebalance plans this task with the adjusted time.") },
            el("span", { class: "pl-calib-pill" }, icon("gauge"), c.opt_out ? "Your estimate" : "Calibrated"),
            el("span", { class: "pl-calib-text", text: c.opt_out ? "Using your " + c.estimate + "m (calibration would say " + c.minutes + "m)" : c.text }),
            el("button", { type: "button", class: "pl-linkbtn", onclick: function () { setOverride(t, !c.opt_out); } },
               c.opt_out ? "Use calibrated" : (adjusted ? "Use my estimate" : "Ignore")));
        return pill;
    }
    async function setOverride(t, useMine) {
        var res = await request("/api/telemetry/override", "POST", { task_id: t.id, use_my_estimate: useMine });
        if (!res.ok) { status(res.data.error || "Couldn’t update the estimate.", "error"); return; }
        status(useMine ? "Rebalance will use your own estimate for “" + t.title + "”." : "Rebalance will use the calibrated time.", "success");
        openInspector(t.id, null, true);
        loadRisk(true);
    }

    function memorySection(t, m) {
        var s = section("Memory · FSRS spaced repetition", "plInspMemory");
        var toggle = el("button", { type: "button", class: "pl-switch", role: "switch", "aria-checked": String(m.enabled),
                                    "aria-label": "Track as an exam / memorization unit",
                                    onclick: function () { setMemoryUnit(t, !m.enabled); } });
        s.appendChild(el("div", { class: "pl-mem-head" }, toggle,
            el("span", { text: m.enabled ? "Tracked as an exam / memorization unit" : "Track as an exam / memorization unit" })));
        if (!m.enabled) {
            if (m.suggested) s.appendChild(el("p", { class: "pl-muted", text: "Looks like exam material: tracking it adds short review blocks right before you’d start forgetting." }));
            return s;
        }
        var st = m.state || {};
        var r = st.retrievability;
        s.appendChild(el("div", { class: "pl-mem-stats" },
            el("div", {}, el("strong", { text: r == null ? "New" : Math.round(r * 100) + "%" }), el("span", { text: "recall now" })),
            el("div", {}, el("strong", { text: st.stability_days == null ? "–" : (st.stability_days < 1 ? "<1" : Math.round(st.stability_days)) + " d" }), el("span", { text: "stability" })),
            el("div", {}, el("strong", { text: st.next_review_at ? (st.due ? "Due now" : fmtDay(st.next_review_at.slice(0, 10))) : "–" }), el("span", { text: "next review" }))));
        s.appendChild(el("p", { class: "pl-muted", text: "Target retention " + Math.round((st.desired_retention || 0.9) * 100) +
            "%. Rebalance Week places each review just before recall would drop below it." }));
        var row = el("div", { class: "pl-rate", role: "group", "aria-label": "How well did you remember it?" });
        [["again", "Again"], ["hard", "Hard"], ["good", "Good"], ["easy", "Easy"]].forEach(function (x) {
            row.appendChild(el("button", { type: "button", class: "pl-rate-btn is-" + x[0], onclick: function () { rateReview(t, x[0]); } }, x[1]));
        });
        s.appendChild(el("p", { class: "pl-field-label", text: "Just reviewed it? Rate your recall:" }));
        s.appendChild(row);
        return s;
    }
    async function setMemoryUnit(t, enabled) {
        var res = await request("/api/fsrs/units", "POST", { task_id: t.id, enabled: enabled });
        if (!res.ok) { status(res.data.error || "Couldn’t update the memory unit.", "error"); return; }
        status(enabled ? "“" + t.title + "” is now a memory unit: reviews will be scheduled automatically." : "Stopped tracking “" + t.title + "”.", "success");
        openInspector(t.id, null, true);
    }
    async function rateReview(t, rating) {
        var res = await request("/api/fsrs/review", "POST", { task_id: t.id, rating: rating });
        if (!res.ok) { status(res.data.error || "Couldn’t save the rating.", "error"); return; }
        status(res.data.message, "success");
        openInspector(t.id, null, true);
    }

    var riskEl = $("#plRisk"), rescueEl = $("#plRescue"), riskTimer = null;
    function loadRisk(now) {
        clearTimeout(riskTimer);
        riskTimer = setTimeout(async function () {
            var res = await request("/api/risk/summary?compact=1");
            if (res.ok) renderRisk(res.data);
        }, now ? 0 : 400);
    }
    function renderRisk(r) {
        state.risk = r;
        renderPulse();
        renderBanner();
    }
    /* One calm line for everything that asks for a new plan: what waits from earlier, and a week that is too full. The
       numbers are there for whoever wants them. It is only drawn again when it changes, so it stays open or focused. */
    var bannerShows = "";
    function renderBanner() {
        var r = state.risk || {}, s = r.summary || {}, waiting = waitingTasks(), n = waiting.length, lines = [];
        if (s.rescue_recommended || s.bottlenecks) lines.push(s.headline);
        (r.top_risks || []).filter(function (x) { return x.level !== "low"; }).slice(0, 2).forEach(function (x) {
            lines.push(x.title + ": " + (new Date(x.due) < new Date() ? "was due " : Math.round(x.probability * 100) + "% risk of missing ") +
                       fmtDay(x.due.slice(0, 10)));
        });
        if (r.next_spike) lines.push(fmtDay(r.next_spike.date) + " is " + Math.round(r.next_spike.ratio * 100) + "% of your sustainable load (" + fmtMinutes(r.next_spike.sustainable_minutes) + ")");
        if (r.top_bottleneck && r.top_bottleneck.severity === "alert") lines.push(r.top_bottleneck.message);
        var title = n > 1 ? n + " tasks from earlier are waiting" : n ? quoted(waiting[0].title) + " is waiting from earlier"
            : s.rescue_recommended ? "This week is fuller than it fits" : s.bottlenecks ? "One task holds up others" : "";
        var shows = JSON.stringify([title, lines, state.showWaiting]);
        if (shows === bannerShows) return;
        bannerShows = shows;
        var focused = riskEl.contains(document.activeElement) && document.activeElement.className, open = !!$("details[open]", riskEl);
        riskEl.hidden = !title;
        riskEl.replaceChildren();
        if (!title) return;
        riskEl.appendChild(el("div", { class: "pl-risk-main" }, icon("sunrise", "ic"), el("div", {},
            el("strong", { text: title }),
            n || s.rescue_recommended ? el("p", { text: "No need to sort it all out: Rescue my week finds time for what matters, and you can undo it." }) : null,
            lines.length ? el("details", { open: open }, el("summary", { text: "What’s tight" }), el("ul", {}, lines.map(function (l) { return el("li", { text: l }); }))) : null)));
        riskEl.appendChild(el("div", { class: "pl-risk-acts" },
            n ? el("button", { type: "button", class: "btn btn-ghost btn-sm pl-look", "aria-expanded": String(state.showWaiting), "aria-controls": "plList", onclick: lookThrough },
                   state.showWaiting ? "Put them away" : n > 1 ? "Look through them" : "Look at it") : null,
            n || s.rescue_recommended ? el("button", { type: "button", class: "btn btn-primary btn-sm pl-rescue-btn", onclick: proposeRescue }, icon("wand-sparkles"), "Rescue my week") : null));
        if (focused) { var again = $$("button, summary", riskEl).filter(function (b) { return b.className === focused; })[0]; if (again) again.focus({ preventScroll: true }); }
    }
    function lookThrough() {
        state.showWaiting = !state.showWaiting;
        if (state.showWaiting && state.view !== "today") setView("today"); else render();
        var first = state.showWaiting && $('.pl-group[data-group="waiting"]', list);
        if (first) first.scrollIntoView({ block: "nearest" });
    }
    async function proposeRescue() {
        rescueEl.hidden = false;
        rescueEl.replaceChildren(el("p", { class: "pl-muted", text: "Simulating three recovery plans…" }));
        var res = await request("/api/rescue/propose", "POST", {});
        if (!res.ok) { rescueEl.replaceChildren(el("p", { class: "pl-status is-error", text: res.data.error || "Couldn’t build rescue plans." })); return; }
        if (res.data.empty) { rescueEl.replaceChildren(el("p", { class: "pl-muted", text: res.data.message })); return; }
        var cards = res.data.plans.map(function (p) {
            var m = p.metrics;
            return el("div", { class: "pl-plan" + (p.pareto_optimal ? " is-pareto" : "") },
                el("div", { class: "pl-plan-head" }, el("strong", { text: p.label }), p.pareto_optimal ? el("span", { class: "pl-kind", text: "Pareto-optimal" }) : null),
                el("p", { class: "pl-muted", text: p.note }),
                el("dl", { class: "pl-plan-metrics" },
                    el("dt", { text: "Deadline work missed" }), el("dd", { text: m.missed_minutes ? fmtMinutes(m.missed_minutes) + " (" + m.deadlines_missed + ")" : "None" }),
                    el("dt", { text: "Blocks moved" }), el("dd", { text: String(m.moved_blocks) }),
                    el("dt", { text: "Busiest day" }), el("dd", { text: fmtMinutes(m.peak_daily_minutes) })),
                p.overridden_rules.length ? el("p", { class: "pl-plan-note" }, "Relaxes soft rules: ", p.overridden_rules.map(function (n) { return el("code", { text: n }); })) : null,
                p.deferred.length ? el("p", { class: "pl-plan-note", text: "Defer: " + p.deferred.map(function (x) { return x.title; }).join(", ") }) : null,
                p.highlights.length ? el("ul", { class: "pl-plan-why", "aria-label": "Why these times" }, p.highlights.map(function (h) {
                    return el("li", {}, el("span", { class: "pl-plan-slot" }, el("strong", { text: h.when }), " " + h.title), whyLine(h.why));
                })) : null,
                el("button", { type: "button", class: "btn btn-primary btn-sm", onclick: function () { applyRescue(res.data.proposal_id, p); } }, "Apply " + p.label));
        });
        rescueEl.replaceChildren(
            el("div", { class: "pl-rescue-head" }, el("h3", { text: "Rescue my week" }),
               el("button", { type: "button", class: "icon-btn", "aria-label": "Close", onclick: function () { rescueEl.hidden = true; } }, icon("x"))),
            el("div", { class: "pl-plans" }, cards),
            el("p", { class: "pl-muted", text: "Only Syllabix study blocks move; your calendar events stay put. Every plan can be undone, right away or later from Syllabix AI → History." }));
    }
    /* The panel closes at once and the rows move to the times of the plan. If it is refused, both come back. */
    async function applyRescue(proposalId, plan) {
        rescueEl.hidden = true;
        list.focus({ preventScroll: true });
        status("Applying " + plan.label + "…", "info");
        var next = {};
        plan.option.blocks.slice().sort(function (a, b) { return a.start_utc < b.start_utc ? -1 : 1; }).forEach(function (b) {
            var slot = fmtDay(b.start.slice(0, 10)) + " " + fmtTime(b.start.slice(11, 16));
            next[b.task_id] = next[b.task_id] || { start: b.start, end: b.end, date: b.start.slice(0, 10), label: slot, title: slot, count: 0, why: b.why };
            next[b.task_id].count++;
        });
        var res = await change(function () {
            data.tasks.forEach(function (t) { if (next[t.id]) t.next_block = copy(next[t.id]); });
        }, "/api/rescue/apply", { proposal_id: proposalId, plan: plan.key });
        status("");
        if (res.ok) {
            window.SPToast.applied(res.data.summary + ".", res.data.revision_id, function () { status("Your week is as it was before.", "success"); refresh(true); loadRisk(true); });
        } else {
            rescueEl.hidden = false;
            refused("Couldn’t apply " + plan.label, res);
        }
        settled();
        loadRisk(true);
    }

    /* Inspector: a slide-over that starts closed; Esc or a click outside closes it. */
    document.addEventListener("keydown", function (e) {
        if (e.key !== "Escape") return;
        if (!filterMenu.hidden) { setFilterMenu(false); filterBtn.focus(); return; }
        if (exportMenu.open) { exportMenu.open = false; $("summary", exportMenu).focus(); return; }
        if (e.target === input) return;
        if (ws.getAttribute("data-inspector") === "open") {
            var id = state.selectedId;
            closeInspector();
            var row = id && $('.pl-row[data-id="' + id + '"]', list);
            if (row) row.focus();
        }
    });
    document.addEventListener("click", function (e) {
        if (ws.getAttribute("data-inspector") !== "open") return;
        var inside = e.composedPath().some(function (n) {
            return n.nodeType === 1 && (n.id === "inspector" || n.id === "inspectorToggle" ||
                   n.classList.contains("pl-row") || n.classList.contains("theme-pill"));
        });
        if (!inside) closeInspector();
    });

    /* So does moving on with Tab: whatever has the keyboard focus must not lie under the drawer. */
    document.addEventListener("focusin", function (e) {
        if (ws.getAttribute("data-inspector") === "open" && ws.contains(e.target) && e.target.matches(":focus-visible") &&
            !e.target.closest("#inspector, #inspectorToggle")) closeInspector();
    });

    /* ------------------------------------------------------------------ boot */
    $("#current-date").textContent = new Date().toLocaleDateString("en-US", { weekday: "long", year: "numeric", month: "long", day: "numeric" });
    renderCourseChips();
    render();
    var requested = Number(new URLSearchParams(location.search).get("task"));
    if (requested && byId(requested)) openInspector(requested);
    else if (window.SPShell) window.SPShell.closeInspector();
    loadRuleInsights();
    loadRisk(true);
    if (new URLSearchParams(location.search).has("rescue")) {      // "Rescue my week" on the dashboard
        history.replaceState(null, "", "/planner");
        proposeRescue();
    }
    window.SyllabixPlanner = { refresh: refresh, setView: setView, parse: parseLocal, state: state };
})();
