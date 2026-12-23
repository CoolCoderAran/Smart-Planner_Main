/* The "Keyboard shortcuts" window (partials/shortcuts.html). "?" opens and closes it on every signed-in page, and so
 * does any [data-shortcuts-open] button. Its content comes from guide.SHORTCUTS. */
(function () {
    "use strict";
    var dialog = document.getElementById("shortcuts");
    if (!dialog || !dialog.showModal) return;

    function isTyping(node) {
        return !!(node && node.closest && node.closest("input:not([type=checkbox]):not([type=radio]), textarea, select, [contenteditable]"));
    }
    /* The welcome steps, an editor, a confirmation or the tour is asking something: don't cover it. */
    function isBusy() {
        return document.body.classList.contains("driver-active") ||
            Array.prototype.some.call(document.querySelectorAll('[aria-modal="true"], dialog[open]'), function (n) { return n.getClientRects().length > 0; });
    }

    /* On window and in the capture phase, so that this runs before every page's own shortcuts: while the window is open,
     * "N" must not create an event behind it, and Esc must not close a second thing. (Esc itself is the browser's.) */
    window.addEventListener("keydown", function (e) {
        var isHotkey = e.key === "?" && !e.ctrlKey && !e.metaKey && !e.altKey && !e.repeat;
        if (dialog.open) {
            e.stopPropagation();
            if (isHotkey) { e.preventDefault(); dialog.close(); }
        } else if (isHotkey && !isTyping(e.target) && !isBusy()) {
            e.preventDefault();
            dialog.showModal();
        }
    }, true);

    document.getElementById("shortcutsClose").addEventListener("click", function () { dialog.close(); });
    dialog.addEventListener("click", function (e) {
        e.stopPropagation();                                    // not a click beside the Planner's open task
        if (e.target === dialog) dialog.close();                // the backdrop
    });
    document.addEventListener("click", function (e) { if (e.target.closest("[data-shortcuts-open]")) dialog.showModal(); });
})();
