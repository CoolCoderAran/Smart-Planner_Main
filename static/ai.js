// ==========================================
// The chat of Syllabix AI. The server keeps the conversations, so they follow the student across devices. An answer arrives
// while it is written (Server-Sent Events). What the model or the student wrote is shown with textContent, never as HTML.
// intelligence.js (the panel beside the chat) and voice.js use some of the functions here.
// ==========================================

function getCsrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || "";
}

const MAX_MESSAGE = 4000;       // characters, as in ai.py
const MAX_PROPOSED_TASKS = 5;
const OFFLINE = "Syllabix can’t be reached. Check your connection.";
const TEXT = window.SPText;     // prefs.js: times, dates and lengths as on every page

let currentThreadId = null;     // null: the next message starts a new conversation
let view = 0;                   // goes up whenever another conversation is shown. What was asked for before that belongs to an older one
let loading = null;             // the conversation that was chosen last, on its way
let proposal = {};              // what waits in the panel: {all, tasks, blocks} and the answer it came with, {message}
let aiConfigured = document.body.dataset.aiConfigured !== "false";
let welcome = null;             // the greeting, as the server wrote it

/** JSON request with CSRF headers. Errors carry .code, .status and .data from the server. */
function postJson(url, payload, method = "POST") {
    return fetch(url, {
        method,
        headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": getCsrfToken(),
            "X-Requested-With": "XMLHttpRequest"
        },
        body: payload === undefined ? undefined : JSON.stringify(payload)
    }).catch(() => { throw new Error(OFFLINE); }).then(answerOf);
}

function getJson(url) {
    return fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" } }).catch(() => { throw new Error(OFFLINE); }).then(answerOf);
}

async function answerOf(response) {
    const data = await response.json().catch(() => ({}));
    if (response.ok) return data;
    const err = new Error(data.error || data.message || "That didn’t work. Please try again.");
    Object.assign(err, { code: data.code, status: response.status, data });
    throw err;
}

function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg"), use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    svg.setAttribute("class", "ic");
    svg.setAttribute("aria-hidden", "true");
    use.setAttribute("href", `#i-${name}`);
    svg.appendChild(use);
    return svg;
}

