// ==========================================
// FOCUS MODE: EXECUTION COCKPIT
// One task, one ring, four controls. The session is mirrored in localStorage and
// heart-beaten to the server, so a refresh or a dropped connection never loses focus time.
// Focus time and breaks are counted by the clock, never by ticks: a page may sleep for an hour.
// The server knows the session, so what happens to it on another device arrives here with the next heartbeat.
// ==========================================
const TEXT = window.SPText;
const MODES = {
    pomodoro: { focus: 25, break: 5 },
    deepwork: { focus: 90, break: 15 },
    quickburst: { focus: 15, break: 3 },
    examcrunch: { focus: 50, break: 10 }
};

// Preferences saved in Settings (window.APP_PREFS, see prefs.js).
const PREFS = window.APP_PREFS || {};

// "Pomodoro" follows the user's default focus/break lengths from Settings.
MODES.pomodoro = {
    focus: PREFS.default_focus_mins || MODES.pomodoro.focus,
    break: PREFS.break_mins || MODES.pomodoro.break
};

let secondsRemaining = (PREFS.default_focus_mins || 25) * 60;
let breakSeconds = 0;                  // length of the break, and when it is over by this device's clock
let breakEndsAt = 0;
let isLongBreak = false;
let currentMode = "pomodoro";          // Pomodoro preset (pomodoro / deepwork / quickburst / examcrunch / custom)
let isBreak = false;
let isRunning = false;
let isPaused = false;
let activeSessionId = null;
let activeStartedAt = null;
let activeTotalPausedSeconds = 0;
let activePausedAt = null;
let activePlannedMinutes = null;

// Cockpit state
const FX = {
    kind: "pomodoro",                  // pomodoro | countdown | flowtime
    task: null,                        // /focus/cockpit task context
    queue: [],
    taskId: null,
    countdownEdited: false,
    flowBreak: null,
    heartbeat: null,
    acts: 0,                           // what was done here so far: an answer from before that is out of date
    looked: 0,
    driftDismissed: null,
    revisionId: null,
    abandonArmed: null,
    mutedAudio: null,
    zen: false,
    checkin: null,
    statusTimer: null
};
// A guest of the demo has a place of their own: what a student who uses this browser finished offline waits for that student.
const MINE = PREFS.demo ? "sp_demo_focus_" : "sp_focus_";
const LIVE_KEY = MINE + "live";
const PENDING_KEY = MINE + "pending";
const BREAK_KEY = MINE + "break";
const KIND_KEY = "sp_focus_kind";
const HEARTBEAT_MS = 30000;

const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
const $ = id => document.getElementById(id);

/**
 * Helper function to send POST requests with JSON payloads. A request that never reached the
 * server (offline, DNS, dropped Wi-Fi) rejects with error.network = true.
 */
function postJSON(url, payload, leaving) {
    return fetch(url, {
        method: "POST",
        keepalive: !!leaving,               // the page may be gone before the answer comes
        headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": csrf,
            "X-Requested-With": "XMLHttpRequest"
        },
        body: JSON.stringify(payload)
    }).catch(err => {
        const e = new Error("You’re offline.");
        e.network = true;
        e.cause = err;
        throw e;
    }).then(async response => {
        let data = {};
        try {
            data = await response.json();
        } catch (_) {
            // Non-JSON error page (e.g. proxy timeout); fall through to generic message.
        }
        if (!response.ok) {
            const e = new Error(data.error || data.message || `Request failed (HTTP ${response.status}).`);
            e.status = response.status;
            e.code = data.code;
            e.data = data;
            throw e;
        }
        return data;
    });
}

async function getJSON(url) {
    const response = await fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" } });
    let data = {};
    try { data = await response.json(); } catch (_) { /* empty */ }
    if (!response.ok) {
        const e = new Error(data.error || `Request failed (HTTP ${response.status}).`);
        e.status = response.status;
        e.data = data;
        throw e;
    }
    return data;
}

// ---------- time ----------
// The server's clock counts: two devices then show the same time left, even if the clock of one of them is wrong.
let clockSkew = 0;
function timeIs(answer) {
    const off = answer && answer.now ? Date.parse(answer.now) - Date.now() : NaN;
    if (!isNaN(off)) clockSkew = Math.abs(off) < 2000 ? 0 : off;
}
function serverNow() { return Date.now() + clockSkew; }

// The ticks come from a worker: a browser slows the timers of a page in the background down to one a minute.
let ticker = null, timer = null;
function startTicking() {
    stopTicking();
    const plain = () => { if (!timer) timer = setInterval(tickTimer, 1000); };
    if (!window.Worker) { plain(); return; }
    ticker = new Worker("/static/ticker.js");
    ticker.onmessage = tickTimer;
    ticker.onerror = plain;
}
function stopTicking() {
    if (ticker) ticker.terminate();
    clearInterval(timer);
    ticker = timer = null;
}

// ---------- crash-safe persistence ----------
function storeGet(key, fallback) {
    try {
        const raw = localStorage.getItem(key);
        return raw ? JSON.parse(raw) : fallback;
    } catch (_) { return fallback; }
}
function storeSet(key, value) {
    try {
        if (value === null || value === undefined) localStorage.removeItem(key);
        else localStorage.setItem(key, JSON.stringify(value));
    } catch (_) { /* private mode / quota: the server copy still exists */ }
}

function saveLive() {
    if (!activeSessionId) return storeSet(LIVE_KEY, null);
    storeSet(LIVE_KEY, {
        session_id: activeSessionId, started_at: activeStartedAt, total_paused_seconds: activeTotalPausedSeconds,
        paused_at: activePausedAt, planned_minutes: activePlannedMinutes, kind: FX.kind, mode: currentMode,
        task_id: FX.taskId, title: FX.task ? FX.task.title : null
    });
}

// A pause / resume / complete / abandon that couldn't reach the server is replayed in order.
function queuePending(url, payload) {
    const list = storeGet(PENDING_KEY, []);
    list.push({ url, payload, at: new Date().toISOString() });
    storeSet(PENDING_KEY, list.slice(-20));
}

async function postOrQueue(url, payload) {
    try {
        return await postJSON(url, payload);
    } catch (error) {
        if (!error.network) throw error;
        queuePending(url, payload);
        return { queued: true };
    }
}

