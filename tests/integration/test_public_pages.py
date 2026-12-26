"""The pages that everybody can open: whom they are talking to, and whether the privacy policy, the terms and the samples say what
the code does. (Whom the pages load things from: tests/unit/test_static_contract.py.)"""
import re
from datetime import datetime

import pytest

import app as appmod
import calendar_engine
import config
import email_service
import settings_store
from calendar_providers import google, microsoft


@pytest.fixture
def text(anon):
    """``text("/privacy")``: what somebody reads there."""
    def read(path, browser=anon):
        page = re.sub(r"<(script|style|svg|title)\b.*?</\1>", " ", browser.get(path).get_data(as_text=True), flags=re.S)
        return " ".join(re.sub(r"<[^>]+>", " ", page).replace("&amp;", "&").split())
    return read


def links(browser, path):
    page = browser.get(path).get_data(as_text=True)
    return [(" ".join(re.sub(r"<[^>]+>", " ", label).split()), href) for href, label in re.findall(r'<a href="([^"]+)"[^>]*>(.*?)</a>', page, re.S)]


# --------------------------------------------------------------------------- who is reading
@pytest.mark.parametrize("path", ["/about", "/privacy", "/terms"])
def test_somebody_who_is_logged_in_is_not_asked_to_log_in(client, path):
    """The menu and the end of the page offered "Log in" and "Sign up" to everybody, and "Open planner" led to the dashboard."""
    found = links(client.raw, path)
    assert ("Open dashboard", "/dashboard") in found and ("Settings", "/settings") in found
    assert not [link for link in found if link[1] in ("/login", "/signup")]


@pytest.mark.parametrize("path", ["/", "/about", "/privacy", "/terms"])
def test_a_visitor_and_a_guest_of_the_demo_are_offered_an_account(anon, start_demo, path):
    found = links(anon, path)
    assert {("Start Free", "/signup"), ("Log in", "/login"), ("Sign up", "/signup")} <= set(found)
    guest = links(start_demo().raw, path)
    assert {("Back to your demo", "/planner"), ("Log in", "/login"), ("Sign up", "/signup")} <= set(guest)
    assert not [link for link in found + guest if link[1] == "/dashboard"]


@pytest.mark.parametrize("path", ["/", "/about", "/privacy", "/terms", "/contact", "/login", "/no-such-page"])
def test_the_year_is_this_year(anon, monkeypatch, path):
    """It was typed in, in four places."""
    class InFiveYears(datetime):
        @classmethod
        def now(cls, tz=None):
            now = datetime.now(tz)
            return now.replace(year=now.year + 5, day=1)
    monkeypatch.setattr(appmod, "datetime", InFiveYears)
    years = re.findall(r"&copy; (\d{4})", anon.get(path).get_data(as_text=True))
    assert years == [str(datetime.now().year + 5)] or (years == [] and path == "/login")


# --------------------------------------------------------------------------- the privacy policy and the terms, and the code
def test_both_name_every_calendar_that_can_be_connected(app, text):
    with app.app_context():
        kinds = [p["id"] for p in calendar_engine.provider_availability()]
    names = {"google": "Google Calendar", "microsoft": "Outlook", "apple": "iCloud Calendar", "ics": "calendar link"}
    assert kinds == list(names)
    for page in (text("/privacy"), text("/terms")):
        assert [name for name in names.values() if name not in page] == []
    assert ".ics file" in text("/privacy") and "app-specific password" in text("/privacy")


def test_the_policy_names_what_we_ask_google_and_microsoft_for(text):
    """If the code ever asks for more, this has to be read again."""
    policy = text("/privacy")
    assert google.SCOPES.split() == ["https://www.googleapis.com/auth/calendar.readonly", "https://www.googleapis.com/auth/calendar.events"]
    assert "From Google we request read access and event-editing access only." in policy
    assert microsoft.SCOPES.split() == ["offline_access", "User.Read", "Calendars.ReadWrite"]
    assert "access to your calendars and to your basic profile" in policy


def test_the_policy_knows_about_the_login_with_google(anon, text, monkeypatch):
    """"We do not use Google to sign you in", it said, below a page with "Continue with Google"."""
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    assert "Continue with Google" in text("/login")
    assert "scope=openid+email+profile&" in anon.get("/auth/google").headers["Location"]
    policy = text("/privacy")
    assert "“Continue with Google”" in policy and "your name, your email address, and the number of your Google Account" in policy
    assert "do not use Google to sign you in" not in policy


def test_the_policy_lists_what_the_download_contains(client, text):
    export = client.get("/settings/export?format=json").get_json()
    words = {"profile": "profile", "settings": "settings", "notepad": "notes", "tasks": "tasks", "rules": "rules", "chats": "Syllabix AI conversations",
             "reviews": "reviews", "focus_sessions": "focus sessions", "events": "events", "achievements": "badges", "feedback": "feedback"}
    assert set(export) - {"exported_at", "note"} == set(words)
    [listed] = re.findall(r"See the data we hold about you and download (.*?) as a JSON or CSV file", text("/privacy"))
    assert [word for word in words.values() if word not in listed] == []


def test_numbers_in_the_policy(text):
    policy = text("/privacy")
    assert email_service.RESTORE_DAYS == 7 and "a link that undoes the change for seven days" in policy
    assert "ends after 24 hours" in policy
    assert settings_store.has_password and "if your account has a password, by entering it" in policy


def test_the_terms_agree_with_the_license(text):
    """They forbade to copy or read the source code, which the repository gives to everybody under the AGPL."""
    terms = text("/terms")
    assert "GNU Affero General Public License, version 3" in terms and "nothing in these Terms limits the rights that it gives you" in terms
    for gone in ("reverse engineer", "extract the source code", "may not copy, duplicate, or adapt", "exclusive property"):
        assert gone not in terms


def test_promises_that_were_not_true(anon, text):
    for path in ("/", "/about"):
        page = text(path)
        assert "waits for your approval, and every change" not in page and "Paste a messy list" not in page and "Deadline Risk" not in page
    assert "the moment your week changes" not in text("/")
    assert "to save." not in text("/")


def test_no_page_calls_the_assistant_by_an_old_name(anon, text):
    for path in ("/", "/about", "/privacy", "/terms", "/login", "/signup"):
        assert not re.search(r"Syllabix Intelligence|\bTerra\b", text(path)), path


def test_configuration_is_not_shown_to_visitors(text):
    """What the owner has to set up is in the README, not on a page."""
    for path in ("/", "/about", "/privacy", "/terms", "/contact"):
        assert config.openai_model() not in text(path) and "API_KEY" not in text(path)
