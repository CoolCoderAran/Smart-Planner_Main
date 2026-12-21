"""Symbolic scheduling rules: storage, HTTP API and natural-language compilation.

All routes are JSON, authenticated, user-scoped and CSRF-protected (app.protect_state_changes).

    GET    /api/rules                    list the student's rules
    POST   /api/rules                    {lisp_code, source_nl?, priority?, is_active?}  (validated)
    GET    /api/rules/<id>               one rule + its compiled, pretty-printed S-expression
    POST   /api/rules/<id>   (or PATCH)  {is_active?, priority?, lisp_code?, source_nl?}
    DELETE /api/rules/<id>   (or POST /api/rules/<id>/delete)
    POST   /api/rules/compile            {text, save?}  natural language -> validated defrules
    POST   /api/rules/dry-run            {rule_id} or {lisp_code}  -> 14-day before/after preview

Nothing reaches PostgreSQL until it has passed lisp_engine.validate_program (read, compile,
static types, smoke run under budget), whether it came from the student or from the model.
"""
from __future__ import annotations

import dataclasses
from typing import List, Literal

import psycopg
from flask import Blueprint, current_app, jsonify, request
from pydantic import BaseModel, ConfigDict, Field

import db
import openai_client
from ai_metrics import Timer, log_request
from auth import require_auth
from lisp_engine import LispError, RuleBinding, compile_cached, rule_for, validate_program

rules_bp = Blueprint("rules", __name__, url_prefix="/api/rules")

MAX_RULES_PER_USER = 25
MAX_NL_CHARS = 500
DRY_RUN_HORIZON_DAYS = 14
DRY_RUN_ITERATIONS = 300
DRY_RUN_BUDGET_MS = 1200
DRY_RUN_PER_MINUTE = 6
DRY_RUN_PER_DAY = 150
_COLUMNS = "id, name, kind, source_nl, lisp_code, is_active, priority, version, created_at, updated_at"


def api_error(message, code, status, **extra):
    body = {"error": message, "code": code}
    body.update(extra)
    return jsonify(body), status


def _json():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _invalid(exc):
    return api_error(f"This rule isn't valid: {exc}", "RULE_INVALID", 400, lisp_error=exc.code)


def _priority(value):
    if value in (None, ""):
        return 0
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError("priority must be an integer between -100 and 100") from None
    if not -100 <= value <= 100:
        raise ValueError("priority must be an integer between -100 and 100")
    return value


def _row(r, detail=False):
    out = {
        "id": r["id"], "name": r["name"], "kind": r["kind"], "source_nl": r["source_nl"],
        "lisp_code": r["lisp_code"], "is_active": r["is_active"], "priority": r["priority"],
        "version": r["version"],
        "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
        "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
    }
    if detail:
        try:
            out["compiled"] = compile_cached(r["lisp_code"]).describe()
        except LispError as exc:          # e.g. stored before an engine change
            out["compiled"] = None
            out["compile_error"] = str(exc)
    return out


def _owned(conn, user_id, rule_id):
    return conn.execute(f"SELECT {_COLUMNS} FROM symbolic_rules WHERE id = %s AND user_id = %s",
                        (rule_id, user_id)).fetchone()


def active_rules(conn, user_id):
    """``(bindings, warnings)`` for the scheduler: the user's active rules, compiled (cached by
    (user_id, rule_id, version))."""
    try:
        rows = conn.execute(
            """SELECT id, name, kind, priority, version, lisp_code FROM symbolic_rules
                WHERE user_id = %s AND is_active ORDER BY priority DESC, id""",
            (user_id,),
        ).fetchall()
    except psycopg.errors.UndefinedTable:
        conn.rollback()     # migration not applied yet: schedule without rules
        return [], []
    bindings, warnings = [], []
    for r in rows:
        try:
            rule = rule_for(user_id, r["id"], r["version"], r["lisp_code"])
        except LispError as exc:
            warnings.append(f"Rule '{r['name']}' was skipped: {exc}")
            continue
        bindings.append(RuleBinding(r["id"], rule.name, rule.kind, r["priority"], rule))
    return bindings, warnings