let flushing = false;
async function flushPending() {
    if (flushing) return;
    flushing = true;
    try {
        let list = storeGet(PENDING_KEY, []);
        const waiting = list.length;
        while (list.length) {
            try {
                await postJSON(list[0].url, list[0].payload);
            } catch (error) {
                if (error.network) break;          // still offline: keep the rest for later
                // 4xx: already applied from another tab / expired; drop it
            }
            list = list.slice(1);
            storeSet(PENDING_KEY, list.length ? list : null);
        }
        if (waiting && !list.length) {
            loadStats();
            loadHistory();
        }
    } finally {
        flushing = false;
    }
}

// Length of the focus phase for the session in progress (server value wins
// so a restored session keeps its original length even if settings changed).
function sessionFocusMinutes() {
    if (activeSessionId) return activePlannedMinutes;      // null = Flowtime (open-ended)
    return getFocusMinutes();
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
    if (PREFS.sound_enabled === false || FX.mutedAudio) return;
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

function clampInt(value, lo, hi, fallback) {
    const n = parseInt(value, 10);
    return isNaN(n) ? fallback : Math.max(lo, Math.min(hi, n));
}

function getFocusMinutes() {
    if (FX.kind === "flowtime") return null;
    if (FX.kind === "countdown") return clampInt($("fxCountdownMins")?.value, 1, 600, 45);
    if (currentMode === "custom") {
        const val = parseInt($("customFocus")?.value, 10);
        return isNaN(val) || val < 1 ? 25 : val;
    }
    return MODES[currentMode]?.focus || 25;
}

function getBreakMinutes() {
    if (FX.kind === "flowtime") return FX.flowBreak || 5;
    if (FX.kind === "countdown") return PREFS.break_mins || 5;
    if (currentMode === "custom") {
        const val = parseInt($("customBreak")?.value, 10);
        return isNaN(val) || val < 1 ? 5 : val;
    }
    return MODES[currentMode]?.break || 5;
}

function serverMode() {
    return FX.kind === "pomodoro" ? currentMode : FX.kind;
}

function elapsedSeconds() {
    if (!activeStartedAt) return 0;
    const start = Date.parse(activeStartedAt);
    if (isNaN(start)) return 0;
    let paused = activeTotalPausedSeconds || 0;
    if (activePausedAt) {
        const p = Date.parse(activePausedAt);
        if (!isNaN(p)) paused += Math.max(0, (serverNow() - p) / 1000);
    }
    return Math.max(0, Math.floor((serverNow() - start) / 1000 - paused));
}

function setLabel(button, text) {
    const span = button?.querySelector("span");
    if (span) span.textContent = text;
    else if (button) button.textContent = text;
}

/**
 * Updates button visibility and labels based on exact HTML element IDs:
 * #btnPrimary, #btnPause, #btnEnd (+ cockpit #fxPlus5, #fxComplete)
 */
function updateButtonUI() {
    const btnPrimary = $("btnPrimary");
    const btnPause = $("btnPause");
    const btnEnd = $("btnEnd");
    const plus5 = $("fxPlus5");
    const complete = $("fxComplete");
    if (!btnPrimary || !btnPause || !btnEnd) return;

    const inFocus = !isBreak && !!activeSessionId;
    const show = (el, on) => { if (!el) return; el.style.display = on ? "" : "none"; el.hidden = !on; };
    let state;
    if (!isRunning && !isPaused) {
        state = isBreak ? "break-idle" : "idle";
        show(btnPrimary, true);
        setLabel(btnPrimary, isBreak ? "Start break" : "Start focus");
        show(btnPause, false);
        show(btnEnd, isBreak);
        setLabel(btnEnd, "Skip break");
    } else if (isRunning) {
        state = isBreak ? "break" : "running";
        show(btnPrimary, false);
        show(btnPause, !isBreak);
        btnPause.disabled = false;
        setLabel(btnPause, "Pause");
        show(btnEnd, true);
        setLabel(btnEnd, isBreak ? "Skip break" : "Abandon");
    } else {
        state = "paused";
        show(btnPrimary, true);
        setLabel(btnPrimary, "Resume");
        show(btnPause, false);
        show(btnEnd, true);
        setLabel(btnEnd, "Abandon");
    }
    show(plus5, inFocus && !!activePlannedMinutes);
    show(complete, inFocus);
    disarmAbandon();
    const cockpit = $("focusCockpit");
    if (cockpit) {
        cockpit.dataset.state = state;
        cockpit.dataset.kind = FX.kind;
    }
    renderTaskChrome();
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

    const modeSelect = $("modeSelect");
    if (modeSelect) currentMode = modeSelect.value;

    const customSettings = $("customSettings");
    if (customSettings) {
        customSettings.style.display = currentMode === "custom" ? "grid" : "none";
    }

    isBreak = false;
    const mins = getFocusMinutes();
    secondsRemaining = (mins || 0) * 60;
    $("phaseLabel").textContent = "Focus time";
    updateDisplay();
    updateButtonUI();
}

function fmtClock(total) {
    total = Math.max(0, Math.floor(total));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const mm = String(m).padStart(2, "0");
    const ss = String(s).padStart(2, "0");
    return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

function setRing(fraction) {
    const bar = $("fxRingBar");
    if (!bar) return;
    const f = Math.max(0, Math.min(1, fraction || 0));
    bar.style.strokeDasharray = `${(f * 100).toFixed(2)} 100`;
    bar.style.opacity = f > 0.002 ? "1" : "0";          // a round cap would draw a dot at 0%
}

function updateDisplay() {
    const display = $("timerDisplay");
    if (!display) return;
    const sub = $("fxRingSub");
    if (isBreak) {
        display.textContent = fmtClock(secondsRemaining);
        setRing(breakSeconds ? 1 - secondsRemaining / breakSeconds : 0);
        if (sub) sub.textContent = isLongBreak ? "long break" : "break";
        return;
    }
    const planned = sessionFocusMinutes();
    if (!planned) {                                     // Flowtime: count up
        const el = activeSessionId ? elapsedSeconds() : 0;
        display.textContent = fmtClock(el);
        setRing((el % 3600) / 3600);
        if (sub) sub.textContent = activeSessionId ? "flowing" : "open-ended";
        return;
    }
    display.textContent = fmtClock(secondsRemaining);
    setRing(activeSessionId ? 1 - secondsRemaining / (planned * 60) : 0);
    if (sub) sub.textContent = (activeSessionId ? "of " : "") + TEXT.duration(planned);
}

/** What is left of this session or break right now. An open-ended session always has something left. */
function timeLeft() {
    if (isBreak) return Math.max(0, Math.ceil((breakEndsAt - Date.now()) / 1000));
    const planned = sessionFocusMinutes();
    return planned ? Math.max(0, planned * 60 - elapsedSeconds()) : 1;
}

function tickTimer() {
    if (!isRunning) return;
    secondsRemaining = timeLeft();
    updateDisplay();
    if (secondsRemaining > 0) return;

    stopTicking();
    isRunning = false;
    playChime();
    if (!isBreak) {
        showPhaseNotification("Focus session complete", "Nice work. Time for a break.");
        sessionFinished();
        return;
    }
    const justNow = Date.now() - breakEndsAt < 60000;
    showPhaseNotification("Your break is over", "Ready for the next focus session?");
    storeSet(BREAK_KEY, null);
    switchPhase();
    updateButtonUI();
    if (PREFS.auto_start_focus && justNow) startTimer();        // after an hour with the lid closed nobody may be there
}

async function startTimer() {
    if (isRunning) return;

    try {
        if (!isBreak && !activeSessionId) {
            const planned = getFocusMinutes();
            const data = await postJSON("/focus/start", {
                task_id: FX.taskId || null,
                mode: serverMode(),
                planned_minutes: planned
            });
            timeIs(data);
            FX.acts++;
            activeSessionId = data.session_id;
            activeStartedAt = data.started_at;
            activePlannedMinutes = data.planned_minutes ?? planned;
            activeTotalPausedSeconds = 0;
            activePausedAt = null;
            FX.driftDismissed = null;
            hideDrift();
            setZen(true);
            startHeartbeat();
        }

        if (isBreak) {
            breakEndsAt = Date.now() + secondsRemaining * 1000;
            storeSet(BREAK_KEY, { ends_at: breakEndsAt, seconds: breakSeconds, long: isLongBreak });
        }

        isRunning = true;
        isPaused = false;
        saveLive();
        updateButtonUI();
        startTicking();
        tickTimer(); // Immediate UI update
    } catch (error) {
        if (error.code === "FOCUS_ALREADY_ACTIVE") {
            await restoreActiveSession();
            setStatus("This session was running already, in another tab or on another device.");
            return;
        }
        setStatus(error.network ? "You’re offline. Starting a session needs a connection." : error.message, true);
    }
}

async function pauseTimer() {
    if (!isRunning || isBreak) return;
    stopTicking();
    FX.acts++;
    isRunning = false;
    isPaused = true;
    activePausedAt = new Date(serverNow()).toISOString();
    saveLive();
    updateButtonUI();

    try {
        const data = await postOrQueue("/focus/pause", { session_id: activeSessionId });
        FX.acts++;
        if (data.paused_at && isPaused) {
            activePausedAt = data.paused_at;
            secondsRemaining = timeLeft();
            updateDisplay();
        }
        saveLive();
    } catch (error) {
        didNotWork(error);
    }
}

/** The server refused a pause or its end: the session has changed elsewhere in the meantime, or something is wrong there. */
function didNotWork(error) {
    FX.acts++;
    sendHeartbeat(error.status >= 500 ? error.message : null);
}

async function resumeTimer() {
    if (!activeSessionId || !isPaused) return;
    const pausedFor = activePausedAt ? Math.max(0, (serverNow() - Date.parse(activePausedAt)) / 1000) : 0;
    FX.acts++;
    try {
        const data = await postOrQueue("/focus/resume", { session_id: activeSessionId });
        activeTotalPausedSeconds = data.queued ? activeTotalPausedSeconds + Math.round(pausedFor)
            : (data.total_paused_seconds || 0);
    } catch (error) {
        didNotWork(error);
        return;
    }
    FX.acts++;
    activePausedAt = null;
    startTimer();
}

function disarmAbandon() {
    if (!FX.abandonArmed) return;
    clearTimeout(FX.abandonArmed);
    FX.abandonArmed = null;
    $("btnEnd")?.classList.remove("is-armed");
}

async function resetTimer() {
    // Abandoning a focus session takes two clicks; skipping a break takes one.
    if (activeSessionId && !isBreak && !FX.abandonArmed) {
        const btn = $("btnEnd");
        setLabel(btn, "Confirm abandon");
        btn?.classList.add("is-armed");
        FX.abandonArmed = setTimeout(() => { FX.abandonArmed = null; updateButtonUI(); }, 3500);
        return;
    }
    disarmAbandon();
    stopTicking();
    isRunning = false;
    isPaused = false;
    storeSet(BREAK_KEY, null);

    if (activeSessionId && !isBreak) {
        try {
            const res = await postOrQueue("/focus/abandon", { session_id: activeSessionId });
            setStatus(res.queued ? "Abandoned. The server hears about it when you’re back online." : "Session abandoned. That’s fine, the next one counts again.");
        } catch (error) {
            setStatus(error.message, true);
        }
    }

    endSessionLocally();
    isBreak = false;
    secondsRemaining = (getFocusMinutes() || 0) * 60;

    $("phaseLabel").textContent = "Focus time";
    updateDisplay();
    updateButtonUI();
}

function endSessionLocally() {
    stopHeartbeat();
    activeSessionId = null;
    activeStartedAt = null;
    activeTotalPausedSeconds = 0;
    activePausedAt = null;
    activePlannedMinutes = null;
    isPaused = false;
    storeSet(LIVE_KEY, null);
    hideDrift();
}

async function sessionFinished() {
    if (!activeSessionId) return;
    stopTicking();
    isRunning = false;

    const sessionId = activeSessionId;
    const task = FX.task;
    const elapsed = elapsedSeconds();
    const flowtime = !activePlannedMinutes;
    let response = null;
    try {
        response = await postOrQueue("/focus/complete", {
            session_id: sessionId,
            note: $("brainDumpNotes")?.value || "",
            client_active_seconds: elapsed
        });
        if (response.queued) {
            setStatus("Saved on this device. It counts as soon as you’re back online.");
        } else if (response.success) {
            loadStats();
            loadHistory();
        }
    } catch (error) {
        setStatus("This session couldn’t be saved. " + error.message, true);
    } finally {
        FX.flowBreak = flowtime ? Math.max(5, Math.round(elapsed / 60 / 5)) : null;
        endSessionLocally();
        switchPhase();
        updateButtonUI();
        if (PREFS.auto_start_breaks) startTimer();
    }
    if (response && response.success && !response.already) {
        if (task) openCheckin(sessionId, task, response.minutes);
        else setStatus(`${TEXT.duration(response.minutes)} of focus logged.`);
    }
}

async function completeNow() {
    if (!activeSessionId || isBreak) return;
    playChime();
    await sessionFinished();
}

async function extendSession(minutes) {
    if (!activeSessionId || !activePlannedMinutes) return;
    FX.acts++;
    try {
        const data = await postJSON("/focus/extend", { session_id: activeSessionId, minutes });
        FX.acts++;
        activePlannedMinutes = data.planned_minutes;
        secondsRemaining = timeLeft();
        saveLive();
        updateDisplay();
        updateButtonUI();
        setStatus(`${minutes} minutes more. This session now takes ${TEXT.duration(activePlannedMinutes)}.`);
        if (data.drift) showDrift(data.drift, true);
    } catch (error) {
        setStatus(error.network ? "You’re offline. More time needs a connection." : error.message, true);
    }
}

function switchPhase() {
    if (!isBreak) {
        const every = PREFS.long_break_every || 4;
        isLongBreak = nextCycleCount() % every === 0;
        secondsRemaining = breakSeconds = (isLongBreak ? (PREFS.long_break_mins || 15) : getBreakMinutes()) * 60;
        isBreak = true;
    } else {
        isBreak = false;
        isLongBreak = false;
        secondsRemaining = (getFocusMinutes() || 0) * 60;
    }
    $("phaseLabel").textContent = !isBreak ? "Focus time" : isLongBreak ? "Long break" : "Break";
    updateDisplay();
}

/** A break goes on when the page is loaded again. */
function restoreBreak() {
    const found = storeGet(BREAK_KEY, null);
    if (!found || activeSessionId || isBreak) return;
    if (!(found.ends_at > Date.now())) { storeSet(BREAK_KEY, null); return; }
    isBreak = isRunning = true;
    isLongBreak = !!found.long;
    breakSeconds = found.seconds;
    breakEndsAt = found.ends_at;
    $("phaseLabel").textContent = isLongBreak ? "Long break" : "Break";
    updateButtonUI();
    startTicking();
    tickTimer();
}

function adoptSession(s, fromLocal) {
    activeSessionId = s.id || s.session_id;
    activeStartedAt = s.started_at;
    activeTotalPausedSeconds = s.total_paused_seconds || 0;
    activePausedAt = s.paused_at || null;
    activePlannedMinutes = s.planned_minutes || null;
    const mode = s.mode || "pomodoro";
    if (mode === "countdown" || mode === "flowtime") {
        FX.kind = mode;
    } else {
        FX.kind = "pomodoro";
        currentMode = MODES[mode] || mode === "custom" ? mode : "pomodoro";
        const modeSelect = $("modeSelect");
        if (modeSelect) modeSelect.value = currentMode;
    }
    if (fromLocal && s.kind) FX.kind = s.kind;
    const taskId = s.task_id || null, wanted = FX.taskId;
    if (taskId === wanted) return;
    selectTask(taskId, { keepUrl: false });
    if (wanted && !fromLocal) setStatus("You’re still in this session. Complete or abandon it before you start with another task.");
}

async function restoreActiveSession() {
    let active = null;
    let offline = false;
    try {
        const response = await fetch("/focus/active");
        if (response.ok) active = (await response.json()).active;
        timeIs(active);
    } catch (_) {
        offline = true;
    }
    if (activeSessionId) return;                            // one was started here meanwhile
    const local = storeGet(LIVE_KEY, null);
    if (offline && local && local.session_id) {
        active = local;                                    // no network: trust this device's copy
        setStatus("You’re offline. The session goes on here and is saved when you’re back.");
    } else if (!active && local) {
        storeSet(LIVE_KEY, null);                          // ended in another tab
    }
    if (!active) return;
    try {
        adoptSession(active, offline);
        if (isBreak) stopTicking();                         // a session that began on another device ends the break here
        isBreak = isRunning = false;
        storeSet(BREAK_KEY, null);
        $("phaseLabel").textContent = "Focus time";
        secondsRemaining = timeLeft();
        updateDisplay();
        startHeartbeat();

        if (secondsRemaining <= 0) {
            await sessionFinished();
        } else if (activePausedAt) {
            isRunning = false;
            isPaused = true;
            saveLive();
            updateButtonUI();
        } else {
            setZen(true);
            startTimer();
        }
    } catch (error) {
        console.error("Could not restore active focus session.", error);
    }
}

// ---------- heartbeat + drift ----------
function startHeartbeat() {
    stopHeartbeat();
    FX.heartbeat = setInterval(() => sendHeartbeat(), HEARTBEAT_MS);
    setTimeout(sendHeartbeat, 4000);
}
function stopHeartbeat() {
    clearInterval(FX.heartbeat);
    FX.heartbeat = null;
}
async function sendHeartbeat(problem) {
    if (!activeSessionId || isBreak) return;
    saveLive();
    await flushPending();
    if (storeGet(PENDING_KEY, []).length) return;          // offline: what was done here has to arrive before anything else
    const acts = FX.acts;
    try {
        const data = await postJSON("/focus/heartbeat", { session_id: activeSessionId, active_seconds: elapsedSeconds() });
        if (acts !== FX.acts) return;
        follow(data.session);
        if (typeof problem === "string") setStatus(problem, true);
        if (data.drift) showDrift(data.drift, false);
    } catch (error) {
        if (error.code === "SESSION_NOT_ACTIVE" && acts === FX.acts) {
            stopTicking();
            isRunning = false;
            endSessionLocally();
            isBreak = false;
            loadMode();
            setStatus("This session was ended in another tab or on another device.");
            loadStats();
            loadHistory();
        }
    }
}

/** What has been done to this session in another tab or on another device. */
function follow(session) {
    if (!session || session.id !== activeSessionId) return;
    timeIs(session);
    activeTotalPausedSeconds = session.total_paused_seconds;
    activePausedAt = session.paused_at;
    activePlannedMinutes = session.planned_minutes;
    if (session.paused_at && isRunning) {
        stopTicking();
        isRunning = false;
        isPaused = true;
        setStatus("Paused in another tab or on another device.");
    } else if (!session.paused_at && isPaused) {
        isPaused = false;
        isRunning = true;
        startTicking();
        setStatus("It goes on: you resumed it in another tab or on another device.");
    }
    secondsRemaining = timeLeft();
    saveLive();
    updateDisplay();
    updateButtonUI();
}

/** Back on this page: what happened elsewhere counts at once, not only with the next heartbeat. */
function lookAgain() {
    if (document.hidden || Date.now() - FX.looked < 1000) return;       // (a window that comes to the front says so twice)
    FX.looked = Date.now();
    if (activeSessionId) sendHeartbeat();
    else if (!isBreak) restoreActiveSession();
    loadFocusNotes();
}

function hideDrift() {
    const chip = $("fxDrift");
    if (chip) chip.hidden = true;
}

function showDrift(drift, fromUser) {
    const chip = $("fxDrift");
    if (!chip || !drift) return;
    const key = drift.conflict ? drift.conflict.start : null;
    if (!drift.drift || !drift.message) {
        if (fromUser && drift.triggered) setStatus("That still fits: nothing else on your schedule collides with it.");
        if (!FX.revisionId) hideDrift();
        return;
    }
    if (!fromUser && key && FX.driftDismissed === key) return;
    $("fxDriftMsg").textContent = drift.message;
    $("fxShiftBtn").hidden = !drift.can_shift;
    $("fxExtendBtn").hidden = !activePlannedMinutes;
    $("fxUndoBtn").hidden = true;
    FX.revisionId = null;
    chip.dataset.key = key || "";
    chip.hidden = false;
}

async function shiftRestOfDay() {
    if (!activeSessionId) return;
    const btn = $("fxShiftBtn");
    btn.disabled = true;
    $("fxDriftMsg").textContent = "Planning the rest of today again…";
    try {
        const data = await postJSON("/focus/drift/shift", { session_id: activeSessionId });
        const n = (data.shifted || []).length;
        $("fxDriftMsg").textContent = n
            ? `Moved ${TEXT.count(n, "study block")}: ${data.shifted.map(b => b.title).slice(0, 2).join(", ")}${n > 2 ? ` and ${n - 2} more` : ""}.`
            : "Your schedule fits as it is. Nothing moved.";
        FX.revisionId = data.revision_id || null;
        $("fxShiftBtn").hidden = true;
        $("fxExtendBtn").hidden = true;
        $("fxUndoBtn").hidden = !FX.revisionId;
        FX.driftDismissed = $("fxDrift").dataset.key || null;
    } catch (error) {
        $("fxDriftMsg").textContent = error.network ? "You’re offline. Try that again when you’re back." : error.message;
    } finally {
        btn.disabled = false;
    }
}

async function undoShift() {
    if (!FX.revisionId) return;
    try {
        await postJSON(`/api/intelligence/revisions/${FX.revisionId}/undo`, {});
        $("fxDriftMsg").textContent = "Your study blocks are back where they were.";
        FX.revisionId = null;
        $("fxUndoBtn").hidden = true;
    } catch (error) {
        $("fxDriftMsg").textContent = error.data && error.data.code === "REVISION_CONFLICT"
            ? "Some of these blocks have changed since. Syllabix AI → History lets you choose what to keep."
            : error.network ? "You’re offline. Try that again when you’re back." : error.message;
    }
}

// ---------- task context ----------
function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
        if (v === null || v === undefined || v === false) return;
        if (k === "class") node.className = v;
        else if (k === "text") node.textContent = v;
        else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
        else node.setAttribute(k, v === true ? "" : v);
    });
    children.flat().forEach(c => { if (c !== null && c !== undefined) node.append(c); });
    return node;
}

