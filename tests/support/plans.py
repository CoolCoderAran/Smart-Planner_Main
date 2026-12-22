"""Checks a plan the way a student would: against the clock, the calendar and the prerequisites."""
from datetime import datetime


def validate_plan(option, tasks, events, cfg):
    """What is wrong with a rescue or drift plan: a block before its prerequisite is finished, on top of busy
    calendar time, or in the past. Empty = a valid plan."""
    problems = []
    blocks = sorted(option["blocks"], key=lambda b: b["start"])
    ends, starts = {}, {}
    for b in blocks:
        s, e = datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])
        starts.setdefault(b["task_id"], s)
        ends[b["task_id"]] = max(ends.get(b["task_id"], e), e)
        if s < cfg.now:
            problems.append(f"{b['title']} starts in the past")
    by_id = {t.id: t for t in tasks}
    for tid, s in starts.items():
        for dep in (by_id[tid].depends_on if tid in by_id else ()):
            if dep in ends and ends[dep] > s:
                problems.append(f"{by_id[tid].title} starts before its prerequisite finishes")
    for b in blocks:
        s, e = datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])
        for ev in events:
            if ev.calendar_hidden or ev.is_study_block or (ev.transparency or "opaque") == "transparent" or ev.is_all_day:
                continue
            if max(s, ev.start) < min(e, ev.end):
                problems.append(f"{b['title']} overlaps the calendar event {ev.title or ev.id}")
    return problems
