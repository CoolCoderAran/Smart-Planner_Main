// ==========================================
// TIMER MODES & STATE VARIABLES
// ==========================================
const MODES = {
    pomodoro: { focus: 25, break: 5 },
    deepwork: { focus: 90, break: 15 },
    quickburst: { focus: 15, break: 3 },
    examcrunch: { focus: 50, break: 10 }
};

// Preferences saved in Settings (injected on every page by navbar.html / prefs.js).
const PREFS = window.APP_PREFS || {};

// "Pomodoro" follows the user's default focus/break lengths from Settings.
MODES.pomodoro = {
    focus: PREFS.default_focus_mins || MODES.pomodoro.focus,
    break: PREFS.break_mins || MODES.pomodoro.break
};

let timer = null;
let secondsRemaining = (PREFS.default_focus_mins || 25) * 60;
let isLongBreak = false;
let currentMode = "pomodoro";
let isBreak = false;
let isRunning = false;
let isPaused = false;
let activeSessionId = null;
let activeStartedAt = null;
let activeTotalPausedSeconds = 0;
let activePausedAt = null;
let activePlannedMinutes = null;

const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";

/**
 * Helper function to send POST requests with JSON payloads.
 */
function postJSON(url, payload) {
    return fetch(url, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": csrf,
            "X-Requested-With": "XMLHttpRequest"
        },
        body: JSON.stringify(payload)
    }).then(async response => {
        let data = {};
        try {
            data = await response.json();
        } catch (_) {
            // Non-JSON error page (e.g. proxy timeout); fall through to generic message.
        }
        if (!response.ok) throw new Error(data.error || data.message || `Request failed (HTTP ${response.status}).`);
        return data;
    });
}

// Length of the focus phase for the session in progress (server value wins
// so a restored session keeps its original length even if settings changed).
function sessionFocusMinutes() {
    return activePlannedMinutes || getFocusMinutes();
}

// How many focus sessions have finished in this browser tab; every Nth earns a long break.
function nextCycleCount() {
    let count = 0;
    try {
        count = parseInt(sessionStorage.getItem("sp_focus_cycle"), 10) || 0;
        sessionStorage.setItem("sp_focus_cycle", String(count + 1));
    } catch (_) { /* storage unavailable: behave like a fresh cycle */ }
    return count + 1;
}

// Short chime generated with the Web Audio API (no audio file needed).
function playChime() {
    if (PREFS.sound_enabled === false) return;
    const volume = Math.max(0, Math.min(100, Number(PREFS.sound_volume ?? 60))) / 100;
    if (!volume) return;
    try {
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return;
        const ctx = new Ctx();
        const start = ctx.currentTime;
        [660, 880, 990].forEach((freq, i) => {
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            const t = start + i * 0.22;
            osc.type = "sine";
            osc.frequency.value = freq;
            gain.gain.setValueAtTime(0.0001, t);
            gain.gain.exponentialRampToValueAtTime(0.3 * volume + 0.0001, t + 0.03);
            gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.3);
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.start(t);
            osc.stop(t + 0.32);
        });
        setTimeout(() => ctx.close(), 1500);
    } catch (_) { /* autoplay policy or no audio device: stay silent */ }
}

function showPhaseNotification(title, body) {
    if (!PREFS.notify_timer_end || !("Notification" in window) || Notification.permission !== "granted") return;
    try {
        new Notification(title, { body, tag: "syllabix-timer" });
    } catch (_) { /* some browsers block constructor notifications */ }
}

function getFocusMinutes() {
    if (currentMode === "custom") {
        const val = parseInt(document.getElementById("customFocus")?.value, 10);
        return isNaN(val) || val < 1 ? 25 : val;
    }
    return MODES[currentMode]?.focus || 25;
}

function getBreakMinutes() {
    if (currentMode === "custom") {
        const val = parseInt(document.getElementById("customBreak")?.value, 10);
        return isNaN(val) || val < 1 ? 5 : val;
    }
    return MODES[currentMode]?.break || 5;
}

/**
 * Updates button visibility and labels based on exact HTML element IDs:
 * #btnPrimary, #btnPause, #btnEnd
 */