/** How long it will take: the student's estimate, and what their focus sessions say about it (as in the Planner). */
function calibrationText(task) {
    const c = task && task.calibration;
    if (!c || !c.estimate) return "";
    if (c.opt_out || c.basis === "none" || c.applied_minutes === c.estimate) return `Planned for ${TEXT.duration(c.estimate)}.`;
    return c.text;
}

function renderTaskChrome() {
    const task = FX.task;
    const idle = !activeSessionId && !isRunning && !isPaused;
    $("fxTitle").textContent = task ? task.title : (idle && !isBreak ? "What are you focusing on?" : "General focus");
    const course = $("fxCourse");
    course.hidden = !(task && task.subject);
    if (task && task.subject) course.textContent = `#${task.subject}`;
    const why = $("fxWhy");
    const headline = task && task.why ? task.why.headline : "";
    why.hidden = !headline;
    why.textContent = headline;
    const calib = $("fxCalib");
    const text = calibrationText(task);
    calib.hidden = !text || !idle;
    calib.textContent = text;
    $("fxQueue").hidden = !idle || isBreak || !!FX.taskId;
    $("fxChangeTask").hidden = !idle || isBreak || !FX.taskId;
    $("fxSetup").hidden = !idle || isBreak;
    document.querySelectorAll(".fx-kind").forEach(b => b.setAttribute("aria-checked", String(b.dataset.kind === FX.kind)));
    document.querySelectorAll(".fx-kind-opts").forEach(o => { o.hidden = o.dataset.for !== FX.kind; });
}

