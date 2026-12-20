/* Theme switcher shared by the workspace and any page that wants one.
 *   AppTheme.set("glass")   apply now, remember in localStorage, save to the account
 *   AppTheme.get()          current theme id
 *   AppTheme.list           [{id, name, hint}]
 * Fires a "themechange" event on document so widgets can update their labels. */
(function () {
    "use strict";
    var LIST = [
        { id: "obsidian", name: "Calm Obsidian", hint: "Deep, quiet dark" },
        { id: "modern",   name: "Modern Light",  hint: "Clean and bright" },
        { id: "glass",    name: "Glassmorphism", hint: "Frosted gradient" },
        { id: "midnight", name: "Midnight Cyber", hint: "True black, cyan" }
    ];
    var root = document.documentElement;
    var lastSaved;   // theme most recently sent to the account (undefined until first use)

    function isValid(id) { return LIST.some(function (t) { return t.id === id; }); }
    function get() { return root.getAttribute("data-theme") || "obsidian"; }

    function set(id, opts) {
        if (!isValid(id)) id = "obsidian";
        root.setAttribute("data-theme", id);
        try { localStorage.setItem("appTheme", id); } catch (e) { /* private mode */ }
        var prefs = window.APP_PREFS;
        var persist = !(opts && opts.persist === false);
        if (lastSaved === undefined && prefs) lastSaved = prefs.theme;
        if (persist && window.AppPrefs && prefs && prefs.authenticated && lastSaved !== id) {
            // Fire and forget: the UI already changed. If the save fails this browser
            // still remembers the choice (localStorage); we just retry on the next pick.
            var previous = lastSaved;
            lastSaved = id;
            window.AppPrefs.save({ theme: id }).catch(function () { lastSaved = previous; });
        }
        document.dispatchEvent(new CustomEvent("themechange", { detail: { theme: id } }));
    }

    window.AppTheme = { list: LIST, get: get, set: set, isValid: isValid };
})();


