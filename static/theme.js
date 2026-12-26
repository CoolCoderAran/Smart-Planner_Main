/* Theme switcher shared by the workspace and any page that wants one.
 *   AppTheme.set("glass")   apply now, remember in localStorage, save to the account
 *   AppTheme.get()          current theme id
 *   AppTheme.list           [{id, name, hint}]
 * Fires a "themechange" event on document so widgets can update their labels. Its detail is {theme, kept}: kept is false for a
 * preview, set(id, { persist: false }), which the settings page shows before anything is saved. */
(function () {
    "use strict";
    var LIST = [
        { id: "obsidian", name: "Calm Obsidian", hint: "Deep, quiet dark" },
        { id: "modern",   name: "Modern Light",  hint: "Clean and bright" },
        { id: "glass",    name: "Glassmorphism", hint: "Frosted gradient" },
        { id: "midnight", name: "Midnight Cyber", hint: "True black, cyan" }
    ];
    var root = document.documentElement, wanted = null, saving = false;

    function isValid(id) { return LIST.some(function (t) { return t.id === id; }); }
    function get() { return root.getAttribute("data-theme") || "obsidian"; }

    function set(id, opts) {
        if (!isValid(id)) id = "obsidian";
        root.setAttribute("data-theme", id);
        try { localStorage.setItem("appTheme", id); } catch (e) { /* private mode */ }
        var keep = !(opts && opts.persist === false);
        if (keep) { wanted = id; save(); }
        document.dispatchEvent(new CustomEvent("themechange", { detail: { theme: id, kept: keep } }));
    }

    /* The page has changed already. One request at a time, so that of several quick choices the last one stays. If it can't be
       saved, this browser still remembers it, and the next choice tries again. */
    function save() {
        var prefs = window.APP_PREFS, id = wanted;
        if (saving || !window.AppPrefs || !prefs || !prefs.authenticated || prefs.theme === id) return;
        saving = true;
        window.AppPrefs.save({ theme: id }).catch(function () { wanted = null; }).then(function () {
            saving = false;
            if (wanted && wanted !== id) save();
        });
    }

    window.AppTheme = { list: LIST, get: get, set: set, isValid: isValid };
})();