def _count(conn, user_id):
    return conn.execute("SELECT COUNT(*) AS n FROM symbolic_rules WHERE user_id = %s", (user_id,)).fetchone()["n"]


def _insert(conn, user_id, rule, code, source_nl, priority, is_active):
    return conn.execute(
        f"""INSERT INTO symbolic_rules (user_id, name, kind, source_nl, lisp_code, is_active, priority)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (user_id, name) DO NOTHING
            RETURNING {_COLUMNS}""",
        (user_id, rule.name, rule.kind, source_nl, code, is_active, priority),
    ).fetchone()


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

@rules_bp.route("", methods=["GET"])
@require_auth
def list_rules(user_id):
    rows = db.get_db().execute(
        f"SELECT {_COLUMNS} FROM symbolic_rules WHERE user_id = %s ORDER BY priority DESC, id", (user_id,)
    ).fetchall()
    return jsonify({"rules": [_row(r) for r in rows], "limit": MAX_RULES_PER_USER})


@rules_bp.route("", methods=["POST"])
@require_auth
def create_rule(user_id):
    data = _json()
    code = str(data.get("lisp_code") or "").strip()
    if not code:
        return api_error("lisp_code is required.", "VALIDATION_ERROR", 400)
    try:
        priority = _priority(data.get("priority"))
    except ValueError as exc:
        return api_error(str(exc), "VALIDATION_ERROR", 400)
    try:
        rule = validate_program(code)
    except LispError as exc:
        return _invalid(exc)
    conn = db.get_db()
    if _count(conn, user_id) >= MAX_RULES_PER_USER:
        return api_error(f"You can keep up to {MAX_RULES_PER_USER} rules.", "RULE_LIMIT", 400)
    source_nl = (str(data.get("source_nl") or "").strip()[:1000]) or None
    row = _insert(conn, user_id, rule, code, source_nl, priority, data.get("is_active", True) is not False)
    if row is None:
        return api_error(f"You already have a rule named {rule.name}.", "RULE_EXISTS", 409)
    conn.commit()
    return jsonify({"success": True, "rule": _row(row, detail=True)}), 201


@rules_bp.route("/<int:rule_id>", methods=["GET"])
@require_auth
def get_rule(user_id, rule_id):
    row = _owned(db.get_db(), user_id, rule_id)
    if row is None:
        return api_error("Rule not found.", "RULE_NOT_FOUND", 404)
    return jsonify({"rule": _row(row, detail=True)})


@rules_bp.route("/<int:rule_id>", methods=["POST", "PATCH"])
@require_auth
def update_rule(user_id, rule_id):
    data = _json()
    conn = db.get_db()
    row = _owned(conn, user_id, rule_id)
    if row is None:
        return api_error("Rule not found.", "RULE_NOT_FOUND", 404)
    fields = {}
    if "is_active" in data:
        fields["is_active"] = data["is_active"] in (True, 1, "1", "true")
    if "priority" in data:
        try:
            fields["priority"] = _priority(data["priority"])
        except ValueError as exc:
            return api_error(str(exc), "VALIDATION_ERROR", 400)
    if "source_nl" in data:
        fields["source_nl"] = (str(data["source_nl"] or "").strip()[:1000]) or None
    bump = 0
    if "lisp_code" in data:
        code = str(data["lisp_code"] or "").strip()
        try:
            rule = validate_program(code)
        except LispError as exc:
            return _invalid(exc)
        if code != row["lisp_code"]:
            fields.update(lisp_code=code, name=rule.name, kind=rule.kind)
            bump = 1
    if not fields:
        return api_error("Nothing to update.", "VALIDATION_ERROR", 400)
    sets = ", ".join(f"{k} = %s" for k in fields)
    try:
        updated = conn.execute(
            f"""UPDATE symbolic_rules SET {sets}, version = version + %s, updated_at = now()
                 WHERE id = %s AND user_id = %s RETURNING {_COLUMNS}""",
            (*fields.values(), bump, rule_id, user_id),
        ).fetchone()
    except psycopg.errors.UniqueViolation:
        conn.rollback()
        return api_error("You already have a rule with that name.", "RULE_EXISTS", 409)
    conn.commit()
    return jsonify({"success": True, "rule": _row(updated, detail=True)})


