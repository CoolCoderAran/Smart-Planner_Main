/* Workspace shell shared by every signed-in page: the side bar, the panel on the right, the drawers of small screens, the theme pill.
 * Pages without a panel simply omit #inspector.
 *   window.SPShell.openInspector(by)     by: the id of the element that gets the focus back when it is closed again
 *   window.SPShell.closeInspector()  .isInspectorOpen()  .closeRail()
 * A panel is closed until the student opens it (DESIGN_RULES.md, rule 8). With data-inspector-key on #workspace it then stays the way
 * they leave it on a wide screen, where it has a column of its own. Without one (the Planner) it belongs to a single task.
 * document "shell:inspector" {open, was, byStudent} follows every change. */
(function () {
    "use strict";
    var $ = function (s, r) { return (r || document).querySelector(s); };
    var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
    var ws = $("#workspace");
    if (!ws) return;
    var COMPACT = window.matchMedia("(max-width: 899px)");
    var WIDE = window.matchMedia("(min-width: 1280px)");
    function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) {} return null; }

    /* rail */
    var collapse = $("#railCollapse"), railOpen = $("#railOpen"), scrim = $("#scrim");
    function labelCollapse() {              // in the drawer of a small screen the same button closes it
        if (!collapse) return;
        var closed = ws.getAttribute("data-rail") === "collapsed", label = COMPACT.matches ? "Close navigation" : closed ? "Expand sidebar" : "Collapse sidebar";
        if (COMPACT.matches) collapse.removeAttribute("aria-pressed"); else collapse.setAttribute("aria-pressed", String(closed));
        collapse.setAttribute("aria-label", label); collapse.setAttribute("title", label);
    }
    function setRail(state) {
        ws.setAttribute("data-rail", state);
        labelCollapse();
        store("sp_ws_rail", state);
    }
    labelCollapse();
    if (store("sp_ws_rail") === "collapsed") setRail("collapsed");
    if (collapse) collapse.addEventListener("click", function () { if (COMPACT.matches) setRailDrawer(false); else setRail(ws.getAttribute("data-rail") === "collapsed" ? "expanded" : "collapsed"); });
    function setRailDrawer(open) {
        var was = ws.getAttribute("data-rail-open") === "true";
        if (open) ws.setAttribute("data-rail-open", "true"); else ws.removeAttribute("data-rail-open");
        if (railOpen) railOpen.setAttribute("aria-expanded", String(open));
        syncScrim();
        if (open) $(".rail-link", ws).focus();                  // the focus goes in with the drawer and comes back out with it
        else if (was && railOpen) railOpen.focus();
    }
    if (railOpen) railOpen.addEventListener("click", function () { setRailDrawer(true); });

    /* panel */
    var inspector = $("#inspector"), toggle = $("#inspectorToggle"), closeBtn = $("#inspectorClose");
    var KEY = ws.getAttribute("data-inspector-key"), openedBy = "inspectorToggle";
    function isOpen() { return ws.getAttribute("data-inspector") === "open"; }
    function remembered() { return !!KEY && WIDE.matches && store(KEY) === "open"; }
    function setInspector(open, byStudent) {
        var was = isOpen();
        ws.setAttribute("data-inspector", open ? "open" : "closed");
        if (toggle) toggle.setAttribute("aria-expanded", String(open));
        if (inspector) { if (open) inspector.removeAttribute("inert"); else inspector.setAttribute("inert", ""); }
        if (byStudent && KEY && WIDE.matches) store(KEY, open ? "open" : "closed");
        syncScrim();
        document.dispatchEvent(new CustomEvent("shell:inspector", { detail: { open: open, was: was, byStudent: !!byStudent } }));
    }
    function closeAndGoBack() {
        setInspector(false, true);
        var back = document.getElementById(openedBy) || toggle;
        if (back) back.focus({ preventScroll: true });
    }
    setInspector(remembered(), false);
    if (toggle) toggle.addEventListener("click", function () {
        openedBy = "inspectorToggle";
        setInspector(!isOpen(), true);
        if (isOpen() && !WIDE.matches) inspector.focus();
    });
    if (closeBtn) closeBtn.addEventListener("click", closeAndGoBack);
    WIDE.addEventListener("change", function () { if (KEY) setInspector(remembered(), false); });
    function syncScrim() {
        var drawer = ws.getAttribute("data-rail-open") === "true" || (isOpen() && !WIDE.matches);
        if (scrim) scrim.hidden = !drawer;
        $(".ws-main", ws).toggleAttribute("inert", drawer);     // Tab stays in the drawer, as the scrim keeps the mouse there
    }
    if (scrim) scrim.addEventListener("click", function () { setRailDrawer(false); setInspector(false, true); });
    COMPACT.addEventListener("change", function () { setRailDrawer(false); labelCollapse(); });
    window.SPShell = {
        openInspector: function (by) { if (by) openedBy = by; setInspector(true, !!by); },
        closeInspector: function () { setInspector(false, false); },
        closeRail: function () { setRailDrawer(false); },
        isInspectorOpen: isOpen
    };

    /* theme pill */
    var themeBtn = $("#themeBtn"), menu = $("#themeMenu"), nameEl = $("#themeName");
    if (themeBtn && menu && window.AppTheme) {
        var swatch = $(".swatch", themeBtn);
        var render = function () {
            var cur = window.AppTheme.get();
            var meta = window.AppTheme.list.filter(function (t) { return t.id === cur; })[0];
            nameEl.textContent = meta ? meta.name : "Theme";
            themeBtn.setAttribute("aria-label", "Theme: " + nameEl.textContent);     // small screens hide the text
            swatch.className = "swatch swatch-" + cur;
            $$("[data-theme-choice]", menu).forEach(function (b) { b.setAttribute("aria-checked", String(b.getAttribute("data-theme-choice") === cur)); });
        };
        var setMenu = function (open) {
            menu.hidden = !open; themeBtn.setAttribute("aria-expanded", String(open));
            if (open) ($('[aria-checked="true"]', menu) || $("[data-theme-choice]", menu)).focus();
        };
        themeBtn.addEventListener("click", function (e) { e.stopPropagation(); setMenu(menu.hidden); });
        menu.addEventListener("click", function (e) {
            var c = e.target.closest("[data-theme-choice]"); if (!c) return;
            window.AppTheme.set(c.getAttribute("data-theme-choice")); setMenu(false); themeBtn.focus();
        });
        menu.addEventListener("keydown", function (e) {
            var items = $$("[data-theme-choice]", menu), i = items.indexOf(document.activeElement);
            if (e.key === "ArrowDown") { items[(i + 1) % items.length].focus(); e.preventDefault(); }
            if (e.key === "ArrowUp") { items[(i - 1 + items.length) % items.length].focus(); e.preventDefault(); }
        });
        document.addEventListener("click", function (e) { if (!menu.hidden && !e.target.closest("#themePill")) setMenu(false); });
        document.addEventListener("themechange", render);
        render();
        document.addEventListener("keydown", function (e) {
            if (e.key !== "Escape" || ws.hasAttribute("inert")) return;             // a window in front has its own Esc
            if (!menu.hidden) { setMenu(false); themeBtn.focus(); }
            else if (ws.getAttribute("data-rail-open") === "true") setRailDrawer(false);
            else if (KEY && !WIDE.matches && isOpen()) closeAndGoBack();
        });
    }

    /* A focus session that is going on, here or on another device (partials/focus_pill.html). It shows whole minutes: nothing ticks
     * beside the work. The server is asked again when the student comes back to the page or the session changes in another tab. */
    var pill = $("#focusPill");
    if (pill) {
        var FORGOTTEN = 12 * 60;                    // minutes: then the server gives a session up
        var session = null, skew = 0, told = false;
        var showSession = function () {
            var at = !session ? 0 : session.paused_at ? Date.parse(session.paused_at) : Date.now() + skew;
            var spent = session ? (at - Date.parse(session.started_at)) / 60000 - session.total_paused_seconds / 60 : 0;
            var there = !!session && (Date.now() + skew - Date.parse(session.started_at)) / 60000 < FORGOTTEN;
            pill.hidden = !there;
            $$("[data-no-session]").forEach(function (n) { n.hidden = there; });
            if (!there) return;
            var left = session.planned_minutes ? Math.ceil(session.planned_minutes - spent) : null, over = left !== null && left <= 0;
            var time = window.SPText.duration(left === null ? Math.floor(Math.max(0, spent)) : left);
            var text = over ? "Time’s up" : session.paused_at ? "Paused" : time + (left === null ? "" : " left"), words = $("#focusPillText");
            pill.classList.toggle("is-over", over);
            words.textContent = text.replace(" left", "");
            if (text !== words.textContent) words.insertAdjacentHTML("beforeend", '<span class="hide-phone"> left</span>');       // no room for it there
            pill.title = session.title || "Your focus session";
            pill.setAttribute("aria-label", "Focus session" + (session.title ? " on “" + session.title + "”" : "") + ": " + text + ". Back to Focus Mode");
            if (over && !told && !document.hidden && window.SPToast) {
                told = true;
                window.SPToast.show("Your focus time is over. Well done.", { label: "Finish", run: function () { window.location.href = "/focus"; } });
            }
        };
        var takeSession = function (found) {
            var off = found ? Date.parse(found.now) - Date.now() : 0;
            session = found;
            skew = Math.abs(off) < 2000 ? 0 : off;                          // the clock of this device may be wrong
            showSession();
        };
        var askAgain = function () {
            fetch("/focus/active", { headers: { "X-Requested-With": "XMLHttpRequest" } })
                .then(function (r) { return r.ok ? r.json() : null; })
                .then(function (d) { if (d) takeSession(d.active); })
                .catch(function () { /* no connection: it goes on as it was */ });
        };
        takeSession(JSON.parse(pill.getAttribute("data-session")));
        setInterval(showSession, 5000);
        document.addEventListener("visibilitychange", function () { if (!document.hidden) askAgain(); });
        window.addEventListener("storage", function (e) { if (/_focus_live$/.test(e.key || "")) askAgain(); });
    }

    /* Arrow keys inside a group of tabs, choices or menu items, the way screen readers announce them. Groups with a
     * handler of their own (theme menu, Settings) have prevented the default before this runs. */
    document.addEventListener("keydown", function (e) {
        var step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
        if (!step || e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey || !e.target.closest) return;
        var item = e.target.closest("[role=tab], [role=radio], [role=menuitem], [role=menuitemradio]");
        var group = item && item.closest("[role=tablist], [role=radiogroup], [role=menu]");
        if (!group) return;
        var role = item.getAttribute("role"), items = $$("[role=" + role + "]", group).filter(function (n) { return !n.disabled && !n.hidden; });
        var next = items[(items.indexOf(item) + step + items.length) % items.length];
        e.preventDefault();
        e.stopImmediatePropagation();                           // ← and → also turn the calendar's pages
        next.focus();
        if (role === "tab" || role === "radio") next.click();
    });
})();


