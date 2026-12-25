"""The in-app guide: /docs and the lists that the page, the ``?`` window and the welcome steps share.

Every example here is shown to students as something that works, so tests/unit/test_guide.py runs each
one through the real quick-add parser and the real rule engine.
"""
from __future__ import annotations

from flask import Blueprint, render_template

from auth import require_auth_page

guide_bp = Blueprint("guide", __name__)

# (what to type, what Syllabix makes of it)
QUICK_ADD = (
    ("Lab report fri 5pm p1 #bio 45m", "Due Friday at 5 PM, top priority, course Bio, 45 minutes of work."),
    ("Read chapter 4 tomorrow 30m", "Due tomorrow, 30 minutes."),
    ("Essay outline in 3 days high priority 2 hours", "Plain words work too: P1, due in three days, 2 hours."),
    ("Problem set every mon/wed 8pm #calc 1h", "Comes back every Monday and Wednesday at 8 PM."),
    ("Write up results after “Run experiment” 1h30", "Waits until the task “Run experiment” is done."),
    ("Study guide wed of week 3 #history", "Counts from the semester start you set in Syllabix AI."),
    ("Study group thu 3-4pm", "Thursday at 3 PM, for an hour."),
    ("Review “The Day After Tomorrow” by friday !", "What stands in quotes stays a title. The ! makes it top priority."),
)

RULES = (
    {"name": "no-late-math", "kind": "hard", "title": "No math after 7 PM",
     "code": """(defrule no-late-math :hard "No math after 7 PM." (task slot)
  (not (and (string-equal (task-course task) "Math")
            (> (slot-end-hour slot) 19.0))))"""},
    {"name": "sunday-mornings-off", "kind": "hard", "title": "Keep Sunday mornings free",
     "code": """(defrule sunday-mornings-off :hard "Keep Sunday mornings free." (slot)
  (not (and (eq (slot-day-of-week slot) :sun)
            (< (slot-hour slot) 12.0))))"""},
    {"name": "three-hours-a-day", "kind": "hard", "title": "At most 3 hours of study blocks a day",
     "code": """(defrule three-hours-a-day :hard "At most 3 hours a day." (state slot)
  (<= (+ (slot-load-today state slot) (slot-minutes slot)) 180))"""},
    {"name": "rest-after-exams", "kind": "hard", "title": "Leave 30 minutes free after an exam",
     "code": """(defrule rest-after-exams :hard "30 minutes free after an exam." (state slot)
  (every (lambda (e)
           (or (not (search "exam" (string-downcase (event-title e))))
               (< (minutes-since-event-end e slot) 0)
               (>= (minutes-since-event-end e slot) 30)))
         (day-events state slot)))"""},
    {"name": "hard-work-at-my-peak", "kind": "soft", "title": "Prefer peak hours for difficult tasks",
     "code": """(defrule hard-work-at-my-peak :soft "Difficult tasks in peak hours." (task slot prefs)
  (if (and (= (task-difficulty task) 3) (is-peak-window? slot prefs)) 40 0))"""},
    {"name": "fewer-switches", "kind": "soft", "title": "Avoid switching courses back to back",
     "code": """(defrule fewer-switches :soft "Avoid back-to-back course switches." (task prev-task)
  (if (context-switch? prev-task task) -40 0))"""},
)

# Every shortcut the pages really have, in the order of the sidebar. ``page`` is app._NAV_SECTIONS' name for the page
# (None: everywhere). In a key, a space means "together" and " / " means "or".
SHORTCUTS = (
    {"page": None, "title": "Everywhere", "keys": (
        ("?", "Show or hide this list"),
        ("Esc", "Close the open window or menu"),
        ("Ctrl Z / ⌘ Z", "Undo what you just completed, deleted or applied"),
    )},
    {"page": "dashboard", "title": "Dashboard", "keys": (
        ("Enter", "Add the task you typed in the bar"),
        ("← / →", "Previous or next day, from a day tab"),
        ("Home / End", "First or last day, from a day tab"),
    )},
    {"page": "planner", "title": "Planner", "keys": (
        ("/", "Jump to the search and add bar"),
        ("Enter", "Add the task, or open the selected one"),
        ("Alt ↑ / Alt ↓", "Move the selected task up or down"),
        ("Esc", "Clear the bar, or close the task details"),
    )},
    {"page": "calendar", "title": "Calendar", "keys": (
        ("N", "New event"),
        ("T", "Go to today"),
        ("← / →", "Earlier or later"),
        ("D / W / M / A", "Day, week, month or agenda view"),
    )},
    {"page": "ai", "title": "Syllabix AI", "keys": (
        ("Enter", "Send the message"),
        ("Shift Enter", "Start a new line"),
    )},
    {"page": "focus", "title": "Focus Mode", "keys": (
        ("Space", "Pause or resume the timer"),
        ("M", "Mute or unmute the ambient sound"),
        ("Esc", "Leave the distraction-free view"),
    )},
    {"page": "settings", "title": "Settings", "keys": (
        ("/", "Search the settings"),
        ("Ctrl S / ⌘ S", "Save your changes"),
    )},
    {"page": "docs", "title": "Quick start", "keys": (
        ("/", "Search this guide"),
    )},
)


@guide_bp.app_context_processor
def inject_shortcuts():
    """For partials/shortcuts.html, which is on every signed-in page."""
    return {"shortcut_groups": SHORTCUTS}


@guide_bp.route("/docs")
@require_auth_page
def docs(user_id):
    return render_template("docs.html", quick_add=QUICK_ADD, rules=RULES)