@rules_bp.route("/<int:rule_id>", methods=["DELETE"])
@rules_bp.route("/<int:rule_id>/delete", methods=["POST"])
@require_auth
def delete_rule(user_id, rule_id):
    conn = db.get_db()
    cur = conn.execute("DELETE FROM symbolic_rules WHERE id = %s AND user_id = %s", (rule_id, user_id))
    if cur.rowcount == 0:
        return api_error("Rule not found.", "RULE_NOT_FOUND", 404)
    conn.commit()
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# Natural language -> Lisp (OpenAI Structured Outputs)
# ---------------------------------------------------------------------------

class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RuleDraft(_Strict):
    name: str = Field(description="kebab-case rule name, e.g. no-late-math")
    kind: Literal["hard", "soft"]
    summary: str = Field(description="one plain-English sentence describing the rule")
    lisp_code: str = Field(description="exactly one (defrule ...) form, optionally preceded by (defun ...) helpers")


class RuleCompileReply(_Strict):
    rules: List[RuleDraft] = Field(max_length=5)
    unsupported: List[str] = Field(description="parts of the request that cannot be expressed as rules")


COMPILER_PROMPT = r"""You compile a student's scheduling preferences into rules for Syllabix's sandboxed Common Lisp rule engine. A rule is evaluated for ONE candidate study block: TASK placed in SLOT.

PROGRAM (one per rule):
  (defrule NAME KIND "short doc" (PARAMS...) BODY)
  - NAME: unique kebab-case symbol, e.g. no-late-math (also put it in "name").
  - KIND :hard -> return non-nil to ALLOW the block, nil to FORBID it.
    KIND :soft -> return a number: a score delta, usually -100..+100 (nil = 0).
  - PARAMS: any of task slot state prev-task prefs now user-profile, bound by name. Declare only what you use.
  - Optional (defun helper (args) ...) forms may come before the defrule.

LANGUAGE: defun lambda let let* if cond case when unless and or not progn quote #'
Builtins: + - * / mod min max abs round floor = /= < > <= >= eq eql equal string= string-equal string-downcase search member (with :test #'string-equal) list car cdr first rest length append reverse mapcar remove-if remove-if-not reduce every some find-if count-if null.
There are NO loops, setf, format, global variables or I/O.

PRIMITIVES
  (task-course task) -> string such as "Math" (compare with string-equal)
  (task-title task) -> string      (task-priority task) -> :p1 (highest) :p2 :p3 :p4
  (task-priority-level task) -> 1..4   (task-difficulty task) -> 1..3
  (task-duration task) -> remaining minutes   (task-due-in-hours task now) -> float or nil
  (task-depends-on task) -> list of prerequisite task ids
  (slot-hour slot) -> start hour as a float (19.5 = 7:30 PM)   (slot-end-hour slot)   (slot-minutes slot)
  (slot-day-of-week slot) -> :mon :tue :wed :thu :fri :sat :sun   (slot-days-from-today slot) -> 0, 1, ...
  (slot-load-today state slot) -> minutes of other study blocks already that day
  (is-peak-window? slot prefs) -> t/nil   (prefs-max-daily-minutes prefs)
  (context-switch? prev-task task) -> t when the back-to-back previous block is another course (nil if prev-task is nil)
  (day-events state slot) -> that day's calendar events; (event-title e) (event-start-hour e) (event-end-hour e)
  (minutes-since-event-end e slot) -> minutes from the event's end to the slot's start (negative = before it ends)
  (all-day-busy? e)  (calendar-visible? e)
  (calibrated-duration task user-profile) -> minutes this student really needs (learned from focus sessions)
  (user-energy-at-hour slot user-profile) -> the student's measured focus efficiency 0..1 at that hour
  (user-velocity user-profile) -> overall actual/estimated ratio

GUIDANCE
- "never / always / don't / no" -> :hard. "prefer / try to / front-load / avoid if possible" -> :soft.
- Match courses case-insensitively. When the student names a kind of work ("problem sets"), you may also test the title with (search "problem set" (string-downcase (task-title task))).
- Find exams with (search "exam" (string-downcase (event-title e))).
- One rule per independent preference, at most 5. Anything you cannot express goes in "unsupported"; never guess.

EXAMPLES
"No math after 7pm" ->
(defrule no-late-math :hard "No math after 7 PM." (task slot)
  (not (and (string-equal (task-course task) "Math") (>= (slot-hour slot) 19.0))))
"Give me 30 minutes after exams" ->
(defrule exam-recovery :hard "Leave 30 minutes free after an exam." (slot state)
  (every (lambda (e)
           (or (not (search "exam" (string-downcase (event-title e))))
               (< (minutes-since-event-end e slot) 0)
               (>= (minutes-since-event-end e slot) 30)))
         (day-events state slot)))
"Front-load P1 tasks on Tuesdays" ->
(defrule tuesday-p1-first :soft "Put P1 work early on Tuesdays." (task slot)
  (if (and (eq (task-priority task) :p1) (eq (slot-day-of-week slot) :tue))
      (max 0 (- 40 (* 4 (- (slot-hour slot) 8))))
      0))
"Avoid switching courses back to back" ->
(defrule fewer-switches :soft "Avoid back-to-back course switches." (task prev-task)
  (if (context-switch? prev-task task) -40 0))"""


