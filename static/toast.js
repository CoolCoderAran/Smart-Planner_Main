/* Short messages at the bottom of the signed-in pages (styles in shell.css).
 *   SPToast.show("Deleted “Essay”.", { undo: takeItBack })        an Undo button; Ctrl+Z / ⌘Z presses the newest one
 *   SPToast.show("…", { label: "Show", run: fn })                 any other single action
 *   SPToast.error("…", { label: "Try again", run: again })
 * They last 5 seconds (errors 8), and longer while the mouse or the keyboard focus is on them: nobody has to race.
 *
 * And on all of these pages: whoever logs out in one tab, or out and in again, has other tabs open that can't do anything any
 * more. The first refusal there says so once, with a button that helps. */
(function () {
    "use strict";
    var region = document.getElementById("toastRegion"), open = [], MOST = 3;
    if (!region) {
        region = document.createElement("div");
        region.id = "toastRegion";
        region.className = "toast-region";
        region.setAttribute("role", "status");
        region.setAttribute("aria-live", "polite");
        document.body.appendChild(region);
    }

    function show(text, opts) {
        opts = opts || {};
        var node = document.createElement("div"), words = document.createElement("span"), timer = null, cameFrom = null;
        var run = opts.undo || opts.run, seconds = opts.seconds || (opts.kind === "error" ? 8 : 5);
        node.className = "toast" + (opts.kind ? " " + opts.kind : "");
        words.className = "toast-text";
        words.textContent = text;
        node.appendChild(words);
        var toast = { undo: !!opts.undo, close: close, press: function () { close(); run(); } };
        if (run) {
            var button = document.createElement("button");
            button.type = "button";
            button.className = "toast-action";
            button.textContent = opts.undo ? "Undo" : opts.label;
            button.addEventListener("click", function (e) { e.stopPropagation(); toast.press(); });      // no click beside an open drawer
            node.appendChild(button);
        }
        function stay() { clearTimeout(timer); }
        function wait() { stay(); if (seconds < Infinity) timer = setTimeout(close, seconds * 1000); }
        function close() {
            if (open.indexOf(toast) < 0) return;
            open.splice(open.indexOf(toast), 1);
            stay();
            if (node.contains(document.activeElement)) {            // the focus goes back to where it came from
                var back = cameFrom && cameFrom.isConnected ? cameFrom : document.getElementById("plList") || document.getElementById("main");
                if (back) { if (back.tabIndex < 0) back.setAttribute("tabindex", "-1"); back.focus({ preventScroll: true }); }
            }
            node.classList.add("leaving");
            setTimeout(function () { node.remove(); }, 250);
        }
        node.addEventListener("mouseenter", stay);
        node.addEventListener("mouseleave", function () { if (!node.contains(document.activeElement)) wait(); });
        node.addEventListener("focusin", function (e) { if (!node.contains(e.relatedTarget)) cameFrom = e.relatedTarget; stay(); });
        node.addEventListener("focusout", function (e) { if (!node.contains(e.relatedTarget)) wait(); });

        open.push(toast);
        if (open.length > MOST) open[0].close();
        region.appendChild(node);
        wait();
        return toast;
    }

    document.addEventListener("keydown", function (e) {
        if (!(e.ctrlKey || e.metaKey) || e.shiftKey || e.altKey || e.key.toLowerCase() !== "z") return;
        if (e.target.closest && e.target.closest("input:not([type=checkbox]):not([type=radio]), textarea, select, [contenteditable]")) return;
        var newest = open.filter(function (t) { return t.undo; }).pop();
        if (newest) { e.preventDefault(); newest.press(); }
    });

    /* A Rebalance or Rescue that has just been saved. Undoing it is refused if some of its blocks were moved by hand since:
       the history of Syllabix AI asks what to keep then. `restored` runs when everything is back. */
    function applied(text, revisionId, restored) {
        return show(text, revisionId ? { undo: async function () {
            var res = null, data = {};
            try {
                res = await fetch("/api/intelligence/revisions/" + revisionId + "/undo", {
                    method: "POST", credentials: "same-origin", body: "{}",
                    headers: { "Content-Type": "application/json", "Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
                               "X-CSRF-Token": (document.querySelector('meta[name="csrf-token"]') || {}).content || "" }
                });
                data = await res.json();
            } catch (e) { /* no connection, or an error page instead of an answer */ }
            if (res && res.ok) restored();
            else show("Couldn’t undo that: " + (data.error || "the server can’t be reached."), {
                kind: "error", label: "Open History", run: function () { window.location.href = "/ai#history"; } });
        } } : {});
    }

    var plain = window.fetch, said = false;
    if (plain) window.fetch = function () {
        return plain.apply(window, arguments).then(function (res) {
            if (!said && res.headers && res.headers.get("X-Page-Outdated")) {
                said = true;
                show("You’ve logged out or in again since you opened this page. Reload it to go on.", {
                    kind: "error", seconds: Infinity, label: "Reload", run: function () { window.location.reload(); } });
            }
            return res;
        });
    };

    window.SPToast = {
        show: show,
        applied: applied,
        error: function (text, opts) { return show(text, Object.assign({ kind: "error" }, opts)); }
    };
})();
