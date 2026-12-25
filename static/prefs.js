/* Applies the signed-in user's saved display preferences on every page.
 *
 * Each page renders the preferences as JSON in #app-prefs; this script
 * exposes them as window.APP_PREFS and sets the data-* attributes that
 * hub.css reacts to. It also offers AppPrefs.save() so any page can persist a
 * change (the dashboard theme menu uses it).
 *
 * SPText writes durations, days and times the same way on every page. The pages are in English, so dates are too, whatever
 * language the browser speaks.
 */
(function () {
    "use strict";

    var root = document.documentElement;
    var prefs = {};

    try {
        var el = document.getElementById("app-prefs");
        prefs = JSON.parse(el ? el.textContent : "{}") || {};
    } catch (_) {
        prefs = {};
    }
    window.APP_PREFS = prefs;

    function apply(p) {
        if (!p) return;
        if (p.authenticated && p.theme) {
            // The account's saved theme wins over this browser's. Unknown/retired
            // ids (e.g. "nordic") are ignored; the server already maps them.
            var known = !window.AppTheme || window.AppTheme.isValid(p.theme);
            if (known) {
                root.setAttribute("data-theme", p.theme);
                try { localStorage.setItem("appTheme", p.theme); } catch (_) { /* private mode */ }
            }
        }
        root.setAttribute("data-interface-size", p.interface_size || "default");
        root.setAttribute("data-reduce-motion", p.reduce_motion ? "true" : "false");
    }

    function csrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.content : "";
    }

    function save(changes) {
        return fetch("/api/settings", {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRF-Token": csrfToken(),
                "X-Requested-With": "XMLHttpRequest"
            },
            body: JSON.stringify({ changes: changes })
        }).then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (data) {
                if (!response.ok) throw new Error(data.error || "Could not save your settings.");
                if (data.settings) {
                    Object.keys(window.APP_PREFS).forEach(function (key) {
                        if (key in data.settings) window.APP_PREFS[key] = data.settings[key];
                    });
                    apply(Object.assign({}, window.APP_PREFS, { theme: null }));         // (that has changed at once, see theme.js, and maybe once more since)
                }
                return data;
            });
        });
    }

    /* Format a Date as a clock time using the user's 12h/24h preference. */
    function formatTime(date, options) {
        return date.toLocaleTimeString("en-US", Object.assign(
            { hour: "numeric", minute: "2-digit" }, prefs.time_format === "24h" ? { hourCycle: "h23" } : { hour12: true },
            options || {}
        ));
    }

    /* 45 min, 3 h, 1 h 15 min */
    function duration(minutes) {
        var m = Math.max(0, Math.round(minutes || 0)), h = Math.floor(m / 60);
        return (h ? h + " h" : "") + (h && m % 60 ? " " : "") + (m % 60 || !h ? m % 60 + " min" : "");
    }

    /* Minutes since midnight as a time: 5:30 PM or 17:30 */
    function clock(minutes) {
        var h = Math.floor(minutes / 60) % 24, m = String(Math.floor(minutes % 60)).padStart(2, "0");
        return prefs.time_format === "24h" ? String(h).padStart(2, "0") + ":" + m : ((h % 12) || 12) + ":" + m + (h < 12 ? " AM" : " PM");
    }

    window.SPText = {
        duration: duration,
        clock: clock,
        time: formatTime,
        date: function (date, options) { return date.toLocaleDateString("en-US", options); },
        /** "1 task", "3 tasks" (as timezones.count) */
        count: function (n, what) { return n.toLocaleString("en-US") + " " + what + (n === 1 ? "" : "s"); },
        number: function (n) { return Number(n).toLocaleString("en-US"); }
    };

    window.AppPrefs = { apply: apply, save: save, formatTime: formatTime };
    apply(prefs);
})();