def _check_drafts(drafts):
    """Validate every draft; returns a list of result dicts (compiled or with an error)."""
    out = []
    for d in drafts:
        entry = {"name": d.name, "kind": d.kind, "summary": d.summary, "lisp_code": d.lisp_code.strip()}
        try:
            rule = validate_program(entry["lisp_code"])
        except LispError as exc:
            entry.update(valid=False, error=str(exc), lisp_error=exc.code)
        else:
            entry.update(valid=True, name=rule.name, kind=rule.kind, compiled=rule.describe())
        out.append(entry)
    return out


def _merge_usage(a, b):
    keys = set(a or {}) | set(b or {})
    return {k: (a or {}).get(k, 0) + (b or {}).get(k, 0) for k in keys}


def compile_natural_language(text):
    """Model call + validation + one repair round. Returns (results, unsupported, usage, model)."""
    messages = [{"role": "system", "content": COMPILER_PROMPT},
                {"role": "user", "content": text}]
    first = openai_client.parse_structured(messages, RuleCompileReply)
    reply, usage, model = first.parsed, first.usage, first.model
    results = _check_drafts(reply.rules[:5])
    failed = [r for r in results if not r["valid"]]
    if failed:
        feedback = "\n".join(f"- {r['name']}: {r['error']}" for r in failed)
        messages = messages + [   # a new list: the first request's messages stay as sent
            {"role": "assistant", "content": reply.model_dump_json()},
            {"role": "user", "content": "The rule engine rejected these rules:\n" + feedback
             + "\nReturn the complete corrected set of rules (same JSON format). Use only the listed "
               "builtins and primitives."},
        ]
        try:
            second = openai_client.parse_structured(messages, RuleCompileReply)
        except openai_client.AIError:
            second = None   # keep the first answer and its errors
        if second is not None:
            usage = _merge_usage(usage, second.usage)
            retry = _check_drafts(second.parsed.rules[:5])
            if sum(r["valid"] for r in retry) >= sum(r["valid"] for r in results):
                results, reply = retry, second.parsed
    return results, list(reply.unsupported)[:10], usage, model


