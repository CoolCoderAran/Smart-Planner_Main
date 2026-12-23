/* /docs: the search box filters the entries on the page, and the copy buttons copy an example. */
(function () {
    "use strict";
    var root = document.getElementById("docs"), search = document.getElementById("docSearch"), status = document.getElementById("docStatus");
    var sections = Array.prototype.map.call(root.querySelectorAll(".doc-section"), function (node) {
        var about = node.querySelector("h2").textContent + " " + (node.dataset.keywords || "");
        return { node: node, entries: Array.prototype.map.call(node.querySelectorAll("[data-doc]"), function (entry) {
            return { node: entry, text: (about + " " + entry.textContent + " " + (entry.dataset.keywords || "")).toLowerCase() };
        }) };
    });

    function filter() {
        var words = search.value.toLowerCase().split(/\s+/).filter(Boolean), found = 0;
        sections.forEach(function (section) {
            var shown = 0;
            section.entries.forEach(function (entry) {
                entry.node.hidden = !words.every(function (word) { return entry.text.indexOf(word) >= 0; });
                if (!entry.node.hidden) shown++;
            });
            section.node.hidden = !shown;
            found += shown;
        });
        root.classList.toggle("is-searching", words.length > 0);
        status.textContent = !words.length ? "" : found ? found + (found === 1 ? " result" : " results")
            : "Nothing matches “" + search.value.trim() + "”. Try a shorter word.";
    }
    search.addEventListener("input", filter);
    search.addEventListener("keydown", function (e) { if (e.key === "Escape") { search.value = ""; filter(); } });
    document.addEventListener("keydown", function (e) {
        if (e.key !== "/" || e.ctrlKey || e.metaKey || e.target.closest("input, textarea, select")) return;
        e.preventDefault();
        search.focus();
    });

    root.addEventListener("click", async function (e) {
        var button = e.target.closest("[data-copy]");
        if (!button) return;
        try {
            await navigator.clipboard.writeText(button.dataset.copy);
            status.textContent = "Copied. Paste it into the Planner’s bar.";
            button.classList.add("is-done");
            window.setTimeout(function () { button.classList.remove("is-done"); }, 1500);
        } catch (err) {
            status.textContent = "Your browser didn’t allow copying. Select the text instead.";
        }
    });
})();