function renderQueue() {
    const list = $("fxQueueList");
    if (!list) return;
    list.replaceChildren(...FX.queue.map(item => el("li", {},
        el("button", { type: "button", class: "fx-qitem" + (item.live ? " is-live" : ""), "data-task-id": item.task_id,
                       onclick: () => selectTask(item.task_id) },
            el("span", { class: "fx-qtitle", text: item.title }),
            el("span", { class: "fx-qmeta" },
                item.subject ? el("span", { class: "fx-course", text: `#${item.subject}` }) : null,
                el("span", { class: "fx-qlabel" + (item.source === "mcts" ? " is-mcts" : ""), text: item.label }),
                item.minutes ? el("span", { class: "fx-qest", text: TEXT.duration(item.minutes) }) : null)))));
    if (!FX.queue.length) {
        const hasTasks = $("taskSelect").options.length > 1;
        list.append(el("li", { class: "fx-qempty" }, hasTasks ? "Nothing scheduled. Pick a task below, or just press Start focus."
            : ["No tasks yet. Press Start focus for a free session, or ", el("a", { href: "/planner", text: "add a task" }), "."]));
    }
}

function renderContext() {
    const task = FX.task;
    $("fxCtxEmpty").hidden = !!task;
    ["fxCtxWhy", "fxCtxSubs", "fxCtxNotes"].forEach(id => { $(id).hidden = true; });
    if (!task) return;
    const why = task.why || { chips: [], detail: [] };
    if (why.chips.length || why.detail.length) {
        $("fxCtxWhy").hidden = false;
        $("fxWhyChips").replaceChildren(...why.chips.map(c => el("li", { class: "fx-chip", text: c })));
        $("fxWhyDetail").replaceChildren(...why.detail.map(d => el("li", { text: d })));
    }
    if (task.subtasks.length) {
        $("fxCtxSubs").hidden = false;
        renderSubtasks();
    }
    if (task.notes) {
        $("fxCtxNotes").hidden = false;
        $("fxNotes").textContent = task.notes;
    }
}

