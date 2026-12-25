"""Which late tasks are shown where they belong, and which ones wait together behind one calm line.

A wall of red "Overdue" badges tells a student who fell behind only that they fell behind. So:

* a late task that has a study block coming up is taken care of. It belongs to the day it is planned for, not to today;
* up to three tasks that are one or two days late are shown among the others;
* everything that is later than that waits behind a single line that offers Rescue My Week. If more than three are a day
  or two late, those wait there as well.

The Planner and the dashboard both ask this module, so they always agree.
"""
from datetime import timedelta

from scheduling_data import STUDY_BLOCK_SOURCES
from timezones import to_local, utc_text

STALE_DAYS = 3          # late for so many days: it waits
MOST_SHOWN = 3          # more fresh ones than this are a wall, too


def split(tasks, today, planned=()):
    """``(shown, waiting)``: the ids of the open tasks that were due before ``today``, each list in the order of ``tasks``.
    ``planned``: the ids of tasks with a study block still to come."""
    late = [t for t in tasks if not t["completed"] and t["due_date"] and t["due_date"] < today.isoformat() and t["id"] not in planned]
    fresh_since = (today - timedelta(days=STALE_DAYS - 1)).isoformat()
    shown = [t["id"] for t in late if t["due_date"] >= fresh_since]
    if len(shown) > MOST_SHOWN:
        shown = []
    return shown, [t["id"] for t in late if t["id"] not in shown]


def planned_tasks(conn, user_id, now):
    """``{id: start}`` of the top-level tasks that have a study block coming up or running, for themselves or for one of their
    steps, with the next one."""
    found = {r["id"]: to_local(r["next"], now.tzinfo) for r in conn.execute(
        """WITH RECURSIVE up AS (
               SELECT t.id, t.parent_id, e.start_time FROM planner_tasks t JOIN events e ON e.planner_task_id = t.id
                WHERE e.user_id = %s AND e.is_deleted = 0 AND e.source = ANY(%s) AND e.end_time > %s AND t.user_id = e.user_id
               UNION
               SELECT p.id, p.parent_id, up.start_time FROM planner_tasks p JOIN up ON p.id = up.parent_id)
           SELECT id, min(start_time) AS next FROM up WHERE parent_id IS NULL GROUP BY id""",
        (user_id, list(STUDY_BLOCK_SOURCES), utc_text(now))).fetchall()}
    return {task: start for task, start in found.items() if start}              # (a stored time may be unreadable)


def short_date(day, today):
    """"Dec 3", or "Dec 3, 2025" if that is another year."""
    return day.strftime("%b %d").replace(" 0", " ") + ("" if day.year == today.year else f", {day.year}")


def was_due(due, today):
    """"yesterday", "Tuesday" or "Dec 3", for "was due …"."""
    days = (today - due).days
    if days == 1:
        return "yesterday"
    if 1 < days < 7:
        return due.strftime("%A")
    return short_date(due, today)
