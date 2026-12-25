/* The Weekly Reset without loading the page again: a task that is moved or archived is gone at once and can be brought back
 * (toast.js). Without this script the same buttons send the form. */
(function () {
    "use strict";
    var box = document.getElementById("resetOpen");
    if (!box) return;

    function request(method, body) {
        return fetch("/weekly-reset", {
            method: method, credentials: "same-origin", body: body && JSON.stringify(body),
            headers: { "Content-Type": "application/json", "Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
                       "X-CSRF-Token": (document.querySelector('meta[name="csrf-token"]') || {}).content || "" }
        });
    }
    /* What is open now, as the server draws it. */
    async function refresh() {
        try {
            var res = await request("GET");
            var fresh = res.ok && new DOMParser().parseFromString(await res.text(), "text/html").getElementById("resetOpen");
            if (!fresh) return;
            var held = box.contains(document.activeElement);
            box.replaceChildren.apply(box, Array.from(document.importNode(fresh, true).childNodes));
            if (held) (box.querySelector(".rs-open button") || box).focus({ preventScroll: true });
        } catch (e) { /* no connection: what is shown is right anyway */ }
    }

    box.addEventListener("submit", async function (e) {
        var button = e.submitter;
        if (!button || !button.name) return;
        e.preventDefault();
        var all = button.value === "all", rows = Array.from(box.querySelectorAll(".rs-open li")).filter(function (row) {
            return !row.hidden && (all || row.dataset.task === button.value);
        });
        var next = !all && (rows[0].nextElementSibling || rows[0].previousElementSibling), body = {};
        body[button.name] = all ? "all" : [Number(button.value)];
        rows.forEach(function (row) { row.hidden = true; });
        (next && !next.hidden ? next.querySelector('[name="' + button.name + '"]') : box).focus({ preventScroll: true });
        var res = null, data = {};
        try { res = await request("POST", body); data = await res.json(); } catch (err) { /* no connection, or an error page */ }
        if (res && res.ok) {
            window.SPToast.applied(data.summary + ".", data.revision_id, refresh);
            refresh();
        } else {
            rows.forEach(function (row) { row.hidden = false; });
            window.SPToast.error("Couldn’t save that: " + (data.error || "check your connection and try again."));
        }
    });
})();