function renderSubtasks() {
    const subs = FX.task ? FX.task.subtasks : [];
    $("fxSubCount").textContent = `${subs.filter(s => s.completed).length}/${subs.length}`;
    $("fxSubs").replaceChildren(...subs.map(s => el("li", {},
        el("label", { class: "fx-sub" + (s.completed ? " is-done" : "") },
            el("input", { type: "checkbox", checked: s.completed, onchange: e => toggleSubtask(s, e.target) }),
            el("span", { text: s.title })))));
}

async function toggleSubtask(sub, box) {
    box.disabled = true;
    try {
        const data = await postJSON(`/planner/toggle/${sub.id}`, {});
        sub.completed = !!(data.task && data.task.completed);
    } catch (error) {
        box.checked = sub.completed;
        setStatus(error.network ? "You’re offline. That step isn’t saved yet: tick it again when you’re back." : error.message, true);
    } finally {
        box.disabled = false;
        renderSubtasks();
    }
}

async function loadCockpit(taskId) {
    try {
        const data = await getJSON("/focus/cockpit" + (taskId ? `?task_id=${encodeURIComponent(taskId)}` : ""));
        FX.queue = data.queue || [];
        FX.task = data.task || null;
    } catch (error) {
        if (error.status === 404) {
            FX.task = null;
            FX.taskId = null;
            FX.queue = (error.data && error.data.queue) || FX.queue;
            setStatus("That task is no longer open.", true);
        }
    }
    const c = FX.task && FX.task.calibration;
    if (c && c.applied_minutes && !FX.countdownEdited && !activeSessionId) {
        const box = $("fxCountdownMins");
        if (box) box.value = c.applied_minutes;
        if (FX.kind === "countdown") loadMode();
    }
    renderQueue();
    renderContext();
    updateButtonUI();
}

