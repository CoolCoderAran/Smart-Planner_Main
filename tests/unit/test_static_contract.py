"""Static front-end contract, no server needed: the four themes define the full semantic token
set, themed stylesheets use tokens instead of literal colours, required assets exist, and the
production build checks for them."""
import os
import re

import pytest

import settings_store

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
THEMES = ("obsidian", "modern", "glass", "midnight")
TOKENS = ["--bg-canvas", "--bg-surface", "--bg-elevated", "--border-hairline", "--text-primary", "--text-secondary",
          "--accent-primary", "--accent-soft"]
LITERAL_COLOUR = r"#[0-9a-fA-F]{3,8}\b|rgba?\("


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as fh:
        return fh.read()


def test_exactly_four_themes_with_obsidian_as_the_default():
    assert settings_store.THEMES == THEMES and settings_store.DEFAULT_THEME == "obsidian"


@pytest.mark.parametrize("theme", THEMES)
def test_every_theme_defines_the_full_semantic_contract(theme):
    css = read("static/hub.css")
    block = re.search(r'(?:^|\n)(?:[^\n{]*\[data-theme="%s"\][^\n{]*)\{(.*?)\n\}' % theme, css, re.S).group(1)
    assert [v for v in TOKENS if v + ":" not in block] == []


def test_obsidian_matches_the_brief():
    css = read("static/hub.css")
    for token in ("--bg-canvas: #09090B", "--bg-surface: #111114", "--border-hairline: rgba(255, 255, 255, 0.08)",
                  "--text-primary: #FAFAFA", "--text-secondary: #A1A1AA"):
        assert token in css


def test_dashboard_and_shell_css_only_use_literal_colours_for_the_theme_swatches():
    css = read("static/dashboard.css") + read("static/shell.css")
    assert len(re.findall(LITERAL_COLOUR, css)) == 8            # the 4 theme-preview swatches x 2 stops


@pytest.mark.parametrize("sheet", ["static/tour.css", "static/analytics.css", "static/docs.css"])
def test_feature_stylesheets_are_fully_theme_driven(sheet):
    css = read(sheet)
    assert "var(--" in css
    assert re.findall(LITERAL_COLOUR, css) == []


def test_tour_css_uses_the_semantic_tokens():
    tour = read("static/tour.css")
    assert all(t in tour for t in ("var(--bg-elevated)", "var(--border-hairline)", "var(--text-primary)",
                                   "var(--accent-primary)"))


@pytest.mark.parametrize("path", [
    "static/vendor/driver/driver.js.iife.js", "static/vendor/driver/driver.css", "static/vendor/driver/LICENSE",
    "static/onboarding.js", "static/tour.js", "templates/partials/onboarding_modal.html",
    "templates/partials/sample_banner.html", "backend/sample_seeder.py", "backend/terra_context.py",
    "backend/onboarding.py", "static/planner_nlp.js", "static/analytics.js", "static/study.js",
])
def test_required_files_exist(path):
    assert os.path.isfile(os.path.join(ROOT, path))


def test_the_build_fails_fast_when_a_runtime_file_is_missing():
    build = read("build.sh")
    for path in ("static/tour.js", "static/vendor/driver/driver.js.iife.js", "templates/partials/onboarding_modal.html",
                 "backend/sample_seeder.py", "backend/terra_context.py", "backend/guide.py", "templates/docs.html",
                 "templates/partials/shortcuts.html", "static/shortcuts.js"):
        assert path in build


def test_tailwind_scans_the_partials_and_scripts_that_use_its_classes():
    config = read("tailwind.config.js")
    assert all(x in config for x in ("partials/onboarding_modal.html", "partials/sample_banner.html",
                                     "static/onboarding.js", "static/tour.js"))


def test_no_test_scripts_ship_inside_the_backend_package():
    assert not [n for n in os.listdir(os.path.join(ROOT, "backend")) if re.search(r"(smoke|_test)\.py$|^test_", n)]


def test_tests_wait_on_conditions_never_on_fixed_sleeps():
    """A fixed sleep is either too short on a slow machine (a flake) or too long everywhere else. Tests wait
    on conditions: Playwright's waits, tests/e2e/jsdom/wait.js, or a polling loop with a deadline."""
    polling_loops = {os.path.join("tests", "support", "dbtools.py"),      # polls the pool until idle, with a deadline
                     os.path.join("tests", "e2e", "jsdom", "wait.js"),    # the condition-wait helpers themselves
                     os.path.join("tests", "unit", "test_static_contract.py")}
    fixed = re.compile(r"\bwaitForTimeout\(|\btime\.sleep\(|(?<![\w.])sleep\(|setTimeout\(\s*r\s*,\s*[1-9]")
    offenders = []
    for folder, dirs, files in os.walk(os.path.join(ROOT, "tests")):
        dirs[:] = [d for d in dirs if d not in ("node_modules", "__pycache__", ".out")]
        for name in files:
            if not name.endswith((".py", ".js")):
                continue
            rel = os.path.relpath(os.path.join(folder, name), ROOT)
            if rel in polling_loops:
                continue
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                offenders += [f"{rel}:{n}" for n, line in enumerate(fh, 1) if fixed.search(line)]
    assert not offenders, offenders
