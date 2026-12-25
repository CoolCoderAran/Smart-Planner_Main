"""The microphone of Syllabix AI in a real headless browser that really records (tests/e2e/voice.e2e.js). AssemblyAI is the stand-in of
support/fakes.py, which checks every request; what the browser records must arrive there as sound, and only when it should."""
import array
import os
import threading
import uuid

import pytest
from werkzeug.security import generate_password_hash

import voice
from support.node import E2E, checks_from, run_node

PASSWORD = "Str0ng-Passw0rd!"
LONG = "Can you plan my week? The biology lab report is due on Monday, and I have soccer practice on Tuesday and Thursday until six."


def beeps(samples):
    """Where the beeps of the test microphone start. There is one every half second."""
    loud = [i for i, level in enumerate(samples) if abs(level) > 2000]
    return loud[:1] + [later for earlier, later in zip(loud, loud[1:]) if later - earlier > voice.RATE // 10]


@pytest.mark.slow
def test_a_message_is_spoken(node, playwright_node, live_server, assemblyai, sql, monkeypatch):
    sql("DELETE FROM auth_throttle")
    monkeypatch.setattr(voice, "PER_MINUTE", 100)
    email, too_late = f"voice-{uuid.uuid4().hex[:8]}@e2e.test", threading.Event()
    sql.insert("users", username=email.split("@")[0], email=email, password_hash=generate_password_hash(PASSWORD), email_verified=True,
               onboarding_completed=True)
    assemblyai.answers = [
        "Plan my week around the biology exam.", "And there is soccer on Tuesday.",
        lambda request: too_late.wait(4) and "Never seen.",                                 # Esc comes first
        assemblyai.problem(503, "Capacity Exceeded", "try later"), "Second try.",
        {"text": "", "llm_response": None}, "That was long.", LONG]
    code, stdout, stderr = run_node(node, os.path.join(E2E, "voice.e2e.js"), [live_server, email, PASSWORD], env=playwright_node, timeout=130)
    too_late.set()
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 33, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"

    heard = assemblyai.heard
    assert len(heard) == 9                                          # cancelled and accidental ones never got here
    found = [beeps(array.array("h", recording.audio)) for recording in heard]
    gaps = [later - earlier for starts in found for earlier, later in zip(starts, starts[1:])]
    assert all(found) and len(found[0]) >= 3 and all(abs(gap - voice.RATE / 2) < voice.RATE / 20 for gap in gaps), gaps     # sound, at the right speed
    assert heard[3].audio == heard[4].audio                         # "Try again" sent the same one
