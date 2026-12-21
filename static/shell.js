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
    function setRail(state) {
        ws.setAttribute("data-rail", state);
        if (collapse) {
            collapse.setAttribute("aria-pressed", String(state === "collapsed"));
            var label = state === "collapsed" ? "Expand sidebar" : "Collapse sidebar";
            collapse.setAttribute("aria-label", label); collapse.setAttribute("title", label);
        }
        store("sp_ws_rail", state);
    }
    if (store("sp_ws_rail") === "collapsed") setRail("collapsed");
    if (collapse) collapse.addEventListener("click", function () { setRail(ws.getAttribute("data-rail") === "collapsed" ? "expanded" : "collapsed"); });
    function setRailDrawer(open) {
        if (open) ws.setAttribute("data-rail-open", "true"); else ws.removeAttribute("data-rail-open");
        if (railOpen) railOpen.setAttribute("aria-expanded", String(open));
        syncScrim();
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
    setInspector(!startsClosed && WIDE.matches ? store("sp_ws_inspector") !== "closed" : false, false);
    if (toggle) toggle.addEventListener("click", function () { setInspector(ws.getAttribute("data-inspector") !== "open", true); });
    if (closeBtn) closeBtn.addEventListener("click", function () { setInspector(false, true); if (toggle) toggle.focus(); });
    WIDE.addEventListener("change", function (e) { if (!startsClosed) setInspector(e.matches ? store("sp_ws_inspector") !== "closed" : false, false); });
    function syncScrim() {
        var drawer = ws.getAttribute("data-rail-open") === "true" || (ws.getAttribute("data-inspector") === "open" && !WIDE.matches);
        if (scrim) scrim.hidden = !drawer;
    }
    if (scrim) scrim.addEventListener("click", function () { setRailDrawer(false); setInspector(false, false); });
    COMPACT.addEventListener("change", function () { setRailDrawer(false); });
    window.SPShell = {
        openInspector: function () { setInspector(true, false); },
        closeInspector: function () { setInspector(false, false); },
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
            if (e.key !== "Escape") return;
            if (!menu.hidden) { setMenu(false); themeBtn.focus(); }
            else if (ws.getAttribute("data-rail-open") === "true") setRailDrawer(false);
        });
    }
})();


