"""Security over HTTP + PostgreSQL, generated from the real route table so a new endpoint is
covered the day it is added:

* every protected route rejects anonymous callers (401 JSON for APIs/AJAX, redirect for pages);
* every state-changing route rejects a request without the CSRF token, signed in or not;
* SQL-injection payloads in every query parameter and in stored text change nothing and leak
  nothing;
* User B can never read or modify any of User A's tasks, rules, sessions, memory units, chat
  threads, revisions, calendar events or proposals (checked against a database snapshot);
* security headers on every response.
"""
import json
import re

import pytest

from support.fakes import completion

PUBLIC = {"home", "about", "login", "signup", "forgot_password", "reset_password", "verify_email", "terms", "privacy",
          "contact", "favicon", "static", "google_signin", "google_signin_callback", "subscribe", "unsubscribe",
          "api_newsletter", "calendar_feed.private_feed", "logout"}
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
    (Page navigations redirect even for XHR by design: see app._auth_redirect.)"""
    for r in (anon.get(url, headers={"X-Requested-With": "XMLHttpRequest"}), anon.get(url)):
        assert r.status_code in (302, 401), r.status_code
        if r.status_code == 302:
            assert not url.startswith("/api/") and r.headers["Location"].endswith("/login")
        else:
            assert r.get_json()["code"] in ("AUTH_REQUIRED", "UNAUTHENTICATED")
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


def test_revoking_other_sessions_bumps_the_session_version(client, sql):
    other = client.other_device()
    r = client.post("/api/settings/sessions/revoke", json={})
    assert r.status_code == 200
    assert sql.scalar("SELECT session_version FROM users WHERE id = %s", client.user_id) == 1
    assert other.get("/api/settings").status_code == 401                      # the old cookie says sv=0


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


# --------------------------------------------------------------------------- isolation
@pytest.fixture
def owned(make_client, seed, sql, use_ai):
    """User A with one of everything; returns (client A, ids, snapshot())."""
    from support.calendar_fakes import vcal, vevent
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
    a.post("/api/calendar/ics/import", json={"text": vcal(vevent("a@x", "A's feed event", "20300106T100000Z", "20300106T110000Z"))})
    connection = sql.scalar("SELECT id FROM calendar_connections WHERE user_id = %s", uid)
    rescue = sql.insert("rescue_proposals", user_id=uid, payload=json.dumps({"plans": []}))
    proposal = sql.insert("ai_proposals", user_id=uid, kind="rebalance", payload=json.dumps({"options": []}))
    ids = dict(task=task, sub=sub, rule=rule, session=session, thread=thread, revision=revision, event=event,
               connection=connection, rescue=rescue, proposal=proposal)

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
    ("POST", "/planner/recurrence/{task}", {"recurrence": "daily"}), ("POST", "/planner/reorder", {"ordered_ids": ["{task}"]}),
    ("POST", "/planner/batch", {"action": "delete", "task_ids": ["{task}"]}),
    ("POST", "/planner/quick-add", {"title": "pwned", "depends_on": ["{task}"]}),
    ("GET", "/api/intelligence/tasks/{task}/dependencies", None),
    ("POST", "/api/intelligence/tasks/{task}/dependencies", {"depends_on": []}),
    ("POST", "/api/telemetry/override", {"task_id": "{task}", "use_my_estimate": True}),
    ("POST", "/api/fsrs/review", {"task_id": "{task}", "rating": "good"}), ("POST", "/api/fsrs/units", {"task_id": "{task}", "enabled": False}),
    ("GET", "/api/rules/{rule}", None), ("POST", "/api/rules/{rule}", {"is_active": False}), ("DELETE", "/api/rules/{rule}", None),
    ("POST", "/api/rules/dry-run", {"rule_id": "{rule}"}),
    ("POST", "/focus/pause", {"session_id": "{session}"}), ("POST", "/focus/complete", {"session_id": "{session}"}),
    ("POST", "/focus/abandon", {"session_id": "{session}"}), ("POST", "/focus/heartbeat", {"session_id": "{session}"}),
    ("POST", "/focus/extend", {"session_id": "{session}", "minutes": 15}), ("GET", "/focus/drift?session_id={session}", None),
    ("POST", "/focus/drift/shift", {"session_id": "{session}"}), ("GET", "/focus/session/{session}/note", None),
    ("POST", "/focus/session/{session}/note", {"note": "pwned"}), ("GET", "/focus/cockpit?task_id={task}", None),
    ("GET", "/api/ai/threads/{thread}/messages", None), ("POST", "/api/ai/threads/{thread}/delete", None),
    ("DELETE", "/api/ai/threads/{thread}", None), ("POST", "/api/ai/chat", {"query": "hi", "thread_id": "{thread}"}),
    ("GET", "/api/intelligence/revisions/{revision}/check", None), ("POST", "/api/intelligence/revisions/{revision}/undo", {}),
    ("POST", "/api/intelligence/revisions/{revision}/restore", {}),
    ("POST", "/api/calendar/events/update/{event}", {"title": "pwned", "start_time": "2030-01-05T10:00", "end_time": "2030-01-05T11:00"}),
    ("POST", "/api/calendar/events/delete/{event}", None), ("POST", "/api/calendar/events/{event}/dismiss-conflict", None),
    ("POST", "/api/calendar/connections/{connection}", {"visible": False}), ("DELETE", "/api/calendar/connections/{connection}", None),
    ("POST", "/api/calendar/connections/{connection}/sync", None), ("POST", "/api/calendar/default-target", {"connection_id": "{connection}"}),
    ("POST", "/api/intelligence/calendars/{connection}", {"is_visible": False}),
    ("POST", "/api/rescue/apply", {"proposal_id": "{rescue}", "plan": "sprint"}),
    ("POST", "/api/intelligence/rebalance/apply", {"proposal_id": "{proposal}"}),
    ("POST", "/api/intelligence/ingest/apply", {"proposal_id": "{proposal}"}),
]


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
def test_another_student_can_never_read_or_change_my_data(owned, make_client, method, path, body):
    a, ids, snapshot = owned
    before = snapshot()
    b = make_client()
    url = path.format(**ids)
    r = b.raw.open(url, method=method, json=fill(body, ids) if body is not None else {},
                   headers={"X-CSRF-Token": b.csrf, "X-Requested-With": "XMLHttpRequest"})
    text = r.get_data(as_text=True)
    no_op = r.status_code == 200 and r.get_json(silent=True) == {"dismissed": False}     # idempotent, user-scoped no-op
    assert r.status_code in (400, 403, 404, 409) or no_op, (r.status_code, text[:200])
    assert "A's essay" not in text and "A's event" not in text and "a-rule" not in text
    assert snapshot() == before


def test_listings_only_ever_show_my_own_rows(owned, make_client):
    b = make_client()
    for url in ("/planner", "/planner/view", "/api/rules", "/api/fsrs/units", "/api/ai/threads", "/api/intelligence/revisions",
                "/api/calendar/connections", "/api/calendar/sync-history", "/planner/insights/rules", "/api/analytics/summary",
                "/api/achievements", "/focus/active", "/get_recent_sessions", "/settings/export"):
        text = b.get(url).get_data(as_text=True)
        assert "A's essay" not in text and "A's event" not in text and "a-rule" not in text and "A's feed event" not in text, url


# --------------------------------------------------------------------------- headers + escaping
@pytest.mark.parametrize("path", ["/", "/login", "/dashboard", "/api/settings"])
def test_security_headers_on_every_response(client, path):
    r = client.raw.get(path)
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


@pytest.mark.parametrize("page", ["/dashboard", "/planner", "/focus", "/analytics", "/calendar"])
def test_user_content_is_html_escaped_on_every_page(client, page):
    client.post("/planner/add", json={"title": "<img src=x onerror=alert(1)> \"quoted\"", "subject": "<b>bold</b>",
                                      "due_date": "2030-01-01"})
    html = client.raw.get(page).get_data(as_text=True)
    assert "<img src=x onerror=alert(1)>" not in html and "<b>bold</b>" not in html
