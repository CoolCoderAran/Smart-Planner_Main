"""Styles, scripts, pictures and sounds: a browser keeps them for as long as they stay the same (backend/static_files.py)."""
import os
import re

import pytest

import static_files

PAGES = ["/", "/login", "/about", "/privacy", "/dashboard", "/planner", "/calendar", "/ai", "/focus", "/analytics", "/settings", "/docs", "/weekly-reset"]


@pytest.mark.parametrize("path", PAGES)
def test_what_a_page_loads_is_kept_for_a_year(app, client, path):
    """Browsers used to ask again for each of about twenty files with every page, and for a sound of 24 megabytes every time."""
    browser = client.other_device().raw if path == "/login" else client.raw
    if path in ("/", "/login"):
        browser.delete_cookie("session")
    page = browser.get(path).get_data(as_text=True)
    addresses = set(re.findall(r'(?:src|href)="(/static/[^"]+)"', page))
    if not os.path.exists(os.path.join(app.static_folder, "landing-tailwind.css")):               # build.sh makes it; the server tests on GitHub run without
        addresses.discard("/static/landing-tailwind.css")
    assert len(addresses) >= 7 and [a for a in addresses if not re.fullmatch(r"/static/[\w./-]+\?v=[0-9a-f]{12}", a)] == []
    for address in addresses:
        answer = browser.get(address)
        assert (answer.status_code, answer.headers["Cache-Control"]) == (200, "public, max-age=31536000"), address


def test_every_other_address_is_asked_for_again(anon):
    for address in "/static/hub.css", "/static/hub.css?v=", "/static/hub.css?v=3.8", "/static/icon-192.png":
        answer = anon.get(address)
        assert (answer.status_code, answer.headers["Cache-Control"]) == (200, "no-cache")
        assert anon.get(address, headers={"If-None-Match": answer.headers["ETag"]}).status_code == 304


def test_a_change_has_a_new_address_at_once(app, tmp_path, monkeypatch):
    monkeypatch.setattr(app, "static_folder", str(tmp_path))
    style = tmp_path / "hub.css"
    style.write_text("a { color: red }")
    with app.test_request_context():
        first = app.url_for("static", filename="hub.css")
        assert app.url_for("static", filename="hub.css") == first
        style.write_text("a { color: tan }")                                            # as long as before
        os.utime(style, ns=(1, 1))                                                      # and from another moment
        second = app.url_for("static", filename="hub.css")
    assert first != second and first.split("?")[0] == second.split("?")[0]
    answer = app.test_client().get(first)                                                # a page that is still open
    assert answer.data == b"a { color: tan }" and answer.headers["Cache-Control"] == "no-cache"
    assert app.test_client().get(second).headers["Cache-Control"] == "public, max-age=31536000"


def test_a_file_that_is_not_there(app, anon):
    assert static_files.version(app.static_folder, "nothing.css") is None
    assert static_files.version(app.static_folder, "../backend/app.py") is None
    with app.test_request_context():
        assert app.url_for("static", filename="nothing.css") == "/static/nothing.css"
    assert anon.get("/static/nothing.css?v=123456789abc").status_code == 404


def test_the_sounds_are_small_and_allowed_here(app):
    """They were 92 MB. The one of pink noise and the one of brown noise said "PERSONAL USE ONLY" about themselves."""
    folder = os.path.join(app.static_folder, "audio")
    sounds = {name: open(os.path.join(folder, name), "rb").read() for name in os.listdir(folder) if name.endswith(".mp3")}
    assert set(sounds) == {"pink.mp3", "brown.mp3", "beta.mp3", "rain.mp3", "cafe.mp3", "fire.mp3"}
    assert sum(map(len, sounds.values())) < 20_000_000 and max(map(len, sounds.values())) < 6_000_000
    assert [name for name, content in sounds.items() if b"use only" in content.replace(b"\0", b"").lower() or b"copyright" in content.lower()] == []
    with open(os.path.join(folder, "SOURCES.txt"), encoding="utf-8") as notes:
        written = notes.read()
    assert [name for name in sounds if name not in written] == []
