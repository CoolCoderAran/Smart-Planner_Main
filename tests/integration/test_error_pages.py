"""What people and scripts see when a request goes wrong: a page with a way back for the one, a code for the other, and
never a word about the inside of the server."""
import re

import pytest

import planner_view


def title(r):
    """The status and headline of an error page (after checking that it is one: styled, with links back)."""
    page = r.get_data(as_text=True)
    assert r.mimetype == "text/html" and "landing-tailwind.css" in page and 'href="/"' in page
    return r.status_code, re.search(r"<h1[^>]*>(.+?)</h1>", page, re.S).group(1)


def form(c, path, **fields):
    c.get("/login")
    with c.session_transaction() as s:
        return c.post(path, data={"csrf_token": s["csrf_token"], **fields})


def test_an_address_that_does_not_exist(anon, client):
    assert title(anon.get("/no/such/page")) == (404, "Page not found")
    assert title(client.raw.get("/planner/no-such-page")) == (404, "Page not found")
    r = client.get("/api/no-such-thing")
    assert (r.status_code, r.get_json()) == (404, {"error": "Not found.", "code": "NOT_FOUND"})


def test_a_page_that_is_used_the_wrong_way(anon, client):
    assert title(anon.get("/logout")) == (405, "That didn&#39;t work")
    r = client.get("/planner/add")
    assert (r.status_code, r.get_json()["code"]) == (405, "METHOD_NOT_ALLOWED")


def test_a_form_with_something_that_no_database_can_store(anon):
    assert title(form(anon, "/login", email="ada\0", password="x")) == (400, "That didn&#39;t work")


def test_a_form_that_is_far_too_big(anon):
    """A status without a text of its own is called by its name."""
    status, headline = title(form(anon, "/login", email="x" * 600_000, password="x"))
    assert status == 413 and "Large" in headline


@pytest.mark.allows_500
def test_a_crash_tells_nothing_about_the_server(client, monkeypatch):
    def crash(*_args):
        raise RuntimeError("password=hunter2 in /srv/syllabix/backend/secret.py")
    monkeypatch.setattr(planner_view, "build_view", crash)
    r = client.raw.get("/planner")
    assert title(r) == (500, "Something went wrong")
    script = client.get("/planner/view")
    assert (script.status_code, script.get_json()["code"]) == (500, "UNEXPECTED_ERROR")
    for answer in (r, script):
        assert "hunter2" not in answer.get_data(as_text=True) and "backend" not in answer.get_data(as_text=True)


def test_the_icon_old_browsers_ask_for(anon):
    r = anon.get("/favicon.ico")
    assert r.status_code == 301 and anon.get(r.headers["Location"]).status_code == 200
