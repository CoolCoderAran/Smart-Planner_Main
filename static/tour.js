/* 3-step spotlight tour (Driver.js, vendored in static/vendor/driver).
 *
 *   window.SPTour.start()     replay the tour (also bound to the ? button in the header)
 *
 * Auto-starts once right after the first onboarding answer (flagged in sessionStorage by
 * onboarding.js). The look comes entirely from static/tour.css and the theme tokens.
 */
(function () {
    "use strict";

    var ws = document.getElementById("workspace");
    if (!ws) return;
    var factory = window.driver && window.driver.js && window.driver.js.driver;

    var active = null;

    var hasSample = function () { return ws.getAttribute("data-has-sample") === "true"; };
    var reducedMotion = function () {
        return (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) ||
            document.documentElement.getAttribute("data-reduce-motion") === "true";
    };
    // The overlay is an SVG whose fill we hand over as a colour; reuse the theme's scrim.
    var scrimColour = function () {
        var value = getComputedStyle(document.documentElement).getPropertyValue("--scrim").trim();
        return value || "rgba(0, 0, 0, 0.6)";
    };

    function buildSteps() {
        return [
            {
                element: "#dictation",
                popover: {
                    title: "Capture anything, hands-free",
                    description: "Type a task the way you’d say it, like “Lab report fri 5pm #bio 45m”, and it lands in your planner " +
                        "with its day, time, course and length. Or press the microphone and say it.",
                    side: "bottom", align: "center"
                }
            },
            {
                element: "#schedule",
                popover: {
                    title: "Your adaptive schedule",
                    description: "See overlapping blocks side by side, jump between the next 7 days with the tabs, " +
                        "and use Rebalance Week to let Syllabix Intelligence fix a crowded week in one click.",
                    side: "top", align: "start"
                }
            },
            {
                element: "#inspector",
                popover: {
                    title: "Syllabix Intelligence context",
                    description: "Tell Syllabix how much energy you have today, and your day follows. Below it: your deadline " +
                        "pressure, pacing advice and focus velocity, all built from your real tasks, events and focus sessions.",
                    side: "left", align: "start",
                    doneBtnText: "Keep exploring"
                },
                onHighlightStarted: function () {
                    if (window.SPWorkspace) window.SPWorkspace.openInspector();
                },
                // The inspector column animates open; re-measure once it has settled.
                onHighlighted: function () {
                    window.setTimeout(function () { if (active) active.refresh(); }, 340);
                }
            }
        ];
    }

    /* Final step: offer "Clear sample data & start fresh" next to "Keep exploring". */
    function decoratePopover(popover, opts) {
        popover.wrapper.setAttribute("role", "dialog");
        popover.wrapper.setAttribute("aria-label", "Syllabix tour");
        var total = opts.config.steps.length;
        if (opts.state.activeIndex !== total - 1 || !hasSample()) return;
        if (popover.wrapper.querySelector(".sp-tour-cta")) return;

        var cta = document.createElement("div");
        cta.className = "sp-tour-cta";
        var button = document.createElement("button");
        button.type = "button";
        button.className = "sp-tour-clear";
        button.textContent = "Clear sample data & start fresh";
        var note = document.createElement("p");
        note.className = "sp-tour-note";
        note.setAttribute("role", "status");
        note.setAttribute("aria-live", "polite");
        button.addEventListener("click", async function () {
            button.disabled = true;
            var ok = window.SPSample ? await window.SPSample.clear(note) : false;
            if (ok === false) {
                button.disabled = false;
                note.classList.add("is-error");
            }
        });
        cta.appendChild(button);
        cta.appendChild(note);
        popover.wrapper.appendChild(cta);
    }

    function start() {
        if (!factory) { if (window.console) console.warn("Driver.js did not load; tour unavailable."); return false; }
        if (active) return false;
        var onboarding = document.getElementById("onboarding");
        if (onboarding && !onboarding.hidden && onboarding.getAttribute("data-required") === "true") return false;

        var inspectorWasOpen = window.SPWorkspace ? window.SPWorkspace.isInspectorOpen() : true;
        var steps = buildSteps();
        active = factory({
            steps: steps,
            showProgress: true,
            progressText: "{{current}} of {{total}}",
            nextBtnText: "Next",
            prevBtnText: "Back",
            doneBtnText: "Keep exploring",
            closeBtnLabel: "Close tour",
            popoverClass: "sp-tour",
            overlayColor: scrimColour(),
            overlayOpacity: 1,
            stagePadding: 8,
            stageRadius: 12,
            animate: !reducedMotion(),
            smoothScroll: !reducedMotion(),
            allowClose: true,
            onPopoverRender: decoratePopover,
            onDestroyed: function () {
                active = null;
                // Put the drawer back the way the student had it.
                if (!inspectorWasOpen && window.SPWorkspace) window.SPWorkspace.closeInspector();
            }
        });
        active.drive();
        return true;
    }

    window.SPTour = { start: start };

    var button = document.getElementById("tourBtn");
    if (button) button.addEventListener("click", start);

    // Right after the first onboarding answer the page reloads; begin the tour once it settles.
    var pending = null;
    try { pending = window.sessionStorage.getItem("sp_start_tour"); } catch (e) { /* private mode */ }
    if (pending === "1") {
        try { window.sessionStorage.removeItem("sp_start_tour"); } catch (e) { /* ignore */ }
        window.setTimeout(start, 500);
    }
})();


