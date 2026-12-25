"""Why a study block is where it is, in one line that a student can check.

The scheduler weighs rules, deadlines, focus hours and prerequisites against each other (mcts_scheduler.evaluate). What of
that holds for one block is computed here from the block, its task and the rules, never remembered or guessed. So a reason
is also right for a block that the student has moved by hand.

    for_blocks(conn, user_id, tz, now, blocks)      study blocks on the calendar
    explain_option(option, tasks, cfg, ...)         the blocks of a Rebalance or Rescue proposal
    highlights(option, existing, cfg)               what such a proposal changes first
    rules_at_work(symbolic, rules)                  what the student's rules did to such a proposal

The first three return or add ``{"kind", "icon", "text", "facts"}``: what it is mostly about, the line and everything that holds. The most telling fact comes first; a deadline that is met is always mentioned.
"""
import logging
from datetime import datetime, timezone

import scheduling_data
from lisp_engine import LispError
from timezones import minutes_of_day, utc_text

BEST_ENERGY = 0.7           # of the way from the student's weakest to their strongest hour, as in mcts_scheduler._peak_window
RULE_WORDS = 60             # what a rule says may be long; the inspector has all of it
HIGHLIGHTS = 3
ICONS = {"catchup": "sunrise", "late": "triangle-alert", "rule": "shield-check", "memory": "brain", "peak": "flame", "unlocks": "arrow-right",
         "deadline": "calendar-check", "free": "clock"}


