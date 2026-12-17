/* ==========================================================================
   SMART PLANNER CALENDAR ENGINE
   Full bidirectional integration with planner.py backend and planner.js
   ========================================================================== */

let currentView = "month"; // Options: "month" | "week" | "day"
let currentDate = new Date();

// Respect the server's idea of "today" (user timezone); fall back to the injected month.
if (typeof serverToday !== "undefined" && /^\d{4}-\d{2}-\d{2}$/.test(serverToday)) {
    currentDate = new Date(serverToday + "T00:00:00");
} else if (typeof currentYear !== "undefined" && typeof currentMonth !== "undefined" && currentYear && currentMonth) {
    currentDate = new Date(Number(currentYear), Number(currentMonth) - 1, 1);
}

let calendarEventsRequestId = 0;

// 0 = Sunday-first, 1 = Monday-first (Settings -> Appearance).
function weekStartOffset() {
    return (window.APP_PREFS && window.APP_PREFS.week_start === "monday") ? 1 : 0;
}

function clockLabel(date) {
    return window.AppPrefs
        ? window.AppPrefs.formatTime(date)
        : date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function applyWeekStartToHeader() {
    const header = document.querySelector(".calendar-weekdays");
    if (!header) return;
    const names = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
    const offset = weekStartOffset();
    header.replaceChildren(...names.map((_, i) => {
        const cell = document.createElement("div");
        cell.textContent = names[(i + offset) % 7];
        return cell;
    }));
}

document.addEventListener("DOMContentLoaded", function () {
    updateCalendarView();

    // View Picker Buttons
    const viewBtns = document.querySelectorAll(".view-btn");
    viewBtns.forEach(btn => {
        btn.addEventListener("click", function () {
            viewBtns.forEach(b => b.classList.remove("active"));
            this.classList.add("active");
            currentView = this.dataset.view || "month";
            updateCalendarView();
        });
    });

    // Navigation Buttons
    document.getElementById("prevMonthBtn")?.addEventListener("click", () => navigate(-1));
    document.getElementById("nextMonthBtn")?.addEventListener("click", () => navigate(1));
    document.getElementById("todayBtn")?.addEventListener("click", () => {
        currentDate = new Date();
        updateCalendarView();
    });

    // Google Calendar Sync Button
    document.getElementById("gcalSyncBtn")?.addEventListener("click", syncGoogleCalendar);

    applyWeekStartToHeader();
    handleGoogleRedirectResult();

    // Escape Key Handler for Modals
    document.addEventListener("keydown", event => {
        if (event.key === "Escape") {
            closeCalendarModal();
            closeCalendarEventModal();
            if (typeof closeModal === "function") closeModal();
        }
    });
});

// Navigation helper across Month/Week/Day views
function navigate(direction) {
    if (currentView === "month") {
        // Move by whole months without overflowing (e.g. Jan 31 + 1 month must not land in March).
        const target = new Date(currentDate.getFullYear(), currentDate.getMonth() + direction, 1);
        const daysInTarget = new Date(target.getFullYear(), target.getMonth() + 1, 0).getDate();
        target.setDate(Math.min(currentDate.getDate(), daysInTarget));
        currentDate = target;
    } else if (currentView === "week") {
        currentDate.setDate(currentDate.getDate() + (7 * direction));
    } else if (currentView === "day") {
        currentDate.setDate(currentDate.getDate() + direction);
    }
    updateCalendarView();
}

// Safely format dates to YYYY-MM-DD
function formatDateISO(d) {
    if (!d) return "";
    if (typeof d === "string") return d.split("T")[0].split(" ")[0];
    if (d instanceof Date) {
        const year = d.getFullYear();
        const month = String(d.getMonth() + 1).padStart(2, '0');
        const day = String(d.getDate()).padStart(2, '0');
        return `${year}-${month}-${day}`;
    }
    return "";
}

// Normalize numeric priorities (1=High, 2=Medium, 3=Low)
function normalizePriority(p) {
    const num = Number(p);
    if (num === 1) return { name: "High", class: "priority-high" };
    if (num === 3) return { name: "Low", class: "priority-low" };
    return { name: "Medium", class: "priority-medium" };
}

function getCalendarTasks() {
    return typeof rawTasksData !== "undefined" && Array.isArray(rawTasksData) ? rawTasksData : [];
}

function getCalendarToday() {
    return typeof serverToday !== "undefined" && serverToday ? serverToday : formatDateISO(new Date());
}

// Core View Switcher
function updateCalendarView() {
    const grid = document.getElementById("calendarGrid");
    const display = document.getElementById("currentMonthYearDisplay");
    if (!grid) return;

    grid.innerHTML = "";
    grid.className = `calendar-grid view-${currentView}`;

    const weekdays = document.querySelector(".calendar-weekdays");
    if (weekdays) weekdays.style.display = currentView === "day" ? "none" : "grid";

    if (currentView === "month") renderMonthView(grid, display);
    else if (currentView === "week") renderWeekView(grid, display);
    else if (currentView === "day") renderDayView(grid, display);

    loadCalendarEvents(grid);
}

// ---------------------------------------------------------------------------
// Calendar events (manual, AI-scheduled and Google-synced)
// ---------------------------------------------------------------------------

function parseISODate(dateStr) {
    return new Date(`${dateStr}T00:00:00`);
}

function addDays(date, days) {
    const copy = new Date(date);
    copy.setDate(copy.getDate() + days);
    return copy;
}

// Local calendar dates (YYYY-MM-DD) that an event should appear on.
function eventDates(ev) {
    if (ev.is_all_day) {
        const startStr = String(ev.start_time || "").slice(0, 10);
        if (!/^\d{4}-\d{2}-\d{2}$/.test(startStr)) return [];
        const endStr = String(ev.end_time || "").slice(0, 10);
        const start = parseISODate(startStr);
        const endExclusive = /^\d{4}-\d{2}-\d{2}$/.test(endStr) ? parseISODate(endStr) : addDays(start, 1);
        const dates = [];
        for (let d = start, i = 0; d < endExclusive && i < 62; d = addDays(d, 1), i++) {
            dates.push(formatDateISO(d));
        }
        return dates.length ? dates : [startStr];
    }
    const local = new Date(ev.start_time);
    return isNaN(local.getTime()) ? [] : [formatDateISO(local)];
}

async function loadCalendarEvents(grid) {
    const cells = Array.from(grid.querySelectorAll(".calendar-day[data-date]"));
    if (!cells.length) return;

    const requestId = ++calendarEventsRequestId;
    const first = parseISODate(cells[0].dataset.date);
    const lastExclusive = addDays(parseISODate(cells[cells.length - 1].dataset.date), 1);

    let feed;
    try {
        const params = new URLSearchParams({
            start: first.toISOString(),
            end: lastExclusive.toISOString()
        });
        const result = await apiRequest(`/api/calendar/feed?${params}`, "GET");
        feed = Array.isArray(result.feed) ? result.feed : [];
    } catch (error) {
        console.error("Could not load calendar events:", error);
        return;
    }

    // Ignore stale responses if the user navigated while this was loading.
    if (requestId !== calendarEventsRequestId) return;

    feed
        .filter(ev => ev.entity_type === "event")
        .sort((a, b) => String(a.start_time).localeCompare(String(b.start_time)))
        .forEach(ev => {
            eventDates(ev).forEach(dateISO => {
                const container = grid.querySelector(`.calendar-day[data-date="${dateISO}"] .day-tasks`);
                if (container) container.appendChild(createEventBadge(ev));
            });
        });
}

function formatEventTime(ev) {
    if (ev.is_all_day) return "All day";
    const start = new Date(ev.start_time);
    const end = new Date(ev.end_time);
    if (isNaN(start.getTime())) return "";
    const startLabel = clockLabel(start);
    return isNaN(end.getTime()) ? startLabel : `${startLabel} – ${clockLabel(end)}`;
}

function createEventBadge(ev) {
    const badge = document.createElement("button");
    badge.type = "button";
    badge.className = "calendar-event-badge";
    badge.title = `${ev.title} (${formatEventTime(ev)})`;

    const title = document.createElement("span");
    title.className = "badge-title";
    title.textContent = ev.title;
    const time = document.createElement("span");
    time.className = "badge-time";
    time.textContent = ev.is_all_day ? "All day" : clockLabel(new Date(ev.start_time));
    badge.append(title, time);

    badge.addEventListener("click", e => {
        e.stopPropagation();
        openCalendarEventModal(ev);
    });
    return badge;
}

function openCalendarEventModal(ev) {
    const modal = document.getElementById("calendarEventModal");
    if (!modal) return;

    document.getElementById("calEventTitle").textContent = ev.title || "Untitled Event";
    document.getElementById("calEventTime").textContent = formatEventTime(ev);
    document.getElementById("calEventLocation").textContent = ev.location || "—";
    document.getElementById("calEventDescription").textContent = ev.description || "—";

    const deleteBtn = document.getElementById("calEventDeleteBtn");
    if (deleteBtn) {
        deleteBtn.onclick = async () => {
            if (!confirm("Delete this event?")) return;
            try {
                await apiRequest(`/api/calendar/events/delete/${encodeURIComponent(ev.id)}`, "DELETE");
                closeCalendarEventModal();
                window.location.reload();
            } catch (error) {
                alert(error.message);
            }
        };
    }

    modal.classList.add("active", "open");
    modal.style.display = "flex";
}

function closeCalendarEventModal() {
    const modal = document.getElementById("calendarEventModal");
    if (modal) {
        modal.classList.remove("active", "open");
        modal.style.display = "none";
    }
}

// Show the outcome of the Google OAuth round trip, then auto-sync after connecting.
function handleGoogleRedirectResult() {
    const params = new URLSearchParams(window.location.search);
    const connected = params.get("gcal_connected");
    const error = params.get("gcal_error");
    if (!connected && !error) return;

    window.history.replaceState(null, "", window.location.pathname);

    if (error) {
        alert(`Google Calendar could not be connected (${error}). Please try again.`);
    } else {
        syncGoogleCalendar();
    }
}

// Render Month View
function renderMonthView(grid, display) {
    const year = currentDate.getFullYear();
    const month = currentDate.getMonth();
    const monthNames = ["January", "February", "March", "April", "May", "June", 
                        "July", "August", "September", "October", "November", "December"];
    
    if (display) display.textContent = `${monthNames[month]} ${year}`;

    const firstDayIndex = (new Date(year, month, 1).getDay() - weekStartOffset() + 7) % 7;
    const daysInMonth = new Date(year, month + 1, 0).getDate();

    for (let i = 0; i < firstDayIndex; i++) {
        const emptyCell = document.createElement("div");
        emptyCell.classList.add("calendar-day", "empty");
        grid.appendChild(emptyCell);
    }

    for (let day = 1; day <= daysInMonth; day++) {
        const dayDate = new Date(year, month, day);
        grid.appendChild(createDayCell(day, formatDateISO(dayDate)));
    }
}

// Render Week View
function renderWeekView(grid, display) {
    const startOfWeek = new Date(currentDate);
    startOfWeek.setDate(currentDate.getDate() - ((currentDate.getDay() - weekStartOffset() + 7) % 7));

    const endOfWeek = new Date(startOfWeek);
    endOfWeek.setDate(startOfWeek.getDate() + 6);

    if (display) {
        display.textContent = `${startOfWeek.toLocaleDateString('default', { month: 'short', day: 'numeric' })} - ${endOfWeek.toLocaleDateString('default', { month: 'short', day: 'numeric', year: 'numeric' })}`;
    }

    for (let i = 0; i < 7; i++) {
        const dayDate = new Date(startOfWeek);
        dayDate.setDate(startOfWeek.getDate() + i);
        grid.appendChild(createDayCell(dayDate.getDate(), formatDateISO(dayDate), true));
    }
}

// Render Day View
function renderDayView(grid, display) {
    const dateISO = formatDateISO(currentDate);
    if (display) {
        display.textContent = currentDate.toLocaleDateString('default', { weekday: 'long', month: 'long', day: 'numeric', year: 'numeric' });
    }

    const dayCell = createDayCell(currentDate.getDate(), dateISO, true);
    dayCell.classList.add("single-day-view");
    grid.appendChild(dayCell);
}

// Construct Individual Day Cells with Task Badges and Workload Tag
function createDayCell(dayNumber, dateISO, showWeekdayLabel = false) {
    const dayCell = document.createElement("div");
    dayCell.classList.add("calendar-day");
    dayCell.dataset.date = dateISO;
    const todayISO = getCalendarToday();
    if (dateISO === todayISO) dayCell.classList.add("today");

    let headerHTML = `<span class="day-number">${dayNumber}</span>`;
    if (showWeekdayLabel) {
        const d = new Date(dateISO + "T00:00:00");
        const weekday = d.toLocaleDateString('default', { weekday: 'short' });
        headerHTML = `<span class="weekday-label">${weekday}</span> ` + headerHTML;
    }

    const matchingTasks = getCalendarTasks().filter(t => {
        if (!t.due_date || t.is_deleted) return false;
        return formatDateISO(t.due_date) === dateISO;
    });

    const pendingTasks = matchingTasks.filter(t => !t.completed);
    const totalMinutes = pendingTasks.reduce((acc, t) => acc + (parseInt(t.estimated_minutes) || 0), 0);

    let workloadHTML = "";
    if (totalMinutes > 0) {
        const loadClass = totalMinutes > 120 ? "heavy" : (totalMinutes > 60 ? "moderate" : "light");
        workloadHTML = `<span class="workload-tag ${loadClass}">${totalMinutes}m</span>`;
    }

    dayCell.innerHTML = `
        <div class="day-header">
            ${headerHTML}
            ${workloadHTML}
        </div>
        <div class="day-tasks"></div>
    `;

    // Drag and Drop Event Listeners for Rescheduling Tasks
    dayCell.addEventListener("dragover", event => {
        event.preventDefault();
        dayCell.classList.add("drag-over");
    });
    dayCell.addEventListener("dragleave", event => {
        if (!dayCell.contains(event.relatedTarget)) dayCell.classList.remove("drag-over");
    });
    dayCell.addEventListener("drop", async event => {
        event.preventDefault();
        dayCell.classList.remove("drag-over");
        const taskId = event.dataTransfer?.getData("text/plain");
        if (taskId) await updateTaskDeadline(taskId, dateISO);
    });

    // Double-click cell to create new task with pre-filled due date
    dayCell.addEventListener("dblclick", () => {
        if (typeof openModal === "function") {
            openModal();
            const dueInput = document.getElementById("modalDueDate");
            if (dueInput) dueInput.value = dateISO;
        }
    });

    const tasksContainer = dayCell.querySelector(".day-tasks");

    matchingTasks.forEach(task => {
        const taskBadge = document.createElement("button");
        taskBadge.type = "button";
        taskBadge.draggable = true;
        const isOverdue = !task.completed && dateISO < todayISO;
        const prioInfo = normalizePriority(task.priority);

        taskBadge.className = `calendar-task-badge ${prioInfo.class}`;
        if (task.completed) taskBadge.classList.add("completed");
        if (isOverdue) taskBadge.classList.add("overdue");

        taskBadge.innerHTML = `
            <span class="badge-title">${isOverdue ? '⚠️ ' : ''}${escapeHTML(task.title)}</span>
            <span class="badge-time">${task.estimated_minutes || 30}m</span>
        `;

        taskBadge.addEventListener("dragstart", event => {
            event.dataTransfer.setData("text/plain", String(task.id));
            taskBadge.classList.add("is-dragging");
        });
        taskBadge.addEventListener("dragend", () => taskBadge.classList.remove("is-dragging"));

        taskBadge.addEventListener("click", (e) => {
            e.stopPropagation();
            openCalendarTaskModal(task);
        });

        tasksContainer.appendChild(taskBadge);
    });

    return dayCell;
}

// Drag & Drop Reschedule API Request
async function updateTaskDeadline(taskId, newDateISO) {
    const task = getCalendarTasks().find(t => String(t.id) === String(taskId));
    if (!task || formatDateISO(task.due_date) === newDateISO) return;

    try {
        await apiRequest(`/planner/update/${encodeURIComponent(taskId)}`, "POST", {
            title: task.title,
            subject: task.subject || "",
            due_date: newDateISO,
            due_time: task.due_time || "23:59",
            estimated_minutes: Number(task.estimated_minutes) || 30,
            priority: task.priority || 2
        });
        window.location.reload();
    } catch (error) {
        alert(error.message || "Failed to reschedule task.");
    }
}

// Task Inspection Modal Handler
function openCalendarTaskModal(task) {
    const modal = document.getElementById("calendarTaskModal");
    if (!modal) return;

    const prioInfo = normalizePriority(task.priority);

    document.getElementById("calModalTitle").textContent = task.title || "Untitled Task";
    document.getElementById("calModalSubject").textContent = task.subject || "General";
    document.getElementById("calModalDueDate").textContent = formatDateISO(task.due_date) || "None";
    document.getElementById("calModalPriority").textContent = `${prioInfo.name} (P${task.priority || 2})`;
    document.getElementById("calModalEst").textContent = task.estimated_minutes || 30;
    document.getElementById("calModalStatus").textContent = task.completed ? "Completed" : "Pending";

    const editBtn = document.getElementById("calEditBtn");
    const toggleBtn = document.getElementById("calToggleBtn");
    const deleteBtn = document.getElementById("calDeleteBtn");

    if (editBtn) {
        editBtn.onclick = () => {
            closeCalendarModal();
            if (typeof editTask === "function") {
                editTask(task.id, task.title, task.subject, task.estimated_minutes, task.priority, formatDateISO(task.due_date), task.due_time);
            }
        };
    }

    if (toggleBtn) {
        toggleBtn.onclick = async () => {
            try {
                await apiRequest(`/planner/toggle/${encodeURIComponent(task.id)}`, "POST");
                closeCalendarModal();
                window.location.reload();
            } catch (error) {
                alert(error.message);
            }
        };
    }

    if (deleteBtn) {
        deleteBtn.onclick = async () => {
            if (!confirm("Are you sure you want to delete this task?")) return;
            try {
                await apiRequest(`/planner/delete/${encodeURIComponent(task.id)}`, "DELETE");
                closeCalendarModal();
                window.location.reload();
            } catch (error) {
                alert(error.message);
            }
        };
    }

    modal.classList.add("active", "open");
    modal.style.display = "flex";
}

function closeCalendarModal() {
    const modal = document.getElementById("calendarTaskModal");
    if (modal) {
        modal.classList.remove("active", "open");
        modal.style.display = "none";
    }
}

function escapeHTML(str) {
    return String(str || "").replace(/[&<>"']/g, c => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    })[c]);
}

// Optional Google Calendar Sync API
// Google Calendar connection-aware sync.
// OAuth must use a top-level browser navigation so Google can display consent.
async function syncGoogleCalendar() {
    const button = document.getElementById("gcalSyncBtn");
    if (!button || button.dataset.busy === "true") return;

    const originalText = button.textContent;
    button.dataset.busy = "true";
    button.disabled = true;
    button.textContent = "Checking Google Calendar…";

    let navigatingToOAuth = false;

    try {
        // Check connection status before attempting to sync.
        const status = await apiRequest(
            "/api/calendar/google/status",
            "GET"
        );

        if (!status || status.configured !== true) {
            throw new Error(
                "Google Calendar is not configured on the server. " +
                "Check the Google OAuth environment variables in Render."
            );
        }

        // If not connected, redirect the browser to Google's OAuth flow.
        if (status.connected !== true) {
            button.textContent = "Opening Google…";
            navigatingToOAuth = true;

            window.location.assign(
                "/api/calendar/google/connect"
            );

            return;
        }

        // The account is connected, so syncing is now appropriate.
        button.textContent = "Syncing…";

        const response = await apiRequest(
            "/api/calendar/google/sync",
            "POST"
        );

        alert(
            `Google Calendar synced successfully!\n` +
            `Imported: ${response.pulled ?? 0}\n` +
            `Exported: ${response.pushed ?? 0}`
        );

        window.location.reload();

    } catch (error) {
        alert(
            error?.message ||
            "Google Calendar could not be connected or synced. Please try again."
        );

    } finally {
        // Keep the button disabled while navigating to Google.
        if (!navigatingToOAuth) {
            button.disabled = false;
            button.textContent = originalText;
            delete button.dataset.busy;
        }
    }
}