@rules_bp.route("/compile", methods=["POST"])
@require_auth
def compile_rules(user_id):
    import ai  # local import keeps blueprint modules independent at import time

    data = _json()
    text = " ".join(str(data.get("text") or "").split())
    if not text:
        return api_error("Describe the scheduling preference you want as a rule.", "TEXT_REQUIRED", 400)
    if len(text) > MAX_NL_CHARS:
        return api_error(f"Please keep it under {MAX_NL_CHARS} characters.", "TEXT_TOO_LONG", 400)
    if not openai_client.is_configured():
        return api_error("Rule compilation needs Syllabix AI, and the AI service isn't set up on this "
                         "server (OPENAI_API_KEY).", "AI_NOT_CONFIGURED", 503, ai_configured=False)
    allowed, rate_error = ai.check_rate_limit(user_id)
    if not allowed:
        return api_error(rate_error, "RATE_LIMITED", 429)
    db.release_db()   # don't pin a pool connection for the model call
    timer = Timer()
    try:
        results, unsupported, usage, model = compile_natural_language(text)
    except openai_client.AIRefusal as exc:
        log_request(user_id, "rules_compile", "refused", model=openai_client.model_name(),
                    latency_ms=timer.ms, usage=exc.usage)
        return api_error(exc.refusal, "AI_REFUSED", 422, refused=True)
    except openai_client.AIError as exc:
        log_request(user_id, "rules_compile", "error", model=openai_client.model_name(),
                    error_code=exc.code, latency_ms=timer.ms)
        return api_error(exc.message, exc.code, exc.status, retryable=exc.retryable)

    saved = 0
    if data.get("save"):
        conn = db.get_db()
        room = MAX_RULES_PER_USER - _count(conn, user_id)
        for entry in results:
            if not entry["valid"]:
                continue
            if room <= 0:
                entry["save_error"] = f"rule limit ({MAX_RULES_PER_USER}) reached"
                continue
            rule = compile_cached(entry["lisp_code"])
            row = _insert(conn, user_id, rule, entry["lisp_code"], text, 0, True)
            if row is None:
                entry["save_error"] = f"you already have a rule named {rule.name}"
                continue
            entry["id"] = row["id"]
            saved += 1
            room -= 1
        conn.commit()
    log_request(user_id, "rules_compile", "ok", model=model, latency_ms=timer.ms, usage=usage)
    return jsonify({"success": True, "rules": results, "unsupported": unsupported, "saved": saved})


# ---------------------------------------------------------------------------
# Dry run: how would this rule change my next 14 days?
# ---------------------------------------------------------------------------

def _dry_run_rate_error(conn, user_id):
    counts = conn.execute(
        """SELECT COUNT(*) FILTER (WHERE created_at >= now() - interval '1 minute') AS recent,
                  COUNT(*) AS daily
             FROM ai_request_metrics
            WHERE user_id = %s AND endpoint = 'rules_dry_run' AND created_at >= now() - interval '1 day'""",
        (user_id,),
    ).fetchone()
    if counts["daily"] >= DRY_RUN_PER_DAY:
        return "You've previewed a lot of rules today. Try again tomorrow."
    if counts["recent"] >= DRY_RUN_PER_MINUTE:
        return "Too many previews in a short period. Please wait a moment and try again."
    return None


def _summary(result):
    opt = result.options[0]
    return {
        "reward": opt["reward"],
        "rule_score": opt.get("rule_score"),
        "blocks": [{k: b[k] for k in ("task_id", "title", "chunk_index", "start", "end", "date", "start_time",
                                      "end_time", "late")} | {"rules": b.get("rules", [])} for b in opt["blocks"]],
        "unscheduled": opt["unscheduled"],
    }


def _diff(before, after, trace):
    key = lambda b: (b["task_id"], b["chunk_index"])  # noqa: E731
    old = {key(b): b for b in before["blocks"]}
    new = {key(b): b for b in after["blocks"]}
    why_task = {}
    for t in trace:
        why_task.setdefault(t["task_id"], []).append(t["message"])
    moved, added, removed = [], [], []
    for k, b in new.items():
        reasons = [n["message"] for n in b.get("rules", [])] + why_task.get(b["task_id"], [])
        if k not in old:
            added.append({"task_id": b["task_id"], "title": b["title"], "to": b["start"], "why": reasons[:3]})
        elif old[k]["start"] != b["start"]:
            moved.append({"task_id": b["task_id"], "title": b["title"], "chunk_index": b["chunk_index"],
                          "from": old[k]["start"], "to": b["start"], "why": reasons[:3]})
    for k, b in old.items():
        if k not in new:
            removed.append({"task_id": b["task_id"], "title": b["title"], "from": b["start"],
                            "why": why_task.get(b["task_id"], [])[:3]})
    return {"moved": moved, "added": added, "removed": removed}


