"""Feedback / Report a bug: what is stored, what never is, and how much one student can send."""
import pytest

import feedback


@pytest.fixture
def stored(sql):
    return lambda client: sql("SELECT kind, message, route FROM user_feedback WHERE user_id = %s ORDER BY id", client.user_id)


def send(client, message="The calendar is great.", **more):
    return client.post("/api/feedback", json={"message": message, "route": "/calendar", **more})


def test_a_message_is_stored_with_its_page(client, stored):
    r = send(client, "  Dark mode is lovely.\n\nCould it be darker? 🌚 ", kind="idea")
    assert (r.status_code, r.get_json()) == (201, {"success": True, "message": "Thank you. We read every message."})
    assert send(client, "Export fails", kind="bug", route="/planner").status_code == 201
    assert stored(client) == [{"kind": "idea", "message": "Dark mode is lovely.\n\nCould it be darker? 🌚", "route": "/calendar"},
                              {"kind": "bug", "message": "Export fails", "route": "/planner"}]


@pytest.mark.parametrize("address, route", [
    ("/planner?task=17&q=my+diagnosis#plan", "/planner"), ("/planner/task/17/details", "/planner/task/<int:task_id>/details"),
    ("/reset-password/abcDEF123-secret", "/reset-password/<token>"), ("/calendar/feed/s3cr3t-t0ken.ics", "/calendar/feed/<token>.ics"),
    ("/weekly-reset", "/weekly-reset"), ("https://evil.example/planner?token=abc", "unknown"), ("/no/such/page/of-mine", "unknown"),
    ("/api/feedback", "unknown"), ("", "unknown"), (None, "unknown"), ({"a": 1}, "unknown"), ("/" + "x" * 5000, "unknown"), ("javascript:alert(1)", "unknown"),
])
def test_of_an_address_only_the_pattern_is_kept(client, stored, address, route):
    assert send(client, route=address).status_code == 201
    assert stored(client)[0]["route"] == route


def test_passwords_and_keys_in_a_message_are_taken_out(client, stored):
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9P"
    send(client, f"I can’t log in with password: Hunter2-Hunter2 and\nAuthorization: Bearer abcdef0123456789 and {jwt} and {'k' * 48}\x00\x07")
    message = stored(client)[0]["message"]
    assert not any(secret in message for secret in ("Hunter2", "abcdef0123456789", jwt, "k" * 48, "\x07"))
    assert message.startswith("I can’t log in with password: [redacted] and\n") and message.count("[redacted") == 5


@pytest.mark.parametrize("body, code", [
    ({"message": ""}, "MESSAGE_REQUIRED"), ({"message": " \n\x00 "}, "MESSAGE_REQUIRED"), ({}, "MESSAGE_REQUIRED"), ({"message": None}, "MESSAGE_REQUIRED"),
    ({"message": "x y " * 501}, "MESSAGE_TOO_LONG"), ({"message": "Hi", "kind": "praise"}, "INVALID_KIND"), ({"message": "Hi", "kind": ["bug"]}, "INVALID_KIND"),
])
def test_a_message_that_cannot_be_used_is_refused_and_does_not_count(client, stored, body, code):
    for _ in range(7):                                      # more than an hour's allowance
        r = client.post("/api/feedback", json=body)
        assert (r.status_code, r.get_json()["code"]) == (400, code)
    assert stored(client) == [] and send(client, "x y " * 499).status_code == 201


def test_five_messages_an_hour_and_fifteen_a_day(client, make_client, stored, sql):
    def an_hour_passes():
        sql("UPDATE auth_throttle SET created_at = created_at - interval '61 minutes' WHERE bucket LIKE 'feedback/%%'")
    for sent in 5, 10, 15:
        assert [send(client).status_code for _ in range(5)] == [201] * 5
        refused = send(client)
        assert refused.status_code == 429 and refused.get_json()["code"] == "RATE_LIMITED" and len(stored(client)) == sent
        assert int(refused.headers["Retry-After"]) == refused.get_json()["retry_after"] > 0
        an_hour_passes()
    assert "hour" in refused.get_json()["error"]            # the day is used up: it takes until the first ones are a day old
    assert send(client).status_code == 429 and send(make_client()).status_code == 201           # and everybody has their own
    for _ in range(22):
        an_hour_passes()
    assert send(client).status_code == 201


def test_it_takes_a_signed_in_student_and_their_token(client, anon, sql):
    assert anon.post("/api/feedback", json={"message": "x"}).status_code in (302, 401, 403)
    assert client.post("/api/feedback", json={"message": "x"}, csrf=False).status_code == 403
    assert sql.scalar("SELECT count(*) FROM user_feedback WHERE user_id = %s", client.user_id) == 0


def test_the_message_belongs_to_the_student(client, sql, caplog):
    with caplog.at_level("DEBUG"):
        send(client, "Only for the makers", kind="bug")
    assert "Only for the makers" not in caplog.text
    exported = client.get("/settings/export?format=json").get_json()["feedback"]
    assert [(f["kind"], f["message"], f["route"]) for f in exported] == [("bug", "Only for the makers", "/calendar")]
    assert "Only for the makers" in client.get("/settings/export").get_data(as_text=True)
    sql("DELETE FROM users WHERE id = %s", client.user_id)
    assert sql.scalar("SELECT count(*) FROM user_feedback WHERE user_id = %s", client.user_id) == 0


@pytest.mark.parametrize("page", ["/dashboard", "/planner", "/calendar", "/ai", "/focus", "/analytics", "/settings", "/docs", "/weekly-reset"])
def test_every_page_has_the_window_and_one_button_for_it(make_client, page):
    html = make_client(onboarding_completed=True).raw.get(page).get_data(as_text=True)
    assert html.count("data-feedback-open") == html.count('<dialog class="kbd-dialog fb-dialog" id="feedback"') == html.count("feedback.js") == 1
    assert f'maxlength="{feedback.MAX_MESSAGE_LENGTH}"' in html