function updateButtonUI() {
    const btnPrimary = document.getElementById("btnPrimary");
    const btnPause = document.getElementById("btnPause");
    const btnEnd = document.getElementById("btnEnd");

    if (!btnPrimary || !btnPause || !btnEnd) return;

    if (!isRunning && !isPaused) {
        // IDLE STATE
        btnPrimary.style.display = "inline-block";
        btnPrimary.innerText = "Start Focus";
        btnPause.style.display = "none";
        btnEnd.style.display = "none";
    } else if (isRunning) {
        // RUNNING STATE
        btnPrimary.style.display = "none";
        btnPause.style.display = "inline-block";
        btnPause.innerText = "Pause";
        btnPause.disabled = false;
        btnEnd.style.display = "inline-block";
        btnEnd.innerText = "End Session";
    } else if (isPaused) {
        // PAUSED STATE
        btnPrimary.style.display = "inline-block";
        btnPrimary.innerText = "Resume";
        btnPause.style.display = "inline-block";
        btnPause.innerText = "Paused";
        btnPause.disabled = true;
        btnEnd.style.display = "inline-block";
        btnEnd.innerText = "End Session";
    }
}

function handlePrimaryAction() {
    if (isPaused) {
        resumeTimer();
    } else if (!isRunning) {
        startTimer();
    }
}

function loadMode() {
    if (isRunning || activeSessionId) return;

    const modeSelect = document.getElementById("modeSelect");
    if (modeSelect) currentMode = modeSelect.value;

    const customSettings = document.getElementById("customSettings");
    if (customSettings) {
        customSettings.style.display = currentMode === "custom" ? "grid" : "none";
    }

    isBreak = false;
    secondsRemaining = getFocusMinutes() * 60;
    const phaseLabel = document.getElementById("phaseLabel");
    if (phaseLabel) phaseLabel.innerText = "Focus Time";
    updateDisplay();
    updateButtonUI();
}