@rules_bp.route("/dry-run", methods=["POST"])
@require_auth
def dry_run(user_id):
    import mcts_scheduler
    import scheduling_data

    data = _json()
    conn = db.get_db()
    baseline, warnings = active_rules(conn, user_id)
    if data.get("rule_id") not in (None, ""):
        try:
            rule_id = int(data["rule_id"])
        except (TypeError, ValueError):
            return api_error("rule_id must be an integer.", "VALIDATION_ERROR", 400)
        row = _owned(conn, user_id, rule_id)
        if row is None:
            return api_error("Rule not found.", "RULE_NOT_FOUND", 404)
        try:
            rule = rule_for(user_id, row["id"], row["version"], row["lisp_code"])
        except LispError as exc:
            return _invalid(exc)
        candidate = RuleBinding(row["id"], rule.name, rule.kind, row["priority"], rule)
        baseline = [b for b in baseline if b.id != row["id"]]
    elif str(data.get("lisp_code") or "").strip():
        try:
            rule = validate_program(str(data["lisp_code"]).strip())
            priority = _priority(data.get("priority"))
        except LispError as exc:
            return _invalid(exc)
        except ValueError as exc:
            return api_error(str(exc), "VALIDATION_ERROR", 400)
        candidate = RuleBinding(None, rule.name, rule.kind, priority, rule)
        baseline = [b for b in baseline if b.name != rule.name]
    else:
        return api_error("Send a rule_id or lisp_code to preview.", "VALIDATION_ERROR", 400)

    rate_error = _dry_run_rate_error(conn, user_id)
    if rate_error:
        return api_error(rate_error, "RATE_LIMITED", 429)
    timer = Timer()
    tasks, events, existing, cfg, _meta = scheduling_data.load_inputs(
        conn, user_id, overrides={"horizon_days": DRY_RUN_HORIZON_DAYS})
    db.release_db()   # CPU-bound from here on
    rule_info = candidate.rule.describe() | {"id": candidate.id, "priority": candidate.priority}
    if not tasks:
        log_request(user_id, "rules_dry_run", "empty", latency_ms=timer.ms)
        return jsonify({"success": True, "empty": True, "rule": rule_info,
                        "message": "No open tasks need study time, so there is nothing to preview."})
    # Fixed seed and an iteration (not wall-clock) bound, so both runs see the same search.
    cfg = dataclasses.replace(cfg, profiles=("recommended",), iterations=DRY_RUN_ITERATIONS,
                              time_budget_ms=DRY_RUN_BUDGET_MS)
    try:
        before = mcts_scheduler.optimize(tasks, events, cfg, existing_blocks=existing, rules=baseline)
        after = mcts_scheduler.optimize(tasks, events, cfg, existing_blocks=existing, rules=baseline + [candidate])
    except Exception:  # noqa: BLE001
        current_app.logger.exception("Rule dry-run failed")
        log_request(user_id, "rules_dry_run", "error", error_code="SCHEDULER_ERROR", latency_ms=timer.ms)
        return api_error("The scheduler hit an unexpected problem.", "SCHEDULER_ERROR", 500)
    trace = [t for t in (after.symbolic or {}).get("trace", []) if t["rule"] == candidate.name]
    b_sum, a_sum = _summary(before), _summary(after)
    log_request(user_id, "rules_dry_run", "ok", latency_ms=timer.ms,
                mcts_iterations=before.iterations + after.iterations, reward_score=after.reward)
    return jsonify({
        "success": True,
        "rule": rule_info,
        "horizon_days": cfg.horizon_days,
        "baseline": b_sum,
        "with_rule": a_sum,
        "changes": _diff(b_sum, a_sum, trace),
        "trace": trace,
        "evaluations": (after.symbolic or {}).get("evaluations", 0),
        "warnings": warnings + after.warnings,
    })