def _span(delta):
    """About how long, never more than it is: "35 min", "5 h", "1 day 20 h", "3 days"."""
    from planner_view import _human_span
    minutes = int(delta.total_seconds() // 60)
    return _human_span(minutes if minutes < 120 else minutes // 60 * 60)


def rule_words(rule):
    text = " ".join((rule.doc or rule.name.replace("-", " ")).split()).rstrip(".")
    return text if len(text) <= RULE_WORDS else text[:RULE_WORDS - 1].rstrip() + "…"


def _in_best_hours(start, end, energy, peak):
    """Where the student focuses best: learned from their sessions if there are enough, else the hours in their settings.
    At least half of the block has to be there."""
    if energy:
        middle = start + (end - start) / 2
        return (energy[start.hour] + energy[middle.hour]) / 2 >= BEST_ENERGY
    begins, minutes = start.hour * 60 + start.minute, (end - start).total_seconds() / 60
    return 2 * (min(begins + minutes, peak[1]) - max(begins, peak[0])) >= minutes


def reason(start, end, now, *, deadline=None, best_hours=False, review=False, rule=None, unlocks=()):
    """``rule``: (what the block has to do with it, the rule): "breaks", "wish" (a soft rule that gives points for it),
    "keeps" (a hard rule about such tasks) or "day" (a hard rule about this day)."""
    about, words = (rule[0], rule_words(rule[1])) if rule else (None, "")
    facts = []
    if deadline is not None and deadline <= now:
        facts.append(("catchup", "Time to catch up on this"))
    elif deadline is not None and end > deadline:
        facts.append(("late", f"Ends {_span(end - deadline)} after the deadline"))
    if about == "breaks":
        facts.append(("late", f"Breaks your rule: {words}"))
    if review:
        facts.append(("memory", "A review before you’d forget it"))
    if about == "keeps":
        facts.append(("rule", f"Your rule: {words}"))
    if best_hours:
        facts.append(("peak", "In your best focus hours"))
    if about == "wish":
        facts.append(("rule", f"Your wish: {words}"))
    if unlocks:
        more = f" +{len(unlocks) - 1}" if len(unlocks) > 1 else ""
        facts.append(("unlocks", f"Unlocks “{unlocks[0]}”{more}"))
    if about == "day":
        facts.append(("rule", f"Your rule: {words}"))
    in_time = deadline is not None and end <= deadline and not review
    if in_time:
        facts.append(("deadline", f"{_span(deadline - end)} before it’s due"))
    if not facts:
        facts.append(("free", "Fills a free slot"))
    line = facts[:2] if not in_time or len(facts) == 1 else [facts[0], facts[-1]]
    return {"kind": facts[0][0], "icon": ICONS[facts[0][0]], "text": " · ".join([line[0][1]] + [t[0].lower() + t[1:] for _k, t in line[1:]]),
            "facts": [text for _kind, text in facts]}


# ---------------------------------------------------------------------------
# Study blocks on the calendar
# ---------------------------------------------------------------------------

def telling_rule(rc, row, start, end):
    """The rule that says most about this block: one that it breaks, else the soft rule that likes it best, else the hard rule
    that leaves the fewest other hours of that day. A hard rule that would allow the whole day has nothing to do with it."""
    s, e = rc.to_abs(start), rc.to_abs(end)
    day = s // 1440
    if not 0 <= day < rc.cfg.horizon_days:          # the context only knows the calendar of the next days
        return None
    wish, keeps = (0, None), (0, None)
    task, length = rc.task_of(row), e - s
    first, last = day * 1440 + rc.cfg.work_start, day * 1440 + rc.cfg.work_end - length
    hours = [*range(first, last, 120), last]
    for b in rc.bindings:
        try:
            if b.kind == "soft":
                wish = max(wish, (b.rule.score(rc.values(task, s, e, own_block=True)), b), key=lambda x: x[0])
            elif not b.rule.allows(rc.values(task, s, e, own_block=True)):
                return "breaks", b.rule
            else:
                ruled_out = sum(not b.rule.allows(rc.values(task, h, h + length, own_block=True)) for h in hours)
                keeps = max(keeps, (ruled_out, b), key=lambda x: x[0])
        except LispError:                           # it is switched off in a rebalance, too
            continue
    if wish[1]:
        return "wish", wish[1].rule
    if keeps[1]:
        return "keeps" if "task" in keeps[1].rule.params else "day", keeps[1].rule
    return None


def for_blocks(conn, user_id, tz, now, blocks):
    """``{key: reason}`` for study blocks ``(key, task id, start, end)`` that aren't over. The reasons are an extra: without
    them (a rule that can't be read, say) the pages still work, so this never fails."""
    blocks = [b for b in blocks if all(b[1:]) and b[3] > now]       # (a time may be unreadable)
    if not blocks:
        return {}
    try:
        return _for_blocks(conn, user_id, tz, now, blocks)
    except Exception:  # noqa: BLE001
        conn.rollback()
        logging.getLogger("syllabix.trust").exception("Reasons for study blocks failed; user_id=%s", user_id)
        return {}


def _for_blocks(conn, user_id, tz, now, blocks):
    import planner_view
    import telemetry_engine
    tasks = {r["id"]: r for r in conn.execute(
        """SELECT t.id, t.parent_id, t.title, t.subject, t.priority, t.estimated_minutes,
                  COALESCE(t.due_date, p.due_date) AS due_date,
                  CASE WHEN t.due_date IS NULL THEN p.due_time ELSE t.due_time END AS due_time
             FROM planner_tasks t LEFT JOIN planner_tasks p ON p.id = t.parent_id
            WHERE t.user_id = %s AND t.id = ANY(%s)""", (user_id, list({b[1] for b in blocks}))).fetchall()}
    waiting = {}
    for r in conn.execute(
            """SELECT d.depends_on_task_id AS needed, t.title FROM task_dependencies d JOIN planner_tasks t ON t.id = d.task_id
                WHERE d.user_id = %s AND t.is_deleted = 0 AND t.completed = 0 AND d.depends_on_task_id = ANY(%s)
                ORDER BY t.due_date NULLS LAST, t.id""",
            (user_id, [i for t in tasks.values() for i in (t["id"], t["parent_id"]) if i])).fetchall():
        waiting.setdefault(r["needed"], []).append(r["title"])
    reviews = {(r["planner_task_id"], r["start_time"]) for r in conn.execute(
        """SELECT planner_task_id, start_time FROM events
            WHERE user_id = %s AND is_deleted = 0 AND planner_task_id = ANY(%s) AND title LIKE 'Review: %%'""",
        (user_id, list(tasks))).fetchall()}
    rc = planner_view._RuleContext(conn, user_id)
    if rc.bindings:                                 # they come with everything the scheduler knows
        energy, peak = rc.cfg.energy_curve, (rc.cfg.peak_start, rc.cfg.peak_end)
    else:
        prefs = scheduling_data.get_prefs(conn, user_id)
        energy = telemetry_engine.get_profile(conn, user_id, tz=tz).relative_energy()
        peak = minutes_of_day(prefs["peak_start"]), minutes_of_day(prefs["peak_end"])
    out = {}
    for key, task_id, start, end in [b for b in blocks if b[1] in tasks]:           # (one may have been deleted this second)
        task, start, end = tasks[task_id], start.astimezone(tz), end.astimezone(tz)
        out[key] = reason(
            start, end, now, deadline=scheduling_data.task_deadline(task["due_date"], task["due_time"], tz),
            best_hours=_in_best_hours(start, end, energy, peak), review=(task_id, utc_text(start)) in reviews,
            rule=telling_rule(rc, task, start, end) if rc.bindings else None,
            unlocks=waiting.get(task_id) or waiting.get(task["parent_id"]) or ())
    return out


# ---------------------------------------------------------------------------
# Proposals
# ---------------------------------------------------------------------------

def rules_at_work(symbolic, rules):
    """Which rules kept study time out of how many possible times, and how many tasks that was about. The one that did most comes first.
    ``symbolic["trace"]`` only has the rules and tasks with the most of them, so the numbers of a rule are "at least"."""
    named, out = {b.name: b.rule for b in rules}, {}
    for t in (symbolic or {}).get("trace", ()):
        if t["rule"] in named:
            row = out.setdefault(t["rule"], {"words": rule_words(named[t["rule"]]), "times": 0, "tasks": []})
            row["times"] += t["pruned_candidates"]
            row["tasks"].append(t["task"])
    return sorted(out.values(), key=lambda row: -row["times"])


def explain_option(option, tasks, cfg, rules=(), symbolic=None):
    """Add ``why`` to every block of a plan. The rules come from the scheduler's own proof: the points that soft rules gave
    a block, and the hard rules about such tasks that ruled out other times. (One about a certain day may have ruled out a
    time on another day than this block's, so it is no reason here.)"""
    by_id = {t.id: t for t in tasks}
    waiting = {}
    for t in tasks:
        for needed in t.depends_on:
            waiting.setdefault(needed, []).append(t.title)
    named = {b.name: b.rule for b in rules}
    ruled_out = {}
    for t in (symbolic or {}).get("trace", ()):         # (the one that ruled out most comes first)
        if t["rule"] in named and "task" in named[t["rule"]].params:
            ruled_out.setdefault(t["task_id"], named[t["rule"]])
    peak = cfg.peak_start, cfg.peak_end
    now = cfg.now.astimezone(timezone.utc)
    for b in option["blocks"]:
        task = by_id[b["task_id"]]
        start, end = datetime.fromisoformat(b["start"]).astimezone(cfg.tz), datetime.fromisoformat(b["end"]).astimezone(cfg.tz)
        rule = None
        liked = max(b.get("rules") or (), key=lambda r: r["delta"], default=None)
        if liked and liked["delta"] > 0 and liked["rule"] in named:
            rule = "wish", named[liked["rule"]]
        elif task.id in ruled_out:
            rule = "keeps", ruled_out[task.id]
        b["why"] = reason(start, end, now, deadline=task.deadline, best_hours=_in_best_hours(start, end, cfg.energy_curve, peak),
                          review=task.release is not None, rule=rule, unlocks=waiting.get(task.id, ()))
    return option


def highlights(option, existing, cfg):
    """The first blocks that a plan adds or moves, or simply its first ones if everything stays where it is."""
    from planner_view import _slot_label
    today = cfg.now.astimezone(cfg.tz).date()
    kept = {(task_id, start.astimezone(timezone.utc)) for task_id, start, _end in existing}
    blocks = sorted(option["blocks"], key=lambda b: b["start_utc"])
    changed = [b for b in blocks if (b["task_id"], datetime.fromisoformat(b["start"]).astimezone(timezone.utc)) not in kept]
    return [{"title": b["title"], "when": _slot_label(datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"]), today)[0],
             "why": b["why"]} for b in (changed or blocks)[:HIGHLIGHTS]]
