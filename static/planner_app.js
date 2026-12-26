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
    var VIEWS = { today: "Today", next7: "Next 7 days", blocked: "Blocked", active: "All active", completed: "Completed" };
    var SORTS = { mcts: "Best Fit", due: "Due date", priority: "Priority" };
    var FORM = ["title", "priority", "subject", "due_date", "due_time", "estimated_minutes", "recurrence", "notes"];
    var MOST_ELSEWHERE = 30;                                    // what a search shows from the other views
    var state = {
        view: store("sp_planner_view") in VIEWS ? store("sp_planner_view") : prefs.demo ? "next7" : "today",      // a guest comes to see a week, also at 11 PM
        sort: store("sp_planner_sort") in SORTS ? store("sp_planner_sort") : "mcts",
        allRules: [], risk: null,
        filters: { priority: new Set(), course: new Set(), rule: new Set() },
        query: "", typed: "", tag: "", parsed: null, aiParsed: null, aiText: "",
        selectedId: null, details: null, drafts: {}, saved: null,             // drafts: what was typed into the details and isn't saved yet, by task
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
            opts.keepalive = opts.body.length < 30000;          // it arrives even if the student leaves the page this second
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
    var Q = window.SPQuickAdd, TEXT = window.SPText, isoToDate = Q.toDate, fmtTime = Q.time, fmtMinutes = Q.minutes, fmtRecurrence = Q.repeats;
    function dayDiff(iso) { return Q.daysBetween(data.today, iso); }
    function fmtDay(iso, long) { return Q.day(iso, data.today, long); }
    function fullDay(iso) { return TEXT.date(isoToDate(iso), { weekday: "long", month: "long", day: "numeric", timeZone: "UTC" }); }
    /** The student's day of a moment that the server names in UTC. */
    function dayOf(moment) {
        var d = new Intl.DateTimeFormat("en-US", { timeZone: data.tz, year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date(moment));
        function get(type) { return d.filter(function (x) { return x.type === type; })[0].value; }
        return get("year") + "-" + get("month") + "-" + get("day");
    }
    function quoted(text) { return "“" + text + "”"; }
    function plural(n, what) { return n + " " + what + (n === 1 ? "" : "s"); }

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
        var c = { apply: apply, savedAt: Infinity }, turn = new Promise(function (go) { c.later = go; });
        line.then(c.later);
        pending.push(c);
        project();
        var saved = turn.then(function () { c.later = null; return typeof body === "function" ? body() : body; }).then(function (sent) {
            return sent ? request(url, "POST", sent) : { ok: false, skipped: true, data: {} };
        }).then(function (res) {
            if (res.ok) c.savedAt = asked;
            else { pending.splice(pending.indexOf(c), 1); project(); }
            return res;
        });
        line = saved.catch(function () { /* whatever goes wrong with one, the next one is sent */ });
        return saved;
    }
    /* A change that can be taken back for five seconds. The server says what exactly has to be undone. `failed` ({text, action}) is for a refusal. */
    async function undoable(text, apply, restore, what, url, body, failed) {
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
        if (!res.ok && !takenBack) { toast.close(); refused(failed ? failed.text : "Couldn’t save that", res, failed && failed.action); }
        settled();
        return res;
    }
    /* A change of some fields of tasks. `now` changes a task on the page; everything it touches is put back by Undo. */
    function changeFields(ids, now, text, what, url, body, failed) {
        var before = {};
        ids.forEach(function (id) { var t = byId(id); if (t) before[id] = copy(t); });
        return undoable(text, function () { ids.map(byId).filter(Boolean).forEach(now); }, function () {
            ids.map(byId).filter(Boolean).forEach(function (t) { CHANGEABLE.forEach(function (name) { t[name] = before[t.id][name]; }); });
        }, what, url, body, failed);
    }
    var CHANGEABLE = FORM.concat(["is_overdue", "sort_order"]);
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

    function searching() { return !!(state.query || state.tag); }
    function groupsFor(view) {
        var open = openTasks(), today = data.today, all = !searching() && !anyFilter();             // empty groups are for dropping a task there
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
            ].concat(state.showWaiting || !all ? [{ key: "waiting", label: "From earlier", hint: "Take one, or let “Rescue my week” find time for them", tasks: waiting }] : []);
        }
        if (view === "next7") {
            return data.days.map(function (d) {
                return { key: d.date, label: d.label, dropDue: d.date, keepEmpty: all,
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
                return { key: "p" + p, label: ["High", "Medium", "Low"][p - 1] + " priority · P" + p, dropPriority: p, keepEmpty: all,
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
        if (state.tag && t.subject.toLowerCase() !== state.tag.toLowerCase()) return false;
        return !state.query || found(t.title + " " + t.subject + " " + (t.notes || "") + " " + (t.steps || []).join(" "));
    }
    function found(text) {
        text = text.toLowerCase();
        return state.query.toLowerCase().split(/\s+/).every(function (word) { return text.indexOf(word) >= 0; });
    }
    /* A search looks through all tasks, whichever view is open. What the view itself doesn't show comes after it. */
    function elsewhere(groups) {
        if (!state.tag && state.query.length < 2) return null;
        var here = groups.reduce(function (all, g) { return all.concat(g.tasks); }, []);
        var tasks = data.tasks.filter(function (t) { return here.indexOf(t) < 0 && matches(t); });
        return tasks.length ? { key: "elsewhere", label: here.some(matches) ? "Also in your planner" : "Not here, but in your planner", tasks: tasks, most: MOST_ELSEWHERE } : null;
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
        var words = findings.map(function (f) { return f.words; }).filter(function (n, i, a) { return a.indexOf(n) === i; });
        return el("button", { type: "button", class: "pl-chip pl-rulechip" + (hard ? " is-hard" : " is-soft"), "data-action": "rules",
                              title: words.join("\n"), "aria-label": "Your rules for this task: " + words.join(", ") },
                  icon("shield-check"), el("span", { class: "pl-rulechip-label", text: words.length === 1 ? words[0] : words.length + " rules" }));
    }
    function dueChip(t) {
        if (t.completed || !t.due_date) return null;
        var diff = dayDiff(t.due_date), overdue = diff < 0;
        var text = overdue ? "Was due " + (diff === -1 ? "yesterday" : diff > -7 ? TEXT.date(isoToDate(t.due_date), { weekday: "short", timeZone: "UTC" }) : fmtDay(t.due_date))
            : fmtDay(t.due_date) + (t.due_time && t.due_time !== "23:59" ? " " + fmtTime(t.due_time) : "");
        return el("span", { class: "pl-due" + (overdue ? " is-overdue" : diff === 0 ? " is-today" : ""),
                            title: "Due " + fullDay(t.due_date) + (t.due_time ? ", " + fmtTime(t.due_time) : "") }, text);
    }
    function whyLine(why, cls) {
        return el("span", { class: "why why-" + why.kind + (cls ? " " + cls : ""), title: "Why here? " + why.facts.join(" · ") },
                  icon(why.icon, "ic"), el("span", {}, el("span", { class: "sr-only", text: "Why here: " }), why.text));
    }
    function renderRow(t) {
        var why = t.next_block && !t.completed && t.next_block.why, age = fresh.id === t.id ? Date.now() - fresh.at : Infinity;
        var steps = state.query && !found(t.title + " " + t.subject) ? (t.steps || []).filter(found) : [];       // it was found because of these
        var step = steps.filter(function (s) { return s.toLowerCase().indexOf(state.typed) >= 0; })[0] || steps[0];         // ("Worksheet p2": there p2 is no priority)
        var badges = el("span", { class: "pl-badges" },
            step ? el("span", { class: "pl-chip pl-step", title: "Subtask: " + step }, icon("list-checks"), el("span", { text: step })) : null,
            t.subtask_total ? ring(t.subtask_done, t.subtask_total) : null,
            t.next_block && !t.completed ? el("span", { class: "pl-chip pl-slot", title: "Next study block: " + t.next_block.title +
                (t.next_block.count > 1 ? " · " + t.next_block.count + " blocks planned" : "") }, icon("clock"), el("span", { text: t.next_block.label })) : null,
            t.blocked_by.length && !t.completed ? el("span", { class: "pl-chip pl-lock", title: "Blocked by: " + t.blocked_by.map(function (d) { return d.title; }).join(", ") },
                icon("lock"), el("span", { text: "Blocked by: " + t.blocked_by[0].title + (t.blocked_by.length > 1 ? " +" + (t.blocked_by.length - 1) : "") })) :
            (t.depends_on.length && !t.completed ? el("span", { class: "pl-chip pl-unlock", title: "Prerequisites done: " + t.depends_on.map(function (d) { return d.title; }).join(", ") },
                icon("check"), "Unlocked") : null),
            ruleBadge(t),
            t.recurrence ? el("span", { class: "pl-chip pl-rec", title: fmtRecurrence(t.recurrence) }, icon("refresh-cw"), el("span", { class: "sr-only", text: fmtRecurrence(t.recurrence) })) : null,
            dueChip(t),
            courseTag(t.subject)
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
                t.completed ? null : el("a", { class: "pl-focus", href: "/focus?task_id=" + t.id, "aria-label": "Start focus: " + t.title, title: "Start a focus session for this task (tracks estimated vs actual time)" },
                    icon("play"), el("span", { text: "Start focus" })),
                el("button", { type: "button", class: "pl-act", "data-action": "open", "aria-label": "Details for " + t.title, title: "Details" }, icon("pencil")),
                el("button", { type: "button", class: "pl-act is-danger", "data-action": "delete", "aria-label": "Delete " + t.title, title: "Delete" }, icon("trash-2")))
        );
        return row;
    }

    function courseTag(name) {
        return name && name !== "General" ? el("span", { class: "pl-course", style: "--course:" + courseColor(name), title: name }, "#" + name) : null;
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
        if (!action) return;
        var body = { action: action, task_ids: ids };
        setSelecting(false);
        if (action === "delete") res = await deleteTasks(ids, what, "/planner/batch", body);
        else if (action === "complete") res = await completeTasks(ids, "Done: " + what, what, "/planner/batch", body);
        else res = await changeFields(ids, function (t) { t.due_date = data.today; t.is_overdue = false; }, "Moved " + what + " to today.", what, "/planner/batch", body, { text: "Couldn’t move " + what });
        if (!res.ok) tick(ids);                                     // as before, for another try
    });
    /* A finger can't point at a row to see its tick box, so a button shows them. */
    var selectBtn = $("#plSelect");
    function setSelecting(on) {
        list.classList.toggle("is-selecting", on);
        selectBtn.setAttribute("aria-pressed", String(on));
        selectBtn.textContent = on ? "Cancel" : "Select";
        if (!on) tick([]);
    }
    selectBtn.addEventListener("click", function () { setSelecting(selectBtn.getAttribute("aria-pressed") !== "true"); });
    $("#batchCancel").addEventListener("click", function () { setSelecting(false); list.focus({ preventScroll: true }); });
    function tick(ids) {
        $$(".pl-select", list).forEach(function (box) { box.checked = ids.indexOf(Number(box.value)) >= 0; });
        updateBatchBar();
    }

    /* ------------------------------------------------------------------ list render */
    function render() {
        var groups = data.tasks.length ? groupsFor(state.view) : [], shown = 0, frag = document.createDocumentFragment();
        var cross = state.view === "next7" || state.view === "active", more = elsewhere(groups);
        groups.concat(more || []).forEach(function (g) {
            var rows = g.tasks.filter(matches).sort(cmp), total = rows.length;
            if (!rows.length && !g.keepEmpty) return;
            shown += rows.length;
            if (g.most) rows = rows.slice(0, g.most);
            var head = el("div", { class: "pl-group-head" },
                el("h3", { text: g.label }),
                el("span", { class: "pl-group-count", text: String(total) }),
                g.hint ? el("span", { class: "pl-group-hint", text: g.hint }) : null);
            if (g.load) {
                var pct = g.load.capacity ? Math.min(100, Math.round(g.load.minutes / g.load.capacity * 100)) : 0;
                head.appendChild(el("span", { class: "pl-load" + (g.load.minutes > g.load.capacity ? " is-over" : pct >= 85 ? " is-high" : ""),
                                              title: fmtMinutes(g.load.minutes) + " of study blocks planned. Your daily limit is " + fmtMinutes(g.load.capacity) + "." },
                    el("span", { class: "pl-load-bar" }, el("span", { style: "width:" + pct + "%" })),
                    fmtMinutes(g.load.minutes) + " planned"));
            }
            var ul = el("ul", { class: "pl-rows", "data-group": g.key, "data-cross": cross && g !== more ? "1" : "0" });
            if (g.dropDue) ul.dataset.due = g.dropDue;
            if (g.dropPriority) ul.dataset.priority = String(g.dropPriority);
            rows.forEach(function (t) { ul.appendChild(renderRow(t)); });
            if (!rows.length) ul.appendChild(el("li", { class: "pl-empty-row", text: state.view === "next7" ? "Nothing due" + (CAN_DRAG ? " — drop a task here to move its due date." : ".") : CAN_DRAG ? "Drop a task here." : "No tasks." }));
            if (total > rows.length) ul.appendChild(el("li", { class: "pl-empty-row", text: "… and " + (total - rows.length) + " more. Another word narrows it down." }));
            frag.appendChild(el("section", { class: "pl-group", "data-group": g.key }, head, ul));
        });
        var archived = searching() ? data.archived.filter(function (t) { return matches({ title: t.title, subject: t.subject }); }) : data.archived;
        if (archived.length && !anyFilter() && (state.view === "completed" || searching())) {
            shown += archived.length;
            frag.appendChild(archivedGroup(archived));
        }
        var focused = keyboardFocus();
        var keep = ticked();        // ticks survive a redraw; a task that is no longer shown is no longer selected
        list.replaceChildren(frag);
        tick(keep);
        restoreFocus(focused);
        if (!shown && !groups.some(function (g) { return g.keepEmpty; })) {
            list.appendChild(emptyState());
        } else if (!shown && (searching() || anyFilter())) {
            list.insertBefore(emptyState(), list.firstChild);
        }
        updateChrome();
    }
    function archivedGroup(archived) {      // what the Weekly Reset put away
        return el("section", { class: "pl-group", "data-group": "archived" },
            el("div", { class: "pl-group-head" }, el("h3", { text: "Archived" }), el("span", { class: "pl-group-count", text: String(archived.length) }),
               el("span", { class: "pl-group-hint", text: "Out of the way, and back whenever you like" })),
            el("ul", { class: "pl-rows" }, archived.map(function (t) {
                return el("li", { class: "pl-archived" }, el("span", { class: "pl-title", text: t.title }), courseTag(t.subject),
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
            state.tag ? ["No tasks for " + state.tag + ". Type a title, too, to add one."] :
            anyFilter() ? ["No tasks match these filters.", "Clear filters", function () { $("#plClearFilters").click(); }] :
            !data.tasks.length ? ["Your plan starts with one task.", "Try an example", tryExample] :
            { today: ["Nothing due today.", "See the next 7 days", function () { setView("next7"); }],
              blocked: ["Nothing is waiting. Type after “task name” to make a task wait for another."],
              completed: ["Tick off a task and it lands here."] }[state.view];
        return el("div", { class: "pl-empty" }, icon(searching() ? "search" : "circle-check", "ic ic-lg"), el("p", { text: is[0] }),
                  is[1] ? el("button", { type: "button", class: "btn btn-ghost", onclick: is[2] }, is[1]) : null);
    }
    function tryExample() {              // fills the bar, so that the chips explain it; Enter adds it
        input.value = "Read chapter 4 tomorrow 30m";
        onBarInput();
        input.focus();
    }
    function updateChrome() {
        $("#plViewTitle").textContent = VIEWS[state.view];
        $("#current-date").textContent = fullDay(data.today);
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
            meta = fmtMinutes(mins) + " of work due · " + fmtMinutes(load) + " planned";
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
    function renderPulse() {             // module 1: today's study blocks and the student's daily limit
        var box = $("#plPulse"), dot = $("#plPulseDot");
        if (!box) return;
        var limit = data.max_daily_minutes, today = data.days[0] ? data.days[0].scheduled_minutes : 0;
        var full = data.days.filter(function (d) { return d.scheduled_minutes > limit; }).length;
        var level = today > limit ? "is-high" : full ? "is-warn" : "is-ok", usual = data.sustainable_daily_minutes;
        dot.className = "pl-mod-dot " + level;
        box.replaceChildren(
            el("p", { class: "pl-pulse-num" }, el("strong", { text: fmtMinutes(today) }), " of " + fmtMinutes(limit)),
            el("span", { class: "pl-load-bar is-wide pl-pulse-bar " + level, title: fmtMinutes(today) + " of study blocks planned today. Your daily limit is " + fmtMinutes(limit) + "." },
                el("span", { style: "width:" + Math.min(100, Math.round(today / limit * 100)) + "%" })),
            el("p", { class: "pl-pulse-status " + level }, el("span", { class: "pl-mod-dot " + level, "aria-hidden": "true" }),
                full ? full + " day" + (full === 1 ? " is" : "s are") + " over your limit" : "Balanced"),
            el("p", { class: "pl-empty-note", text: data.sustainable_source === "learned" ? "You usually study about " + fmtMinutes(Math.round(usual / 15) * 15 || usual) + " a day."
                                                                                        : "After 5 days with focus sessions, your usual pace shows here." }));
    }
    function renderRuleChips() {         // module 3: the student's rules with on/off toggles
        var box = $("#plRuleChips");
        box.replaceChildren();
        if (!state.rulesLoaded) { box.appendChild(el("span", { class: "pl-empty-note", text: "Checking rules…" })); return; }
        var addRule = el("button", { type: "button", class: "pl-addrule", onclick: startRule }, icon("plus"), "Add rule");
        if (!state.allRules.length) { box.appendChild(addRule); return; }
        var affected = {};
        Object.keys(state.rulesByTask).forEach(function (tid) {
            (state.rulesByTask[tid] || []).forEach(function (f) { affected[f.rule] = (affected[f.rule] || 0) + 1; });
        });
        state.allRules.forEach(function (r) {
            box.appendChild(el("div", { class: "pl-rulerow" + (r.is_active ? "" : " is-off") },
                el("button", { type: "button", class: "pl-switch pl-switch-sm", role: "switch", "aria-checked": String(!!r.is_active),
                               "aria-label": r.words, onclick: function () { toggleRule(r); } }),
                el("button", { type: "button", class: "pl-fchip pl-fchip-rule is-" + r.kind, "data-filter": "rule", "data-value": r.name,
                               "aria-pressed": String(state.filters.rule.has(r.name)), disabled: !r.is_active,
                               title: KIND[r.kind] + ": " + r.words + ". Click to show the tasks it is about." },
                    el("span", { class: "pl-rule-name", text: r.words }),
                    affected[r.name] ? el("span", { class: "pl-count", text: String(affected[r.name]) }) : null)));
        });
        box.appendChild(addRule);
    }
    var KIND = { hard: "Rule", soft: "Wish" };                      // (as in the reasons on study blocks, trust.py)
    function startRule() {
        window.SPShell.closeRail();         // first: the bar can't take the focus while the drawer is open
        input.value = "/rule ";
        onBarInput();
        input.focus();
    }
    async function toggleRule(r) {
        var res = await request("/api/rules/" + r.id, "POST", { is_active: !r.is_active });
        if (!res.ok) { status(res.data.error || "Couldn’t update the rule.", "error"); return; }
        status("“" + r.words + "” is " + (r.is_active ? "off" : "on") + " from the next plan on.", "success");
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
        var body = { ordered_ids: ids, moved_id: movedId }, t = byId(movedId), name = quoted(t.title);
        function order() { ids.forEach(function (id, i) { var x = byId(id); if (x) x.sort_order = (i + 1) * 10; }); }
        if (crossed && (ul.dataset.priority || ul.dataset.due)) {
            if (ul.dataset.priority) body.priority = Number(ul.dataset.priority);
            else body.due_date = ul.dataset.due;
            await changeFields([movedId].concat(ids), function (x) {
                order();
                if (x.id === movedId && body.priority) x.priority = body.priority;
                if (x.id === movedId && body.due_date) { x.due_date = body.due_date; x.is_overdue = false; }
            }, name + (body.priority ? " is P" + body.priority + " now." : " is due " + inWords(body.due_date) + " now."), name, "/planner/reorder", body, { text: "Couldn’t move " + name });
            return;
        }
        var res = await change(order, "/planner/reorder", body);
        if (!res.ok) refused("Couldn’t save the new order", res);
        else status(state.sort === "mcts" && t.next_block ? "Order saved. “Best Fit” keeps tasks with a study block in the order of your plan; sort by priority or due date to arrange them freely."
            : "Order saved.", "success");
        refresh(true);
    }
    function inWords(iso) { var day = fmtDay(iso, true); return /^To/.test(day) ? day.toLowerCase() : "on " + day; }

    /* ------------------------------------------------------------------ inspector */
    function closeInspector() { window.SPShell.closeInspector(); }
    /* However the panel was closed: what was typed there is saved, and can be undone. */
    document.addEventListener("shell:inspector", function (e) {
        if (e.detail.open || !state.selectedId) return;
        var t = byId(state.selectedId);
        state.selectedId = state.saved = null;
        $$(".pl-row.is-selected", list).forEach(function (r) { r.classList.remove("is-selected"); });
        if (t) saveTask(t, true);
    });
    async function openInspector(id, section, quiet) {
        var t = byId(id), other = state.selectedId !== id && state.selectedId && byId(state.selectedId);
        if (!t) return;
        if (state.selectedId !== id) state.saved = null;
        state.selectedId = id;
        if (other) saveTask(other, true);
        $$(".pl-row", list).forEach(function (r) { r.classList.toggle("is-selected", Number(r.dataset.id) === id); });
        if (!window.SPShell.isInspectorOpen()) window.SPShell.openInspector();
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
        var name = e.target.dataset.field;
        if (FORM.indexOf(name) >= 0 || name === "subtask") note(name, e.target.value);
    });
    function note(name, value) {
        state.saved = null;
        (state.drafts[state.selectedId] = state.drafts[state.selectedId] || {})[name] = value;
    }
    /* What was typed and is different from the task. Only that is sent, so nothing that was changed elsewhere meanwhile is overwritten. */
    function unsaved(t) {
        var typed = state.drafts[t.id] || {}, out = {};
        FORM.forEach(function (name) {
            if (!(name in typed)) return;
            var value = name === "priority" || name === "estimated_minutes" ? Number(typed[name]) : name === "notes" ? typed[name] : typed[name].replace(/\s+/g, " ").trim();
            if (value !== (t[name] === null || t[name] === undefined ? "" : t[name])) out[name] = value;
        });
        return out;
    }
    function renderInspector(t, d) {
        var draft = state.drafts[t.id] || {}, at = inspBody.contains(document.activeElement) && document.activeElement, field_ = at && at.dataset.field;
        var select = field_ && at.selectionStart != null ? [at.selectionStart, at.selectionEnd] : null;
        function typed(name, saved) { return name in draft ? draft[name] : saved; }
        var title = el("input", { "data-field": "title", class: "pl-insp-title", value: typed("title", t.title), maxlength: "255", "aria-label": "Title" });
        var prio = el("select", { "data-field": "priority", class: "glass-input" },
            [1, 2, 3].map(function (p) { return el("option", { value: p, selected: Number(typed("priority", t.priority)) === p, text: "P" + p + " · " + ["High", "Medium", "Low"][p - 1] }); }));
        var due = el("input", { "data-field": "due_date", type: "date", class: "glass-input", value: typed("due_date", t.due_date || "") });
        var time = el("input", { "data-field": "due_time", type: "time", class: "glass-input", value: typed("due_time", t.due_time || "") });
        var est = el("input", { "data-field": "estimated_minutes", type: "number", class: "glass-input", min: "1", max: "1440", value: typed("estimated_minutes", t.estimated_minutes) });
        var course = el("input", { "data-field": "subject", class: "glass-input", value: typed("subject", t.subject || ""), maxlength: "100", list: "plCourseList" });
        var notes = el("textarea", { "data-field": "notes", class: "glass-input", rows: "4", maxlength: "20000", placeholder: "Notes, links, instructions…" });
        notes.value = typed("notes", t.notes || "");
        var said = state.saved && state.saved.id === t.id ? state.saved : { text: "", kind: "" };
        var saveState = el("span", { class: "pl-save-state" + (said.kind ? " is-" + said.kind : ""), role: "status", text: said.text });
        var save = el("button", { type: "button", "data-field": "save", class: "btn btn-primary", onclick: function () { saveTask(t); } }, "Save changes");

        var actual = d && d.row ? d.row.actual_minutes : t.actual_minutes, plan = t.estimated_minutes || 0;
        var ratio = plan ? Math.min(100, Math.round(actual / plan * 100)) : 0;

        var body = [
            el("div", { class: "pl-insp-top" },
                el("button", { type: "button", "data-field": "done", class: "pl-check pl-check-lg", "aria-pressed": String(t.completed),
                               "aria-label": t.completed ? "Mark not done" : "Mark done", onclick: function () { toggleDone(t.id); } }, icon("check")),
                title),
            el("div", { class: "pl-insp-actions" },
                t.completed ? null : el("a", { class: "btn btn-primary btn-sm", href: "/focus?task_id=" + t.id }, icon("play"), "Start focus"),
                el("button", { type: "button", class: "btn btn-ghost btn-sm pl-delete", onclick: function () { removeTask(t.id); } }, icon("trash-2"), "Delete")),
            el("div", { class: "pl-fields" }, field("Priority", prio), field("Course", course), field("Due date", due), field("Due time", time),
               field("Minutes of work", est), repeatField(t, typed("recurrence", t.recurrence || ""))),
            el("div", { class: "pl-estimate", title: "Actual time comes from completed focus sessions on this task and its subtasks." },
                el("div", { class: "pl-estimate-row" }, el("span", { text: "Planned " + fmtMinutes(plan) }), el("span", { text: "Done " + fmtMinutes(actual) +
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

    /* Never, every day, every weekday, or certain days of the week. */
    var DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], WEEKDAYS = "weekly:mon,tue,wed,thu,fri";
    function repeatField(t, value) {
        var certain = value && value !== "daily" && value !== WEEKDAYS, chosen = certain ? value.slice(7).split(",") : [];
        function set(rec) { note("recurrence", rec); renderInspector(t, state.details && state.details.task.id === t.id ? state.details : null); }
        var kind = el("select", { "data-field": "repeats", class: "glass-input", onchange: function () {
            var first = isoToDate((state.drafts[t.id] || {}).due_date || t.due_date || data.today);
            set(kind.value === "certain" ? "weekly:" + DAYS[(first.getUTCDay() + 6) % 7] : kind.value);
        } }, [["", "Never"], ["daily", "Every day"], [WEEKDAYS, "Every weekday"], ["certain", "On certain days"]].map(function (o) {
            return el("option", { value: o[0], selected: o[0] === (certain ? "certain" : value), text: o[1] });
        }));
        return [field("Repeats", kind), !certain ? null : el("div", { class: "pl-days", role: "group", "aria-label": "Repeats on" }, DAYS.map(function (d) {
            var on = chosen.indexOf(d) >= 0, name = Q.repeats("weekly:" + d).slice(6);
            return el("button", { type: "button", "data-field": "repeats-" + d, class: "pl-day", "aria-pressed": String(on), "aria-label": name, title: name, onclick: function () {
                var next = DAYS.filter(function (x) { return x === d ? !on : chosen.indexOf(x) >= 0; });
                if (next.length) set("weekly:" + next.join(","));
            } }, name.slice(0, 2));
        }))];
    }

    /* The row shows the new values right away. If they are refused it goes back, and the form keeps what was typed. `byItself`: the panel was
       closed, or another task opened. Then a field that was left empty is no reason to complain: it stays as it was. */
    async function saveTask(t, byItself) {
        var fields = unsaved(t), typed = state.drafts[t.id] || {}, name = quoted(t.title);
        if (byItself) ["title", "estimated_minutes"].forEach(function (f) { if (!fields[f]) delete fields[f]; });
        delete state.drafts[t.id];
        if (typed.subtask) state.drafts[t.id] = { subtask: typed.subtask };
        if (!Object.keys(fields).length) {
            if (!byItself) { state.saved = { id: t.id, text: "Saved", kind: "ok" }; project(); }
            return;
        }
        if (!byItself) state.saved = { id: t.id, text: "Saving…", kind: "" };
        var res = await changeFields([t.id], function (row) { Object.assign(row, fields); row.is_overdue = !row.completed && !!row.due_date && row.due_date < data.today; },
            "Saved your changes to " + name + ".", name, "/planner/update/" + t.id, fields,
            { text: "Couldn’t save " + name, action: byItself ? { label: "Open", run: function () { openInspector(t.id); } } : {} });
        if (!res.ok) state.drafts[t.id] = Object.assign({}, typed, state.drafts[t.id]);
        if (!byItself) state.saved = res.ok ? { id: t.id, text: "Saved", kind: "ok" } : { id: t.id, text: res.data.error || "Couldn’t save.", kind: "error" };
        project();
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
                                value: (state.drafts[t.id] || {}).subtask, "aria-label": "Add a subtask" });
        add.addEventListener("keydown", async function (e) {
            if (e.key !== "Enter" || !add.value.trim() || add.readOnly) return;
            e.preventDefault();
            add.readOnly = true;                                    // a second Enter must not add it twice
            var res = await request("/planner/subtask/add", "POST", { parent_id: t.id, title: add.value.trim() });
            add.readOnly = false;
            if (!res.ok) { status(res.data.error || "Couldn’t add the subtask.", "error"); return; }
            add.value = "";
            if (state.drafts[t.id]) delete state.drafts[t.id].subtask;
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
        if (!deps.length && !unlocks.length) ul.appendChild(el("li", { class: "pl-muted", text: "None. Add one if another task has to be done first." }));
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
        var s = section("Study blocks");
        if (!blocks.length) {
            s.appendChild(el("p", { class: "pl-muted" }, "None planned yet. ",
                el("a", { href: "/dashboard", class: "pl-link", text: "Rebalance week" }), " finds time for it."));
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
        var s = section("Your rules for this task", "plInspRules");
        (warnings || []).forEach(function (w) { s.appendChild(el("p", { class: "pl-status is-warn", text: w })); });
        if (!rules.length) {
            s.appendChild(el("p", { class: "pl-muted", text: state.rules.length
                ? (state.rules.length === 1 ? "Your rule isn’t" : "None of your " + state.rules.length + " rules is") + " about this task in the next 7 days."
                : "You have no rules yet. Type /rule and a wish into the bar at the top, such as “/rule no math after 7pm”." }));
            return s;
        }
        // One entry per rule; subtasks it also applies to are listed instead of repeated.
        var grouped = [], byKey = {};
        rules.forEach(function (r) {
            var key = [r.rule, r.error, r.blocked, r.delta_min, r.delta_max].join("|");
            if (byKey[key]) { byKey[key].others.push(r.task_title); return; }
            byKey[key] = Object.assign({ others: [] }, r);
            grouped.push(byKey[key]);
        });
        var ul = el("ul", { class: "pl-rule-list" });
        grouped.forEach(function (r) {
            var detail = r.error ? "Left out, because Syllabix couldn’t follow it."
                : r.kind === "hard" ? (r.blocked === r.checked ? "Leaves no time for this in the next 7 days." : "Rules out " + r.blocked + " of " + r.checked + " possible times.")
                : r.delta_min === r.delta_max ? "Counts the same for every time, so it doesn’t move this."
                : r.delta_min >= 0 ? "Prefers some times." : r.delta_max <= 0 ? "Avoids some times if it can." : "Prefers some times and avoids others.";
            ul.appendChild(el("li", { class: "is-" + r.kind },
                el("div", { class: "pl-rule-head" }, el("span", { class: "pl-kind", text: KIND[r.kind] }), el("strong", { text: r.words })),
                r.task_id !== state.selectedId || r.others.length
                    ? el("p", { class: "pl-muted", text: "Applies to: " + [r.task_title].concat(r.others).join(", ") }) : null,
                el("p", { class: "pl-muted", text: detail })));
        });
        s.appendChild(ul);
        return s;
    }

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
        return Q.parse(text, { today: data.today, now_minutes: data.now_minutes, at: loadedAt, semester_start: data.semester_start,
            courses: data.courses, tasks: data.all_tasks.filter(function (t) { return !t.completed; }) });
    }
    var KIND_ICON = { date: "calendar-days", time: "clock", range: "clock", priority: "zap", duration: "timer", tag: "graduation-cap",
                      recurrence: "refresh-cw", depends: "lock" };
    function chipLabel(span, p) {
        switch (span.kind) {
            case "date":
                var diff = dayDiff(span.value);
                return fmtDay(span.value, true) + (diff > 1 && diff < 7 ? " · " + TEXT.date(isoToDate(span.value), { month: "short", day: "numeric", timeZone: "UTC" }) : "");
            case "time": return fmtTime(span.value);
            case "range": return span.value.split("-").map(fmtTime).join(" – ");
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
            chipsEl.appendChild(el("span", { class: "pl-pchip is-rule" }, icon("brain"), "New rule"));
            chipsEl.appendChild(el("span", { class: "pl-hint", text: isLisp(p.rule_text) ? "Press Enter to check and save this rule"
                : p.rule_text ? "Press Enter to turn “" + p.rule_text + "” into a rule" : "Say what you’d like, such as “/rule no math after 7pm”" }));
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
        state.typed = text.trim().toLowerCase();
        state.tag = p.mode === "rule" ? "" : p.subject || "";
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
        voice.drop();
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
        input.value = "";
        state.aiParsed = null;
        addTask(Q.body(p), text, p === local ? null : p, Q.missing(p));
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
        var hidden = !$('.pl-row[data-id="' + id + '"]', list) && !searching() && !anyFilter();
        status("Added " + quoted(p.title) + (bits.length ? " · " + bits.join(" · ") : "") +
               (missing ? ". " + missing : hidden ? ". You’ll find it under “All active”." : "."), missing ? "warn" : "success");
        settled();
    }

    async function refineWithAI(text) {
        if (!data.ai_configured) {      // no key on the server: don't even ask; the local parse stands
            status("Syllabix AI isn’t available here yet, so the text was read without it. Check the details, then press Add.", "warn");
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
        status((res.data && res.data.error) || "Syllabix AI couldn’t read that. The details below were read without it.", "warn");
        onBarInput();
        return false;
    }

    function isLisp(text) { return text.charAt(0) === "("; }
    var OTHER_WORDS = "Try it in other words, such as “no math after 7pm” or “keep Sunday mornings free”.";
    function ruleCode(title, code, open) { return el("details", { class: "pl-code", open: open }, el("summary", { text: title }), el("pre", { class: "pl-lisp", text: code })); }
    /* replaceChildren() writes the word "null" for a part that isn't there, so those are left out. */
    function showRuleBox(parts) {
        ruleBox.hidden = false;
        ruleBox.replaceChildren.apply(ruleBox, parts.filter(Boolean).concat(
            el("button", { type: "button", class: "pl-linkbtn", onclick: function () { ruleBox.hidden = true; } }, "Close")));
    }
    /* A finished (defrule …), e.g. from /docs: the server checks it before it saves it, no AI involved. */
    async function saveLispRule(code) {
        var res = await request("/api/rules", "POST", { lisp_code: code });
        if (!res.ok) {
            status(res.data.error || "Couldn’t save the rule.", "error");
            if (res.data.detail) showRuleBox([ruleCode("For people who write code: what exactly is wrong", res.data.detail)]);
            return;
        }
        if (parseLocal(input.value).rule_text === code) input.value = "";      // otherwise the next thing is being typed already
        onBarInput();
        status("“" + res.data.rule.words + "” counts from the next plan on.", "success");
        loadRuleInsights();
    }
    async function compileRule(text) {
        ruleBox.hidden = true;
        if (isLisp(text)) return saveLispRule(text);
        if (!text) { status("Describe the rule after /rule, e.g. “/rule no math after 7pm”.", "info"); return; }
        ruleBox.hidden = false;
        if (!data.ai_configured) {
            ruleBox.replaceChildren(el("p", { class: "pl-muted" }, "Only Syllabix AI can turn a sentence into a rule, and it isn’t available here yet. ",
                el("a", { class: "pl-link", href: "/docs#rules" }, "The guide has ready-made rules"), " that you can paste here."));
            return;
        }
        ruleBox.replaceChildren(el("p", { class: "pl-muted", text: "Turning “" + text + "” into a rule…" }));
        var res = await request("/api/rules/compile", "POST", { text: text, save: false });
        if (!res.ok) { ruleBox.replaceChildren(el("p", { class: "pl-status is-error", text: res.data.error || "Couldn’t turn that into a rule." })); return; }
        var cards = res.data.rules.map(function (r) {
            var saveBtn = r.valid ? el("button", { type: "button", class: "btn btn-primary btn-sm" }, "Save rule") : null;
            var card = el("div", { class: "pl-rulecard" + (r.valid ? "" : " is-invalid") },
                el("div", { class: "pl-rule-head" }, el("span", { class: "pl-kind", text: KIND[r.kind] }), el("strong", { text: r.summary })),
                ruleCode("Show the code", r.valid ? r.compiled.canonical : r.lisp_code, !r.valid),
                r.valid ? null : el("p", { class: "pl-muted", text: "Syllabix AI made a mistake in this one, so it can’t be saved. " + OTHER_WORDS }),
                saveBtn);
            if (saveBtn) saveBtn.addEventListener("click", async function () {
                saveBtn.disabled = true;
                var s = await request("/api/rules", "POST", { lisp_code: r.lisp_code, source_nl: text });
                if (!s.ok) { saveBtn.disabled = false; status(s.data.error || "Couldn’t save the rule.", "error"); return; }
                saveBtn.textContent = "Saved";
                status("“" + s.data.rule.words + "” counts from the next plan on.", "success");
                loadRuleInsights();
            });
            return card;
        });
        var cant = (res.data.unsupported || []).join("; ").replace(/\.$/, "");
        showRuleBox(cards.concat(cant ? el("p", { class: "pl-muted", text: "Syllabix can’t do this with a rule: " + cant + "." })
            : cards.length ? null : el("p", { class: "pl-muted", text: "Syllabix couldn’t make a rule out of that. " + OTHER_WORDS })));
    }

    /* ------------------------------------------------------------------ voice */
    var mic = $("#plMic"), promptBtn = $("#plPrompt"), bar = $("#plBar");
    var holdTimer = null, held = false;
    var voice = Q.dictation({
        input: input, mic: mic, say: status, changed: onBarInput, submit: submitBar,
        listening: function (on, kind) {
            bar.classList.toggle("is-listening", on);
            mic.setAttribute("aria-label", on ? "Stop listening" : "Start voice dictation");
            if (on) status(kind === "prompt" ? "Listening… say the whole task; Syllabix AI fills in the fields when you stop."
                                             : "Listening… speak your task. Say “add task” or press Enter to save it.", "info");
            else if (/^Listening/.test(statusEl.textContent)) status("");
        },
        ended: function (kind) { if (kind === "prompt" && input.value.trim()) refineWithAI(input.value.trim()); }
    });
    if (!voice.supported) promptBtn.classList.add("is-unsupported");
    mic.addEventListener("pointerdown", function () {
        held = false;
        clearTimeout(holdTimer);
        holdTimer = setTimeout(function () { held = true; voice.toggle("prompt"); }, 450);
    });
    ["pointerup", "pointerleave", "pointercancel"].forEach(function (ev) {
        mic.addEventListener(ev, function () { clearTimeout(holdTimer); if (held && ev === "pointerup") voice.stop(); });
    });
    mic.addEventListener("click", function () {
        if (held) { held = false; return; }       // the hold already started prompt mode
        voice.toggle(promptBtn.getAttribute("aria-pressed") === "true" ? "prompt" : "dictate");
    });
    promptBtn.addEventListener("click", function () {
        var on = promptBtn.getAttribute("aria-pressed") !== "true";
        promptBtn.setAttribute("aria-pressed", String(on));
        if (!voice.supported) { voice.toggle("prompt"); return; }         // says why
        status(on ? "Voice prompt mode on: tap the mic and speak the whole task." : "Voice prompt mode off.", "info");
    });

    /* ------------------------------------------------------------------ how long it really takes */
    function calibrationPill(t, c) {
        if (c.basis === "none" || (c.minutes === c.estimate && !c.opt_out)) return el("p", { class: "pl-calib is-none", text: c.text });
        return el("div", { class: "pl-calib" + (c.opt_out ? " is-off" : ""), title: "Learned from your focus sessions." },
            el("span", { class: "pl-calib-text" }, icon("gauge"), c.opt_out ? "“Rebalance week” uses your " + fmtMinutes(c.estimate) + ". Your focus sessions say " + fmtMinutes(c.minutes) + "." : c.text),
            el("button", { type: "button", class: "pl-linkbtn", onclick: function () { setOverride(t, !c.opt_out); } }, c.opt_out ? "Use " + fmtMinutes(c.minutes) : "Use my " + fmtMinutes(c.estimate)));
    }
    async function setOverride(t, useMine) {
        var res = await request("/api/telemetry/override", "POST", { task_id: t.id, use_my_estimate: useMine });
        if (!res.ok) { status(res.data.error || "Couldn’t update the estimate.", "error"); return; }
        status(useMine ? "“Rebalance week” uses your own estimate for “" + t.title + "”." : "“Rebalance week” uses the time you really need for “" + t.title + "”.", "success");
        openInspector(t.id, null, true);
        loadRisk(true);
    }

    function memorySection(t, m) {
        var s = section("Learn it by heart", "plInspMemory"), label = "Plan short reviews before I forget it";
        s.appendChild(el("div", { class: "pl-mem-head" }, el("button", { type: "button", class: "pl-switch", role: "switch", "aria-checked": String(m.enabled), "aria-label": label,
                                                                          onclick: function () { setMemoryUnit(t, !m.enabled); } }), el("span", { text: label })));
        if (!m.enabled) {
            if (m.suggested) s.appendChild(el("p", { class: "pl-muted", text: "Looks like something to remember for an exam. Then this helps." }));
            return s;
        }
        var st = m.state || {};
        var r = st.retrievability;
        s.appendChild(el("div", { class: "pl-mem-stats" },
            el("div", {}, el("strong", { text: r == null ? "New" : Math.round(r * 100) + "%" }), el("span", { text: "remembered now" })),
            el("div", {}, el("strong", { text: st.stability_days == null ? "–" : st.stability_days < 1.5 ? "1 day" : Math.round(st.stability_days) + " days" }), el("span", { text: "it lasts about" })),
            el("div", {}, el("strong", { text: st.next_review_at ? (st.due ? "Now" : fmtDay(dayOf(st.next_review_at))) : "–" }), el("span", { text: "next review" }))));
        s.appendChild(el("p", { class: "pl-muted", text: "“Rebalance week” plans each review just before you’d remember less than " + Math.round((st.desired_retention || 0.9) * 100) + "% of it." }));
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
        if (!res.ok) { status(res.data.error || "Couldn’t change that.", "error"); return; }
        status(enabled ? "“Rebalance week” plans short reviews for “" + t.title + "” from now on." : "No more reviews for “" + t.title + "”.", "success");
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
            var day = fmtDay(x.due.slice(0, 10), true).replace(/^(Today|Tomorrow|Yesterday)$/, function (d) { return d.toLowerCase(); });       // (the server writes these in the student's zone)
            lines.push(quoted(x.title) + (new Date(x.due) < new Date() ? " was due " + day : " is due " + day + ": " + Math.round(x.probability * 100) + "% risk that the time won’t be enough"));
        });
        if (r.next_spike) lines.push(fmtDay(r.next_spike.date, true) + " has " + fmtMinutes(r.next_spike.planned_minutes) + " of study. Your daily limit is " + fmtMinutes(data.max_daily_minutes) + ".");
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
            n || s.rescue_recommended ? el("p", { text: "No need to sort it all out: “Rescue my week” finds time for what matters, and you can undo it." }) : null,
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
        rescueEl.replaceChildren(el("p", { class: "pl-muted", text: "Working out three plans…" }));
        var res = await request("/api/rescue/propose", "POST", {});
        if (!res.ok) { rescueEl.replaceChildren(el("p", { class: "pl-status is-error", text: res.data.error || "Couldn’t build rescue plans." })); return; }
        if (res.data.empty) { rescueEl.replaceChildren(el("p", { class: "pl-muted", text: res.data.message })); return; }
        var cards = res.data.plans.map(function (p) {
            var m = p.metrics;
            return el("div", { class: "pl-plan" },
                el("div", { class: "pl-plan-head" }, el("strong", { text: p.name })),
                el("p", { class: "pl-muted", text: p.note }),
                el("dl", { class: "pl-plan-metrics" },
                    el("dt", { text: "Too late for a deadline" }), el("dd", { text: m.missed_minutes ? fmtMinutes(m.missed_minutes) + " (" + plural(m.deadlines_missed, "task") + ")" : "Nothing" }),
                    el("dt", { text: "Study blocks moved" }), el("dd", { text: String(m.moved_blocks) }),
                    el("dt", { text: "Busiest day" }), el("dd", { text: fmtMinutes(m.peak_daily_minutes) })),
                p.wishes_left_out.length ? el("p", { class: "pl-plan-note", text: "Leaves out: " + p.wishes_left_out.map(function (w) { return "“" + w + "”"; }).join(", ") }) : null,
                p.deferred.length ? el("p", { class: "pl-plan-note", text: "For later: " + p.deferred.map(function (x) { return x.title; }).join(", ") }) : null,
                p.highlights.length ? el("ul", { class: "pl-plan-why", "aria-label": "Why these times" }, p.highlights.map(function (h) {
                    return el("li", {}, el("span", { class: "pl-plan-slot" }, el("strong", { text: h.when }), " " + h.title), whyLine(h.why));
                })) : null,
                el("button", { type: "button", class: "btn btn-primary btn-sm", onclick: function () { applyRescue(res.data.proposal_id, p); } }, "Use “" + p.name + "”"));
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
        status("Putting “" + plan.name + "” into your calendar…", "info");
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
            refused("Couldn’t use “" + plan.name + "”", res);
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

    /* Leaving the page: what is still in the details, or waits for its turn, goes out now. */
    window.addEventListener("pagehide", function () {
        var t = state.selectedId && byId(state.selectedId);
        if (t) saveTask(t, true);
        pending.forEach(function (c) { if (c.later) { c.later(); } });
    });

    /* ------------------------------------------------------------------ boot */
    renderCourseChips();
    render();
    var requested = Number(new URLSearchParams(location.search).get("task"));
    if (requested && byId(requested)) openInspector(requested);
    loadRuleInsights();
    loadRisk(true);
    var came = new URLSearchParams(location.search);
    if (came.has("rescue")) {                                       // "Rescue my week" on the dashboard
        history.replaceState(null, "", "/planner");
        proposeRescue();
    } else if (came.get("text")) {                                  // a rule that was typed into the bar there
        history.replaceState(null, "", "/planner");
        input.value = came.get("text");
        onBarInput();
        input.focus();
    }
    window.SyllabixPlanner = { refresh: refresh, setView: setView, parse: parseLocal, state: state };
})();
