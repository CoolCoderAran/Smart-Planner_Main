/* Runs in <head>, before first paint, so there is never a flash of the wrong theme.
 * Order of trust: the server-rendered data-theme (the account's saved choice),
 * then this browser's last choice, then the default. Retired themes (nordic)
 * and anything unknown fall back to Calm Obsidian. Keep in sync with
 * settings_store.THEMES and theme.js. */
(function () {
    var valid = { obsidian: 1, modern: 1, glass: 1, midnight: 1 };
    var root = document.documentElement;
    var theme = root.getAttribute("data-theme");
    if (!valid[theme]) {
        try { theme = localStorage.getItem("appTheme"); } catch (e) { theme = null; }
    }
    if (!valid[theme]) theme = "obsidian";
    root.setAttribute("data-theme", theme);
})();


