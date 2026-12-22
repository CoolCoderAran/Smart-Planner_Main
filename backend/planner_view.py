"""Planner workspace: view model + JSON endpoints for the 3-pane Planner.

The original planner routes (planner.py: /planner, /add, /update, /toggle, /delete, /subtask/add,
/batch) are unchanged; this module only adds:

    POST /planner/quick-add              unified bar: already-parsed fields + recurrence + depends_on ids
    POST /planner/parse                  deterministic parse (planner_nlp), same as the in-browser parser
    POST /planner/parse/ai               Syllabix AI parse (Structured Outputs) for ambiguous / spoken text
    POST /planner/reorder                drag-and-drop: order (+ optional new priority / due date)
    POST /planner/recurrence/<id>        set or clear a task's recurrence
    GET  /planner/view                   the page's view model (refresh without reloading)
    GET  /planner/task/<id>/details      inspector: subtasks, edges, est vs actual, placement reasons, rules
    GET  /planner/insights/rules         which active Lisp rules constrain which tasks (rule badges)
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import List, Optional

from flask import Blueprint, current_app, jsonify, request
from pydantic import BaseModel, ConfigDict, Field

import db
import engine_client
import openai_client
import planner
import planner_nlp
import scheduling_data
from ai_metrics import Timer, log_request
from auth import require_auth
from timezones import parse_day

planner_view_bp = Blueprint("planner_view", __name__, url_prefix="/planner")

RECURRENCE_RE = re.compile(r"^(daily|weekly:(mon|tue|wed|thu|fri|sat|sun)(,(mon|tue|wed|thu|fri|sat|sun)){0,6})$")
MAX_DEPS = 10
BLOCK_WINDOW_DAYS = 14
MAX_RULE_EVALS = 60_000


def api_error(message, code, status, **extra):
    return jsonify({"error": message, "code": code, **extra}), status


def _json():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def _fmt_clock(dt):
    return dt.strftime("%I:%M %p").lstrip("0")


def _slot_label(start, end, today):
    day = start.date()
    if day == today:
        head = "Today"
    elif day == today + timedelta(days=1):
        head = "Tomorrow"
    elif 0 < (day - today).days < 7:
        head = start.strftime("%a")
    else:
        head = start.strftime("%b %d").replace(" 0", " ")
    return f"{head} {_fmt_clock(start)}", f"{head} {_fmt_clock(start)}–{_fmt_clock(end)}"


def _human_span(minutes):
    minutes = int(abs(minutes))
    days, rem = divmod(minutes, 1440)
    hours = rem // 60
    if days:
        return f"{days} day{'s' if days != 1 else ''}" + (f" {hours} h" if hours and days < 3 else "")
    if hours:
        return f"{hours} h" + (f" {rem % 60} min" if rem % 60 else "")
    return f"{minutes} min"


# ---------------------------------------------------------------------------
# View model (server-rendered page)
# ---------------------------------------------------------------------------

def _descendants(children, tid):
    out, stack = [], list(children.get(tid, ()))
    while stack:
        c = stack.pop()
        out.append(c)
        stack.extend(children.get(c, ()))
    return out


def _study_blocks(conn, user_id, tz, now, days):
    now_utc = now.astimezone(timezone.utc)
    rows = conn.execute(
        """SELECT planner_task_id, start_time, end_time FROM events
            WHERE user_id = %s AND is_deleted = 0 AND source = ANY(%s) AND planner_task_id IS NOT NULL
              AND end_time >= %s AND start_time < %s
            ORDER BY start_time, id""",
        (user_id, list(scheduling_data.STUDY_BLOCK_SOURCES), scheduling_data.utc_text(now_utc),
         scheduling_data.utc_text(now_utc + timedelta(days=days))),
    ).fetchall()
    out = []
    for r in rows:
        try:
            start = scheduling_data.parse_event_time(r["start_time"], 0, tz).astimezone(tz)
            end = scheduling_data.parse_event_time(r["end_time"], 0, tz).astimezone(tz)
        except (TypeError, ValueError):
            continue
        out.append((r["planner_task_id"], start, end))
    return out


def build_view(conn, user_id, tasks):
    """Everything the Planner page needs beyond the task rows planner.py already loads."""
    tz = scheduling_data.user_tz(conn, user_id)
    now = datetime.now(tz)
    today = now.date()
    prefs = scheduling_data.get_prefs(conn, user_id)
    meta = {r["id"]: dict(r) for r in conn.execute(
        "SELECT id, title, completed, parent_id FROM planner_tasks WHERE user_id = %s AND is_deleted = 0",
        (user_id,),
    ).fetchall()}
    children = {}
    for r in meta.values():
        if r["parent_id"] is not None:
            children.setdefault(r["parent_id"], []).append(r["id"])
    deps, unlocks = {}, {}
    for r in conn.execute("SELECT task_id, depends_on_task_id FROM task_dependencies WHERE user_id = %s",
                          (user_id,)).fetchall():
        if r["task_id"] in meta and r["depends_on_task_id"] in meta:
            deps.setdefault(r["task_id"], []).append(r["depends_on_task_id"])
            unlocks.setdefault(r["depends_on_task_id"], []).append(r["task_id"])
    actual = {r["task_id"]: int(r["minutes"] or 0) for r in conn.execute(
        """SELECT task_id, SUM(duration_minutes) AS minutes FROM focus_sessions
            WHERE user_id = %s AND status = 'completed' AND task_id IS NOT NULL GROUP BY task_id""",
        (user_id,),
    ).fetchall()}
    blocks = _study_blocks(conn, user_id, tz, now, BLOCK_WINDOW_DAYS)
    blocks_by_task = {}
    for tid, s, e in blocks:
        blocks_by_task.setdefault(tid, []).append((s, e))

    def ref(tid):
        return {"id": tid, "title": meta[tid]["title"], "completed": bool(meta[tid]["completed"])}

    rows = []
    for t in tasks:
        family = [t["id"]] + _descendants(children, t["id"])
        subs = family[1:]
        upcoming = sorted(b for f in family for b in blocks_by_task.get(f, ()))
        dep_ids = sorted({d for f in family for d in deps.get(f, ()) if d not in family})
        unlock_ids = sorted({u for f in family for u in unlocks.get(f, ()) if u not in family})
        nxt = None
        if upcoming:
            s, e = upcoming[0]
            short, full = _slot_label(s, e, today)
            nxt = {"start": s.isoformat(), "end": e.isoformat(), "label": short, "title": full,
                   "date": s.date().isoformat(), "count": len(upcoming)}
        rows.append({
            "id": t["id"], "title": t["title"], "subject": t.get("subject") or "",
            "priority": t.get("priority") or 2, "due_date": t.get("due_date") or "", "due_time": t.get("due_time") or "",
            "estimated_minutes": t.get("estimated_minutes") or 0, "notes": t.get("notes") or "",
            "completed": bool(t.get("completed")), "is_overdue": bool(t.get("is_overdue")),
            "recurrence": t.get("recurrence"), "sort_order": t.get("sort_order"),
            "subtask_total": len(subs), "subtask_done": sum(1 for s in subs if meta[s]["completed"]),
            "next_block": nxt,
            "depends_on": [ref(d) for d in dep_ids],
            "blocked_by": [ref(d) for d in dep_ids if not meta[d]["completed"]],
            "unlocks": [ref(u) for u in unlock_ids],
            "actual_minutes": sum(actual.get(f, 0) for f in family),
        })

    day_minutes = {}
    for _tid, s, e in blocks:
        day_minutes[s.date()] = day_minutes.get(s.date(), 0) + int((e - s).total_seconds() // 60)
    cap = int(prefs.get("max_daily_minutes") or 240)
    sustainable, sustainable_source = None, "default"
    try:   # Cognitive Engine v3: learned sustainable daily focus (75th pct of recent focus days)
        import telemetry_engine
        sustainable = telemetry_engine.get_profile(conn, user_id, tz=tz).sustainable_daily_minutes
        sustainable_source = "learned" if sustainable else "default"
    except Exception:  # noqa: BLE001 - optional sidebar context
        conn.rollback()
    sustainable = int(sustainable or round(0.75 * cap))
    days = []
    for i in range(7):
        d = today + timedelta(days=i)
        days.append({"date": d.isoformat(), "label": "Today" if i == 0 else ("Tomorrow" if i == 1 else d.strftime("%a %b %d").replace(" 0", " ")),
                     "weekday": d.strftime("%a"), "scheduled_minutes": day_minutes.get(d, 0), "capacity_minutes": cap})
    courses = sorted({r["subject"] for r in rows if r["subject"] and not r["completed"]}, key=str.lower)
    return {
        "tasks": rows,
        "all_tasks": [{"id": r["id"], "title": r["title"], "completed": bool(r["completed"])} for r in meta.values()],
        "days": days,
        "courses": courses,
        "today": today.isoformat(),
        "now_minutes": now.hour * 60 + now.minute,
        "tz": str(tz),
        "semester_start": prefs.get("semester_start_date"),
        "max_daily_minutes": cap,
        "sustainable_daily_minutes": sustainable,
        "sustainable_source": sustainable_source,
        "ai_configured": openai_client.is_configured(),
    }


@planner_view_bp.route("/view", methods=["GET"])
@require_auth
def view_model(user_id):
    """The same view model the page embeds, for refreshing after an action without a reload."""
    conn = db.get_db()
    return jsonify(build_view(conn, user_id, planner.load_index_tasks(conn, user_id)))


# ---------------------------------------------------------------------------
# Quick-add, parse, reorder, recurrence
# ---------------------------------------------------------------------------

def _owned_ids(conn, user_id, ids):
    if not ids:
        return set()
    return {r["id"] for r in conn.execute(
        "SELECT id FROM planner_tasks WHERE user_id = %s AND is_deleted = 0 AND id = ANY(%s)", (user_id, list(ids))
    ).fetchall()}


def _int_list(value, limit, what):
    if value in (None, ""):
        return [], None
    if not isinstance(value, list) or len(value) > limit:
        return None, f"{what} must be a list of at most {limit} task ids."
    try:
        return sorted({int(v) for v in value}), None
    except (TypeError, ValueError):
        return None, f"{what} must contain task ids."


@planner_view_bp.route("/quick-add", methods=["POST"])
@require_auth
def quick_add(user_id):
    data = _json()
    title = " ".join(str(data.get("title") or "").split())
    if not title:
        return api_error("Give the task a title.", "VALIDATION_ERROR", 400)
    if len(title) > planner.MAX_TITLE_LENGTH:
        return api_error(f"Task title exceeds maximum length of {planner.MAX_TITLE_LENGTH} characters.",
                         "VALIDATION_ERROR", 400)
    # The title was parsed in the browser already: validate the other fields with the shared
    # validator, but don't let the legacy shortcut parser re-read words like "today's" in it.
    fields = {k: data[k] for k in ("subject", "priority", "due_date", "due_time", "estimated_minutes", "notes")
              if data.get(k) not in (None, "")}
    validated, error = planner.validate_task_input({**fields, "title": "task"}, user_id=user_id)
    if error:
        return api_error(error, "VALIDATION_ERROR", 400)
    recurrence = data.get("recurrence") or None
    if recurrence is not None and not RECURRENCE_RE.match(str(recurrence)):
        return api_error("Recurrence must look like daily or weekly:mon,wed.", "VALIDATION_ERROR", 400)
    dep_ids, err = _int_list(data.get("depends_on"), MAX_DEPS, "depends_on")
    if err:
        return api_error(err, "VALIDATION_ERROR", 400)
    conn = db.get_db()
    if len(_owned_ids(conn, user_id, dep_ids)) != len(dep_ids):
        return api_error("A prerequisite task was not found.", "TASK_NOT_FOUND", 404)
    if recurrence and not validated["due_date"]:
        validated["due_date"] = planner_nlp.next_occurrence(recurrence, planner._user_today_date(user_id)).isoformat()
        validated["due_time"] = validated["due_time"] or "23:59"
    task_id = conn.execute(
        """INSERT INTO planner_tasks
               (user_id, title, subject, due_date, due_time, estimated_minutes, priority, notes, recurrence,
                completed, is_deleted)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 0) RETURNING id""",
        (user_id, title, validated["subject"], validated["due_date"], validated["due_time"],
         validated["estimated_minutes"], validated["priority"], validated["notes"] or "", recurrence),
    ).fetchone()["id"]
    for dep in dep_ids:   # a brand-new task has no dependents, so these edges can't form a cycle
        conn.execute("INSERT INTO task_dependencies (user_id, task_id, depends_on_task_id) VALUES (%s, %s, %s)",
                     (user_id, task_id, dep))
    conn.commit()
    planner._check_achievements_safely(user_id)
    return jsonify({"success": True, "task": planner._task_response(conn, task_id, user_id),
                    "depends_on": dep_ids}), 201


def _parse_context(conn, user_id):
    tz = scheduling_data.user_tz(conn, user_id)
    now = datetime.now(tz)
    prefs = scheduling_data.get_prefs(conn, user_id)
    sem = prefs.get("semester_start_date")
    rows = conn.execute(
        """SELECT id, title, subject FROM planner_tasks WHERE user_id = %s AND is_deleted = 0 AND completed = 0
            ORDER BY id DESC LIMIT 200""",
        (user_id,),
    ).fetchall()
    return {
        "today": now.date(), "now_minutes": now.hour * 60 + now.minute,
        "semester_start": date.fromisoformat(sem) if sem else None, "tz": tz, "now": now,
        "courses": sorted({r["subject"] for r in rows if r["subject"]}, key=str.lower),
        "tasks": [{"id": r["id"], "title": r["title"]} for r in rows],
    }


def _local_parse(text, ctx):
    return planner_nlp.parse(text, ctx["today"], now_minutes=ctx["now_minutes"], semester_start=ctx["semester_start"],
                             courses=ctx["courses"], tasks=ctx["tasks"])


@planner_view_bp.route("/parse", methods=["POST"])
@require_auth
def parse_text(user_id):
    text = str(_json().get("text") or "")[:500]
    return jsonify({"success": True, "source": "local", "parsed": _local_parse(text, _parse_context(db.get_db(), user_id))})


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ParsedTask(_Strict):
    title: str = Field(description="the task itself, without dates, durations, priorities or tags")
    subject: Optional[str] = Field(description="course / subject, preferably one of the student's courses")
    due_expression: Optional[str] = Field(description="the due date exactly as said, e.g. 'next Thursday', or null")
    due_date: Optional[str] = Field(description="YYYY-MM-DD or null")
    due_time: Optional[str] = Field(description="HH:MM 24h or null")
    estimated_minutes: Optional[int]
    priority: Optional[int] = Field(description="1 high, 2 medium, 3 low, or null")
    recurrence: Optional[str] = Field(description="'daily', 'weekly:mon,wed' style, or null")
    depends_on_titles: List[str] = Field(description="titles of existing tasks this one must wait for")
    notes: Optional[str]


def _ai_prompt(ctx):
    sem = ctx["semester_start"].isoformat() if ctx["semester_start"] else "unknown"
    titles = "; ".join(t["title"] for t in ctx["tasks"][:40]) or "none"
    return (
        "You turn a student's spoken or typed request into ONE planner task for Syllabix. "
        "Return only the fields; never invent details that weren't said.\n"
        f"Today is {ctx['now'].strftime('%A, %B %d, %Y')} ({ctx['today'].isoformat()}), local time "
        f"{ctx['now'].strftime('%H:%M')}, timezone {ctx['tz']}. Semester start: {sem}.\n"
        f"Student's courses: {', '.join(ctx['courses']) or 'none yet'}.\n"
        f"Existing open tasks: {titles}.\n"
        "Rules: title is short and imperative, without the date/priority/duration words "
        "(\"add a two-hour P1 physics lab draft\" -> \"Physics lab draft\"). due_expression repeats the "
        "date words as spoken; due_date is your best YYYY-MM-DD for it. Priorities: P1/urgent = 1, "
        "P2/critical/important = 2, P3/nonessential = 3, else null. Durations in minutes. Recurrence only "
        "if the student said it repeats. depends_on_titles: when they say \"after I finish X\", name the "
        "matching existing task title exactly as listed."
    )


def _clean_ai(parsed, ctx):
    out = {"mode": "task", "title": " ".join(parsed.title.split())[:255], "priority": None, "due_date": None,
           "due_time": None, "estimated_minutes": None, "subject": None, "tags": [], "recurrence": None,
           "depends_on": [], "rule_text": None, "spans": [], "warnings": []}
    if parsed.priority in (1, 2, 3):
        out["priority"] = parsed.priority
    if parsed.estimated_minutes and 1 <= parsed.estimated_minutes <= 1440:
        out["estimated_minutes"] = parsed.estimated_minutes
    if parsed.subject:
        out["subject"] = planner_nlp._subject("#" + parsed.subject.strip(), ctx["courses"]) if " " not in parsed.subject.strip() \
            else parsed.subject.strip()[:100]
    # Dates: the deterministic resolver wins over the model's arithmetic whenever it understands the words.
    resolved = None
    if parsed.due_expression:
        from relative_dates import resolve_relative_date
        resolved = resolve_relative_date(parsed.due_expression, ctx["today"], ctx["semester_start"])
    if resolved:
        out["due_date"] = resolved.date.isoformat()
        if resolved.time:
            out["due_time"] = resolved.time.strftime("%H:%M")
    elif parsed.due_date:
        try:
            out["due_date"] = date.fromisoformat(parsed.due_date).isoformat()
        except ValueError:
            out["warnings"].append("Syllabix AI returned a date that isn't valid; it was left out.")
    if parsed.due_time and not out["due_time"] and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", parsed.due_time):
        out["due_time"] = parsed.due_time
    if parsed.recurrence and RECURRENCE_RE.match(parsed.recurrence):
        out["recurrence"] = parsed.recurrence
    for title in parsed.depends_on_titles[:MAX_DEPS]:
        out["depends_on"].append({"title": title, "id": planner_nlp._resolve_dep(title, ctx["tasks"])})
    if parsed.notes:
        out["notes"] = parsed.notes.strip()[:2000]
    return out


@planner_view_bp.route("/parse/ai", methods=["POST"])
@require_auth
def parse_text_ai(user_id):
    import ai  # local import keeps blueprint modules independent at import time

    text = " ".join(str(_json().get("text") or "").split())
    if not text:
        return api_error("Say or type the task first.", "TEXT_REQUIRED", 400)
    if len(text) > 500:
        return api_error("Please keep it under 500 characters.", "TEXT_TOO_LONG", 400)
    conn = db.get_db()
    ctx = _parse_context(conn, user_id)
    local = _local_parse(text, ctx)
    if not openai_client.is_configured():
        # Not an error for the student: the local parse is always available.
        return api_error("Syllabix AI isn't set up on this server, so the quick parser was used.",
                         "AI_NOT_CONFIGURED", 503, ai_configured=False, parsed=local, source="local")
    allowed, rate_error = ai.check_rate_limit(user_id)
    if not allowed:
        return api_error(rate_error, "RATE_LIMITED", 429, parsed=local, source="local")
    db.release_db()
    timer = Timer()
    try:
        result = openai_client.parse_structured(
            [{"role": "system", "content": _ai_prompt(ctx)}, {"role": "user", "content": text}], ParsedTask)
    except openai_client.AIRefusal as exc:
        log_request(user_id, "planner_parse", "refused", model=openai_client.model_name(),
                    latency_ms=timer.ms, usage=exc.usage)
        return api_error(exc.refusal, "AI_REFUSED", 422, parsed=local, source="local")
    except openai_client.AIError as exc:
        log_request(user_id, "planner_parse", "error", model=openai_client.model_name(),
                    error_code=exc.code, latency_ms=timer.ms)
        return api_error(exc.message, exc.code, exc.status, parsed=local, source="local")
    log_request(user_id, "planner_parse", "ok", model=result.model, latency_ms=timer.ms, usage=result.usage)
    return jsonify({"success": True, "source": "ai", "parsed": _clean_ai(result.parsed, ctx)})


@planner_view_bp.route("/reorder", methods=["POST"])
@require_auth
def reorder(user_id):
    data = _json()
    ids, err = _int_list(data.get("ordered_ids"), 500, "ordered_ids")
    if err:
        return api_error(err, "VALIDATION_ERROR", 400)
    ordered = []
    for v in data.get("ordered_ids") or []:      # keep the client's order (_int_list sorts)
        if int(v) not in ordered:
            ordered.append(int(v))
    conn = db.get_db()
    if len(_owned_ids(conn, user_id, ordered)) != len(ordered):
        return api_error("One or more tasks were not found.", "TASK_NOT_FOUND", 404)
    for i, tid in enumerate(ordered):
        conn.execute("UPDATE planner_tasks SET sort_order = %s WHERE id = %s AND user_id = %s", ((i + 1) * 10, tid, user_id))
    moved = data.get("moved_id")
    changes = {}
    if moved not in (None, ""):
        try:
            moved = int(moved)
        except (TypeError, ValueError):
            return api_error("moved_id must be a task id.", "VALIDATION_ERROR", 400)
        if not _owned_ids(conn, user_id, [moved]):
            return api_error("Task not found.", "TASK_NOT_FOUND", 404)
        if "priority" in data:
            if data["priority"] not in (1, 2, 3, "1", "2", "3"):
                return api_error("priority must be 1, 2 or 3.", "VALIDATION_ERROR", 400)
            changes["priority"] = int(data["priority"])
        if "due_date" in data:
            raw = str(data["due_date"] or "").strip()
            if raw:
                try:
                    raw = parse_day(raw).isoformat()
                except ValueError:
                    return api_error("due_date must be YYYY-MM-DD.", "VALIDATION_ERROR", 400)
            changes["due_date"] = raw or None
        if changes:
            sets = ", ".join(f"{k} = %s" for k in changes)
            conn.execute(
                f"""UPDATE planner_tasks SET {sets},
                        due_time = CASE WHEN %s::text IS NULL THEN due_time ELSE COALESCE(due_time, '23:59') END,
                        updated_at = CURRENT_TIMESTAMP
                     WHERE id = %s AND user_id = %s""",
                (*changes.values(), changes.get("due_date"), moved, user_id),
            )
    conn.commit()
    return jsonify({"success": True, "ordered": len(ordered), "changes": changes})


@planner_view_bp.route("/recurrence/<int:task_id>", methods=["POST"])
@require_auth
def set_recurrence(user_id, task_id):
    value = _json().get("recurrence") or None
    if value is not None and not RECURRENCE_RE.match(str(value)):
        return api_error("Recurrence must look like daily or weekly:mon,wed.", "VALIDATION_ERROR", 400)
    conn = db.get_db()
    cur = conn.execute("UPDATE planner_tasks SET recurrence = %s, updated_at = CURRENT_TIMESTAMP "
                       "WHERE id = %s AND user_id = %s AND is_deleted = 0", (value, task_id, user_id))
    if cur.rowcount == 0:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)
    conn.commit()
    return jsonify({"success": True, "recurrence": value})


# ---------------------------------------------------------------------------
# Symbolic rules per task (badges, inspector traces, placement reasons)
# ---------------------------------------------------------------------------

class _RuleContext:
    """Rule inputs for the next 7 days, built once per request from the scheduler's own loader."""

    def __init__(self, conn, user_id):
        import mcts_scheduler
        import rules_api
        from lisp_engine import Now, Prefs, State
        from lisp_engine import Task as RuleTask
        from symbolic_policy import by_day, rule_events

        self.bindings, self.warnings = rules_api.active_rules(conn, user_id)
        self.tasks = {}
        if not self.bindings:
            return
        tasks, events, existing, cfg, _meta = scheduling_data.load_inputs(conn, user_id, overrides={"horizon_days": 7})
        self.cfg = cfg
        self.day0 = cfg.now.astimezone(cfg.tz).date()
        self.now_abs = mcts_scheduler._to_abs(cfg.now, cfg, self.day0)
        self.to_abs = lambda dt: mcts_scheduler._to_abs(dt, cfg, self.day0)
        self.events = rule_events(events, cfg, self.day0, mcts_scheduler._to_abs)
        self.state = State(by_day(self.events, cfg.horizon_days))
        self.prefs = Prefs(cfg.work_start, cfg.work_end, cfg.peak_start, cfg.peak_end, cfg.max_daily_minutes,
                           cfg.block_minutes)
        self.now = Now(self.now_abs)
        from lisp_engine import UserProfile
        self.profile = cfg.user_profile if isinstance(cfg.user_profile, UserProfile) else UserProfile()
        self.load = {}
        for _tid, s, e in existing:
            d = self.to_abs(s) // 1440
            self.load[d] = self.load.get(d, 0) + int((e - s).total_seconds() // 60)
        for t in tasks:
            deadline = self.to_abs(t.deadline) if t.deadline else None
            self.tasks[t.id] = RuleTask(t.id, t.title, t.course, t.priority, t.difficulty, t.remaining_minutes,
                                        deadline, t.depends_on, estimate=t.estimate)

    def values(self, task, start, end, own_block=False):
        """Rule inputs for ``task`` in [start, end). ``own_block``: the block is already scheduled,
        so it is not counted in its own day's load."""
        from lisp_engine import Slot
        day = start // 1440
        load = self.load.get(day, 0) - ((end - start) if own_block else 0)
        slot = Slot(start, end, (self.day0.weekday() + day) % 7, max(0, load),
                    (self.day0 + timedelta(days=day)).isoformat())
        return (task, slot, self.state, None, self.prefs, self.now, self.profile)

    def grid(self):
        cfg, out = self.cfg, []
        length = max(15, min(cfg.block_minutes, 120))
        for d in range(7):
            if (self.day0 + timedelta(days=d)).weekday() not in cfg.work_days:
                continue
            for m in range(cfg.work_start, cfg.work_end - length + 1, 60):
                s = d * 1440 + m
                if s >= self.now_abs:
                    out.append((s, s + length))
        return out

    def describe(self, abs_min):
        d = self.day0 + timedelta(days=abs_min // 1440)
        return datetime.combine(d, time(0, 0)) + timedelta(minutes=abs_min % 1440)


def _rule_findings(rc, tasks):
    """What every rule makes of every task on a grid of candidate slots (hourly, working hours, next 7
    days): ``(findings by task id, slots, whether MAX_RULE_EVALS cut it short)``. The Go sidecar does
    the evaluating when there is one."""
    grid, out = rc.grid(), {}
    reply = engine_client.check_rules(rc.bindings, tasks, [rc.values(None, s, e) for s, e in grid], rc.events,
                                      rc.cfg.horizon_days, MAX_RULE_EVALS)
    if reply is None:
        budget = [MAX_RULE_EVALS]
        for task in tasks:
            out[task.id] = _task_rule_findings(rc, task, grid, budget)
        return out, len(grid), budget[0] <= 0
    for x in reply["findings"]:
        b, found = rc.bindings[x["rule"]], out.setdefault(tasks[x["task"]].id, [])
        base = {"rule": b.name, "rule_id": b.id, "kind": b.kind, "checked": len(grid), "doc": b.rule.doc}
        if "error" in x:
            found.append(dict(base, error=x["error"]["message"]))
        elif "slot" in x and b.kind == "hard":
            found.append(dict(base, blocked=x["blocked"], message=x.get("message", "")))
        elif "slot" in x:
            found.append(dict(base, delta_min=float(x["min"]), delta_max=float(x["max"]), message=x.get("message", "")))
    return out, len(grid), reply["evaluations"] >= MAX_RULE_EVALS


def _task_rule_findings(rc, task, grid, budget):
    """[{rule, kind, blocked | delta_min/delta_max, checked, message}] for one task. ``budget`` caps the
    evaluations of all tasks together."""
    from lisp_engine import LispError
    findings = []
    for b in rc.bindings:
        blocked, deltas, example, best = 0, [], None, 0.0
        error = None
        for s, e in grid:
            if budget[0] <= 0:
                break
            budget[0] -= 1
            values = rc.values(task, s, e)
            try:
                if b.kind == "hard":
                    if not b.rule.allows(values):
                        blocked += 1
                        example = example or values
                else:
                    d = b.rule.score(values)
                    deltas.append(d)
                    if d and abs(d) > best:
                        best, example = abs(d), values
            except LispError as exc:
                error = str(exc)
                break
        base = {"rule": b.name, "rule_id": b.id, "kind": b.kind, "checked": len(grid), "doc": b.rule.doc}
        if error:
            findings.append(dict(base, error=error))
        elif b.kind == "hard" and blocked:
            findings.append(dict(base, blocked=blocked, message=b.rule.explain(example)["message"]))
        elif b.kind == "soft" and example is not None:
            findings.append(dict(base, delta_min=min(deltas), delta_max=max(deltas),
                                 message=b.rule.explain(example)["message"]))
    return findings


def _top_level_map(conn, user_id):
    parent = {r["id"]: r["parent_id"] for r in conn.execute(
        "SELECT id, parent_id FROM planner_tasks WHERE user_id = %s AND is_deleted = 0", (user_id,)).fetchall()}

    def top(tid):
        seen = set()
        while parent.get(tid) is not None and tid not in seen:
            seen.add(tid)
            tid = parent[tid]
        return tid
    return top


@planner_view_bp.route("/insights/rules", methods=["GET"])
@require_auth
def rules_insight(user_id):
    conn = db.get_db()
    rc = _RuleContext(conn, user_id)
    rules = [{"id": b.id, "name": b.name, "kind": b.kind, "doc": b.rule.doc} for b in rc.bindings]
    if not rc.bindings:
        return jsonify({"rules": [], "tasks": {}, "warnings": rc.warnings})
    top = _top_level_map(conn, user_id)
    findings, slots, partial = _rule_findings(rc, list(rc.tasks.values()))
    by_row = {}
    for tid, found in findings.items():
        for f in found:
            f["task_id"], f["task_title"] = tid, rc.tasks[tid].title
            by_row.setdefault(str(top(tid)), []).append(f)
    return jsonify({"rules": rules, "tasks": by_row, "slots_checked": slots, "partial": partial, "warnings": rc.warnings})


def _placement_reasons(rc, prefs, task_row, start, end, tz, constraining=None):
    """Why the optimizer's block sits where it does: the reward terms it satisfies, soft-rule
    deltas, and the hard rules that actually constrain this task (``constraining``: name -> finding)."""
    constraining = constraining or {}
    reasons = []
    peak_s, peak_e = (scheduling_data._hhmm_to_minutes(prefs["peak_start"]), scheduling_data._hhmm_to_minutes(prefs["peak_end"]))
    m = start.hour * 60 + start.minute
    if peak_s <= m < peak_e:
        reasons.append(f"In your peak focus window ({prefs['peak_start']}–{prefs['peak_end']}).")
    deadline = scheduling_data.task_deadline(task_row.get("due_date"), task_row.get("due_time"), tz)
    if deadline is not None:
        slack = (deadline - end).total_seconds() / 60
        reasons.append(f"Late: ends {_human_span(slack)} after the deadline." if slack < 0
                       else f"Finishes {_human_span(slack)} before the deadline.")
    if rc is not None and rc.bindings:
        rt = rc.tasks.get(task_row["id"])
        if rt is None:      # a parent task's block: evaluate with the parent's own fields
            from lisp_engine import Task as RuleTask
            dl = scheduling_data.task_deadline(task_row.get("due_date"), task_row.get("due_time"), tz)
            rt = RuleTask(task_row["id"], task_row["title"], task_row.get("subject") or "", task_row.get("priority") or 2,
                          2, task_row.get("estimated_minutes") or 0, rc.to_abs(dl) if dl else None, ())
        if rt is not None:
            from lisp_engine import LispError
            s_abs, e_abs = rc.to_abs(start), rc.to_abs(end)
            values = rc.values(rt, s_abs, e_abs, own_block=True)
            for b in rc.bindings:
                try:
                    info = b.rule.explain(values)
                except LispError:
                    continue
                if b.kind == "soft" and info.get("delta"):
                    reasons.append(info["message"])
                elif b.kind == "hard" and not info.get("allowed"):
                    reasons.append(info["message"] + " (placed before this rule existed: rebalance to fix)")
                elif b.kind == "hard" and b.name in constraining:
                    f = constraining[b.name]
                    reasons.append(f"Respects rule `{b.name}`, which rules out {f['blocked']} of {f['checked']} "
                                   "candidate slots for this task.")
    return reasons


@planner_view_bp.route("/task/<int:task_id>/details", methods=["GET"])
@require_auth
def task_details(user_id, task_id):
    conn = db.get_db()
    task = planner._task_response(conn, task_id, user_id)
    if task is None or task.get("is_deleted"):
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)
    tz = scheduling_data.user_tz(conn, user_id)
    now = datetime.now(tz)
    view = build_view(conn, user_id, [dict(task, is_overdue=False)])
    row = view["tasks"][0]
    family = {task_id}
    stack = list(task["subtasks"])
    while stack:
        st = stack.pop()
        family.add(st["id"])
        stack.extend(st.get("subtasks", []))
    rc = None
    try:
        rc = _RuleContext(conn, user_id)
    except Exception:  # noqa: BLE001 - rules are optional context for the inspector
        current_app.logger.exception("Rule context failed for planner details")
    rules = []
    if rc is not None and rc.bindings:
        findings, _slots, _partial = _rule_findings(rc, [rc.tasks[tid] for tid in sorted(family) if tid in rc.tasks])
        rules = [dict(f, task_id=tid, task_title=rc.tasks[tid].title) for tid, found in findings.items() for f in found]
    prefs = scheduling_data.get_prefs(conn, user_id)
    blocks = []
    by_id = {task_id: task}
    stack = list(task["subtasks"])
    while stack:
        st = stack.pop()
        by_id[st["id"]] = st
        stack.extend(st.get("subtasks", []))
    for tid, s, e in _study_blocks(conn, user_id, tz, now, BLOCK_WINDOW_DAYS):
        if tid in family:
            _short, full = _slot_label(s, e, now.date())
            constraining = {f["rule"]: f for f in rules if f.get("blocked")}
            blocks.append({"task_id": tid, "title": by_id[tid]["title"], "start": s.isoformat(), "end": e.isoformat(),
                           "label": full, "reasons": _placement_reasons(rc, prefs, by_id[tid], s, e, tz, constraining)})
    sessions = conn.execute(
        """SELECT COUNT(*) AS n FROM focus_sessions WHERE user_id = %s AND status = 'completed' AND task_id = ANY(%s)""",
        (user_id, list(family)),
    ).fetchone()["n"]
    cognitive = _cognitive_details(conn, user_id, task, tz)
    return jsonify({
        "task": planner_jsonable(task),
        "row": row,
        "calibration": cognitive["calibration"],
        "memory": cognitive["memory"],
        "blocks": blocks[:12],
        "rules": rules,
        "rule_warnings": rc.warnings if rc is not None else [],
        "focus_sessions": sessions,
        "focus_url": f"/focus?task_id={task_id}",
    })


def _cognitive_details(conn, user_id, task, tz):
    """Calibrated-duration pill and FSRS memory state for the inspector (Cognitive Engine v3)."""
    out = {"calibration": None, "memory": None}
    try:
        import cognitive_api
        import fsrs_scheduler
        import telemetry_engine
        profile = telemetry_engine.get_profile(conn, user_id, tz=tz)
        out["calibration"] = cognitive_api.calibration_for(profile, task)
        state = fsrs_scheduler.get_state(conn, user_id, task["id"])
        out["memory"] = {
            "enabled": state is not None,
            "suggested": fsrs_scheduler.looks_like_memory_unit(task["title"], task.get("subject") or ""),
            "state": fsrs_scheduler.state_to_dict(state) if state else None,
        }
        conn.commit()
    except Exception:  # noqa: BLE001 - optional inspector context
        conn.rollback()
        current_app.logger.exception("Cognitive details failed for task %s", task.get("id"))
    return out


def planner_jsonable(task):
    out = {}
    for k, v in task.items():
        if k == "subtasks":
            out[k] = [planner_jsonable(s) for s in v]
        elif isinstance(v, (datetime, date)):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out
