/* Syllabix workspace controller.
 * Everything here is progressive enhancement: with JavaScript off, the page still
 * renders today's schedule and every task checkbox still works (plain form POSTs).
 *
 * What the page looks like and why: DESIGN_RULES.md
 */
(function () {
    "use strict";

    var $ = function (sel, root) { return (root || document).querySelector(sel); };
    var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };
    var ws = $("#workspace");
    if (!ws) return;

    var COMPACT = window.matchMedia("(max-width: 899px)");
    var WIDE = window.matchMedia("(min-width: 1280px)");

    function store(key, value) {
        try {
            if (value === undefined) return localStorage.getItem(key);
            localStorage.setItem(key, value);
        } catch (e) { /* private mode: state just won't persist */ }
        return null;
    }

    /* ------------------------------------------------------------ rail */
    var collapseBtn = $("#railCollapse");
    function labelCollapse() {              // in the drawer of a small screen the same button closes it
        var closed = ws.getAttribute("data-rail") === "collapsed";
        var label = COMPACT.matches ? "Close navigation" : closed ? "Expand sidebar" : "Collapse sidebar";
        if (COMPACT.matches) collapseBtn.removeAttribute("aria-pressed"); else collapseBtn.setAttribute("aria-pressed", String(closed));
        collapseBtn.setAttribute("aria-label", label);
        collapseBtn.setAttribute("title", label);
    }
    function setRail(state) {
        ws.setAttribute("data-rail", state);
        labelCollapse();
        store("sp_ws_rail", state);
    }
    labelCollapse();
    if (store("sp_ws_rail") === "collapsed") setRail("collapsed");
    collapseBtn.addEventListener("click", function () {
        if (COMPACT.matches) setRailDrawer(false);
        else setRail(ws.getAttribute("data-rail") === "collapsed" ? "expanded" : "collapsed");
    });

    var scrim = $("#scrim");
    var railOpen = $("#railOpen");
    function setRailDrawer(open) {
        var was = ws.getAttribute("data-rail-open") === "true";
        if (open) ws.setAttribute("data-rail-open", "true"); else ws.removeAttribute("data-rail-open");
        railOpen.setAttribute("aria-expanded", String(open));
        syncScrim();
        if (open) $(".rail-link", ws).focus();                  // the focus goes in with the drawer and comes back out with it
        else if (was) railOpen.focus();
    }
    railOpen.addEventListener("click", function () { setRailDrawer(true); });

    /* ------------------------------------------------------- inspector */
    var inspector = $("#inspector");
    var inspToggle = $("#inspectorToggle");
    function setInspector(open, remember) {
        ws.setAttribute("data-inspector", open ? "open" : "closed");
        inspToggle.setAttribute("aria-expanded", String(open));
        if (open) inspector.removeAttribute("inert"); else inspector.setAttribute("inert", "");
        if (remember) store("sp_dash_panel", open ? "open" : "closed");
        syncScrim();
    }
    // Closed until somebody asks for it. Wide screens then remember it; on narrower ones it lies on top of the page.
    var startsOpen = function () { return WIDE.matches && store("sp_dash_panel") === "open"; };
    setInspector(startsOpen(), false);
    inspToggle.addEventListener("click", function () {
        setInspector(ws.getAttribute("data-inspector") !== "open", true);
        if (ws.getAttribute("data-inspector") === "open" && !WIDE.matches) inspector.focus();
    });
    $("#inspectorClose").addEventListener("click", function () { setInspector(false, true); inspToggle.focus(); });
    WIDE.addEventListener("change", function () { setInspector(startsOpen(), false); });

    /* Scrim only exists for the overlay drawers. */
    function syncScrim() {
        var railDrawer = ws.getAttribute("data-rail-open") === "true";
        var inspDrawer = ws.getAttribute("data-inspector") === "open" && !WIDE.matches;
        scrim.hidden = !(railDrawer || inspDrawer);
        $(".ws-main", ws).toggleAttribute("inert", railDrawer || inspDrawer);       // Tab stays in the drawer
    }
    scrim.addEventListener("click", function () { setRailDrawer(false); setInspector(false, false); });
    COMPACT.addEventListener("change", function () { setRailDrawer(false); labelCollapse(); });

    /* ----------------------------------------------------- theme pill */
    var themeBtn = $("#themeBtn"), themeMenu = $("#themeMenu"), themeName = $("#themeName");
    var themeSwatch = $(".swatch", themeBtn);

    function renderTheme() {
        var current = window.AppTheme ? window.AppTheme.get() : "obsidian";
        var meta = (window.AppTheme ? window.AppTheme.list : []).filter(function (t) { return t.id === current; })[0];
        themeName.textContent = meta ? meta.name : "Theme";
        themeBtn.setAttribute("aria-label", "Theme: " + themeName.textContent);     // small screens hide the text
        themeSwatch.className = "swatch swatch-" + current;
        $$("[data-theme-choice]", themeMenu).forEach(function (b) {
            b.setAttribute("aria-checked", String(b.getAttribute("data-theme-choice") === current));
        });
    }
    function setMenu(open) {
        themeMenu.hidden = !open;
        themeBtn.setAttribute("aria-expanded", String(open));
        if (open) {
            var active = $('[aria-checked="true"]', themeMenu) || $("[data-theme-choice]", themeMenu);
            active.focus();
        }
    }
    themeBtn.addEventListener("click", function (e) { e.stopPropagation(); setMenu(themeMenu.hidden); });
    themeMenu.addEventListener("click", function (e) {
        var choice = e.target.closest("[data-theme-choice]");
        if (!choice) return;
        window.AppTheme.set(choice.getAttribute("data-theme-choice"));
        setMenu(false);
        themeBtn.focus();
    });
    themeMenu.addEventListener("keydown", function (e) {
        var items = $$("[data-theme-choice]", themeMenu), i = items.indexOf(document.activeElement);
        if (e.key === "ArrowDown") { items[(i + 1) % items.length].focus(); e.preventDefault(); }
        if (e.key === "ArrowUp") { items[(i - 1 + items.length) % items.length].focus(); e.preventDefault(); }
    });
    document.addEventListener("click", function (e) {
        if (!themeMenu.hidden && !e.target.closest("#themePill")) setMenu(false);
    });
    document.addEventListener("themechange", renderTheme);
    renderTheme();

    /* Escape closes whatever is open, innermost first. */
    document.addEventListener("keydown", function (e) {
        if (e.key !== "Escape" || ws.hasAttribute("inert")) return;                // a window in front has its own Esc
        if (!themeMenu.hidden) { setMenu(false); themeBtn.focus(); return; }
        if (ws.getAttribute("data-rail-open") === "true") { setRailDrawer(false); return; }
        if (ws.getAttribute("data-inspector") === "open" && !WIDE.matches) { setInspector(false, false); inspToggle.focus(); }
    });

    /* ------------------------------------------------- week day tabs */
    var tabs = [];
    function selectDay(tab, focus) {
        tabs.forEach(function (t) {
            var on = t === tab;
            t.classList.toggle("is-selected", on);
            t.setAttribute("aria-selected", String(on));
            t.tabIndex = on ? 0 : -1;
            var panel = document.getElementById("day-" + t.getAttribute("data-day"));
            if (panel) panel.hidden = !on;
        });
        if (focus) tab.focus();
    }
    /* (Re)binds the day tabs; called again after the schedule is refreshed in place. */
    function bindWeekTabs() {
        tabs = $$(".week-day");
        tabs.forEach(function (tab, i) {
            tab.addEventListener("click", function () { selectDay(tab, false); });
            tab.addEventListener("keydown", function (e) {
                var next = null;
                if (e.key === "ArrowRight") next = tabs[(i + 1) % tabs.length];
                if (e.key === "ArrowLeft") next = tabs[(i - 1 + tabs.length) % tabs.length];
                if (e.key === "Home") next = tabs[0];
                if (e.key === "End") next = tabs[tabs.length - 1];
                if (next) { e.preventDefault(); selectDay(next, true); }
            });
        });
    }
    bindWeekTabs();

    /* ------------------------------------------------ the bar that adds */
    var input = $("#addInput"), added = $("#addStatus");
    function say(text) { added.textContent = text; }

    function csrf() {
        var m = $('meta[name="csrf-token"]');
        return m ? m.content : "";
    }

    function dueWords(task) {
        if (!task.due_date) return "";
        var timed = task.due_time && task.due_time !== "23:59";                     // (what has no time of its own is stored like that)
        return ", due " + new Date(task.due_date + "T12:00").toLocaleDateString("en-US", { weekday: "long", month: "short", day: "numeric" }) +
            (timed ? ", " + window.AppPrefs.formatTime(new Date("2000-01-01T" + task.due_time)) : "");
    }

    /* The same parser as in the Planner's bar, and it is told the same, so that a line means the same in both. The clock is the
       student's and goes on while the page is open: "today" is the day on which it is typed. */
    function read(text) {
        var known = JSON.parse($("#parseContext").textContent), now = new Date(Date.now() + known.utc_offset * 60000).toISOString();
        return window.PlannerNLP.parse(text, { today: now.slice(0, 10), nowMinutes: now.slice(11, 13) * 60 + Number(now.slice(14, 16)),
            semesterStart: known.semester_start, courses: known.courses, tasks: known.tasks });
    }

    async function addFromBar() {
        var text = input.value.trim();
        if (!text) return;
        var p = read(text);
        if (p.mode === "rule" || !p.title) {
            say(p.mode === "rule" ? "Rules go in the Planner’s bar. Type a task here." : "Give the task a name too.");
            input.focus();
            return;
        }
        var row = document.createElement("ul");
        row.className = "tasks task-pending";
        row.innerHTML = '<li class="task-row"><span class="task-title"></span></li>';
        $(".task-title", row).textContent = p.title;
        input.value = "";
        say("Adding…");
        try {
            var data = await change(function () {
                var head = $(".day-panel:not([hidden]) .tasks-col .col-head");
                if (head) head.insertAdjacentElement("afterend", row);
            }, "/planner/quick-add", window.PlannerNLP.fields(p));
            var missing = p.depends_on.filter(function (d) { return !d.id; }).map(function (d) { return d.title; });
            say(["Added “" + data.task.title + "”" + dueWords(data.task) + "."].concat(p.warnings,
                missing.length ? "Couldn’t find “" + missing.join("”, “") + "”, so it won’t wait for that." : []).join(" "));
        } catch (err) {
            row.remove();
            window.SPToast.error("Couldn’t add “" + text + "”: " + err.message);
            say("");
            if (!input.value.trim()) input.value = text;            // otherwise the next one is being typed already
        }
    }

    /* ------------------------------------------------ changes show at once
       Whoever ticks or adds a task sees it right away; it is saved meanwhile, one change after the other. When the last
       one is saved, the page is renewed in place. A refused change is taken back and says why. */
    var line = Promise.resolve(), unsaved = [];
    async function change(show, url, body) {
        unsaved.push(show);
        show();
        var sent = line.then(function () { return typeof body === "function" ? body() : body; }).then(function (data) { return data ? postJSON(url, data) : null; });
        line = sent.catch(function () { /* the next one is sent all the same */ });
        var saved = false;
        try {
            var answer = await sent;
            saved = true;
            return answer;
        } finally {
            unsaved.splice(unsaved.indexOf(show), 1);
            if (!unsaved.length) refresh().catch(function (err) { if (saved) window.SPToast.error(err.message); });
        }
    }
    function markDone(id, done) {
        $$(".task-check-form[data-task]").forEach(function (form) {
            if (form.dataset.task !== id) return;
            form.closest(".task-row").classList.toggle("is-done", done);
            $(".task-check", form).setAttribute("aria-pressed", String(done));
        });
    }
    document.addEventListener("submit", async function (e) {
        var form = e.target.closest(".task-check-form");
        if (!form) return;
        e.preventDefault();
        var id = form.dataset.task, title = $(".task-title", form.closest(".task-row")).textContent, first, takenBack = false;
        if (form.closest(".task-row").classList.contains("is-done")) return;                    // pressed twice
        var toast = window.SPToast.show("Done: “" + title + "”", { undo: function () {
            takenBack = true;
            change(function () { markDone(id, false); }, "/planner/undo", function () {
                return first.then(function (data) { return data.undo; }, function () { return null; });
            }).catch(function (err) {
                markDone(id, true);
                window.SPToast.error("Couldn’t undo that: " + err.message);
            });
        } });
        first = change(function () { if (!takenBack) markDone(id, true); }, form.getAttribute("action"), { completed: true });
        try { await first; } catch (err) {
            markDone(id, false);
            toast.close();
            if (!takenBack) window.SPToast.error("Couldn’t complete “" + title + "”: " + err.message);
        }
    });
    $("#addBtn").addEventListener("click", addFromBar);
    input.addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); addFromBar(); } });

    /* "Skip" the look back at last week: the line is gone at once, and the button becomes the one for this week. */
    document.addEventListener("submit", async function (e) {
        if (e.target.id !== "resetNote") return;
        e.preventDefault();
        e.target.hidden = true;
        ($("#weekFix > .btn") || input).focus({ preventScroll: true });
        try { await postJSON("/weekly-reset", { done: true }); }
        catch (err) {
            e.target.hidden = false;
            window.SPToast.error("Couldn’t save that: " + err.message);
            return;
        }
        refresh().catch(function (err) { window.SPToast.error(err.message); });
    });

    async function postJSON(url, body) {
        var res = await fetch(url, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf(),
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json"
            },
            body: JSON.stringify(body || {})
        }).catch(function () { throw new Error("Couldn’t reach the server. Check your connection."); });
        var data = {};
        try { data = await res.json(); } catch (e) { /* non-JSON error page */ }
        if (!res.ok || data.success === false) {
            var err = new Error(data.error || "Request failed (HTTP " + res.status + ").");
            err.code = data.code;
            err.status = res.status;
            throw err;
        }
        return data;
    }

    /* ------------------------------------------ what changes with the tasks
       These parts are taken over from a freshly rendered page. The rest stays as it is, and so do the day that was chosen, the
       place of the keyboard and what isn't saved yet. */
    var LIVE = ["startWith", "figures", "weekFix", "weekBody", "nextDays", "parseContext"], turns = 0;
    async function refresh() {
        var turn = ++turns, stale = "Saved, but the page couldn’t be refreshed. Reload it to see the change.";
        var res = await fetch(window.location.pathname, {
            credentials: "same-origin",
            headers: { "Accept": "text/html", "X-Requested-With": "XMLHttpRequest" }
        }).catch(function () { return { ok: false }; });
        if (!res.ok) throw new Error(stale);
        var doc = new DOMParser().parseFromString(await res.text(), "text/html");
        if (!doc.getElementById("weekBody") || !$("#weekBody")) throw new Error(stale);
        if (turn !== turns) return;                                 // a newer one is on its way
        var focused = document.activeElement, place = focused && focused.closest(LIVE.map(function (id) { return "#" + id; }).join());
        var task = focused && focused.closest("[data-task]"), day = $(".week-day.is-selected").dataset.day, open = $(".waiting[open]");
        LIVE.forEach(function (id) {
            var old = document.getElementById(id), fresh = doc.getElementById(id);
            if (old && fresh) old.replaceChildren.apply(old, Array.from(document.importNode(fresh, true).childNodes));
        });
        bindWeekTabs();
        var tab = tabs.filter(function (t) { return t.dataset.day === day; })[0];
        if (tab) selectDay(tab, false);
        if (open && $(".waiting")) $(".waiting").open = true;
        unsaved.forEach(function (show) { show(); });
        if (place && !focused.isConnected) {                        // whoever works with the keyboard goes on from there
            var list = place.id === "weekBody" ? $(".day-panel:not([hidden])") : place;
            var next = task && ($('[data-task="' + task.dataset.task + '"] .task-check', list) || $(".task-check", list));
            (next || (place.id !== "weekBody" && $(".btn", place)) || $(".week-day.is-selected")).focus({ preventScroll: true });
        }
    }

    /* ------------------------------------------------ Plan my week
       POST /api/intelligence/rebalance builds a plan for 7 days (kept on the server as a proposal), and .../apply saves its best
       option as one revision that can be undone. */
    var week = $("#schedule"), weekStatus = $("#weekStatus");
    function sayWeek(text, kind) {
        weekStatus.textContent = text;
        weekStatus.classList.toggle("is-error", kind === "error");
    }
    function whatChanged(plan) {
        var blocks = function (n) { return n + " study block" + (n === 1 ? "" : "s"); };
        var parts = [[plan.created, blocks(plan.created) + " added"], [plan.moved, plan.moved + " moved"], [plan.removed, plan.removed + " removed"]];
        return parts.filter(function (p) { return p[0]; }).map(function (p) { return p[1]; }).join(", ");
    }
    async function planWeek() {
        if (week.hasAttribute("aria-busy")) return;                 // (disabling the button would take the keyboard away from it)
        week.setAttribute("aria-busy", "true");
        sayWeek("Planning your week…");
        try {
            var plan = await postJSON("/api/intelligence/rebalance", { horizon_days: 7 });
            if (plan.empty) { sayWeek(plan.message); return; }
            var saved = await postJSON("/api/intelligence/rebalance/apply", { proposal_id: plan.proposal_id, option: plan.best });
            await refresh();
            var changed = whatChanged(saved), text = changed ? "Your week is planned: " + changed + "." : "Your week is already well planned. Nothing had to change.";
            sayWeek(text + (changed ? " You can undo it later, too: Syllabix AI → History." : ""));
            window.SPToast.applied(text, changed ? saved.revision_id : null, function () {
                sayWeek("Your week is as it was before.");
                refresh().catch(function (err) { sayWeek(err.message, "error"); });
            });
        } catch (err) {
            sayWeek(err.code === "PLAN_STALE" ? "Your schedule changed in the meantime. Press “Plan my week” again." : err.message, "error");
        } finally {
            week.removeAttribute("aria-busy");
        }
    }
    week.addEventListener("click", function (e) { if (e.target.closest("#planBtn")) planWeek(); });
})();


