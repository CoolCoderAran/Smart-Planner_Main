"""Rule programs: ``(defun ...)* (defrule ...)``.

Syntax::

    (defrule NAME KIND ["docstring"] (PARAMS...) BODY...)

* ``NAME``  kebab-case symbol, e.g. ``no-late-math``.
* ``KIND``  ``:hard`` (non-nil = allowed, nil = the (task, slot) candidate is pruned) or
  ``:soft`` (returns a score delta; nil counts as 0; clamped to +/-1000).
* ``PARAMS`` any of ``task slot state prev-task prefs now user-profile``, bound by name, in any order.
  ``user-profile`` is the student's learned velocity / energy (``calibrated-duration``,
  ``user-energy-at-hour``, ``user-velocity``).
  ``prev-task`` is the block scheduled immediately before this slot on the same day (within
  ``BACK_TO_BACK_MINUTES`` of it, i.e. back to back), or nil.

Helper ``defun`` forms may precede the ``defrule``; they are private to the program.

Validation (:func:`validate_program`) = read + compile (unknown names, arity, forbidden
symbols, static parameter types) + a smoke run over a fixed set of sample tasks and slots
under the normal budgets, so a rule that is saved can't crash or stall the scheduler.
"""
import hashlib
import math
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from fractions import Fraction

from .compiler import FORBIDDEN, SPECIAL_FORMS, Compiler, Scope, _check_name
from .domain import Event, Now, Prefs, Slot, State, Task, UserProfile
from .errors import (DepthLimitExceeded, EvalTimeout, LispCompileError, LispError, LispRuntimeError,
                     LispTypeError)
from .reader import Symbol, brief, intern, pretty, read_all, to_str
from .runtime import BUILTINS, Ctx

STANDARD_PARAMS = ("task", "slot", "state", "prev-task", "prefs", "now", "user-profile")
PARAM_TYPES = {"task": "task", "slot": "slot", "state": "state", "prev-task": "task?",
               "prefs": "prefs", "now": "now", "user-profile": "profile"}
KINDS = {":hard": "hard", ":soft": "soft"}
RULE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
SOFT_CAP = 1000.0
BACK_TO_BACK_MINUTES = 30
ENGINE_VERSION = "1"

_DEFUN, _DEFRULE = intern("defun"), intern("defrule")


class CompiledRule:
    """A validated, compiled rule. Immutable and shareable between users and threads."""
    __slots__ = ("name", "kind", "doc", "params", "param_idx", "uses_state", "uses_prev", "body",
                 "fns", "form", "source", "code_hash")

    def __init__(self, name, kind, doc, params, body, fns, form, source):
        self.name = name
        self.kind = kind
        self.doc = doc
        self.params = params
        self.param_idx = tuple(STANDARD_PARAMS.index(p) for p in params)
        self.uses_state = "state" in params
        self.uses_prev = "prev-task" in params
        self.body = body
        self.fns = fns
        self.form = form
        self.source = source
        self.code_hash = code_hash(source)

    # ``values`` is the tuple (task, slot, state, prev_task, prefs, now, user_profile).
    def run(self, values, trace=None, *, again=True, **budget):
        ctx = Ctx(self.fns, trace=trace, **budget)
        frame = [values[i] for i in self.param_idx]
        frame.append(None)
        try:
            return self.body(frame, ctx)
        except EvalTimeout:
            # The clock also ran if Python collected garbage in the middle of this. That doesn't
            # happen twice in a row, while a slow rule is slow every time.
            if not again:
                raise
            if trace:
                trace.clear()
            return self.run(values, trace, again=False, **budget)
        except LispError:
            raise
        except RecursionError:
            raise DepthLimitExceeded("rule recursed too deeply") from None
        except (ArithmeticError, TypeError, ValueError, IndexError, KeyError, AttributeError) as exc:
            raise LispRuntimeError(f"{type(exc).__name__}: {exc}") from None

    def allows(self, values):
        """Hard rules: True when the candidate may be placed."""
        return self.run(values) is not None

    def score(self, values, trace=None):
        """Soft rules: numeric score delta (nil -> 0), clamped to +/-SOFT_CAP."""
        return _as_delta(self.run(values, trace=trace), self.name)

    def explain(self, values):
        """Re-run with tracing; returns ``{"result", "delta"?, "message", "evidence"}``."""
        trace = []
        result = self.run(values, trace=trace)
        evidence = _evidence(trace)
        out = {"rule": self.name, "kind": self.kind, "evidence": evidence}
        detail = "; ".join(evidence)
        if self.kind == "hard":
            out["allowed"] = result is not None
            if result is None:
                out["message"] = f"Blocked by rule `{self.name}`" + (f": {detail}" if detail else
                                                                     (f" ({self.doc})" if self.doc else ""))
            else:
                out["message"] = f"Allowed by rule `{self.name}`" + (f": {detail}" if detail else "")
        else:
            delta = _as_delta(result, self.name)
            out["delta"] = delta
            out["message"] = f"Rule `{self.name}` {_fmt_delta(delta)}" + (f": {detail}" if detail else "")
        return out

    @property
    def canonical(self):
        """The compiled program, pretty-printed (what the student can inspect)."""
        return "\n".join(pretty(f) for f in self.form)

    def describe(self):
        return {"name": self.name, "kind": self.kind, "doc": self.doc, "params": list(self.params),
                "uses_state": self.uses_state, "canonical": self.canonical}


