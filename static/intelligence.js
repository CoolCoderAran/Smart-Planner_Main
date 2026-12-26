// ==========================================
// THE PANEL BESIDE THE CHAT: plans to choose from, the syllabus import, and the history with undo and restore.
// Depends on ai.js (postJson, getJson, TEXT, dayText, dueText). All dynamic text uses textContent.
// ==========================================

(function () {
    const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
    let lastPlan = null;
    // The student's profile timezone (from the server), so plan times match the calendar
    // even when this browser is set to a different zone.
    let profileTz = document.body?.dataset.timezone || null;
    let lastIngest = null;

    function el(tag, attrs = {}, ...children) {
        const node = document.createElement(tag);
        Object.entries(attrs).forEach(([k, v]) => {
            if (k === "class") node.className = v;
            else if (k === "text") node.textContent = v;
            else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
            else if (v !== undefined && v !== null && v !== false) node.setAttribute(k, v === true ? "" : v);
        });
        children.flat().forEach(c => {
            if (c === null || c === undefined || c === false) return;
            node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
        });
        return node;
    }

    function notice(container, message, kind = "info") {
        container.replaceChildren(el("div", { class: `intel-notice ${kind}`, text: message }));
    }

    function fmtTime(iso) {
        const d = new Date(iso), zone = profileTz ? { timeZone: profileTz } : {};
        return `${TEXT.date(d, { weekday: "short", month: "short", day: "numeric", ...zone })}, ${TEXT.time(d, zone)}`;
    }

    function pct(x) { return `${Math.round((x || 0) * 100)}%`; }

    // --------------------------------------------------------------
    // Tabs
    // --------------------------------------------------------------
    function initTabs() {
        document.querySelectorAll(".intel-tab").forEach(tab => {
            tab.addEventListener("click", () => {
                document.querySelectorAll(".intel-tab").forEach(t => {
                    t.classList.toggle("active", t === tab);
                    t.setAttribute("aria-selected", t === tab ? "true" : "false");
                });
                document.querySelectorAll(".intel-panel").forEach(p => {
                    p.hidden = p.dataset.panel !== tab.dataset.tab;
                });
                if (tab.dataset.tab === "history") refreshRevisions();
                if (tab.dataset.tab === "rebalance") loadPreferences();
            });
        });
        const openLinked = () => { if (["#history", "#syllabus"].includes(window.location.hash)) document.getElementById(window.location.hash.slice(1)).click(); };       // from a message or another page
        openLinked();
        window.addEventListener("hashchange", openLinked);
    }

    // --------------------------------------------------------------
    // Preferences + calendars
    // --------------------------------------------------------------
    let prefsLoaded = false;

    async function loadPreferences(force = false) {
        if (prefsLoaded && !force) return;
        const form = document.getElementById("prefsForm");
        if (!form) return;
        try {
            const data = await getJson("/api/intelligence/preferences");
            const p = data.preferences;
            ["work_start", "work_end", "peak_start", "peak_end", "buffer_minutes", "block_minutes",
             "max_daily_minutes", "horizon_days"].forEach(k => { form.elements[k].value = p[k]; });
            form.elements.semester_start_date.value = p.semester_start_date || "";
            const ingestStart = document.getElementById("ingestSemesterStart");
            if (ingestStart && !ingestStart.value) ingestStart.value = p.semester_start_date || "";

            const days = new Set(String(p.work_days).split(",").map(Number));
            const fs = document.getElementById("workDays");
            fs.querySelectorAll("label").forEach(n => n.remove());
            WEEKDAYS.forEach((name, i) => {
                fs.appendChild(el("label", { class: "weekday" },
                    el("input", { type: "checkbox", name: "work_days", value: String(i), checked: days.has(i) }), name));
            });

            const v = data.velocity;
            document.getElementById("velocityNote").textContent = !v.samples ? "After some focus sessions, plans use the time you really need for a task."
                : Math.abs(v.ratio - 1) < 0.05 ? `Your tasks take about as long as you say (${TEXT.count(v.samples, "finished task")}).`
                : `Your tasks take ${Math.round(v.ratio * 10) / 10} times as long as you say (${TEXT.count(v.samples, "finished task")}). Plans allow for that.`;
            prefsLoaded = true;
        } catch (e) {
            notice(document.getElementById("rebalanceResult"), e.message, "error");
        }
        loadCalendars();
    }

    async function loadCalendars() {
        const box = document.getElementById("calendarList");
        if (!box) return;
        try {
            const { calendars } = await getJson("/api/intelligence/calendars");
            box.replaceChildren();
            if (!calendars.length) return;
            box.appendChild(el("p", { class: "intel-note", text: "Plan around these calendars (the same switches as on the Calendar page):" }));
            calendars.forEach(c => {
                const cb = el("input", { type: "checkbox", checked: !c.is_hidden });
                cb.addEventListener("change", async () => {
                    try {
                        await postJson(`/api/intelligence/calendars/${c.id}`, { is_hidden: !cb.checked });
                    } catch (e) {
                        cb.checked = !cb.checked;
                        window.SPToast.error(e.message);
                    }
                });
                box.appendChild(el("label", { class: "calendar-toggle" }, cb, c.name || c.provider));
            });
        } catch (e) { /* non-critical */ }
    }

    window.savePreferences = async function (event) {
        event.preventDefault();
        const form = event.target;
        const payload = {};
        ["work_start", "work_end", "peak_start", "peak_end", "buffer_minutes", "block_minutes",
         "max_daily_minutes", "horizon_days", "semester_start_date"].forEach(k => { payload[k] = form.elements[k].value; });
        payload.work_days = [...form.querySelectorAll('input[name="work_days"]:checked')].map(i => Number(i.value));
        try {
            await postJson("/api/intelligence/preferences", payload);
            notice(document.getElementById("rebalanceResult"), "Saved. The next plan uses them.", "success");
        } catch (e) {
            notice(document.getElementById("rebalanceResult"), e.message, "error");
        }
    };

    // --------------------------------------------------------------
    // Rebalance
    // --------------------------------------------------------------
    window.runRebalance = async function () {
        const btn = document.getElementById("rebalanceBtn");
        const out = document.getElementById("rebalanceResult");
        btn.disabled = true;
        notice(out, "Trying out plans…");
        try {
            const plan = await postJson("/api/intelligence/rebalance", {});
            lastPlan = plan;
            if (plan.timezone) profileTz = plan.timezone;
            renderPlan(plan);
        } catch (e) {
            notice(out, e.message, "error");
        } finally {
            btn.disabled = false;
        }
    };

    /** Why a study block is where it is (backend/trust.py), in one line. */
    function whyLine(why) {
        const line = el("span", { class: `why why-${why.kind}`, title: `Why here? ${why.facts.join(" · ")}` });
        line.innerHTML = `<svg class="ic" aria-hidden="true"><use href="#i-${why.icon}"/></svg>`;
        line.appendChild(el("span", { text: why.text }));
        return line;
    }

    function renderPlan(plan) {
        const out = document.getElementById("rebalanceResult");
        out.replaceChildren();
        if (plan.empty) {
            notice(out, plan.message);
            return;
        }
        out.appendChild(el("p", { class: "intel-note", text: `${TEXT.count(plan.task_count, "open task")}, planned for the next ${TEXT.count(plan.preferences.horizon_days, "day")}.` }));
        if (plan.pace) out.appendChild(el("p", { class: "intel-note", text: plan.pace }));
        plan.warnings.forEach(w => out.appendChild(el("div", { class: "intel-notice warn", text: w })));
        renderRules(out, plan.rules_at_work);

        plan.options.forEach((opt, idx) => {
            const card = el("div", { class: `plan-option${idx === 0 ? " best" : ""}` });
            card.appendChild(el("div", { class: "plan-head" }, el("strong", { text: opt.label })));
            card.appendChild(el("p", { class: "intel-note", text: opt.description }));
            if (opt.equivalent_to && opt.equivalent_to.length) {
                card.appendChild(el("p", { class: "intel-note", text: `${opt.equivalent_to.map(name => `“${name}”`).join(" and ")} would be the same plan.` }));
            }
            const summary = facts(
                TEXT.count(opt.blocks.length, "study block"), opt.late_blocks && `${opt.late_blocks} after the deadline`,
                opt.moved_near_blocks && `moves ${TEXT.count(opt.moved_near_blocks, "block")} in the next 48 hours`,
                opt.unscheduled.length && `${TEXT.count(opt.unscheduled.length, "task")} without enough time`);
            summary.classList.add("plan-facts");
            card.appendChild(summary);

            card.appendChild(renderDayMetrics(opt.day_metrics));
            card.appendChild(el("details", { class: "plan-rating" }, el("summary", { text: "How good is it?" }), el("div", { class: "components" },
                [["deadline", "In time"], ["prereq", "In the right order"], ["peak", "In your best hours"], ["balance", "Even days"],
                 ["churn", "Few changes"], ["earliness", "Time to spare"], ["calibration", "Realistic"]].map(([key, label]) =>
                    el("span", { class: "component" }, el("span", { text: label }), el("b", { text: pct(opt.components[key]) }))))));

            const list = el("ol", { class: "plan-blocks" });
            opt.blocks.slice(0, 12).forEach(b => list.appendChild(el("li", {},
                el("span", { text: fmtTime(b.start) }),
                ` ${b.title}${b.chunk_count > 1 ? ` (${b.chunk_index}/${b.chunk_count})` : ""}`,
                b.why ? whyLine(b.why) : null)));
            if (opt.blocks.length > 12) list.appendChild(el("li", { class: "more", text: `+${opt.blocks.length - 12} more` }));
            card.appendChild(list);

            card.appendChild(el("button", {
                type: "button", class: `glass-btn ${idx === 0 ? "primary" : ""} full-width`,
                text: "Use this plan", "aria-label": `Use this plan: ${opt.label}`, onclick: () => applyPlan(opt.key),
            }));
            out.appendChild(card);
        });
    }

    /** What the student's own rules did: which kept how many tasks away from times they rule out. */
    function renderRules(out, rules) {
        if (!rules.length) return;
        out.appendChild(el("div", { class: "intel-notice rule-trace" }, el("strong", { text: "Your rules at work" }),
            rules.map(r => el("p", { class: "intel-note", text: `“${r.words}” kept ${r.tasks.length > 1 ? `${r.tasks.length} tasks` : `“${r.tasks[0]}”`} out of those times.` }))));
    }

    /** The height of a bar is how full the day is, its color how little time there is between the work of that day and its deadlines. */
    function renderDayMetrics(days) {
        const name = d => TEXT.date(new Date(`${d.date}T12:00:00Z`), { weekday: "short", day: "numeric", timeZone: "UTC" }).replace(/^(\d+) (.*)$/, "$2 $1");       // "Sat 26"
        const spare = { high: ", little time to spare before a deadline", medium: ", some time to spare before a deadline" };
        const wrap = el("div", { class: "day-metrics", role: "img",
            "aria-label": "How full each day gets. " + days.map(d => `${name(d)}: ${TEXT.duration(d.scheduled_minutes)} of study${spare[d.risk_level] || ""}`).join(". ") });
        days.forEach(d => {
            const height = Math.min(100, Math.round((d.load_ratio || 0) * 100));
            wrap.appendChild(el("div", {
                class: `day risk-${d.risk_level}`,
                title: `${name(d)}: ${TEXT.duration(d.scheduled_minutes)} of study${spare[d.risk_level] || ""}`,
            },
                el("div", { class: "bar" }, el("span", { style: `height:${height}%` })),
                el("small", { text: name(d)[0] })));
        });
        // The numbers are tooltips: without a mouse, the days that matter have to be written out.
        const at = level => days.filter(d => d.risk_level === level), worst = at("high").length ? at("high") : at("medium");
        const more = worst.length > 4 ? ` and ${worst.length - 4} more` : "";
        return el("div", {}, wrap, el("p", { class: "intel-note", text: worst.length
            ? `${worst[0].risk_level === "high" ? "Little" : "Some"} time to spare before a deadline: ${worst.slice(0, 4).map(name).join(", ")}${more}` : "Every deadline is far enough away." }));
    }

    async function applyPlan(optionKey) {
        const out = document.getElementById("rebalanceResult");
        if (!lastPlan) return;
        try {
            const res = await postJson("/api/intelligence/rebalance/apply", { proposal_id: lastPlan.proposal_id, option: optionKey });
            lastPlan = null;
            notice(out, `${res.summary}. You can undo this under History.`, "success");
            window.SPToast.applied(`${res.summary}.`, res.revision_id, () => { notice(out, "Your schedule is as it was before."); refreshRevisions(); });
            refreshRevisions();
        } catch (e) {
            notice(out, e.message, e.code === "PLAN_STALE" ? "warn" : "error");
        }
    }

    // --------------------------------------------------------------
    // Syllabus ingest
    // --------------------------------------------------------------
    window.runIngest = async function (event) {
        event.preventDefault();
        const form = event.target;
        const out = document.getElementById("ingestResult");
        const btn = document.getElementById("ingestBtn");
        const body = new FormData(form);
        const file = form.elements.file.files[0];
        if (!file) body.delete("file");
        if (!file && !String(body.get("text") || "").trim()) {
            notice(out, "Choose a PDF or paste the syllabus text.", "warn");
            return;
        }
        btn.disabled = true;
        notice(out, file ? "Reading your PDF…" : "Reading…");
        try {
            const res = await fetch("/api/intelligence/ingest", {
                method: "POST",
                headers: { "X-CSRF-Token": getCsrfToken(), "X-Requested-With": "XMLHttpRequest" },
                body,
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                if (data.code === "AI_NOT_CONFIGURED") setAiConfigured(false);
                throw new Error(data.error || "That didn’t work. Please try again.");
            }
            lastIngest = data;
            renderIngest(data);
        } catch (e) {
            notice(out, e.message, "error");
        } finally {
            btn.disabled = false;
        }
    };

    function renderIngest(data) {
        const out = document.getElementById("ingestResult");
        out.replaceChildren();
        out.appendChild(el("h4", { text: data.course_name || "What’s in it" }));
        if (!data.items.length) {
            out.appendChild(el("p", { class: "intel-notice", text: "No assignments or exams were found in it." }));
            return;
        }
        (data.warnings || []).forEach(w => out.appendChild(el("div", { class: "intel-notice warn", text: w })));

        const byRef = Object.fromEntries(data.items.map(i => [i.ref, i]));
        const over = data.items.filter(i => i.is_over).length;
        if (over) out.appendChild(el("p", { class: "intel-note", text: `${over === data.items.length ? "All" : over} of these are over already. Tick the ones that are still open.` }));
        const list = el("div", { class: "ingest-items" });
        data.items.forEach(item => {
            const deps = item.depends_on.map(r => byRef[r]?.title || r).join(", ");
            list.appendChild(el("label", { class: "ingest-item" },
                el("input", { type: "checkbox", value: item.ref, checked: !item.is_over }),
                el("div", {},
                    el("strong", { text: item.title }),
                    facts(item.kind[0].toUpperCase() + item.kind.slice(1),
                          (item.due_date ? `${item.is_over ? "was " : ""}due ${dueText(item.due_date, item.due_time)}` : "no date") + (item.due_expression ? ` (“${item.due_expression}”)` : ""),
                          `about ${TEXT.duration(item.estimated_minutes)}`, item.subtasks.length && TEXT.count(item.subtasks.length, "step")),
                    deps ? el("p", { class: "intel-note deps", text: `After: ${deps}` }) : null)));
        });
        out.appendChild(list);
        out.appendChild(el("button", {
            type: "button", class: "glass-btn primary full-width", text: "Add to my planner",
            onclick: applyIngest,
        }));
    }

    async function applyIngest() {
        const out = document.getElementById("ingestResult");
        if (!lastIngest) return;
        const refs = [...out.querySelectorAll(".ingest-item input:checked")].map(i => i.value);
        if (!refs.length) {
            window.SPToast.show("Tick at least one of them.");
            return;
        }
        try {
            const res = await postJson("/api/intelligence/ingest/apply", { proposal_id: lastIngest.proposal_id, refs });
            lastIngest = null;
            notice(out, `${res.summary}. Rebalance finds study time for them.`, "success");
            window.SPToast.applied(`${res.summary}.`, res.revision_id, () => { notice(out, "They are out of your Planner again."); refreshRevisions(); });
            refreshRevisions();
        } catch (e) {
            notice(out, e.message, "error");
        }
    }

    // --------------------------------------------------------------
    // Revisions / undo with conflict resolution
    // --------------------------------------------------------------
    async function refreshRevisions() {
        const box = document.getElementById("revisionList");
        if (!box) return;
        try {
            const { revisions } = await getJson("/api/intelligence/revisions");
            box.replaceChildren();
            if (!revisions.length) {
                notice(box, "Nothing yet.");
                return;
            }
            revisions.forEach(rev => {
                const what = { task: "task", event: "study block" }, done = { create: "added", update: "changed", delete: "removed" };
                const status = { undone: "Undone", partially_undone: "Partly undone" }[rev.status];
                const changes = rev.changes.map(c => `${TEXT.count(c.n, what[c.entity_type])} ${done[c.action]}`);
                if (rev.linked_blocks && status) changes.push(`${TEXT.count(rev.linked_blocks, "study block")} went with them`);
                const row = el("div", { class: `revision status-${rev.status}` },
                    el("div", { class: "plan-head" }, el("strong", { text: rev.summary || "A change" }), status ? el("span", { class: "badge", text: status }) : null),
                    el("p", { class: "intel-note", text: [fmtTime(rev.created_at), changes.join(", ")].filter(Boolean).join(" · ") }));
                const actions = el("div", { class: "revision-actions" });
                if (rev.status !== "undone") {
                    actions.appendChild(el("button", { type: "button", class: "glass-btn", text: "Undo",
                        onclick: () => revert(rev.id, "undo", row) }));
                }
                if (rev.status !== "applied") {
                    actions.appendChild(el("button", { type: "button", class: "glass-btn", text: "Do it again",
                        onclick: () => revert(rev.id, "restore", row) }));
                }
                row.appendChild(actions);
                box.appendChild(row);
            });
        } catch (e) {
            notice(box, e.message, "error");
        }
    }
    window.refreshRevisions = refreshRevisions;

    async function revert(revisionId, direction, row, resolutions = {}) {
        try {
            const res = await postJson(`/api/intelligence/revisions/${revisionId}/${direction}`, { resolutions });
            await refreshRevisions();
            document.getElementById("revisionList").prepend(el("div", { class: "intel-notice success", text: [
                direction === "undo" ? "Undone." : "Done again.",
                res.linked_blocks_removed && `${TEXT.count(res.linked_blocks_removed, "study block")} for those tasks went with them.`,
                res.kept_manual && `${TEXT.count(res.kept_manual, "change")} of yours stayed.`,
                res.pending_calendar_sync && "Your connected calendar follows in a moment.",
            ].filter(Boolean).join(" ") }));
        } catch (e) {
            if (e.code === "REVISION_CONFLICT") {
                showConflicts(revisionId, direction, row, e.data.conflicts);
            } else {
                window.SPToast.error(e.message);
            }
        }
    }

    // what a student calls the columns they can change
    const FIELDS = { title: "title", subject: "course", priority: "priority", due_date: "due date", due_time: "due date", estimated_minutes: "length", notes: "notes",
                     completed: "done or not", start_time: "time", end_time: "time", location: "place", description: "notes", is_deleted: "deleted", recurrence: "repeats" };

    function showConflicts(revisionId, direction, row, conflicts) {
        row.querySelector(".conflict-box")?.remove();
        const box = el("div", { class: "conflict-box", role: "group", "aria-label": "Resolve conflicts" },
            el("p", { text: `You’ve changed ${conflicts.length === 1 ? "one of these" : `${conflicts.length} of these`} since. What do you want to keep?` }));
        const choices = {};
        conflicts.forEach(c => {
            choices[c.item_id] = "keep_manual";
            const name = `conflict-${revisionId}-${c.item_id}`;
            const fields = [...new Set(c.changed_fields.map(f => FIELDS[f]).filter(Boolean))].join(", ");
            const keep = el("input", { type: "radio", name, value: "keep_manual", checked: true });
            const over = el("input", { type: "radio", name, value: "overwrite" });
            [keep, over].forEach(r => r.addEventListener("change", () => { choices[c.item_id] = r.value; }));
            box.appendChild(el("div", { class: "conflict" },
                el("strong", { text: c.title || (c.entity_type === "task" ? "A task" : "A study block") }),
                fields ? el("p", { class: "intel-note", text: `You changed: ${fields}` }) : null,
                el("label", {}, keep, " Keep it as I changed it"),
                el("label", {}, over, direction === "undo" ? " Put it back to how it was before" : " Put it back to how Syllabix had it")));
        });
        box.appendChild(el("button", { type: "button", class: "glass-btn primary", text: "Go on",
            onclick: () => revert(revisionId, direction, row, choices) }));
        row.appendChild(box);
    }

    // --------------------------------------------------------------
    document.addEventListener("DOMContentLoaded", () => {
        initTabs();
        const file = document.getElementById("syllabusFile");
        if (file) file.addEventListener("change", () => {
            const label = document.getElementById("syllabusFileLabel");
            label.textContent = file.files[0] ? file.files[0].name : "Choose a PDF (up to 10 MB)";  // textContent: file names are untrusted
        });
    });
})();
