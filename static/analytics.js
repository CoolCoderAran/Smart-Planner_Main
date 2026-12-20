document.addEventListener("DOMContentLoaded", () => {
    if (typeof Chart !== "undefined") {
        Chart.defaults.font.family = "'Plus Jakarta Sans', system-ui, -apple-system, 'Segoe UI', sans-serif";
        Chart.defaults.font.size = 12;
    }
    fetchAnalyticsData();
});

// Re-colour the charts when the student switches theme.
document.addEventListener("themechange", () => {
    if (!lastData) return;
    renderTrendsChart(lastData.trends);
    renderSubjectChart(lastData.subject_breakdown);
    renderPriorityChart(lastData.priority_distribution);
});

let trendChartInstance;
let subjectChartInstance;
let priorityChartInstance;

async function fetchAnalyticsData() {
    try {
        const response = await fetch("/api/analytics");
        const result = await response.json();
        if (!response.ok || !result.success) throw new Error(result.error || "Unable to load analytics.");

        const data = result.data;
        lastData = data;
        renderMetrics(data.summary);
        renderTrendsChart(data.trends);
        renderSubjectChart(data.subject_breakdown);
        renderPriorityChart(data.priority_distribution);
        renderAchievements(data.achievements || []);
    } catch (error) {
        console.error("Error fetching analytics:", error);
    }
}

function renderMetrics(summary) {
    document.getElementById("metric-total-tasks").textContent = summary.total_tasks;
    document.getElementById("metric-completion-rate").textContent = `${summary.completion_rate}%`;
    document.getElementById("metric-overdue").textContent = summary.overdue_tasks;
    document.getElementById("metric-streak").textContent = `${summary.streak} Day${summary.streak === 1 ? "" : "s"}`;
    document.getElementById("metric-time-comparison").textContent =
        `${summary.total_estimated_minutes}m / ${summary.total_actual_focus_minutes}m`;
}

/* ---- Charts: colours come from the active theme's tokens, so all four themes stay legible ---- */
let lastData = null;
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function themeColors() {
    return {
        accent: css("--accent-primary") || "#6366f1",
        accentText: css("--accent-text") || "#a5b4fc",
        success: css("--success") || "#34d399",
        warning: css("--warning") || "#fbbf24",
        danger: css("--danger") || "#f87171",
        text: css("--text-secondary") || "#a1a1aa",
        muted: css("--text-muted") || "#8b8b96",
        grid: css("--border-hairline") || "rgba(255,255,255,.08)",
        surface: css("--bg-surface") || "#111114"
    };
}

function baseOptions(c, extra) {
    return Object.assign({
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
            legend: { position: "bottom", labels: { color: c.text, usePointStyle: true, pointStyle: "circle", boxWidth: 8, boxHeight: 8, padding: 16 } },
            tooltip: { backgroundColor: c.surface, titleColor: c.text, bodyColor: c.text, borderColor: c.grid, borderWidth: 1, padding: 10, cornerRadius: 8 }
        },
        scales: {
            x: { grid: { display: false }, border: { color: c.grid }, ticks: { color: c.muted } },
            y: { beginAtZero: true, grid: { color: c.grid }, border: { display: false }, ticks: { color: c.muted, precision: 0, maxTicksLimit: 5 } }
        }
    }, extra || {});
}

function setEmpty(canvas, isEmpty, message) {
    const card = canvas.closest(".chart-card");
    if (!card) return;
    card.classList.toggle("is-empty", isEmpty);
    let note = card.querySelector(".chart-empty");
    if (isEmpty && !note) {
        note = document.createElement("p");
        note.className = "chart-empty";
        card.appendChild(note);
    }
    if (note) { note.textContent = message || "No data yet."; note.hidden = !isEmpty; }
}