function selectTask(taskId, opts) {
    opts = opts || {};
    FX.taskId = taskId ? Number(taskId) : null;
    if (!FX.taskId) FX.task = null;
    const select = $("taskSelect");
    if (select) select.value = FX.taskId ? String(FX.taskId) : "";
    if (opts.keepUrl !== false) {
        try {
            const url = new URL(window.location.href);
            if (FX.taskId) url.searchParams.set("task_id", FX.taskId);
            else url.searchParams.delete("task_id");
            history.replaceState(null, "", url);
        } catch (_) { /* old browser */ }
    }
    loadCockpit(FX.taskId);
    renderTaskChrome();
}

function setKind(kind) {
    if (activeSessionId || isRunning) return;
    FX.kind = kind;
    storeSet(KIND_KEY, kind);
    loadMode();
}

// ---------- check-in ----------
function openCheckin(sessionId, task, minutes) {
    const modal = $("fxCheckin");
    FX.checkin = { sessionId, task, outcome: "progress", rating: null };
    $("fxCheckinKicker").textContent = `${TEXT.duration(minutes)} logged`;
    $("fxCheckinTask").textContent = task.title + (task.subject ? `  ·  #${task.subject}` : "");
    $("fxFollowup").value = "";
    $("fxFollowup").hidden = true;
    $("fxReflection").value = "";
    $("fxCheckinErr").textContent = "";
    const mem = task.memory;
    $("fxFsrs").hidden = !(mem && mem.rate);
    document.querySelectorAll(".fx-rate").forEach(b => {
        b.setAttribute("aria-checked", "false");
        const p = mem && mem.preview ? mem.preview[b.dataset.rating] : null;
        b.querySelector("small").textContent = p ? p.label : "";
    });
    document.querySelectorAll(".fx-outcome").forEach(b => b.setAttribute("aria-checked", String(b.dataset.outcome === "progress")));
    modal.hidden = false;
    $("workspace").setAttribute("inert", "");           // Tab stays in the window
    setZen(false);
    modal.querySelector(".fx-outcome[data-outcome='done']")?.focus();
}

function closeCheckin() {
    $("fxCheckin").hidden = true;
    $("workspace").removeAttribute("inert");
    FX.checkin = null;
    $("btnPrimary").focus();
}

async function submitCheckin(event) {
    event.preventDefault();
    const ck = FX.checkin;
    if (!ck) return;
    const save = $("fxCheckinSave");
    save.disabled = true;
    $("fxCheckinErr").textContent = "";
    try {
        const data = await postJSON("/focus/checkin", {
            session_id: ck.sessionId, outcome: ck.outcome, rating: ck.rating,
            reflection: $("fxReflection").value, followup_title: $("fxFollowup").value
        });
        closeCheckin();
        const bits = [];
        if (data.task_completed) bits.push("Marked done.");
        else if (data.outcome === "progress") bits.push("Progress logged.");
        if (data.followup) bits.push(`Added “${data.followup.title}”.`);
        if (data.review) bits.push(`${data.review.rating[0].toUpperCase() + data.review.rating.slice(1)} · next review in ${data.review.label}.`);
        const v = data.velocity || {};
        if (v.before && v.after && v.after.minutes !== v.before.minutes) bits.push(`A task like this now gets ${TEXT.duration(v.after.minutes)} in new plans, not ${TEXT.duration(v.before.minutes)}.`);
        setStatus(bits.join(" ") || "Saved.");
        if (data.task_completed) selectTask(data.followup ? data.followup.id : null);
        else loadCockpit(FX.taskId);
    } catch (error) {
        $("fxCheckinErr").textContent = error.network ? "You’re offline. Try again in a moment." : error.message;
    } finally {
        save.disabled = false;
    }
}

