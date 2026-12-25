/* The "Feedback / Report a bug" window (partials/feedback.html). It sends the message and the path of the page, without
 * anything after a ? or #; the server keeps only the pattern of that path. What was typed stays until it has been sent. */
(function () {
    "use strict";
    var dialog = document.getElementById("feedback");
    if (!dialog || !dialog.showModal) return;
    var form = document.getElementById("feedbackForm"), message = document.getElementById("feedbackMessage");
    var error = document.getElementById("feedbackError"), send = document.getElementById("feedbackSend");
    document.getElementById("feedbackPage").textContent = window.location.pathname;

    function say(text) {
        error.textContent = text;
        if (text) message.setAttribute("aria-invalid", "true"); else message.removeAttribute("aria-invalid");
    }
    document.addEventListener("click", function (e) {
        if (!e.target.closest("[data-feedback-open]")) return;
        say("");
        dialog.showModal();
    });
    ["feedbackClose", "feedbackCancel"].forEach(function (id) { document.getElementById(id).addEventListener("click", function () { dialog.close(); }); });
    dialog.addEventListener("click", function (e) {
        e.stopPropagation();                                    // not a click beside the Planner's open task
        if (e.target === dialog) dialog.close();                // the backdrop
    });
    window.addEventListener("keydown", function (e) {           // before the shortcuts of the page behind it
        if (!dialog.open) return;
        e.stopPropagation();
        if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); form.requestSubmit(); }
    }, true);

    form.addEventListener("submit", async function (e) {
        e.preventDefault();
        if (send.disabled) return;
        if (!message.value.trim()) { say("Write a few words first."); message.focus(); return; }
        say("");
        send.disabled = true;
        var res = null, data = {};
        try {
            res = await fetch("/api/feedback", {
                method: "POST", credentials: "same-origin",
                headers: { "Content-Type": "application/json", "Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
                           "X-CSRF-Token": (document.querySelector('meta[name="csrf-token"]') || {}).content || "" },
                body: JSON.stringify({ message: message.value, kind: form.elements.kind.value, route: window.location.pathname })
            });
            data = await res.json();
        } catch (err) { /* no connection, or an error page instead of an answer */ }
        send.disabled = false;
        if (res && res.ok) {
            form.reset();
            dialog.close();
            window.SPToast.show(data.message, { kind: "success" });
        } else say(data.error || "Couldn’t send it. Check your connection and try again.");
    });
})();
