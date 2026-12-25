/* "Try Live Demo": sends the browser's time zone along, so that the sample week starts today, and says that something is
 * happening, because filling the demo takes a moment. Without this file the button works all the same. */
(function () {
    "use strict";
    document.querySelectorAll("form[data-demo]").forEach(function (form) {
        var button = form.querySelector("button"), label = button.querySelector("span"), text = label.textContent;
        try { form.elements.timezone.value = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { /* UTC then */ }
        form.addEventListener("submit", function () {
            button.disabled = true;             // a second click would start a second demo
            label.textContent = "Getting your demo ready…";
        });
        window.addEventListener("pageshow", function (event) {
            if (event.persisted) { button.disabled = false; label.textContent = text; }        // the back button brought this page back
        });
    });
})();