function updateDisplay() {
    const display = document.getElementById("timerDisplay");
    if (!display) return;
    
    const minutes = Math.floor(Math.max(0, secondsRemaining) / 60);
    const seconds = Math.max(0, secondsRemaining) % 60;
    display.innerText = `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}

function tickTimer() {
    if (!isBreak && activeStartedAt) {
        const startTime = new Date(activeStartedAt).getTime();
        if (isNaN(startTime)) {
            secondsRemaining--;
        } else {
            let pausedOffset = activeTotalPausedSeconds;
            if (activePausedAt) {
                pausedOffset += Math.floor((Date.now() - new Date(activePausedAt).getTime()) / 1000);
            }
            const elapsedRaw = Math.floor((Date.now() - startTime) / 1000);
            const elapsed = Math.max(0, elapsedRaw - pausedOffset);
            secondsRemaining = Math.max(0, (sessionFocusMinutes() * 60) - elapsed);
        }
    } else {
        secondsRemaining--;
    }

    updateDisplay();

    if (secondsRemaining <= 0) {
        clearInterval(timer);
        isRunning = false;
        playChime();
        if (!isBreak) {
            showPhaseNotification("Focus session complete", "Nice work. Time for a break.");
            sessionFinished();
        } else {
            showPhaseNotification("Break's over", "Ready for the next focus session?");
            switchPhase();
            updateButtonUI();
            if (PREFS.auto_start_focus) startTimer();
        }
    }
}

async function startTimer() {
    if (isRunning) return;

    try {
        if (!isBreak && !activeSessionId) {
            const data = await postJSON("/focus/start", {
                task_id: document.getElementById("taskSelect")?.value || null,
                mode: currentMode,
                planned_minutes: getFocusMinutes()
            });
            activeSessionId = data.session_id;
            activeStartedAt = data.started_at;
            activePlannedMinutes = getFocusMinutes();
            activeTotalPausedSeconds = 0;
            activePausedAt = null;
        }

        isRunning = true;
        isPaused = false;
        updateButtonUI();

        tickTimer(); // Immediate UI update
        clearInterval(timer);
        timer = setInterval(tickTimer, 1000);
    } catch (error) {
        alert(error.message || "Failed to start timer session.");
    }
}

async function pauseTimer() {
    if (!isRunning) return;
    clearInterval(timer);
    isRunning = false;
    isPaused = true;
    updateButtonUI();
    
    if (!activeSessionId) return;
    try {
        const data = await postJSON("/focus/pause", { session_id: activeSessionId });
        activePausedAt = data.paused_at;
    } catch (error) {
        console.error("Could not pause focus session on server:", error);
    }
}

async function resumeTimer() {
    if (isRunning) return;
    if (activeSessionId && isPaused) {
        try {
            const data = await postJSON("/focus/resume", { session_id: activeSessionId });
            activeTotalPausedSeconds = data.total_paused_seconds || 0;
            activePausedAt = null;
        } catch (error) {
            console.error("Could not resume focus session on server:", error);
        }
    }
    isPaused = false;
    startTimer();
}

async function resetTimer() {
    clearInterval(timer);
    isRunning = false;
    isPaused = false;
    
    if (activeSessionId) {
        try {
            await postJSON("/focus/abandon", { session_id: activeSessionId });
        } catch (error) {
            console.error("Could not abandon focus session:", error);
        }
    }
    
    activeSessionId = null;
    activeStartedAt = null;
    activeTotalPausedSeconds = 0;
    activePausedAt = null;
    activePlannedMinutes = null;
    isBreak = false;
    secondsRemaining = getFocusMinutes() * 60;
    
    const phaseLabel = document.getElementById("phaseLabel");
    if (phaseLabel) phaseLabel.innerText = "Focus Time";
    updateDisplay();
    updateButtonUI();
}

async function sessionFinished() {
    if (!activeSessionId) return;

    try {
        const response = await postJSON("/focus/complete", {
            session_id: activeSessionId,
            note: document.getElementById("brainDumpNotes")?.value || ""
        });

        if (response.success) {
            console.log("Focus session successfully logged:", response);
            if (response.memory_review) showReviewPrompt(response.memory_review);
            await loadStats();
            await loadHistory();
        }
    } catch (error) {
        console.error("Failed to log focus session:", error);
        alert("Could not log session: " + error.message);
    } finally {
        activeSessionId = null;
        activeStartedAt = null;
        activeTotalPausedSeconds = 0;
        activePausedAt = null;
        activePlannedMinutes = null;
        isPaused = false;
        switchPhase();
        updateButtonUI();
        if (PREFS.auto_start_breaks) startTimer();
    }
}

/* Cognitive Engine v3: 1-tap FSRS recall rating after a session on an exam / memorization unit. */
function showReviewPrompt(info) {
    document.getElementById("fsrsPrompt")?.remove();
    const card = document.createElement("section");
    card.id = "fsrsPrompt";
    card.className = "fsrs-prompt";
    card.setAttribute("role", "dialog");
    card.setAttribute("aria-label", "Rate your recall");
    const title = document.createElement("p");
    title.className = "fsrs-title";
    title.textContent = `How well did you remember “${info.title}”?`;
    const row = document.createElement("div");
    row.className = "fsrs-row";
    const result = document.createElement("p");
    result.className = "fsrs-result";
    result.setAttribute("role", "status");
    [["again", "Again"], ["hard", "Hard"], ["good", "Good"], ["easy", "Easy"]].forEach(([value, label]) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `fsrs-btn is-${value}`;
        btn.textContent = label;
        btn.addEventListener("click", async () => {
            row.querySelectorAll("button").forEach(b => { b.disabled = true; });
            try {
                const res = await postJSON("/api/fsrs/review", { task_id: info.task_id, rating: value });
                result.textContent = res.message || "Saved.";
                setTimeout(() => card.remove(), 4500);
            } catch (error) {
                result.textContent = error.message || "Couldn't save the rating.";
                row.querySelectorAll("button").forEach(b => { b.disabled = false; });
            }
        });
        row.appendChild(btn);
    });
    const skip = document.createElement("button");
    skip.type = "button";
    skip.className = "fsrs-skip";
    skip.textContent = "Skip";
    skip.addEventListener("click", () => card.remove());
    card.append(title, row, result, skip);
    document.body.appendChild(card);
    row.querySelector("button")?.focus();
}

function switchPhase() {
    const phaseLabel = document.getElementById("phaseLabel");
    if (!isBreak) {
        const every = PREFS.long_break_every || 4;
        isLongBreak = nextCycleCount() % every === 0;
        if (phaseLabel) phaseLabel.innerText = isLongBreak ? "Long Break" : "Break Time";
        secondsRemaining = (isLongBreak ? (PREFS.long_break_mins || 15) : getBreakMinutes()) * 60;
        isBreak = true;
    } else {
        isBreak = false;
        isLongBreak = false;
        if (phaseLabel) phaseLabel.innerText = "Focus Time";
        secondsRemaining = getFocusMinutes() * 60;
    }
    updateDisplay();
}

async function restoreActiveSession() {
    try {
        const response = await fetch("/focus/active");
        if (!response.ok) return;
        const data = await response.json();
        if (!data.active) return;

        activeSessionId = data.active.id;
        activeStartedAt = data.active.started_at;
        activeTotalPausedSeconds = data.active.total_paused_seconds || 0;
        activePausedAt = data.active.paused_at || null;
        activePlannedMinutes = data.active.planned_minutes || null;
        currentMode = data.active.mode || "pomodoro";
        
        const modeSelect = document.getElementById("modeSelect");
        if (modeSelect) modeSelect.value = currentMode;

        let pausedSoFar = activeTotalPausedSeconds;
        if (activePausedAt) {
            pausedSoFar += Math.floor((Date.now() - new Date(activePausedAt).getTime()) / 1000);
        }
        
        const startTime = new Date(activeStartedAt).getTime();
        const elapsed = Math.max(0, Math.floor((Date.now() - startTime) / 1000) - pausedSoFar);
        secondsRemaining = Math.max(0, (sessionFocusMinutes() * 60) - elapsed);
        
        const phaseLabel = document.getElementById("phaseLabel");
        if (phaseLabel) phaseLabel.innerText = "Focus Time";
        updateDisplay();

        if (secondsRemaining <= 0) {
            await sessionFinished();
        } else if (activePausedAt) {
            isRunning = false;
            isPaused = true;
            updateButtonUI();
        } else {
            startTimer();
        }
    } catch (error) {
        console.error("Could not restore active focus session.", error);
    }
}

// ==========================================
// STATISTICS & HISTORY
// ==========================================
async function loadStats() {
    try {
        const response = await fetch("/get_study_stats");
        if (!response.ok) return;
        const data = await response.json();

        const today = data.today_minutes || 0;
        document.getElementById("todayMinutes").innerText = today;
        document.getElementById("weeklyMinutes").innerText = data.weekly_minutes || 0;
        document.getElementById("totalSessions").innerText = data.total_sessions || 0;
        document.getElementById("totalMinutes").innerText = data.total_minutes || 0;
        document.getElementById("currentStreak").innerText = `${data.current_streak || 0} Days`;
        document.getElementById("bestStreak").innerText = `${data.best_streak || 0} Days`;

        const target = PREFS.daily_goal_mins || 120;
        const pct = Math.min(100, Math.round((today / target) * 100));
        
        const goalFill = document.getElementById("goalFill");
        const goalProgressText = document.getElementById("goalProgressText");
        if (goalFill) goalFill.style.width = `${pct}%`;
        if (goalProgressText) goalProgressText.innerText = `${today} / ${target} mins`;
    } catch (error) {
        console.error("Could not load stats.", error);
    }
}

function switchTab(tabName) {
    document.querySelectorAll(".tab-btn").forEach(btn => btn.classList.remove("active"));
    document.querySelectorAll(".tab-content").forEach(content => content.classList.remove("active"));
    
    const index = tabName === "history" ? 0 : 1;
    document.querySelectorAll(".tab-btn")[index]?.classList.add("active");
    document.getElementById(tabName === "history" ? "tabHistory" : "tabNotes")?.classList.add("active");
}

let _notesSaveTimer = null;

async function loadFocusNotes() {
    const notesElem = document.getElementById("brainDumpNotes");
    if (!notesElem) return;
    try {
        const response = await fetch("/focus/notes");
        if (!response.ok) return;
        const data = await response.json();
        notesElem.value = data.note || "";
    } catch (error) {
        console.error("Could not load focus notes:", error);
    }
}

async function saveFocusNotes(text) {
    try {
        await postJSON("/focus/notes", { note: text });
    } catch (error) {
        console.error("Could not save focus notes:", error);
    }
}

function initFocusNotes() {
    const notesElem = document.getElementById("brainDumpNotes");
    if (!notesElem) return;

    loadFocusNotes();

    notesElem.addEventListener("input", () => {
        clearTimeout(_notesSaveTimer);
        _notesSaveTimer = setTimeout(() => saveFocusNotes(notesElem.value), 800);
    });
}

let activeAudio = null;
let activeBtn = null;

/**
 * Toggles ambient audio playback.
 * @param {HTMLElement} btnElement - The button element passed via `this` in HTML
 * @param {string} type - Sound identifier (e.g., 'pink', 'brown', 'rain', 'cafe', 'fire', 'beta')
 */
function toggleAudio(btnElement, type) {
    const audioMap = {
        pink: "audioPink",
        brown: "audioBrown",
        rain: "audioRain",
        cafe: "audioCafe",
        fire: "audioFire",
        beta: "audioBeta"
    };

    const targetAudioId = audioMap[type] || `audio${type.charAt(0).toUpperCase() + type.slice(1)}`;
    const audio = document.getElementById(targetAudioId);
    
    if (!audio) {
        console.warn("Audio element not found for ID:", targetAudioId);
        return;
    }

    // Toggle OFF if clicking the currently playing sound
    if (activeAudio === audio) {
        audio.pause();
        audio.currentTime = 0;
        if (activeBtn) activeBtn.classList.remove("playing");
        activeAudio = null;
        activeBtn = null;
        return;
    }

    // Stop any previously playing track
    if (activeAudio) {
        activeAudio.pause();
        activeAudio.currentTime = 0;
    }
    if (activeBtn) {
        activeBtn.classList.remove("playing");
    }

    // Play selected track
    audio.play().then(() => {
        if (btnElement && btnElement instanceof HTMLElement) {
            btnElement.classList.add("playing");
            activeBtn = btnElement;
        }
        activeAudio = audio;
    }).catch(err => {
        console.error("Playback error:", err);
    });
}

async function loadHistory() {
    try {
        const response = await fetch("/get_recent_sessions");
        if (!response.ok) return;
        const sessions = await response.json();
        const tbody = document.getElementById("sessionHistoryBody");
        if (!tbody) return;

        if (!sessions.length) {
            tbody.innerHTML = '<tr><td colspan="5" class="empty-msg">No recent sessions found.</td></tr>';
            return;
        }

        tbody.replaceChildren(...sessions.map(session => {
            const row = document.createElement("tr");
            [
                session.task || "General Focus",
                session.mode || "focus",
                `${session.minutes} mins`,
                session.note ? "Saved" : "None",
                session.completed_at ? new Date(session.completed_at).toLocaleDateString() : ""
            ].forEach(value => {
                const cell = document.createElement("td");
                cell.textContent = value;
                row.appendChild(cell);
            });
            return row;
        }));
    } catch (error) {
        console.error("Could not fetch session history.", error);
    }
}

// Global Event Initialization
document.addEventListener("DOMContentLoaded", () => {
    const pomodoroOption = document.querySelector('#modeSelect option[value="pomodoro"]');
    if (pomodoroOption) {
        pomodoroOption.textContent = `Pomodoro (${MODES.pomodoro.focus}m / ${MODES.pomodoro.break}m)`;
    }
    document.getElementById("modeSelect")?.addEventListener("change", loadMode);
    document.getElementById("customFocus")?.addEventListener("input", loadMode);
    document.getElementById("customBreak")?.addEventListener("input", loadMode);

    loadMode();
    loadStats();
    loadHistory();
    restoreActiveSession();
    initFocusNotes();
});