function renderTrendsChart(trends) {
    const canvas = document.getElementById("trendChart");
    if (!canvas || typeof Chart === "undefined") return;
    trendChartInstance?.destroy();
    const c = themeColors();
    const empty = ![...(trends.completed || []), ...(trends.focus_minutes || [])].some(v => v > 0);
    setEmpty(canvas, empty, "Complete a task or finish a focus session to see your week take shape.");
    if (empty) return;

    trendChartInstance = new Chart(canvas.getContext("2d"), {
        type: "line",
        data: {
            labels: trends.dates,
            datasets: [
                { label: "Completed tasks", data: trends.completed, borderColor: c.accent, backgroundColor: c.accent, tension: 0.35, pointRadius: 3, pointHoverRadius: 5, borderWidth: 2.5, yAxisID: "y" },
                { label: "Focus minutes", data: trends.focus_minutes, borderColor: c.warning, backgroundColor: c.warning, tension: 0.35, pointRadius: 3, pointHoverRadius: 5, borderWidth: 2.5, yAxisID: "y1" }
            ]
        },
        options: baseOptions(c, {
            scales: {
                x: { grid: { display: false }, border: { color: c.grid }, ticks: { color: c.muted } },
                y: { beginAtZero: true, position: "left", grid: { color: c.grid }, border: { display: false }, ticks: { color: c.muted, precision: 0, maxTicksLimit: 5 } },
                y1: { beginAtZero: true, position: "right", grid: { display: false }, border: { display: false }, ticks: { color: c.muted, precision: 0, maxTicksLimit: 5 } }
            }
        })
    });
}

function renderSubjectChart(subjectData) {
    const canvas = document.getElementById("subjectChart");
    if (!canvas || typeof Chart === "undefined") return;
    subjectChartInstance?.destroy();
    const c = themeColors();
    const labels = Object.keys(subjectData || {});
    setEmpty(canvas, labels.length === 0, "Add a subject to your tasks to compare planned and actual time.");
    if (!labels.length) return;

    subjectChartInstance = new Chart(canvas.getContext("2d"), {
        type: "bar",
        data: {
            labels,
            datasets: [
                { label: "Estimated (min)", data: labels.map(k => subjectData[k].est_min), backgroundColor: c.accent, borderRadius: 6, maxBarThickness: 28 },
                { label: "Actual focus (min)", data: labels.map(k => subjectData[k].actual_min), backgroundColor: c.warning, borderRadius: 6, maxBarThickness: 28 }
            ]
        },
        options: baseOptions(c)
    });
}

function renderPriorityChart(priorityDist) {
    const canvas = document.getElementById("priorityChart");
    if (!canvas || typeof Chart === "undefined") return;
    priorityChartInstance?.destroy();
    const c = themeColors();
    const values = [priorityDist.high || 0, priorityDist.medium || 0, priorityDist.low || 0];
    setEmpty(canvas, !values.some(v => v > 0), "Tasks you add will be split by priority here.");
    if (!values.some(v => v > 0)) return;

    priorityChartInstance = new Chart(canvas.getContext("2d"), {
        type: "doughnut",
        data: {
            labels: ["High", "Medium", "Low"],
            datasets: [{ data: values, backgroundColor: [c.danger, c.warning, c.success], borderColor: c.surface, borderWidth: 3, hoverOffset: 4 }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            cutout: "68%",
            plugins: {
                legend: { position: "bottom", labels: { color: c.text, usePointStyle: true, pointStyle: "circle", boxWidth: 8, boxHeight: 8, padding: 16 } },
                tooltip: { backgroundColor: c.surface, titleColor: c.text, bodyColor: c.text, borderColor: c.grid, borderWidth: 1, padding: 10, cornerRadius: 8 }
            }
        }
    });
}

function renderAchievements(achievements) {
    const container = document.getElementById('achievements-container');
    if (!container) return;
    container.innerHTML = '';

    achievements.forEach(item => {
        const card = document.createElement('div');
        card.className = `achievement-card ${item.unlocked ? 'unlocked' : 'locked'}`;
        
        card.innerHTML = `
            <div class="achievement-icon">${item.unlocked ? item.icon : '<svg class="ic" aria-hidden="true"><use href="#i-lock"/></svg>'}</div>
            <div class="achievement-info">
                <h4>${escapeHTML(item.name)}</h4>
                <p>${escapeHTML(item.desc)}</p>
                ${item.unlocked && item.earned_at ? `<small class="earned-date">Unlocked ${escapeHTML(String(item.earned_at).split('T')[0])}</small>` : '<small class="locked-text">Locked</small>'}
            </div>
        `;
        container.appendChild(card);
    });
}

function escapeHTML(str) {
    return String(str || '').replace(/[&<>"']/g, c => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[c]);
}






