/* The microphone of Syllabix AI (backend/voice.py). Press it, speak, press it again: what you meant stands in the message field.
 * Nothing goes to the chat before you press Send.
 *
 * The browser records while the button is lit, for two minutes at most. Only a finished recording leaves it; one that is cancelled
 * before that is thrown away here. If it can't be written down, it stays for another try, so that nobody has to say it twice.
 * (The bars on the dashboard and in the Planner work differently: there the browser itself recognises speech, see quick_add.js.)
 */
(() => {
    "use strict";

    const $ = id => document.getElementById(id);
    const mic = $("voiceMic"), input = $("userInput");
    if (!mic) return;                                   // no key on the server, or a guest of the demo

    const RATE = 16000, LEAST = 0.3, MOST = 120;        // samples and seconds, as in voice.py
    const BLOCKED = "The microphone is blocked. Allow it in your browser’s site settings.";
    const WHY = { NotAllowedError: BLOCKED, SecurityError: BLOCKED, NotFoundError: "No microphone was found.",
                  NotReadableError: "The microphone is busy in another app." };

    let state = "off", now = null;                      // now: the recording this is about, {stream, recorder, pieces, sound, sending}

    /** state: "off", "asking", "listening", "writing", "done" or "failed". `aloud` is for screen readers. Nothing is said aloud
     *  while the microphone listens: it would hear that. */
    function show(next, text = "", aloud = text) {
        state = next;
        mic.setAttribute("aria-pressed", String(state === "listening"));
        mic.setAttribute("aria-busy", String(state === "asking" || state === "writing"));
        $("voiceLine").hidden = !text;
        $("voiceLine").dataset.state = state;
        $("voiceText").textContent = text;
        $("voiceNote").hidden = state !== "listening";
        $("voiceCancel").hidden = state !== "listening" && state !== "writing";
        $("voiceAgain").hidden = !(state === "failed" && now);
        $("voiceSaid").textContent = aloud;
    }
    function fail(why, canTryAgain) {
        if (!canTryAgain) now = null;
        show("failed", why);
    }
    /** The rest happens in finish(). (Pressed twice, the second time finds a recorder that has stopped already.) */
    function stop(take) {
        if (take.recorder && take.recorder.state !== "inactive") take.recorder.stop();
    }
    /** The microphone is let go at once, and the browser's sign for it goes out. */
    function release(take) {
        clearInterval(take.clock);
        if (take.stream) take.stream.getTracks().forEach(track => track.stop());
    }
    function cancel() {
        const take = now;
        now = null;
        if (take) {
            stop(take);
            if (take.sending) take.sending.abort();
            release(take);
        }
        show("off");
    }

    async function start() {
        const take = now = { pieces: [] };
        show("asking");
        try {
            if (!navigator.mediaDevices || !window.MediaRecorder) throw new Error("this browser can’t record");
            take.stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
            if (take !== now) { release(take); return; }                // cancelled while the browser was still asking
            take.recorder = new MediaRecorder(take.stream);
            take.recorder.ondataavailable = e => take.pieces.push(e.data);
            take.recorder.onstop = () => finish(take);                  // also if the microphone is pulled out
            take.recorder.start();
        } catch (err) {
            release(take);
            if (take === now) fail(WHY[err.name] || `The microphone didn’t start: ${err.message}.`);
            return;
        }
        const since = Date.now(), tick = () => {
            const seconds = Math.floor((Date.now() - since) / 1000);
            if (seconds >= MOST) stop(take);
            else show("listening", `Listening… ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")} of 2:00`, "");
        };
        tick();
        take.clock = setInterval(tick, 250);
    }

    async function finish(take) {
        release(take);
        if (take !== now) return;                                       // cancelled
        show("writing", "Writing it down…");
        try { take.sound = await samples(new Blob(take.pieces, { type: take.recorder.mimeType })); } catch (err) { take.sound = []; }
        if (take !== now) return;
        if (take.sound.length < LEAST * RATE) fail("That was too short. Press the microphone, speak, and press it again.");
        else send(take);
    }

    /** The recording as the server wants it: 16-bit samples, 16000 a second, one channel. */
    async function samples(recording) {
        const sound = await new OfflineAudioContext(1, 1, RATE).decodeAudioData(await recording.arrayBuffer());        // (brings it to this rate, too)
        const channels = Array.from({ length: sound.numberOfChannels }, (_, i) => sound.getChannelData(i));
        const out = new Int16Array(Math.min(sound.length, MOST * RATE));
        for (let i = 0; i < out.length; i++) {
            const level = channels.reduce((sum, channel) => sum + channel[i], 0) / channels.length;
            out[i] = Math.max(-1, Math.min(1, level)) * 32767;
        }
        return out;
    }

    async function send(take) {
        show("writing", "Writing it down…");
        take.sending = new AbortController();
        let answer;
        try {
            const response = await fetch("/api/ai/voice", {
                method: "POST", body: take.sound, signal: take.sending.signal,
                headers: { "Content-Type": "audio/pcm", "X-CSRF-Token": getCsrfToken(), "X-Requested-With": "XMLHttpRequest" }
            });
            answer = await response.json().catch(() => ({ error: "That couldn’t be written down. Please try again.", retryable: true }));
        } catch (err) {
            answer = { error: "Syllabix can’t be reached. Check your connection.", retryable: true };
        }
        if (take !== now) return;                                       // cancelled meanwhile
        if (answer.error) { fail(answer.error, answer.retryable); return; }
        if (!answer.text) { fail("Didn’t catch anything. Is your microphone on?"); return; }
        now = null;
        fillInput([input.value.trim(), answer.text].filter(Boolean).join(" "));        // behind what is typed there already
        show("done", "Check it, then send it.", "Your words are in the message field. Check them, then send them.");
        if (matchMedia("(pointer: fine)").matches) input.focus();        // (a phone would open its keyboard over the text)
    }

    mic.addEventListener("click", () => {
        if (state === "listening") stop(now);
        else if (state !== "asking" && state !== "writing") start();
    });
    $("voiceCancel").addEventListener("click", () => { cancel(); mic.focus(); });
    $("voiceAgain").addEventListener("click", () => { mic.focus(); send(now); });
    document.addEventListener("keydown", e => { if (e.key === "Escape" && state !== "off") cancel(); });
    input.addEventListener("input", () => { if (state === "done" || state === "failed") cancel(); });
})();
