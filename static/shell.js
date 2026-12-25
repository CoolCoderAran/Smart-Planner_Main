/* Workspace shell shared by every signed-in page (rail collapse, drawers, theme pill).
 * Pages without an inspector (Planner, AI, Focus, Analytics, Settings) simply omit #inspector.
 * Uses the same localStorage keys as the dashboard so the layout a student chose carries over.
 *   window.SPShell.{openInspector, closeInspector, isInspectorOpen} */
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

    /* inspector */
    var inspector = $("#inspector"), toggle = $("#inspectorToggle"), closeBtn = $("#inspectorClose");
    // Pages whose inspector is a per-item slide-over (Planner) start closed and don't share the
    // dashboard's remembered open/closed state.
    var startsClosed = ws.getAttribute("data-inspector-default") === "closed";
    function setInspector(open, remember) {
        ws.setAttribute("data-inspector", open ? "open" : "closed");
        if (toggle) toggle.setAttribute("aria-expanded", String(open));
        if (inspector) { if (open) inspector.removeAttribute("inert"); else inspector.setAttribute("inert", ""); }
        if (remember && !startsClosed) store("sp_ws_inspector", open ? "open" : "closed");
        syncScrim();
        document.dispatchEvent(new CustomEvent("shell:inspector", { detail: { open: open } }));
    }
    setInspector(inspector && !startsClosed && WIDE.matches ? store("sp_ws_inspector") !== "closed" : false, false);
    if (toggle) toggle.addEventListener("click", function () {
        setInspector(ws.getAttribute("data-inspector") !== "open", true);
        if (ws.getAttribute("data-inspector") === "open" && !WIDE.matches) inspector.focus();
    });
    if (closeBtn) closeBtn.addEventListener("click", function () { setInspector(false, true); if (toggle) toggle.focus(); });
    WIDE.addEventListener("change", function (e) { if (inspector && !startsClosed) setInspector(e.matches ? store("sp_ws_inspector") !== "closed" : false, false); });
    function syncScrim() {
        var drawer = ws.getAttribute("data-rail-open") === "true" || (ws.getAttribute("data-inspector") === "open" && !WIDE.matches);
        if (scrim) scrim.hidden = !drawer;
        $(".ws-main", ws).toggleAttribute("inert", drawer);     // Tab stays in the drawer, as the scrim keeps the mouse there
    }
    if (scrim) scrim.addEventListener("click", function () { setRailDrawer(false); setInspector(false, false); });
    COMPACT.addEventListener("change", function () { setRailDrawer(false); labelCollapse(); });
    window.SPShell = {
        openInspector: function () { setInspector(true, false); },
        closeInspector: function () { setInspector(false, false); },
        closeRail: function () { setRailDrawer(false); },
        isInspectorOpen: function () { return ws.getAttribute("data-inspector") === "open"; }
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
            else if (inspector && !startsClosed && !WIDE.matches && ws.getAttribute("data-inspector") === "open") { setInspector(false, false); if (toggle) toggle.focus(); }
        });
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