/** "Tue, Dec 29" from an ISO date. */
function dayText(iso) {
    return TEXT.date(new Date(`${iso}T12:00:00Z`), { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" });
}

/** "5:00 PM" (or 17:00) from HH:MM. */
function timeText(hhmm) {
    const [hours, minutes] = hhmm.split(":").map(Number);
    return TEXT.clock(hours * 60 + minutes);
}

/** "Tue, Dec 29, 5:00 PM". The last minute of a day is just that day. */
function dueText(iso, hhmm) {
    return dayText(iso) + (hhmm && hhmm !== "23:59" ? `, ${timeText(hhmm)}` : "");
}

// ------------------------------------------------------------------
// Status
// ------------------------------------------------------------------

function setAiConfigured(configured) {
    aiConfigured = configured;
    document.body.dataset.aiConfigured = String(configured);          // (ai.css hides the suggestions without it)
    document.getElementById("aiNotConfigured").hidden = configured;
    document.getElementById("terraStatus").classList.toggle("offline", !configured);
    setStatus(false);
}

function setStatus(thinking) {
    document.getElementById("terraStatusText").textContent = !aiConfigured ? "Not available right now" : thinking ? "Thinking…" : "Ready";
}

/** While an answer is on its way, the conversation it belongs to takes no other question. */
function setWaiting(waiting) {
    document.getElementById("userInput").disabled = waiting;
    document.getElementById("sendBtn").disabled = waiting;
    setStatus(waiting);
}

// ------------------------------------------------------------------
// Conversations
// ------------------------------------------------------------------

/** The list of conversations, newest first. The one on the page stays the one on the page. */
async function loadThreads() {
    const select = document.getElementById("threadSelect");
    let threads = [];
    try {
        threads = (await getJson("/api/ai/threads")).threads;
    } catch (e) {
        window.SPToast.error(`Your conversations didn’t load. ${e.message}`);
        return threads;
    }
    select.replaceChildren(new Option("New conversation", ""), ...threads.map(t => new Option(t.title, t.id)));
    select.value = currentThreadId ?? "";
    return threads;
}

function loadThreadMessages(threadId) {
    loading = showThread(threadId);
    return loading;
}

async function showThread(threadId) {
    const chat = document.getElementById("chatMessages"), mine = ++view;
    currentThreadId = threadId;
    document.getElementById("threadSelect").value = threadId ?? "";
    setWaiting(false);
    if (!threadId) {
        showWelcome();
        return;
    }
    let data;
    try {
        data = await getJson(`/api/ai/threads/${threadId}/messages`);
    } catch (e) {
        data = { messages: [{ role: "assistant", content: `This conversation didn’t load. ${e.message}`, status: "error" }] };
    }
    if (mine !== view) return;                                          // another one was chosen meanwhile
    chat.replaceChildren();
    delete chat.dataset.loading;
    data.messages.forEach(m => {
        if (m.role === "user") appendUserBubbleUI(m.content);
        else appendTerraBubbleUI(m.payload && m.payload.message ? { ...m.payload, status: m.status } : { message: m.content, status: m.status });
    });
    if (!data.messages.length) showWelcome();
    const last = data.messages.map(m => Boolean(m.payload && hasProposals(m.payload))).lastIndexOf(true);
    renderProposals(last < 0 ? {} : { ...data.messages[last].payload, message_id: data.messages[last].id });
    if (last >= 0) pointToProposals(chat.children[last].querySelector(".msg-bubble"));
    chat.scrollTop = chat.scrollHeight;
}

function showWelcome() {
    const chat = document.getElementById("chatMessages");
    chat.replaceChildren(welcome.cloneNode(true));
    delete chat.dataset.loading;
    renderProposals({});
}

function newChatThread() {
    loadThreadMessages(null);
    document.getElementById("userInput").focus();
}

async function clearChatHistory() {
    if (!currentThreadId) {
        showWelcome();
        return;
    }
    if (!confirm("Delete this conversation on all your devices? This can’t be undone.")) return;
    try {
        await postJson(`/api/ai/threads/${currentThreadId}/delete`, {});
    } catch (e) {
        window.SPToast.error(e.message);
        return;
    }
    currentThreadId = null;
    const threads = await loadThreads();
    await loadThreadMessages(threads.length ? threads[0].id : null);
}

// ------------------------------------------------------------------
// Bubbles
// ------------------------------------------------------------------

function appendBubble(cls, iconName, text) {
    const chat = document.getElementById("chatMessages"), msgDiv = document.createElement("div");
    const avatar = document.createElement("div"), bubble = document.createElement("div"), p = document.createElement("p");
    msgDiv.className = `message ${cls}`;
    avatar.className = "msg-avatar";
    avatar.appendChild(icon(iconName));
    bubble.className = "msg-bubble";
    p.textContent = text || "";
    bubble.appendChild(p);
    msgDiv.append(avatar, bubble);
    chat.appendChild(msgDiv);
    chat.scrollTop = chat.scrollHeight;
    return { msgDiv, bubble, p };
}

function appendUserBubbleUI(text) {
    return appendBubble("user-message", "user-round", text);
}

/** Appends an assistant bubble; returns handles so streaming can update it in place. */
function appendTerraBubbleUI(data) {
    const handles = appendBubble("terra-message", "sparkles", data.message), look = { error: "is-error", refused: "is-refusal", partial: "is-partial" };
    if (data.refused || look[data.status]) handles.msgDiv.classList.add(data.refused ? "is-refusal" : look[data.status]);
    renderActions(handles.bubble, data.suggested_actions);
    return handles;
}

function renderActions(bubble, actions) {
    if (!Array.isArray(actions) || !actions.length) return;
    const chips = document.createElement("div");
    chips.className = "suggestion-chips";
    actions.forEach(act => {
        const label = typeof act === "object" ? (act.label || act.action || "Go on") : act, btn = document.createElement("button");
        btn.type = "button";
        btn.className = "chip";
        btn.textContent = label;
        btn.addEventListener("click", () => usePrompt(label));
        chips.appendChild(btn);
    });
    bubble.appendChild(chips);
}

// ------------------------------------------------------------------
// Proposals: tasks and study times that came with an answer. They wait until they are added or newer ones come
// ------------------------------------------------------------------

/** 1-5 proposed tasks from a reply; older stored replies carry a single `proposed_task`. */
function proposedTasksOf(data) {
    const tasks = Array.isArray(data.proposed_tasks) ? data.proposed_tasks : data.proposed_task ? [data.proposed_task] : [];
    return tasks.filter(t => t && typeof t === "object" && t.title).slice(0, MAX_PROPOSED_TASKS);
}

function hasProposals(data) {
    return proposedTasksOf(data).length + (data.proposed_schedule || []).length > 0;
}

function renderProposals(data) {
    const tasks = proposedTasksOf(data);
    proposal = { all: tasks, tasks, blocks: data.proposed_schedule || [], message: data.message_id || null };
    renderProposalList();
}

function part(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    node.textContent = text;
    return node;
}

/** "English · Due Sun, Jan 3 · 2 h 30 min", which only breaks between the facts. */
function facts(...texts) {
    const line = part("p", "proposal-meta", "");
    texts.filter(Boolean).forEach((text, i) => line.append(i ? " · " : "", part("span", "", text)));
    return line;
}

/** In the answer's own bubble: what came with it. On a phone the panel is further down, and another tab may be open. */
function pointToProposals(bubble) {
    const { tasks, blocks } = proposal, chip = part("button", "chip is-pointer", "");
    chip.type = "button";
    chip.append(icon("calendar-check"), " " + [tasks.length && TEXT.count(tasks.length, "new task"), blocks.length && TEXT.count(blocks.length, "study block")].filter(Boolean).join(", "));
    chip.addEventListener("click", () => {
        document.querySelector('.intel-tab[data-tab="proposals"]').click();
        document.getElementById("proposalCard").scrollIntoView({ block: "nearest" });
        document.querySelector("#proposalContainer .proposal-add, #applyAll").focus({ preventScroll: true });
    });
    bubble.appendChild(chip);
}

function renderProposalList() {
    const container = document.getElementById("proposalContainer"), { tasks, blocks } = proposal, PRIORITY = { 1: "Top priority", 3: "Low priority" };
    container.replaceChildren();
    document.getElementById("proposalActions").hidden = !tasks.length && !blocks.length;
    document.querySelector("#applyAll span").textContent = tasks.length + blocks.length === 1 ? "Add it" : "Add all";
    if (!tasks.length && !blocks.length) {
        container.appendChild(part("p", "empty-proposal-state", "Nothing is waiting."));
        return;
    }
    if (tasks.length) container.appendChild(part("h4", "", TEXT.count(tasks.length, "new task")));
    tasks.forEach(task => {
        const card = document.createElement("div"), body = document.createElement("div"), add = part("button", "glass-btn proposal-add", "Add");
        card.className = "proposal-item proposal-task";
        body.className = "proposal-task-body";
        body.append(part("strong", "proposal-title", task.title), facts(
            task.subject, task.due_date ? `Due ${dueText(task.due_date, task.due_time)}` : "No due date", PRIORITY[task.priority],
            task.estimated_minutes && TEXT.duration(task.estimated_minutes)));
        add.type = "button";
        add.setAttribute("aria-label", `Add “${task.title}” to your Planner`);
        add.addEventListener("click", () => applyProposals([task], []));
        card.append(body, add);
        container.appendChild(card);
    });
    if (blocks.length) container.appendChild(part("h4", "", TEXT.count(blocks.length, "study block")));
    blocks.forEach(block => {
        const item = document.createElement("div");
        item.className = "proposal-item";
        item.append(part("strong", "proposal-title", block.title || "Study"), facts(dayText(block.date), `${timeText(block.start_time)} – ${timeText(block.end_time)}`));
        container.appendChild(item);
    });
}

/** Adds these to the Planner and the calendar. What is added leaves the list at once and for good (the server notes it with the
 *  answer), so that nothing gets in twice. Undo brings it back into the list. What the server refuses stays. */
async function applyProposals(tasks, blocks) {
    const buttons = document.querySelectorAll("#applyAll, .proposal-add"), from = proposal;
    const undone = back => { if (proposal === from) { back(); renderProposalList(); } if (window.refreshRevisions) window.refreshRevisions(); };
    buttons.forEach(b => { b.disabled = true; });
    try {
        if (tasks.length) {
            const res = await postJson("/planner/accept-proposal", { proposed_tasks: tasks, message_id: from.message });
            from.tasks = from.tasks.filter(t => !tasks.includes(t));
            window.SPToast.applied(tasks.length === 1 ? `“${tasks[0].title}” is in your Planner.` : `${tasks.length} tasks are in your Planner.`,
                                   res.revision_id, () => undone(() => { from.tasks = from.all.filter(t => tasks.includes(t) || from.tasks.includes(t)); }));
        }
        if (blocks.length) {
            const res = await postJson("/api/calendar/apply-schedule", { blocks, message_id: from.message });
            from.blocks = [];
            window.SPToast.applied(res.message, res.revision_id, () => undone(() => { from.blocks = blocks; }));
        }
    } catch (e) {
        window.SPToast.error(e.message);
    }
    if (proposal === from) renderProposalList();
    document.getElementById("applyAll").disabled = false;
    if (window.refreshRevisions) window.refreshRevisions();
}

function applyAllProposals() {
    applyProposals(proposal.tasks, proposal.blocks);
}

// ------------------------------------------------------------------
// Asking (SSE over fetch, so that the CSRF header can be sent)
// ------------------------------------------------------------------

function parseSseBlock(block) {
    let event = "message";
    const dataLines = [];
    block.split("\n").forEach(line => {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
    });
    if (!dataLines.length) return null;
    try {
        return { event, data: JSON.parse(dataLines.join("\n")) };
    } catch (e) {
        return null;
    }
}

/** Asks and shows the answer while it is written. The student may look at another conversation meanwhile, so everything outside
 *  this answer's own bubble is only touched while `ask` is still what the page shows. True if any of an answer came. */
async function streamChat(ask) {
    const shown = () => ask.view === view;
    const response = await fetch("/api/ai/chat/stream", {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "X-CSRF-Token": getCsrfToken(),
            "X-Requested-With": "XMLHttpRequest"
        },
        body: JSON.stringify({ query: ask.text, thread_id: ask.thread })
    }).catch(() => { throw new Error(OFFLINE); });

    if (!response.ok || !response.body) {
        const data = await response.json().catch(() => ({}));
        if (data.code === "THREAD_NOT_FOUND" && ask.thread) {
            // Deleted meanwhile, in Settings or on another device: then this is the first message of a new conversation.
            ask.thread = null;
            if (shown()) {
                currentThreadId = null;
                document.getElementById("chatMessages").replaceChildren(ask.bubble.msgDiv);
                renderProposals({});
            }
            return streamChat(ask);
        }
        const err = new Error(data.error || "Syllabix AI can’t be reached right now. Please try again.");
        err.code = data.code;
        throw err;
    }

    const handles = appendTerraBubbleUI({ message: "" }), look = handles.msgDiv.classList, chat = document.getElementById("chatMessages");
    if (!shown()) handles.msgDiv.remove();
    look.add("is-streaming");
    ask.stored = true;                                      // the server has the question now, whatever becomes of the answer
    let text = "", refusal = "", final = null, buffer = "";
    const reader = response.body.getReader(), decoder = new TextDecoder();
    while (true) {
        const { value, done } = await reader.read().catch(() => ({ done: true }));         // the connection broke
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let idx;
        while ((idx = buffer.indexOf("\n\n")) >= 0) {
            const parsed = parseSseBlock(buffer.slice(0, idx));
            buffer = buffer.slice(idx + 2);
            if (!parsed) continue;
            const { event, data } = parsed;
            if (event === "meta" && data.thread_id) {
                ask.thread = data.thread_id;
                if (shown()) currentThreadId = data.thread_id;
            } else if (event === "delta" && data.text) {          // empty deltas are skipped
                text += data.text;
                handles.p.textContent = text;
            } else if (event === "refusal" && data.text) {
                refusal += data.text;
                look.add("is-refusal");
                handles.p.textContent = refusal;
            } else if (event === "final") {
                final = data;
            } else if (event === "error") {
                look.add(data.partial_text ? "is-partial" : "is-error");
                handles.p.textContent = data.partial_text ? `${data.partial_text}\n\n${data.error}` : data.error;
                if (data.code === "AI_NOT_CONFIGURED") setAiConfigured(false);
            }
            if (shown()) chat.scrollTop = chat.scrollHeight;
        }
    }

    look.remove("is-streaming");
    if (final) {
        handles.p.textContent = final.message || text;
        if (final.refused) look.add("is-refusal");
        renderActions(handles.bubble, final.suggested_actions);
        if (shown() && hasProposals(final)) {
            renderProposals(final);
            pointToProposals(handles.bubble);
        }
    } else if (text && !look.contains("is-partial")) {
        look.add("is-partial");
    } else if (!text && !refusal && !look.contains("is-error")) {
        look.add("is-error");
        handles.p.textContent = "The connection broke before an answer came. Please try again.";
    }
    if (shown()) chat.scrollTop = chat.scrollHeight;
    return Boolean(final || text || refusal);
}

async function handleChatSubmit(event) {
    if (event) event.preventDefault();
    const input = document.getElementById("userInput"), text = input.value.trim();
    if (!text || input.disabled) return;
    if (!aiConfigured) {
        window.SPToast.show("Syllabix AI can’t answer right now. Your message stays in the field.");
        return;
    }
    if (lengthOf(text) > MAX_MESSAGE) {                     // (the note below the field says by how much)
        window.SPToast.show(`That’s too long for one message: ${TEXT.number(lengthOf(text))} of ${TEXT.number(MAX_MESSAGE)} characters.`);
        return;
    }

    fillInput("");
    setWaiting(true);
    await loading;                                          // (a conversation that was just chosen may still be on its way)
    const ask = { text, thread: currentThreadId, view, stored: false, bubble: appendUserBubbleUI(text) }, threadBefore = currentThreadId;
    let answered = false;
    setWaiting(true);
    try {
        answered = await streamChat(ask);
    } catch (err) {
        if (err.code === "AI_NOT_CONFIGURED") setAiConfigured(false);
        if (ask.view === view) appendTerraBubbleUI({ message: err.message, status: "error" });
    }
    if (ask.view === view) {
        setWaiting(false);
        if (!answered) {                                    // nobody types it twice
            if (!ask.stored) ask.bubble.msgDiv.remove();
            fillInput(text);
        }
        input.focus();
        if (currentThreadId !== threadBefore) loadThreads();
    } else {                                                // the student has moved on, and maybe come back
        if (ask.thread && ask.thread === currentThreadId) loadThreadMessages(currentThreadId);
        loadThreads();
    }
}

// ------------------------------------------------------------------
// The message field
// ------------------------------------------------------------------

function lengthOf(text) { return [...text.trim()].length; }           // as the server counts, an emoji is one

/** Puts a text into the message field as if it had been typed there. */
function fillInput(text) {
    const input = document.getElementById("userInput");
    input.value = text;
    input.dispatchEvent(new Event("input", { bubbles: true }));
}

/** The message field is as high as its text, up to six lines, so that a long message can be read before it is sent. Close to the
 *  limit it says how much room is left. */
function fitInput() {
    const input = document.getElementById("userInput"), note = document.getElementById("inputNote"), length = lengthOf(input.value);
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 136)}px`;
    note.hidden = length <= 0.9 * MAX_MESSAGE;
    note.classList.toggle("is-over", length > MAX_MESSAGE);
    note.textContent = note.hidden ? "" : `${TEXT.number(length)} of ${TEXT.number(MAX_MESSAGE)} characters` +
        (length > MAX_MESSAGE ? ". Please shorten it, or send it in parts." : "");
}

function usePrompt(promptText) {
    const input = document.getElementById("userInput");
    if (input.disabled) return;                             // a reply is still on its way
    fillInput(promptText);
    handleChatSubmit();
}

function handleKeyDown(event) {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {       // (composing: Enter picks a character, as in Japanese)
        event.preventDefault();
        handleChatSubmit(event);
    }
}

document.addEventListener("DOMContentLoaded", () => {
    welcome = document.getElementById("welcome");
    document.getElementById("userInput").addEventListener("input", fitInput);
    setAiConfigured(aiConfigured);
    renderProposals({});
    const select = document.getElementById("threadSelect");
    select.addEventListener("change", () => loadThreadMessages(select.value ? Number(select.value) : null));
    loading = loadThreads().then(threads => view ? null : showThread(threads.length ? threads[0].id : null));        // (unless one was chosen meanwhile)
});
