"""Security over HTTP + PostgreSQL, generated from the real route table so a new endpoint is
covered the day it is added:

* every protected route rejects anonymous callers (401 JSON for APIs/AJAX, redirect for pages);
* every state-changing route rejects a request without the CSRF token, signed in or not;
* SQL-injection payloads in every query parameter and in stored text change nothing and leak
  nothing;
* a dead session (revoked, deleted account, expired, forged) opens nothing anywhere;
* User B can never read or modify any of User A's tasks, rules, sessions, memory units, chat
  threads, revisions, calendar events or proposals (checked against a database snapshot), can't
  tell whether an id of A's exists, and never has A's data in their own schedule; neither can a guest of the demo;
* security headers on every response.
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import safe_json
from support.fakes import completion

PUBLIC = {"home", "about", "login", "signup", "forgot_password", "reset_password", "restore_address", "verify_email", "terms", "privacy",
          "contact", "favicon", "static", "google_signin", "google_signin_callback", "subscribe", "unsubscribe",
          "api_newsletter", "calendar_feed.private_feed", "logout", "health.healthz", "start_demo", "exit_demo"}
CSRF_EXEMPT = {"unsubscribe"}                    # RFC 8058 one-click: the signed token in the URL is the credential
SAMPLE_ARGS = {"int": "999999", "default": "x", "path": "x"}


def build_url(rule):
    url = rule.rule
    for match in re.finditer(r"<(?:(\w+)(?:\([^)]*\))?:)?(\w+)>", rule.rule):
        converter = match.group(1) or "default"
        value = "tasks" if match.group(2) == "target" else SAMPLE_ARGS.get(converter, "x")
        url = url.replace(match.group(0), value)
    return url


def routes(app, methods):
    out = []
    for rule in app.url_map.iter_rules():
        for method in sorted(rule.methods & methods):
            out.append((method, build_url(rule), rule.endpoint))
    return sorted(set(out))


def route_params(methods, include_public=False, exclude=()):
    import app as appmod
    return [pytest.param(m, u, e, id=f"{m} {u}") for m, u, e in routes(appmod.app, methods)
            if (include_public or e not in PUBLIC) and e not in exclude]


# --------------------------------------------------------------------------- authentication
@pytest.mark.parametrize("method, url, endpoint", route_params({"GET"}))
def test_every_protected_page_and_api_rejects_anonymous_readers(anon, method, url, endpoint):
    """Anonymous callers only ever get a 401 (JSON) or a redirect to /login; APIs never redirect.
    (Page navigations redirect even for XHR by design: see auth.require_auth_page.)"""
    for r in (anon.get(url, headers={"X-Requested-With": "XMLHttpRequest"}), anon.get(url)):
        assert r.status_code in (302, 401), r.status_code
        if r.status_code == 302:
            assert not url.startswith("/api/") and r.headers["Location"].endswith("/login")
        else:
            assert r.get_json()["code"] in ("AUTH_REQUIRED", "UNAUTHENTICATED")
            assert r.headers.get("X-Page-Outdated") == "1" or r.get_json()["code"] == "UNAUTHENTICATED"        # toast.js offers to reload
        assert b"<html" not in r.data or b"/login" in r.data


@pytest.mark.parametrize("method, url, endpoint", route_params({"POST", "PUT", "PATCH", "DELETE"}))
def test_every_protected_write_rejects_anonymous_callers_even_with_a_valid_csrf_token(app, method, url, endpoint):
    c = app.test_client()
    c.get("/login")
    with c.session_transaction() as s:
        token = s["csrf_token"]
    r = c.open(url, method=method, json={}, headers={"X-CSRF-Token": token})
    assert r.status_code == 401 and r.get_json()["code"] in ("AUTH_REQUIRED", "UNAUTHENTICATED")


@pytest.mark.parametrize("method, url, endpoint", route_params({"POST", "PUT", "PATCH", "DELETE"}, include_public=True,
                                                             exclude=CSRF_EXEMPT))
def test_every_state_changing_route_requires_the_csrf_token(client, method, url, endpoint):
    r = client.raw.open(url, method=method, json={}, headers={"X-Requested-With": "XMLHttpRequest"})
    assert r.status_code == 403 and r.get_json()["code"] == "CSRF_FAILED"
    assert r.headers["X-Page-Outdated"] == "1" and r.get_json()["error"] == "This page is out of date. Reload it, then try again."
    wrong = client.raw.open(url, method=method, json={}, headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": "nope"})
    assert wrong.status_code == 403


def test_the_only_csrf_exempt_write_is_one_click_unsubscribe_and_its_signed_token_is_the_credential(app, sql, make_user):
    import app as appmod
    import email_service
    exempt = {e for _m, _u, e in routes(appmod.app, {"POST", "PUT", "PATCH", "DELETE"})} & CSRF_EXEMPT
    assert exempt == {"unsubscribe"}
    c = app.test_client()                                                  # a mail client: no session, no CSRF token
    assert c.post("/unsubscribe/forged-token").status_code == 400
    uid = make_user(newsletter_subscribed=True)
    email = sql.scalar("SELECT email FROM users WHERE id = %s", uid)
    with app.app_context():
        token = email_service.make_unsubscribe_token(email)
    assert c.post(f"/unsubscribe/{token}").status_code == 200
    assert sql.scalar("SELECT newsletter_subscribed FROM users WHERE id = %s", uid) is False


def test_a_deleted_account_session_is_cleared(client, sql):
    sql("DELETE FROM users WHERE id = %s", client.user_id)
    assert client.get("/api/settings").status_code == 401
    assert client.raw.get("/dashboard").status_code == 302


@pytest.mark.parametrize("method, url, body, status, code", [
    ("GET", "/api/settings", None, 404, "NOT_FOUND"), ("POST", "/api/settings", {"changes": {"theme": "glass"}}, 400, "VALIDATION_FAILED"),
    ("POST", "/api/onboarding/complete", {"study_mode": "balanced"}, 404, "USER_NOT_FOUND"),
    ("POST", "/api/onboarding/clear-sample", {}, 404, "USER_NOT_FOUND"),
])
def test_an_account_deleted_in_another_tab_while_a_request_is_on_its_way(client, account_deleted_meanwhile, method, url, body, status, code):
    r = client.get(url) if method == "GET" else client.post(url, json=body)
    assert (r.status_code, r.get_json()["code"]) == (status, code)


def test_the_settings_page_of_an_account_that_has_just_been_deleted(client, account_deleted_meanwhile):
    r = client.raw.get("/settings")
    assert r.status_code == 302 and r.headers["Location"].endswith("/login")
    with client.raw.session_transaction() as s:
        assert "user_id" not in s


def test_sample_data_for_an_account_that_is_gone(make_user, sql):
    import sample_seeder
    uid = make_user()
    sql("DELETE FROM users WHERE id = %s", uid)
    assert sample_seeder.seed_sample_week(uid, "balanced") == {"seeded": False, "reason": "no_user"}


def test_revoking_other_sessions_bumps_the_session_version(client, sql):
    other = client.other_device()
    r = client.post("/api/settings/sessions/revoke", json={})
    assert r.status_code == 200
    assert sql.scalar("SELECT session_version FROM users WHERE id = %s", client.user_id) == 1
    assert other.get("/api/settings").status_code == 401                      # the old cookie says sv=0


def signed_cookie(app, data, age_days=0, secret=None):
    """A session cookie exactly as Flask would have issued it ``age_days`` ago."""
    from itsdangerous import TimestampSigner, URLSafeTimedSerializer
    ours = app.session_interface.get_signing_serializer(app)

    class Signer(TimestampSigner):
        def get_timestamp(self):
            return int(time.time()) - age_days * 86400
    keys = [secret] if secret else ours.secret_keys
    return URLSafeTimedSerializer(keys, salt=ours.salt, serializer=ours.serializer, signer=Signer,
                                  signer_kwargs=ours.signer_kwargs).dumps(data)


def with_cookie(app, value):
    c = app.test_client()
    c.set_cookie(app.config["SESSION_COOKIE_NAME"], value)
    return c


@pytest.mark.parametrize("dead", ["revoked", "account deleted", "expired", "forged signature", "demo over"])
def test_a_dead_session_opens_nothing_anywhere(app, make_user, sql, start_demo, dead):
    """Every protected route in the app, reads and writes, with a cookie that used to be good."""
    uid = start_demo().user_id if dead == "demo over" else make_user()
    data = {"user_id": uid, "username": "u", "sv": 0, "csrf_token": "T", **({"demo": True} if dead == "demo over" else {})}
    headers = {"X-CSRF-Token": "T", "X-Requested-With": "XMLHttpRequest"}
    assert with_cookie(app, signed_cookie(app, data)).get("/api/settings").status_code == 200       # the live control
    if dead == "revoked":
        sql("UPDATE users SET session_version = 1 WHERE id = %s", uid)
    elif dead == "account deleted":
        sql("DELETE FROM users WHERE id = %s", uid)
    elif dead == "demo over":
        sql("UPDATE users SET created_at = created_at - interval '1 day' WHERE id = %s", uid)
    cookie = signed_cookie(app, data, age_days=31 if dead == "expired" else 0,
                           secret="not-the-secret-key" if dead == "forged signature" else None)
    opened = []
    for method, url, endpoint in routes(app, {"GET", "POST", "PUT", "PATCH", "DELETE"}):
        if endpoint in PUBLIC or endpoint in CSRF_EXEMPT:
            continue
        r = with_cookie(app, cookie).open(url, method=method, headers=headers, json=None if method == "GET" else {})
        to_login = r.status_code == 302 and r.headers["Location"].endswith("/login")
        # An expired or forged cookie carries no CSRF token either, so writes stop there (403).
        if not (to_login or r.status_code == 401 or (method != "GET" and r.status_code == 403)):
            opened.append((method, url, r.status_code))
    assert opened == []


# --------------------------------------------------------------------------- SQL injection
PAYLOADS = ["' OR '1'='1", "1; DROP TABLE users; --", "1' UNION SELECT password_hash, email FROM users --",
            "%' OR 1=1 --", "\\'; SELECT pg_sleep(5); --", "../../etc/passwd", "1e309", "-1", "😀", "x" * 3000]
QUERIES = ["/api/analytics/summary?range={p}&course={p}", "/api/analytics/export?format=csv&range={p}&course={p}",
           "/api/calendar/feed?start={p}&end={p}", "/focus/cockpit?task_id={p}", "/focus/drift?session_id={p}&extended={p}",
           "/api/risk/summary?compact={p}&refresh={p}", "/api/calendar/sync-history?limit={p}",
           "/api/intelligence/revisions?direction={p}", "/planner?json={p}", "/settings/export?format={p}",
           "/api/telemetry/profile?task_id={p}"]


@pytest.fixture
def victim(make_client, seed):
    a = make_client()
    seed.task(a.user_id, "VICTIM-SECRET-TITLE", subject="TopSecret", estimated_minutes=30)
    return a


@pytest.mark.parametrize("payload", PAYLOADS)
@pytest.mark.parametrize("template", QUERIES)
def test_injection_in_query_parameters_changes_nothing_and_leaks_nothing(client, victim, sql, template, payload):
    users = sql.scalar("SELECT COUNT(*) FROM users")
    r = client.get(template.format(p=payload))
    assert r.status_code < 500
    body = r.get_data(as_text=True)
    assert "VICTIM-SECRET-TITLE" not in body and "password_hash" not in body and "pbkdf2" not in body
    assert sql.scalar("SELECT COUNT(*) FROM users") == users
    assert sql.scalar("SELECT to_regclass('public.users') IS NOT NULL")


@pytest.mark.parametrize("payload", PAYLOADS[:5])
def test_injection_in_stored_text_is_stored_verbatim(client, sql, payload):
    r = client.post("/planner/add", json={"title": f"Essay {payload}", "subject": payload[:100], "notes": payload})
    assert r.status_code in (201, 400)
    if r.status_code == 201:
        row = sql.one("SELECT title, subject, notes FROM planner_tasks WHERE id = %s", r.get_json()["task"]["id"])
        assert row["notes"] == payload.strip()[:5000] and payload.strip()[:50] in row["title"]
    assert sql.scalar("SELECT to_regclass('public.planner_tasks') IS NOT NULL")
    search = client.get("/planner/view").get_json()
    assert all(t["title"] for t in search["tasks"])


# --------------------------------------------------------------------------- hostile values
SOURCES = "".join(path.read_text(encoding="utf-8") for path in (Path(__file__).parents[2] / "backend").rglob("*.py"))
FIELDS = sorted(set(re.findall(r"""(?:\.get\(|\[)["']([a-z]\w*)["']""", SOURCES)))        # every field any view reads, and more
ODD_ITEM = {"id": 10**30, "task_id": "x\0", "title": 5, "start_time": 7, "end_time": None}
HOSTILE = {
    "not an object": None, "NUL and half an emoji": "a\0b\ud83d", "a huge number": 10**30, "a huge number as text": "9" * 40,
    "infinity": float("inf"), "true": True, "a fraction": 1.5, "a list": [1, [2]], "a list of odd objects": [ODD_ITEM], "an object": {"a": 1},
    "the first day": "0001-01-01", "the last day": "9999-12-31", "the last hour": "9999-12-31T23:59",
}


@pytest.mark.parametrize("value", HOSTILE.values(), ids=HOSTILE)
def test_no_write_crashes_whatever_its_fields_contain(owned, app, quota_used, monkeypatch, value):
    """Every write in the app, every field, one kind of nonsense at a time. (503 is the honest answer of a service
    that isn't configured here, such as e-mail.)"""
    a, ids, _snapshot = owned
    monkeypatch.delenv("OPENAI_API_KEY")
    for what in ("rebalances", "rescue plans", "rule previews"):                       # stops before the search, after the parsing
        quota_used(a.user_id, what, 50)
    body = json.dumps({field: value for field in FIELDS} if value is not None else [1])
    crashed = []
    for rule in app.url_map.iter_rules():
        if rule.endpoint in PUBLIC or "revoke" in rule.rule:                           # those would end the session
            continue
        url = re.sub(r"<(?:\w+:)?(\w+?)(?:_id)?>", lambda m: str(ids.get(m.group(1), "tasks" if m.group(1) == "target" else 1)), rule.rule)
        for method in sorted(rule.methods & {"POST", "PUT", "PATCH", "DELETE"}):
            r = a.raw.open(url, method=method, data=body, content_type="application/json",
                           headers={"X-CSRF-Token": a.csrf, "X-Requested-With": "XMLHttpRequest"})
            assert r.status_code != 401, url
            if r.status_code >= 500 and r.status_code != 503:
                crashed.append((method, rule.rule, r.status_code))
    assert crashed == []


@pytest.mark.parametrize("value", ["a%00b", "%ff%fe", "9" * 40, "0001-01-01T00:00:00%2B14:00", "9999-12-31T23:59:59-12:00", "%C2%B2"])
def test_no_page_crashes_whatever_its_address_contains(owned, app, value):
    a, _ids, _snapshot = owned
    query = "&".join(f"{field}={value}" for field in FIELDS if len(field) < 20)
    crashed = []
    for rule in app.url_map.iter_rules():
        if "GET" not in rule.methods or rule.endpoint in PUBLIC:
            continue
        for path in {re.sub(r"<int:\w+>", "9" * 40, re.sub(r"<\w+>", value, rule.rule)), re.sub(r"<[^>]+>", "1", rule.rule)}:
            r = a.raw.get(f"{path}?{query}", headers={"X-Requested-With": "XMLHttpRequest"})
            if r.status_code >= 500 and r.status_code != 503:
                crashed.append((rule.rule, r.status_code))
    assert crashed == []


def test_a_json_body_is_refused_before_it_can_fill_the_memory(client, app):
    """Parsed, a body takes up to 30 times its size, and nobody has to be signed in to send one."""
    body = b'{"title": "' + b"x" * safe_json.MAX_BYTES + b'"}'
    for c, csrf in ((client.raw, client.csrf), (app.test_client(), "none")):
        r = c.post("/planner/add", data=body, content_type="application/json", headers={"X-CSRF-Token": csrf})
        assert r.status_code == (413 if csrf != "none" else 403)
    r = app.test_client().post("/login", data=body, content_type="application/json")             # looks for the token in the body
    assert r.status_code == 413


@pytest.mark.parametrize("token", ["é", "\0", "x" * 10_000])
def test_an_odd_csrf_token_is_simply_wrong(client, token):
    assert client.raw.post("/planner/add", data={"csrf_token": token}, headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 403


@pytest.mark.parametrize("url", ["/api/calendar/google/callback", "/api/calendar/microsoft/callback", "/auth/google/callback"])
def test_an_odd_oauth_state_is_simply_wrong(client, app, monkeypatch, url):
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MS_CLIENT_ID", "MS_CLIENT_SECRET"):
        monkeypatch.setenv(name, "configured")
    c = app.test_client() if url.startswith("/auth") else client.raw
    with c.session_transaction() as s:
        s["google_oauth_state"], s["google_oauth_ts"] = "abc", time.time()
        s["ms_oauth"] = s["google_signin"] = {"state": "abc", "verifier": "v", "nonce": "n", "tz": "UTC", "ts": time.time()}
    r = c.get(url + "?code=x&state=%C3%A9")
    assert r.status_code == 400 or r.headers["Location"].endswith("/login")


# --------------------------------------------------------------------------- isolation
@pytest.fixture
def owned(make_client, seed, sql, use_ai):
    """User A with one of everything; returns (client A, ids, snapshot())."""
    from support.calendar_fakes import vcal, vevent
    from support.clock import days_ahead
    import ai
    a = make_client()
    uid = a.user_id
    task = a.post("/planner/add", json={"title": "A's essay", "estimated_minutes": 60, "due_date": "2030-01-10"}).get_json()["task"]["id"]
    sub = a.post("/planner/subtask/add", json={"parent_id": task, "title": "A's outline"}).get_json()["task"]["id"]
    rule = a.post("/api/rules", json={"lisp_code": "(defrule a-rule :soft (task) 0)"}).get_json()["rule"]["id"]
    session = a.post("/focus/start", json={"task_id": task, "planned_minutes": 25}).get_json()["session_id"]
    a.post("/api/fsrs/units", json={"task_id": task, "enabled": True})
    use_ai(completion(parsed=ai.TerraReply(message="ok", suggested_actions=[], proposed_schedule=[], proposed_tasks=None)))
    thread = a.post("/api/ai/chat", json={"query": "Plan"}).get_json()["thread_id"]
    revision = a.post("/planner/accept-proposal", json={"title": "A's AI task"}).get_json()["revision_id"]
    event = a.post("/api/calendar/events/add", json={"title": "A's event", "start_time": "2030-01-05T10:00",
                                                     "end_time": "2030-01-05T11:00"}).get_json()["event_id"]
    soon = [days_ahead(6, clock).translate({45: "", 58: "", 32: "T"}) + "Z" for clock in ("10:00", "11:00")]
    a.post("/api/calendar/ics/import", json={"text": vcal(vevent("a@x", "A's feed event", *soon))})
    connection = sql.scalar("SELECT id FROM calendar_connections WHERE user_id = %s", uid)
    writable = sql.insert("calendar_connections", user_id=uid, provider="google", display_name="A's Google", can_write=True)
    rescue = sql.insert("rescue_proposals", user_id=uid, payload=json.dumps({"plans": []}))
    proposal = sql.insert("ai_proposals", user_id=uid, kind="rebalance", payload=json.dumps({"options": []}))
    ids = dict(task=task, sub=sub, rule=rule, session=session, thread=thread, revision=revision, event=event,
               connection=connection, writable=writable, rescue=rescue, proposal=proposal)

    def snapshot():
        out = {}
        for table in ("planner_tasks", "symbolic_rules", "focus_sessions", "fsrs_states", "chat_threads", "chat_messages",
                      "ai_revisions", "events", "calendar_connections", "rescue_proposals", "ai_proposals", "task_dependencies"):
            out[table] = sql(f"SELECT * FROM {table} WHERE user_id = %s ORDER BY 1, 2, 3", uid)
        return json.dumps(out, default=str)
    return a, ids, snapshot


ATTACKS = [
    ("GET", "/planner/task/{task}/details", None), ("POST", "/planner/update/{task}", {"title": "pwned"}),
    ("POST", "/planner/toggle/{task}", None), ("POST", "/planner/delete/{task}", None), ("DELETE", "/planner/delete/{sub}", None),
    ("POST", "/planner/subtask/add", {"parent_id": "{task}", "title": "pwned"}),
    ("POST", "/planner/reorder", {"ordered_ids": ["{task}"]}),
    ("POST", "/planner/batch", {"action": "delete", "task_ids": ["{task}"]}), ("POST", "/planner/undo", {"action": "delete", "task_ids": ["{task}"]}),
    ("POST", "/planner/restore/{task}", {}),
    ("POST", "/planner/quick-add", {"title": "pwned", "depends_on": ["{task}"]}),
    ("GET", "/api/intelligence/tasks/{task}/dependencies", None),
    ("GET", "/api/telemetry/profile?task_id={task}", None),
    ("POST", "/api/intelligence/tasks/{task}/dependencies", {"depends_on": []}),
    ("POST", "/api/telemetry/override", {"task_id": "{task}", "use_my_estimate": True}),
    ("POST", "/api/fsrs/review", {"task_id": "{task}", "rating": "good"}), ("POST", "/api/fsrs/units", {"task_id": "{task}", "enabled": False}),
    ("GET", "/api/rules/{rule}", None), ("POST", "/api/rules/{rule}", {"is_active": False}), ("DELETE", "/api/rules/{rule}", None),
    ("PATCH", "/api/rules/{rule}", {"priority": 9}), ("POST", "/api/rules/{rule}/delete", None),
    ("POST", "/focus/start", {"task_id": "{task}", "planned_minutes": 25}), ("POST", "/focus/resume", {"session_id": "{session}"}),
    ("POST", "/focus/checkin", {"session_id": "{session}", "outcome": "done", "rating": "easy"}),
    ("POST", "/focus/pause", {"session_id": "{session}"}), ("POST", "/focus/complete", {"session_id": "{session}"}),
    ("POST", "/focus/abandon", {"session_id": "{session}"}), ("POST", "/focus/heartbeat", {"session_id": "{session}"}),
    ("POST", "/focus/extend", {"session_id": "{session}", "minutes": 15}), ("GET", "/focus/drift?session_id={session}", None),
    ("POST", "/focus/drift/shift", {"session_id": "{session}"}), ("GET", "/focus/session/{session}/note", None),
    ("POST", "/focus/session/{session}/note", {"note": "pwned"}), ("GET", "/focus/cockpit?task_id={task}", None),
    ("GET", "/api/ai/threads/{thread}/messages", None), ("POST", "/api/ai/threads/{thread}/delete", None),
    ("DELETE", "/api/ai/threads/{thread}", None), ("POST", "/api/ai/chat", {"query": "hi", "thread_id": "{thread}"}),
    ("GET", "/api/intelligence/revisions/{revision}/check", None), ("POST", "/api/intelligence/revisions/{revision}/undo", {}),
    ("POST", "/api/intelligence/revisions/{revision}/restore", {}),
    ("POST", "/api/calendar/events/add", {"title": "pwned", "start_time": "2030-01-05T10:00", "end_time": "2030-01-05T11:00", "task_id": "{task}"}),
    ("POST", "/api/calendar/events/update/{event}", {"title": "pwned", "start_time": "2030-01-05T10:00", "end_time": "2030-01-05T11:00"}),
    ("POST", "/api/calendar/events/delete/{event}", None), ("DELETE", "/api/calendar/events/delete/{event}", None),
    ("POST", "/api/calendar/events/{event}/dismiss-conflict", None),
    ("PATCH", "/api/calendar/connections/{connection}", {"visible": False}),
    ("POST", "/api/calendar/connections/{connection}", {"visible": False}), ("DELETE", "/api/calendar/connections/{connection}", None),
    ("POST", "/api/calendar/connections/{writable}/sync", None), ("POST", "/api/calendar/default-target", {"connection_id": "{writable}"}),
    ("PATCH", "/api/calendar/connections/{writable}", {"is_default_target": True}),
    ("POST", "/api/intelligence/calendars/{connection}", {"is_hidden": True}),
    ("POST", "/api/rescue/apply", {"proposal_id": "{rescue}", "plan": "sprint"}),
    ("POST", "/api/intelligence/rebalance/apply", {"proposal_id": "{proposal}"}),
    ("POST", "/api/intelligence/ingest/apply", {"proposal_id": "{proposal}"}),
]


@pytest.fixture(scope="module")
def guest(start_demo):
    return start_demo()


@pytest.fixture(params=["another student", "a guest of the demo"])
def stranger(request, make_client):
    return make_client() if request.param == "another student" else request.getfixturevalue("guest")


def fill(value, ids):
    if isinstance(value, str):
        m = re.fullmatch(r"\{(\w+)\}", value)
        return ids[m.group(1)] if m else value.format(**ids)
    if isinstance(value, list):
        return [fill(v, ids) for v in value]
    if isinstance(value, dict):
        return {k: fill(v, ids) for k, v in value.items()}
    return value


@pytest.mark.parametrize("method, path, body", ATTACKS, ids=[f"{m} {p}" for m, p, _ in ATTACKS])
def test_nobody_else_can_ever_read_or_change_my_data(owned, stranger, method, path, body):
    a, ids, snapshot = owned
    before = snapshot()
    b = stranger
    url = path.format(**ids)
    r = b.raw.open(url, method=method, json=fill(body, ids) if body is not None else {},
                   headers={"X-CSRF-Token": b.csrf, "X-Requested-With": "XMLHttpRequest"})
    text = r.get_data(as_text=True)
    no_op = r.status_code == 200 and r.get_json(silent=True) == {"dismissed": False}     # idempotent, user-scoped no-op
    assert r.status_code in (400, 403, 404, 409) or no_op, (r.status_code, text[:200])
    assert "A's essay" not in text and "A's event" not in text and "a-rule" not in text
    assert snapshot() == before


def test_listings_only_ever_show_my_own_rows(owned, stranger):
    b = stranger
    for url in ("/planner", "/planner/view", "/api/rules", "/api/fsrs/units", "/api/ai/threads", "/api/intelligence/revisions",
                "/api/calendar/connections", "/api/calendar/sync-history", "/planner/insights/rules", "/api/analytics/summary",
                "/api/achievements", "/focus/active", "/get_recent_sessions", "/settings/export", "/planner/export"):
        text = b.get(url).get_data(as_text=True)
        assert "A's essay" not in text and "A's event" not in text and "a-rule" not in text and "A's feed event" not in text, url


def test_the_answer_never_tells_whether_another_students_id_exists(owned, stranger):
    """Same status and same body for A's real ids as for ids that don't exist at all."""
    _a, ids, _snapshot = owned
    nobody = dict.fromkeys(ids, 2_000_000_000)
    b = stranger
    headers = {"X-CSRF-Token": b.csrf, "X-Requested-With": "XMLHttpRequest"}
    tells = []
    for method, path, body in ATTACKS:
        real, none = [b.raw.open(path.format(**who), method=method, json=fill(body, who) if body is not None else {},
                                 headers=headers) for who in (ids, nobody)]
        if (real.status_code, real.get_json(silent=True)) != (none.status_code, none.get_json(silent=True)):
            tells.append((method, path, real.status_code, none.status_code))
    assert tells == []


def test_my_schedule_is_planned_from_my_data_only(make_client, seed):
    """Alice's week is packed, has her own tasks and a rule that forbids everything. None of it
    reaches Bob's rebalance, rescue plans or risk forecast."""
    alice, bob = make_client(), make_client()
    day = datetime.now(timezone.utc).date()
    for offset in range(8):
        date = (day + timedelta(days=offset)).isoformat()
        seed.event(alice.user_id, "ALICE all day", f"{date} 00:00:00", f"{date} 23:59:00")
    seed.task(alice.user_id, "ALICE thesis", due_date=(day + timedelta(days=3)).isoformat(), estimated_minutes=600, priority=1)
    alice.post("/api/rules", json={"lisp_code": "(defrule alice-says-no :hard (task) nil)"})
    mine = seed.task(bob.user_id, "Bob essay", due_date=(day + timedelta(days=4)).isoformat(), estimated_minutes=90)

    plan = bob.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    rescue = bob.post("/api/rescue/propose", json={}).get_json()
    risk = bob.get("/api/risk/summary").get_json()
    assert plan["task_count"] == 1 and plan["options"][0]["blocks"] and plan["rules_at_work"] == []
    for option in plan["options"] + [p["option"] for p in rescue["plans"]]:
        assert {b["task_id"] for b in option["blocks"]} == {mine} and option["unscheduled"] == []
    assert {d["task_id"] for d in risk["deadlines"]} == {mine}
    for answer in (plan, rescue, risk):
        assert "ALICE" not in json.dumps(answer) and "alice-says-no" not in json.dumps(answer)


def test_a_calendar_schedule_never_links_to_another_students_task(client, owned, sql):
    _a, ids, snapshot = owned
    before = snapshot()
    r = client.post("/api/calendar/apply-schedule", json={"blocks": [
        {"task_id": ids["task"], "title": "Mine", "date": "2030-01-05", "start_time": "09:00", "end_time": "10:00"}]})
    assert r.status_code < 300 and snapshot() == before
    assert sql("SELECT planner_task_id, title FROM events WHERE user_id = %s", client.user_id) == [
        {"planner_task_id": None, "title": "Mine"}]


# --------------------------------------------------------------------------- headers + escaping
@pytest.mark.parametrize("path", ["/", "/login", "/dashboard", "/api/settings"])
def test_security_headers_on_every_response(client, path):
    r = client.raw.get(path)
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "Strict-Transport-Security" not in r.headers                                      # http://localhost must keep working


@pytest.mark.parametrize("where, secure", [({"RENDER": "true"}, True), ({"FLASK_ENV": "production"}, True), ({"FLASK_ENV": "development"}, False)],
                         ids=["on Render", "production", "development"])
def test_in_production_the_session_never_travels_unencrypted(where, secure):
    """In a process of its own: the cookie settings are read once, when the app starts."""
    code = ("import app; r = app.app.test_client().get('/login', base_url='https://x.example');"
            "print('Secure' in r.headers['Set-Cookie'], 'max-age' in r.headers.get('Strict-Transport-Security', ''))")
    env = {k: v for k, v in os.environ.items() if k not in ("RENDER", "FLASK_ENV")}
    out = subprocess.run([sys.executable, "-c", code], env=dict(env, **where), cwd=os.path.dirname(safe_json.__file__),
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.split()[-2:] == [str(secure)] * 2, out.stderr[-2000:]


@pytest.mark.parametrize("page", ["/dashboard", "/planner", "/focus", "/analytics", "/calendar"])
def test_user_content_is_html_escaped_on_every_page(client, page):
    client.post("/planner/add", json={"title": "<img src=x onerror=alert(1)> \"quoted\"", "subject": "<b>bold</b>",
                                      "due_date": "2030-01-01"})
    html = client.raw.get(page).get_data(as_text=True)
    assert "<img src=x onerror=alert(1)>" not in html and "<b>bold</b>" not in html