function pickRadio(selector, button, attr) {
    document.querySelectorAll(selector).forEach(b => b.setAttribute("aria-checked", String(b === button)));
    return button.dataset[attr];
}

// ---------- calm chrome: zen, drawer, sound, status ----------
function setZen(on) {
    FX.zen = !!on;
    document.body.classList.toggle("fx-zen", FX.zen);
    $("fxZenBtn")?.setAttribute("aria-pressed", String(FX.zen));
}

function setContext(open) {
    const ctx = $("fxCtx");
    if (!ctx) return;
    ctx.hidden = !open;
    $("fxCtxBtn")?.setAttribute("aria-expanded", String(open));
    $("focusCockpit")?.classList.toggle("has-ctx", open);
}

function setSoundMenu(open) {
    const menu = $("fxSoundMenu");
    if (!menu) return;
    menu.hidden = !open;
    $("fxSoundBtn")?.setAttribute("aria-expanded", String(open));
    if (open) (menu.querySelector('[aria-checked="true"]') || menu.querySelector(".fx-sound")).focus();
}

function syncSoundUI() {
    const playing = activeAudio && !activeAudio.paused;
    const type = playing ? activeAudio.id.replace(/^audio/, "").toLowerCase() : "";
    document.querySelectorAll(".fx-sound").forEach(b => b.setAttribute("aria-checked", String(b.dataset.sound === type)));
    const use = $("fxSoundBtn")?.querySelector("use");
    if (use) use.setAttribute("href", playing ? "#i-volume-2" : "#i-volume-x");
}

/** "" is silence. */
function selectSound(type) {
    const next = type ? $("audio" + type[0].toUpperCase() + type.slice(1)) : null;
    FX.mutedAudio = null;
    if (next === activeAudio) return;
    if (activeAudio) {
        activeAudio.pause();
        activeAudio.currentTime = 0;
    }
    activeAudio = next;
    if (next) next.play().catch(() => {
        if (activeAudio === next) activeAudio = null;
        syncSoundUI();
        setStatus("That sound doesn’t play right now. Try another one.", true);
    });
    setTimeout(syncSoundUI, 150);
}

function toggleMute() {
    if (activeAudio && !activeAudio.paused) {
        FX.mutedAudio = activeAudio;
        activeAudio.pause();
        setStatus("Muted. Press M to bring the sound back.");
    } else if (FX.mutedAudio) {
        FX.mutedAudio.play().catch(() => {});
        FX.mutedAudio = null;
        setStatus("Sound on.");
    } else {
        setStatus("No ambient sound playing. Pick one from the sound menu.");
    }
    setTimeout(syncSoundUI, 150);
}

function setStatus(text, isError) {
    const node = $("fxStatus");
    if (!node) return;
    node.textContent = text || "";
    node.classList.toggle("is-error", !!isError);
    clearTimeout(FX.statusTimer);
    if (text) FX.statusTimer = setTimeout(() => { node.textContent = ""; }, 7000);
}

function isTyping(target) {
    return target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName));
}

function onKeydown(event) {
    if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
    if (!$("fxCheckin").hidden) {
        if (event.key === "Escape") { closeCheckin(); event.preventDefault(); }
        return;
    }
    if (event.key === "Escape") {
        if (!$("fxSoundMenu").hidden) { setSoundMenu(false); $("fxSoundBtn").focus(); return; }
        if (!$("fxCtx").hidden) { setContext(false); $("fxCtxBtn").focus(); return; }
        if (isTyping(event.target)) { event.target.blur(); return; }
        if (FX.zen) { setZen(false); event.preventDefault(); }
        return;
    }
    if (isTyping(event.target)) return;
    if (event.code === "Space" || event.key === " ") {
        if (event.target && /^(BUTTON|A|SUMMARY)$/.test(event.target.tagName)) return;   // let buttons activate
        if (isRunning && !isBreak) { event.preventDefault(); pauseTimer(); }
        else if (isPaused) { event.preventDefault(); resumeTimer(); }
    } else if (event.key === "m" || event.key === "M") {
        event.preventDefault();
        toggleMute();
    }
}

// ==========================================
// STATISTICS & HISTORY
// ==========================================
const MODE_NAMES = { pomodoro: "Pomodoro", deepwork: "Deep work", quickburst: "Quick burst", examcrunch: "Exam crunch",
                     custom: "Custom timer", countdown: "Countdown", flowtime: "Flowtime" };

async function loadStats() {
    try {
        const data = await getJSON("/get_study_stats");
        const goal = PREFS.daily_goal_mins || 120;
        $("weeklyMinutes").textContent = TEXT.duration(data.weekly_minutes);
        $("totalSessions").textContent = TEXT.number(data.total_sessions);
        $("totalMinutes").textContent = TEXT.duration(data.total_minutes);
        $("currentStreak").textContent = TEXT.count(data.current_streak, "day");
        $("bestStreak").textContent = TEXT.count(data.best_streak, "day");
        $("goalFill").style.width = `${Math.min(100, Math.round((data.today_minutes / goal) * 100))}%`;
        $("goalProgressText").textContent = `${TEXT.duration(data.today_minutes)} of ${TEXT.duration(goal)}`;
    } catch (_) { /* no connection: the figures stay as they are */ }
}

function switchTab(name) {
    document.querySelectorAll(".fx-tab").forEach(tab => {
        const on = tab.dataset.tab === name;
        tab.setAttribute("aria-selected", String(on));
        tab.tabIndex = on ? 0 : -1;
        $(tab.getAttribute("aria-controls")).hidden = !on;
    });
}

/** "2026-12-25T01:30:00+05:30", the student's own time, as "Fri, Dec 25" */
function dayOf(iso) {
    return TEXT.date(new Date(iso.slice(0, 10) + "T12:00:00"), { weekday: "short", month: "short", day: "numeric" });
}

async function loadHistory() {
    let sessions;
    try {
        sessions = await getJSON("/get_recent_sessions");
    } catch (_) {
        return;
    }
    const list = $("sessionHistory");
    if (!sessions.length) {
        list.replaceChildren(el("li", { class: "fx-history-empty", text: "Finish a session and it shows up here." }));
        return;
    }
    list.replaceChildren(...sessions.map(s => el("li", {},
        el("div", { class: "fx-history-head" },
            el("strong", { text: s.task }),
            el("span", { text: `${MODE_NAMES[s.mode] || "Focus"} · ${TEXT.duration(s.minutes)} · ${dayOf(s.completed_at)}` })),
        noteOf(s.note))));
}