def _as_delta(v, name):
    if v is None:
        return 0.0
    t = type(v)
    if t is int or t is float or t is Fraction:
        f = float(v)
        if math.isnan(f):
            raise LispRuntimeError(f"soft rule {name} returned NaN")
        return max(-SOFT_CAP, min(SOFT_CAP, f))
    raise LispRuntimeError(f"soft rule {name} must return a number or nil, got {brief(v)}")


def _fmt_delta(d):
    return f"{d:+g}"


def code_hash(source):
    return hashlib.sha256((ENGINE_VERSION + "\0" + source).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Compilation
# ---------------------------------------------------------------------------

def check_defuns(defuns, arity):
    """Validate top-level ``(defun name (params) body...)`` forms (shape, name, no redefined
    built-ins, no duplicates) and record each one's arity in ``arity``. Shared by rule programs
    and :func:`lisp_engine.evaluate`, so a malformed defun is always a LispCompileError."""
    probe = Compiler({}, arity)
    for f in defuns:
        if len(f) < 3:
            raise LispCompileError("defun needs a name, a parameter list and a body")
        name = _check_name(f[1], "function name")
        if name in BUILTINS or name in SPECIAL_FORMS or name.name in STANDARD_PARAMS:
            raise LispCompileError(f"defun {name.name}: redefining a built-in is not allowed")
        if name in arity:
            raise LispCompileError(f"defun {name.name} is defined twice")
        _names, nreq, rest = probe._params(f[2], f)
        arity[name] = (nreq, rest)


def compile_program(source):
    """Read + compile ``source``; raises a LispError subclass on any problem."""
    forms = read_all(source)
    if not forms:
        raise LispCompileError("the program is empty")
    defuns, rules = [], []
    for f in forms:
        if type(f) is not tuple or f[0] not in (_DEFUN, _DEFRULE):
            if type(f) is tuple and type(f[0]) is Symbol and f[0] in FORBIDDEN:
                from .errors import ForbiddenSymbolError
                raise ForbiddenSymbolError(f"{f[0].name} is not allowed")
            raise LispCompileError(f"top-level forms must be (defun ...) or (defrule ...), got {to_str(f)[:80]}")
        (defuns if f[0] is _DEFUN else rules).append(f)
    if len(rules) != 1:
        raise LispCompileError(f"a rule program must contain exactly one defrule (found {len(rules)})")

    fns, arity = {}, {}
    check_defuns(defuns, arity)
    compiler = Compiler(fns, arity)
    for f in defuns:
        compiler.compile_defun(f)

    rule = rules[0]
    if len(rule) < 5:
        raise LispCompileError("defrule syntax: (defrule name :hard|:soft [\"doc\"] (params...) body...)")
    name_sym, kind_sym = rule[1], rule[2]
    if type(name_sym) is not Symbol or not RULE_NAME.match(name_sym.name):
        raise LispCompileError(f"rule name must be a kebab-case symbol like no-late-math, got {brief(name_sym)}")
    if type(kind_sym) is not Symbol or kind_sym.name not in KINDS:
        raise LispCompileError(f"rule kind must be :hard or :soft, got {brief(kind_sym)}")
    rest = rule[3:]
    doc = ""
    if type(rest[0]) is str:
        doc, rest = rest[0][:300], rest[1:]
    if len(rest) < 2:
        raise LispCompileError("defrule needs a parameter list and a body")
    params_form, body_forms = rest[0], rest[1:]
    if params_form is not None and type(params_form) is not tuple:
        raise LispCompileError("defrule parameter list must be a list like (task slot)")
    params = []
    for p in params_form or ():
        if type(p) is not Symbol or p.name not in STANDARD_PARAMS:
            raise LispCompileError(
                f"unknown rule parameter {brief(p)}; use any of: {', '.join(STANDARD_PARAMS)}")
        if p.name in params:
            raise LispCompileError(f"duplicate rule parameter {p.name}")
        params.append(p.name)
    syms = [intern(p) for p in params]
    scope = Scope(syms, None, types={intern(p): PARAM_TYPES[p] for p in params})
    kind = KINDS[kind_sym.name]
    last = body_forms[-1]
    if kind == "soft" and (type(last) is str or last is True or (type(last) is Symbol and last.is_keyword)):
        raise LispTypeError(f"soft rule {name_sym.name} must return a number, not {brief(last)}")
    body = compiler.compile_body(body_forms, scope)
    return CompiledRule(name_sym.name, kind, doc, tuple(params), body, fns, tuple(forms), source)


def _samples():
    """Fixed sample inputs for the validation smoke run (covers nil prev-task, exams, all-day
    events, morning/evening slots, every weekday class of input)."""
    math_task = Task(1, "Problem set 4", "Math", priority=1, difficulty=3, duration=120, deadline=2 * 1440 + 1380,
                     estimate=90)
    essay = Task(2, "Essay draft", "History", priority=3, difficulty=2, duration=90, deadline=None, deps=(1,))
    profile = UserProfile(0.1, {"math": 0.35}, {"deep": 0.2}, [0.4 + 0.02 * h for h in range(24)])
    events = {
        0: (Event("Calculus exam", 600, 720), Event("Gym", 1080, 1140, busy=False)),
        1: (Event("Club meeting", 1440 + 1080, 1440 + 1140, visible=False),),
        2: (Event("Holiday", 2 * 1440, 3 * 1440, all_day=True),),
    }
    state = State(events)
    prefs = Prefs()
    now = Now(480)
    slots = [Slot(540, 590, 0, 0, "day0"), Slot(735, 785, 0, 120, "day0"),
             Slot(1440 + 1170, 1440 + 1220, 1, 300, "day1"), Slot(2 * 1440 + 1380, 2 * 1440 + 1439, 2, 0, "day2"),
             Slot(5 * 1440 + 420, 5 * 1440 + 470, 5, 50, "day5")]
    out = []
    for task, other in ((math_task, essay), (essay, math_task)):
        for slot in slots:
            for prev in (None, other):
                out.append((task, slot, state, prev, prefs, now, profile))
    return out


_SAMPLES = None


def validate_program(source):
    """Compile ``source`` and smoke-test it; returns the CompiledRule or raises LispError."""
    global _SAMPLES
    rule = compile_program(source)
    if _SAMPLES is None:
        _SAMPLES = _samples()
    for values in _SAMPLES:
        try:
            if rule.kind == "hard":
                rule.run(values)
            else:
                rule.score(values)
        except LispError as exc:
            slot = values[1]
            where = f"sample {values[0].course} task at {(slot.start % 1440) / 60:.2f}h"
            raise type(exc)(f"{exc} (while testing on a {where})") from None
    return rule


# ---------------------------------------------------------------------------
# Explanations
# ---------------------------------------------------------------------------

_INFIX = {"=": "=", "/=": "/=", "<": "<", ">": ">", "<=": "<=", ">=": ">=", "eq": "=", "eql": "=",
          "equal": "=", "equalp": "=", "string=": "=", "string-equal": "="}


def _short(value, n=40):
    return to_str(value, n)


def _is_literal(form):
    return (form is None or form is True or type(form) in (int, float, str, Fraction)
            or (type(form) is Symbol and form.is_keyword)
            or (type(form) is tuple and form[0] is intern("quote")))


def _label(form, value):
    v = _short(value)
    if _is_literal(form):
        return v
    if type(form) is Symbol:
        return f"{form.name} {v}"
    if type(form) is tuple and type(form[0]) is Symbol and all(type(a) is Symbol for a in form[1:]):
        return f"{form[0].name} {v}"          # accessor: "slot-hour 19.5"
    return f"{_short(form, 36)} = {v}"


def _render(record):
    form, args, result = record
    op = form[0].name
    if op in _INFIX and len(args) >= 2:
        text = f" {_INFIX[op]} ".join(_label(f, a) for f, a in zip(form[1:], args))
    elif op == "search" and len(args) == 2:
        text = f"{_label(form[1], args[0])} found in {_label(form[2], args[1])}"
    elif op == "member" and len(args) >= 2:
        text = f"{_label(form[1], args[0])} is in {_label(form[2], args[1])}"
    else:
        shown = [_short(a) for a in args if type(a) in (int, float, str, Fraction)]
        text = op + (" " + ", ".join(shown) if shown else "")
    return text if result is not None else "not " + text


def _evidence(trace, limit=3):
    seen, out = set(), []
    for rec in trace:
        text = _render(rec)
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out[-limit:]


# ---------------------------------------------------------------------------
# Cache: compiled programs keyed by (user_id, rule_id, version) and by code hash
# ---------------------------------------------------------------------------

class _LRU:
    def __init__(self, size):
        self.size = size
        self.data = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            value = self.data.get(key)
            if value is not None:
                self.data.move_to_end(key)
            return value

    def put(self, key, value):
        with self.lock:
            self.data[key] = value
            self.data.move_to_end(key)
            while len(self.data) > self.size:
                self.data.popitem(last=False)

    def clear(self):
        with self.lock:
            self.data.clear()


_BY_CODE = _LRU(1024)
_BY_RULE = _LRU(4096)


def compile_cached(source):
    """Validated CompiledRule for ``source``, compiling at most once per process."""
    key = code_hash(source)
    rule = _BY_CODE.get(key)
    if rule is None:
        rule = validate_program(source)
        _BY_CODE.put(key, rule)
    return rule


def rule_for(user_id, rule_id, version, source):
    """Compiled rule for a stored row; keyed by (user_id, rule_id, version)."""
    key = (user_id, rule_id, version, code_hash(source))
    rule = _BY_RULE.get(key)
    if rule is None:
        rule = compile_cached(source)
        _BY_RULE.put(key, rule)
    return rule


def clear_caches():
    _BY_CODE.clear()
    _BY_RULE.clear()


@dataclass(frozen=True)
class RuleBinding:
    """An active rule as the scheduler sees it."""
    id: object
    name: str
    kind: str
    priority: int
    rule: CompiledRule
