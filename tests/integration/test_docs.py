"""/docs, the ? window on every page, and pasting a finished rule: all without Syllabix AI."""
import html
import re

import pytest

import app as appmod
import guide
import settings_store

PAGES = {"/dashboard": "dashboard", "/planner": "planner", "/calendar": "calendar", "/ai": "ai", "/focus": "focus",
         "/analytics": "analytics", "/settings": "settings", "/docs": "docs"}


def page(client, path):
    response = client.get(path, xhr=False)
    assert response.status_code == 200, path
    return response.get_data(as_text=True)


def test_docs_needs_an_account(anon):
    response = anon.get("/docs")
    assert response.status_code == 302 and response.location.endswith("/login")


@pytest.mark.parametrize("theme", settings_store.THEMES)
def test_docs_renders_in_every_theme(make_client, theme):
    client = make_client()
    assert client.post("/api/settings", {"changes": {"theme": theme}}).status_code == 200
    body = page(client, "/docs")
    assert f'<html lang="en" data-theme="{theme}">' in body
    assert re.findall(r'<section class="doc-section" id="(\w+)"', body) == ["add", "rules", "thinking", "data", "keys"]
    assert 'id="docSearch"' in body and 'aria-current="page" title="Quick start' in body
    copies = [html.unescape(text) for text in re.findall(r'data-copy="([^"]*)"', body)]
    assert copies == [text for text, _meaning in guide.QUICK_ADD] + ["/rule " + rule["code"] for rule in guide.RULES]
    for word in ("MCTS", "Lisp", "FSRS", ":hard", ":soft"):
        assert word in body
    kinds = re.findall(r'<span class="doc-kind[^>]*>([^<]*)</span>', body)
    assert kinds == [{"hard": "Rule", "soft": "Wish"}[rule["kind"]] for rule in guide.RULES]           # the Planner's words, not the code's


def test_every_link_on_docs_leads_somewhere(client):
    body = page(client, "/docs")
    main = body[body.index('<main class="docs"'):body.index("</main>")]
    links = {html.unescape(link) for link in re.findall(r'href="([^"]+)"', main)} - {"#i-search", "#i-copy"}
    assert {"/planner", "/calendar/export.ics", "/settings/export?format=csv", "/settings/export?format=json"} <= links
    for link in links:
        path, _, anchor = link.partition("#")
        target = page(client, path) if path else body
        assert not anchor or f'id="{anchor}"' in target, link


@pytest.mark.parametrize("path", PAGES)
def test_the_shortcut_window_is_on_every_page_with_the_pages_own_keys_first(client, path):
    body = page(client, path)
    assert body.count('<dialog class="kbd-dialog" id="shortcuts"') == 1 and body.count("shortcuts.js") == 1
    window = body[body.index('id="shortcuts"'):body.index("</dialog>", body.index('id="shortcuts"'))]
    groups = re.findall(r'data-shortcut-page="(\w+)"', window)
    listed = [group["page"] or "everywhere" for group in guide.SHORTCUTS]
    assert sorted(groups) == sorted(listed) and groups[0] == "everywhere"
    assert groups[1] == (PAGES[path] if PAGES[path] in listed else "dashboard")


@pytest.mark.parametrize("path", PAGES)
def test_every_page_can_save(client, path):
    """The scripts read the CSRF token from this tag. Without it on /settings, nothing there could be saved."""
    assert f'<meta name="csrf-token" content="{client.csrf}">' in page(client, path)


def test_shortcuts_belong_to_pages_that_exist():
    assert {group["page"] for group in guide.SHORTCUTS} - {None} <= {name for _prefix, name in appmod._NAV_SECTIONS}


def test_signed_out_pages_have_no_shortcut_window(anon):
    assert 'id="shortcuts"' not in anon.get("/login").get_data(as_text=True)


def test_every_rule_example_can_be_saved_and_is_active_at_once(client, sql, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    for rule in guide.RULES:
        response = client.post("/api/rules", {"lisp_code": rule["code"]})
        assert response.status_code == 201, response.get_json()
    assert sql("SELECT name, kind FROM symbolic_rules WHERE user_id = %s AND is_active ORDER BY id", client.user_id) == [
        {"name": rule["name"], "kind": rule["kind"]} for rule in guide.RULES]
