/* Syllabix workspace controller.
 * Everything here is progressive enhancement: with JavaScript off, the page still
 * renders today's schedule and every task checkbox still works (plain form POSTs).
 *
 * document "sp:rebalance-week" is fired by the Rebalance Week button before it runs the MCTS rebalance
 * (/api/intelligence/rebalance + /apply); a handler that calls preventDefault() takes over instead.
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

    /* ------------------------------------------------------- inspector
       Closed until the student opens it. On a wide screen, where it has a column of its own, it then stays as they leave it. */
    var inspector = $("#inspector"), inspToggle = $("#inspectorToggle"), openedBy = "inspectorToggle", seenOn = store("sp_energy_seen");
    function isOpen() { return ws.getAttribute("data-inspector") === "open"; }
    function setInspector(open, byStudent) {
        var was = isOpen();
        ws.setAttribute("data-inspector", open ? "open" : "closed");
        inspToggle.setAttribute("aria-expanded", String(open));
        if (open) inspector.removeAttribute("inert"); else inspector.setAttribute("inert", "");
        if (byStudent && WIDE.matches) store("sp_dash_panel", open ? "open" : "closed");
        if (byStudent && was && !open) { seenOn = nudge().dataset.day; store("sp_energy_seen", seenOn); calmNudge(); }
        syncScrim();
    }
    /* "Energy today?" leads here. Whoever has seen the question and closed the panel again isn't asked a second time that day. */
    function nudge() { return $("#energyNudge"); }                              // (renewed together with the schedule)
    function calmNudge() { if (seenOn === nudge().dataset.day) nudge().classList.add("is-quiet"); }
    calmNudge();
    setInspector(WIDE.matches && store("sp_dash_panel") === "open", false);
    inspToggle.addEventListener("click", function () {
        openedBy = "inspectorToggle";
        setInspector(!isOpen(), true);
        if (isOpen() && !WIDE.matches) inspector.focus();
    });
    $(".ws-main", ws).addEventListener("click", function (e) {
        if (!e.target.closest("#energyNudge")) return;
        openedBy = "energyNudge";
        setInspector(true, true);
        inspector.scrollTop = 0;
        ($('.energy-level[aria-pressed="true"]') || $(".energy-level")).focus({ preventScroll: true });
    });
    function closeInspector() { setInspector(false, true); $("#" + openedBy).focus({ preventScroll: true }); }
    $("#inspectorClose").addEventListener("click", closeInspector);
    WIDE.addEventListener("change", function (e) { setInspector(e.matches && store("sp_dash_panel") === "open", false); });

    /* Small public API for other modules (the guided tour opens the inspector for step 3).
       It never persists: a tour must not change the student's saved layout. */
    window.SPWorkspace = {
        openInspector: function () { setInspector(true, false); },
        closeInspector: function () { setInspector(false, false); },
        isInspectorOpen: isOpen
    };

    /* Scrim only exists for the overlay drawers. */
    function syncScrim() {
        var railDrawer = ws.getAttribute("data-rail-open") === "true";
        var inspDrawer = isOpen() && !WIDE.matches;
        scrim.hidden = !(railDrawer || inspDrawer);
        $(".ws-main", ws).toggleAttribute("inert", railDrawer || inspDrawer);       // Tab stays in the drawer
    }
    scrim.addEventListener("click", function () { setRailDrawer(false); setInspector(false, true); });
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
        if (isOpen() && !WIDE.matches) closeInspector();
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

    /* ------------------------------------- Syllabix dictation bar
       It reads a text just as the Planner's bar does (quick_add.js). The line below it says what is understood while the student
       types or speaks, and afterwards what was added. */
    var Q = window.SPQuickAdd;
    var bar = $("#dictation"), input = $("#dictInput"), mic = $("#dictMic"), send = $("#dictSend");
    var hint = $("#dictHint"), name = $("#dictName"), facts = $("#dictFacts"), transcript = $("#dictTranscript"), know;
    function learn(page) {
        know = JSON.parse($("#barKnows", page).textContent);
        know.at = Date.now();
    }
    learn(document);

    function tell(title, text, message, kind) {
        name.textContent = title;
        facts.textContent = text;
        transcript.textContent = message;
        hint.hidden = !!(text || message);
        ["error", "warn", "final"].forEach(function (k) { bar.classList.toggle("is-" + k, kind === k); });
    }
    function say(message, kind) { tell("", "", message, kind); }
    /* ["Tomorrow, 5 PM", "Biology", "45 min", "High priority"]. None of the short ones is split between two lines. */
    function understood(p) {
        var whole = function (text) { return text && text.replace(/ /g, "\u00a0"); };
        return [whole([p.due_date && Q.day(p.due_date, p.today, true), Q.time(p.due_time)].filter(Boolean).join(", ")), p.subject,
                whole(p.estimated_minutes && Q.minutes(p.estimated_minutes)), whole(p.priority && ["High", "Medium", "Low"][p.priority - 1] + " priority"),
                Q.repeats(p.recurrence)]
            .concat(p.depends_on.map(function (d) { return d.id && "After “" + d.title + "”"; }), p.tags.slice(1)).filter(Boolean);
    }
    function doubts(p) {
        return p.depends_on.map(function (d) { return !d.id && "“" + d.title + "” isn’t one of your open tasks"; }).concat(p.warnings).filter(Boolean);
    }
    function read() {
        var text = input.value.trim(), p = text ? Q.parse(text, know) : null, all = p ? understood(p).concat(doubts(p)).join(" · ") : "";
        if (p && p.mode === "rule") tell("", "This rule goes on in the Planner.", "");
        else if (all) tell(p.title ? "“" + p.title + "”" : "", all, "");
        else tell("", voice.on() ? "Listening… say “add task” to save" : "", "");
    }

    var voice = Q.dictation({
        input: input, mic: mic, say: say, changed: read, submit: addFromBar, ended: function () { /* the words are there */ },
        listening: function (on) {
            bar.classList.toggle("is-listening", on);
            if (on || !transcript.textContent) read();              // (or it says what went wrong)
        }
    });
    mic.addEventListener("click", function () { voice.toggle("dictate"); });
    input.addEventListener("input", read);

    function csrf() {
        var m = $('meta[name="csrf-token"]');
        return m ? m.content : "";
    }

    async function addFromBar() {
        voice.drop();
        var text = input.value.trim(), p = Q.parse(text, know);
        if (p.mode === "rule") { window.location.href = "/planner?text=" + encodeURIComponent(text); return; }
        if (!p.title) {
            input.focus();
            if (text) say("It still needs a name.", "error");
            return;
        }
        var row = document.createElement("ul");
        row.className = "tasks task-pending";
        row.innerHTML = '<li class="task-row"><span class="task-title"></span></li>';
        $(".task-title", row).textContent = p.title;
        input.value = "";
        say("Adding…");
        try {
            await change(function () {                              // in the list of its day, if that is one of the seven
                var day = document.getElementById("day-" + (p.due_date || p.today));
                if (day) $(".tasks-col .col-head", day).insertAdjacentElement("afterend", row);
            }, "/planner/quick-add", Q.body(p));
            say([["Added “" + p.title + "”"].concat(understood(p)).join(" · ") + ".", Q.missing(p)].concat(p.warnings).join(" ").trim(), "final");
        } catch (err) {
            row.remove();
            window.SPToast.error("Couldn’t add “" + p.title + "”: " + err.message);
            if (!input.value.trim()) input.value = text;            // otherwise the next one is being typed already
            read();
        }
    }

    /* ------------------------------------------------ changes show at once
       Whoever ticks or adds a task sees it right away; it is saved meanwhile, one change after the other. When the last
       one is saved, the schedule and the numbers are renewed in place. A refused change is taken back and says why. */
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
            if (!unsaved.length) refreshSchedule().catch(function (err) { if (saved) window.SPToast.error(err.message); });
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
    /* "Skip this week": the card is gone at once. */
    var resetCard = $("#resetCard");
    if (resetCard) $("form", resetCard).addEventListener("submit", async function (e) {
        e.preventDefault();
        resetCard.hidden = true;
        input.focus({ preventScroll: true });
        try { await postJSON("/weekly-reset", { done: true }); }
        catch (err) {
            resetCard.hidden = false;
            window.SPToast.error("Couldn’t save that: " + err.message);
        }
    });
    send.addEventListener("click", addFromBar);
    input.addEventListener("keydown", function (e) { if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); addFromBar(); } });

    /* ------------------------------------------------ Rebalance Week
       Runs the existing MCTS engine: POST /api/intelligence/rebalance builds a 7-day plan
       (stored server-side as a proposal), POST /api/intelligence/rebalance/apply saves its
       recommended option as one undoable revision, then the 7-day schedule is re-rendered
       in place from a fresh copy of this page. */
    var rebalance = $("#rebalanceBtn"), rebalanceStatus = $("#rebalanceStatus");
    var REBALANCE_HORIZON_DAYS = 7;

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

    function setRebalanceStatus(text, kind) {
        rebalanceStatus.textContent = text;
        rebalanceStatus.classList.toggle("is-error", kind === "error");
        rebalanceStatus.classList.toggle("is-success", kind === "success");
    }

    /* Swap the numbers, the week tabs, the day panels and what the side panel says about them for freshly rendered ones, keeping
       the selected day. */
    var LIVE = ["energyNudge", "pressure", "pacingText", "nextUp", "suggestion"], schedules = 0;
    async function refreshSchedule() {
        var lookingThrough = function () { return $(".waiting details"); };
        var turn = ++schedules;
        var current = $("#schedule");
        var selected = $(".week-day.is-selected");
        var selectedDay = selected ? selected.getAttribute("data-day") : null;
        var res = await fetch(window.location.pathname, {
            credentials: "same-origin",
            headers: { "Accept": "text/html", "X-Requested-With": "XMLHttpRequest" }
        }).catch(function () { return { ok: false }; });
        if (!res.ok) throw new Error("Saved, but the schedule couldn’t be refreshed. Reload the page to see it.");
        var doc = new DOMParser().parseFromString(await res.text(), "text/html");
        var fresh = doc.getElementById("schedule");
        var head = current && $(".section-head", current);
        if (!fresh || !head) throw new Error("Saved, but the schedule couldn’t be refreshed. Reload the page to see it.");
        if (turn !== schedules) return;                             // a newer one is on its way
        learn(doc);
        var focused = document.activeElement && document.activeElement.closest(".task-check-form, .week-day, .tl-event");
        var numbers = doc.querySelector(".metrics");
        if (numbers) $(".metrics").replaceChildren.apply($(".metrics"), Array.from(document.importNode(numbers, true).childNodes));
        LIVE.forEach(function (id) {
            var old = document.getElementById(id), now = doc.getElementById(id);
            if (old && now && old.outerHTML !== now.outerHTML) old.replaceWith(document.importNode(now, true));
        });
        calmNudge();
        var wasOpen = lookingThrough() && lookingThrough().open;
        while (head.nextSibling) current.removeChild(head.nextSibling);
        var freshHead = $(".section-head", fresh);
        var node = freshHead ? freshHead.nextSibling : fresh.firstChild;
        while (node) {
            var next = node.nextSibling;
            current.appendChild(document.importNode(node, true));
            node = next;
        }
        bindWeekTabs();
        var keep = selectedDay && tabs.filter(function (t) { return t.getAttribute("data-day") === selectedDay; })[0];
        if (keep) selectDay(keep, false);
        if (wasOpen && lookingThrough()) lookingThrough().open = true;
        unsaved.forEach(function (show) { show(); });
        if (focused && !focused.isConnected) {                      // whoever works with the keyboard goes on from there
            var id = focused.dataset.task, panel = $(".day-panel:not([hidden])");
            var same = id && ($('.task-check-form[data-task="' + id + '"] .task-check', panel) || $(".task-check", panel));
            (same || $(".week-day.is-selected")).focus({ preventScroll: true });
        }
    }

    async function runRebalance() {
        if (rebalance.disabled) return;
        rebalance.disabled = true;
        rebalance.setAttribute("aria-busy", "true");
        $("#schedule").setAttribute("aria-busy", "true");
        setRebalanceStatus("Rebalancing your week…", "");
        try {
            var plan = await postJSON("/api/intelligence/rebalance", { horizon_days: REBALANCE_HORIZON_DAYS });
            if (plan.empty) {
                setRebalanceStatus(plan.message || "No open tasks need study time right now.", "");
                return;
            }
            setRebalanceStatus("Saving the new plan…", "");
            var result = await postJSON("/api/intelligence/rebalance/apply", {
                proposal_id: plan.proposal_id,
                option: plan.best
            });
            await refreshSchedule();
            var summary = (result.summary || "Week rebalanced") + ".";
            setRebalanceStatus(summary + " Undo anytime from Syllabix AI → History.", "success");
            window.SPToast.applied(summary, result.revision_id, function () {
                setRebalanceStatus("Your week is as it was before.", "");
                refreshSchedule().catch(function (err) { setRebalanceStatus(err.message, "error"); });
            });
        } catch (err) {
            var message = err.message || "Couldn’t reach the server. Check your connection.";
            if (err.code === "PLAN_STALE") message = "Your schedule changed while planning. Press Rebalance Week again.";
            setRebalanceStatus(message, "error");
        } finally {
            rebalance.disabled = false;
            rebalance.removeAttribute("aria-busy");
            $("#schedule").removeAttribute("aria-busy");
        }
    }

    if (rebalance) rebalance.addEventListener("click", function () {
        var event = new CustomEvent("sp:rebalance-week", { cancelable: true });
        document.dispatchEvent(event);
        // A module that handles the event calls preventDefault() and owns the UI.
        if (!event.defaultPrevented) runRebalance();
    });

    /* -------------------------------------------------------- energy today
       One tap plans the day for it (POST /api/energy), and the page follows. Undo puts the day back. */
    var energy = $("#energy"), energyNote = $("#energyNote"), energyUndo = $("#energyUndo"), planning = false;
    function showLevel(level) {
        $$(".energy-level", energy).forEach(function (b) { b.setAttribute("aria-pressed", String(b.dataset.level === level)); });
    }
    function sayEnergy(head, text) {
        var strong = document.createElement("strong");
        strong.textContent = head;
        energyNote.replaceChildren(strong, " " + (text || ""));
    }
    async function pickEnergy(level) {
        if (planning) return;
        planning = true;
        var chosen = $('.energy-level[aria-pressed="true"]', energy), was = chosen && chosen.dataset.level;
        var words = Array.from(energyNote.childNodes), undo = energyUndo.hidden, saved = false;
        [energy, $("#schedule")].forEach(function (el) { el.setAttribute("aria-busy", "true"); });
        showLevel(level);
        sayEnergy(level ? "Planning your day…" : "Putting your day back…");
        energyUndo.hidden = true;
        try {
            var now = (await postJSON("/api/energy", { level: level })).energy;
            saved = true;
            if (now) sayEnergy(now.note.head, now.note.text); else sayEnergy("Your day is as it was before.");
            energyUndo.hidden = !(now && now.undo);
            await refreshSchedule();
        } catch (err) {
            if (!saved) { showLevel(was); energyNote.replaceChildren.apply(energyNote, words); energyUndo.hidden = undo; }
            window.SPToast.error(err.message);
        } finally {
            planning = false;
            [energy, $("#schedule")].forEach(function (el) { el.removeAttribute("aria-busy"); });
        }
    }
    energy.addEventListener("click", function (e) {
        var level = e.target.closest(".energy-level");
        if (level && level.getAttribute("aria-pressed") !== "true") pickEnergy(level.dataset.level);
        else if (e.target.closest("#energyUndo")) { $(".energy-level", energy).focus({ preventScroll: true }); pickEnergy(null); }
    });
})();


