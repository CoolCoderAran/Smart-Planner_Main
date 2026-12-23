/* One-question walk-in + sample-data lifecycle (Cycle 4).
 *
 *   window.SPOnboarding.open()/close()   the "What's your focus right now?" dialog
 *   window.SPSample.clear(statusEl?)     POST /api/onboarding/clear-sample, then reload
 *
 * Choosing a card posts to /api/onboarding/complete (saves study_mode, seeds the sample
 * semester server-side), flags the guided tour to start, and reloads so every server-rendered
 * panel shows the new data.
 */
(function () {
    "use strict";

    var $ = function (sel, root) { return (root || document).querySelector(sel); };
    var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };
    var ws = $("#workspace");
    if (!ws) return;

    function csrf() { var m = $('meta[name="csrf-token"]'); return m ? m.content : ""; }

    async function post(url, body) {
        var res;
        try {
            res = await fetch(url, {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrf(),
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "application/json"
                },
                body: JSON.stringify(body || {})
            });
        } catch (networkError) {
            // Never show the browser's raw "Failed to fetch" to a student.
            throw new Error("Couldn’t reach the server. Check your connection and try again.");
        }
        var data = {};
        try { data = await res.json(); } catch (e) { /* non-JSON error page */ }
        return { ok: res.ok, status: res.status, data: data };
    }

    function store(kind, key, value) {
        try {
            var area = kind === "session" ? window.sessionStorage : window.localStorage;
            if (value === undefined) return area.getItem(key);
            if (value === null) area.removeItem(key); else area.setItem(key, value);
        } catch (e) { /* private mode */ }
        return null;
    }

    /* ------------------------------------------------------------ modal */
    var overlay = $("#onboarding");
    if (overlay) {
        var dialog = $(".ob-dialog", overlay);
        var cards = $$(".ob-card", overlay);
        var statusEl = $("#obStatus");
        var skipBtn = $("#obSkip");
        var closeBtn = $("#obClose");
        var busy = false;
        var returnFocus = null;

        var required = function () { return overlay.getAttribute("data-required") === "true"; };

        var say = function (text, isError) {
            statusEl.textContent = text || "";
            statusEl.classList.toggle("is-error", !!isError);
        };

        var setBusy = function (on, activeCard) {
            busy = on;
            cards.forEach(function (c) {
                c.disabled = on;
                c.classList.toggle("is-busy", on && c === activeCard);
            });
            if (skipBtn) skipBtn.disabled = on;
            overlay.setAttribute("aria-busy", String(on));
        };

        var open = function () {
            returnFocus = document.activeElement;
            overlay.hidden = false;
            document.body.classList.add("ob-lock");
            ws.setAttribute("inert", "");           // the workspace is unreachable while asking
            var first = $(".ob-card.is-current", overlay) || cards[0];
            (first || dialog).focus();
        };

        var close = function () {
            if (required() || busy) return;         // the first answer can't be dismissed
            overlay.hidden = true;
            document.body.classList.remove("ob-lock");
            ws.removeAttribute("inert");
            say("");
            if (returnFocus && returnFocus.focus) returnFocus.focus();
        };

        var choose = async function (mode, card, skipSample) {
            if (busy) return;
            setBusy(true, card);
            say(required() ? "Setting up your week…" : "Saving…");
            try {
                var r = await post("/api/onboarding/complete", { study_mode: mode, skip_sample: !!skipSample, sample: "semester" });
                if (!r.ok || !r.data.success) {
                    throw new Error(r.data.error || "Something went wrong. Please try again.");
                }
                if (r.data.start_tour) store("session", "sp_start_tour", "1");
                say(required() ? "All set. Loading your plan…" : "Saved.");
                window.setTimeout(function () { window.location.reload(); }, 350);
            } catch (err) {
                setBusy(false);
                say(err && err.message ? err.message : "Couldn’t reach the server. Check your connection and try again.", true);
            }
        };

        cards.forEach(function (card) {
            card.addEventListener("click", function () { choose(card.getAttribute("data-study-mode"), card, false); });
        });
        if (skipBtn) skipBtn.addEventListener("click", function () { choose("balanced", null, true); });
        if (closeBtn) closeBtn.addEventListener("click", close);
        overlay.addEventListener("mousedown", function (e) { if (e.target === overlay) close(); });

        overlay.addEventListener("keydown", function (e) {
            if (e.key === "Escape") { close(); return; }
            if (e.key !== "Tab") return;
            // Keep keyboard focus inside the dialog.
            var focusable = $$("button:not([disabled]):not([hidden])", dialog);
            if (!focusable.length) { e.preventDefault(); return; }
            var first = focusable[0], last = focusable[focusable.length - 1];
            if (e.shiftKey && (document.activeElement === first || document.activeElement === dialog)) { e.preventDefault(); last.focus(); }
            else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
        });

        var changeFocus = $("#changeFocus");
        if (changeFocus) changeFocus.addEventListener("click", open);

        window.SPOnboarding = { open: open, close: close };
        if (required()) open();                      // first visit: ask right away
    }

    /* ------------------------------------------------------ sample data */
    var bar = $("#sampleBar");

    /* Clears the student's sample rows (never their own), then reloads. Resolves to true on success. */
    async function clearSample(statusNode) {
        var say = function (text, isError) {
            if (!statusNode) return;
            statusNode.textContent = text;
            statusNode.classList.toggle("is-error", !!isError);
        };
        say("Clearing…", false);
        try {
            var r = await post("/api/onboarding/clear-sample");
            if (!r.ok || !r.data.success) throw new Error(r.data.error || "We couldn’t clear the sample data. Please try again.");
            store("session", "sp_sample_dismissed", null);
            say("Sample data cleared. Starting fresh…", false);
            window.setTimeout(function () { window.location.reload(); }, 450);
            return true;
        } catch (err) {
            say(err && err.message ? err.message : "Couldn’t reach the server. Please try again.", true);
            return false;
        }
    }
    window.SPSample = { clear: clearSample };

    if (bar) {
        if (store("session", "sp_sample_dismissed") === "1") bar.hidden = true;
        var clearBtn = $("#sampleClear"), dismiss = $("#sampleDismiss"), sampleStatus = $("#sampleStatus");
        clearBtn.addEventListener("click", async function () {
            clearBtn.disabled = true;
            var ok = await clearSample(sampleStatus);
            if (!ok) clearBtn.disabled = false;
        });
        dismiss.addEventListener("click", function () {
            bar.hidden = true;
            store("session", "sp_sample_dismissed", "1");
        });
    }
})();