/** A short note stands there, a long one opens. */
function noteOf(note) {
    if (!note) return null;
    const first = note.split("\n")[0];
    if (first === note && note.length <= 90) return el("p", { class: "fx-history-note", text: note });
    return el("details", { class: "fx-history-note" }, el("summary", {}, el("span", { text: first })), el("p", { text: note }));
}

// ---------- notepad ----------
const NOTES = { saved: "", timer: null };

async function loadFocusNotes() {
    const box = $("brainDumpNotes");
    try {
        const data = await getJSON("/focus/notes");
        if (box.value !== NOTES.saved) return;              // the student is writing: that counts
        NOTES.saved = data.note || "";
        if (box.value !== NOTES.saved) box.value = NOTES.saved;
    } catch (_) { /* no connection */ }
}

async function saveFocusNotes(leaving) {
    const box = $("brainDumpNotes"), text = box.value, state = $("notesState");
    clearTimeout(NOTES.timer);
    NOTES.timer = null;
    if (text === NOTES.saved) return;
    try {
        await postJSON("/focus/notes", { note: text }, leaving === true);
        NOTES.saved = text;
        state.textContent = "Saved";
        state.classList.remove("is-error");
    } catch (error) {
        state.textContent = error.network ? "You’re offline. This is saved as soon as you’re back." : `Not saved. ${error.message}`;
        state.classList.add("is-error");
        if (error.network) NOTES.timer = setTimeout(saveFocusNotes, 15000);
    }
}

function initFocusNotes() {
    loadFocusNotes();
    $("brainDumpNotes").addEventListener("input", () => {
        clearTimeout(NOTES.timer);
        $("notesState").textContent = "";
        NOTES.timer = setTimeout(saveFocusNotes, 800);
    });
}

let activeAudio = null;

// Global Event Initialization
document.addEventListener("DOMContentLoaded", () => {
    const pomodoroOption = document.querySelector('#modeSelect option[value="pomodoro"]');
    if (pomodoroOption) {
        pomodoroOption.textContent = `Pomodoro: ${MODES.pomodoro.focus} min, ${MODES.pomodoro.break} min break`;
    }
    $("modeSelect")?.addEventListener("change", loadMode);
    $("customFocus")?.addEventListener("input", loadMode);
    $("customBreak")?.addEventListener("input", loadMode);
    $("fxCountdownMins")?.addEventListener("input", () => { FX.countdownEdited = true; loadMode(); });
    document.querySelectorAll(".fx-kind").forEach(b => b.addEventListener("click", () => setKind(b.dataset.kind)));
    $("taskSelect")?.addEventListener("change", e => selectTask(e.target.value || null));
    $("fxChangeTask")?.addEventListener("click", () => selectTask(null));
    $("fxPlus5")?.addEventListener("click", () => extendSession(5));
    $("fxComplete")?.addEventListener("click", completeNow);
    $("fxExtendBtn")?.addEventListener("click", () => extendSession(15));
    $("fxShiftBtn")?.addEventListener("click", shiftRestOfDay);
    $("fxUndoBtn")?.addEventListener("click", undoShift);
    $("fxDriftClose")?.addEventListener("click", () => { FX.driftDismissed = $("fxDrift").dataset.key || "x"; hideDrift(); });
    $("fxZenBtn")?.addEventListener("click", () => setZen(!FX.zen));
    $("fxCtxBtn")?.addEventListener("click", () => setContext($("fxCtx").hidden));
    $("fxCtxClose")?.addEventListener("click", () => { setContext(false); $("fxCtxBtn").focus(); });
    $("fxSoundBtn")?.addEventListener("click", () => setSoundMenu($("fxSoundMenu").hidden));
    document.querySelectorAll(".fx-sound").forEach(b => b.addEventListener("click", () => { selectSound(b.dataset.sound); setSoundMenu(false); $("fxSoundBtn").focus(); }));
    document.addEventListener("click", e => {
        const path = e.composedPath ? e.composedPath() : [];
        if (!$("fxSoundMenu").hidden && !path.some(n => n.classList && n.classList.contains("fx-pop-wrap"))) setSoundMenu(false);
    });
    document.querySelectorAll(".fx-outcome").forEach(b => b.addEventListener("click", () => {
        if (!FX.checkin) return;
        FX.checkin.outcome = pickRadio(".fx-outcome", b, "outcome");
        $("fxFollowup").hidden = FX.checkin.outcome !== "followup";
        if (FX.checkin.outcome === "followup") $("fxFollowup").focus();
    }));
    document.querySelectorAll(".fx-rate").forEach(b => b.addEventListener("click", () => {
        if (!FX.checkin) return;
        FX.checkin.rating = FX.checkin.rating === b.dataset.rating ? null : pickRadio(".fx-rate", b, "rating");
        if (!FX.checkin.rating) b.setAttribute("aria-checked", "false");
    }));
    $("fxCheckinForm")?.addEventListener("submit", submitCheckin);
    $("fxCheckinSkip")?.addEventListener("click", closeCheckin);
    document.querySelectorAll(".fx-tab").forEach(tab => tab.addEventListener("click", () => switchTab(tab.dataset.tab)));
    document.addEventListener("keydown", onKeydown);
    window.addEventListener("online", async () => { await flushPending(); lookAgain(); });
    window.addEventListener("pagehide", () => { saveLive(); saveFocusNotes(true); });
    document.addEventListener("visibilitychange", () => { if (document.hidden) saveFocusNotes(true); else lookAgain(); });
    window.addEventListener("focus", lookAgain);

    const storedKind = storeGet(KIND_KEY, null);
    if (["pomodoro", "countdown", "flowtime"].includes(storedKind)) FX.kind = storedKind;
    const initialTask = $("focusCockpit")?.dataset.taskId || new URLSearchParams(location.search).get("task_id");
    FX.taskId = initialTask ? Number(initialTask) : null;

    loadMode();
    loadCockpit(FX.taskId);
    loadStats();
    loadHistory();
    flushPending().then(restoreActiveSession).then(restoreBreak);
    initFocusNotes();
});
