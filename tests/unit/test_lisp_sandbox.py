"""The Lisp sandbox under pressure, one level below test_lisp_engine.py: every malformed special
form is refused with a message a student can act on, no call shape can dodge the step, depth or
time budgets, nothing forbidden is reachable at run time, and a rule that breaks in the middle of
a search is switched off instead of breaking the schedule."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

import mcts_scheduler as m
import symbolic_policy
from lisp_engine import (DepthLimitExceeded, EvalTimeout, LispCompileError, LispError, LispRuntimeError, LispSyntaxError,
                         Now, Prefs, RuleBinding, Slot, State, StepLimitExceeded, Task, compile_program, evaluate, intern,
                         read_all, read_one, runtime, to_str, validate_program)
from support.samples import MONDAY_8AM as NOW, NEW_YORK as TZ, binding, scheduler_config

BUDGETS = (DepthLimitExceeded, StepLimitExceeded, EvalTimeout)


# --------------------------------------------------------------------------- malformed S-expressions
@pytest.mark.parametrize("src, message", [
    ("(quote)", "quote takes exactly one argument"), ("(quote a b)", "quote takes exactly one argument"),
    ("(function)", "function takes exactly one argument"), ("#'no-such-thing", "undefined function no-such-thing"),
    ("(if)", "if takes a test"), ("(if 1 2 3 4)", "if takes a test"),
    ("(cond 5)", "cond clause must be a list"), ("(cond ())", "empty cond clause"),
    ("(case)", "case needs a key form"), ("(case 1 2)", "case clause must be a list"), ("(case 1 ())", "empty case clause"),
    ("(when)", "when needs a test"), ("(unless)", "unless needs a test"),
    ("(let)", "missing binding list"), ("(let 5 1)", "binding list must be a list"), ("(let* 5 1)", "binding list must be a list"),
    ("(let ((x 1 2)) x)", r"a binding is \(name value\)"), ("(let (5) 1)", "binding must be a list"),
    ("(let ((x 1) (x 2)) x)", "duplicate variable in let"), ("(let ((:k 1)) 1)", "variable must be a symbol"),
    ("(lambda)", "lambda needs a parameter list"), ("(lambda 5 1)", "parameter list must be a list"),
    ("(lambda (&rest) 1)", "&rest must be followed by exactly one name"),
    ("(lambda (&rest a b) 1)", "&rest must be followed by exactly one name"),
    ("(lambda (&key a) 1)", "only &rest"), ("(lambda (a a) 1)", "duplicate parameter"),
    ("(let ((x 1)) (setq x))", "setq needs variable/value pairs"), ("(setq y 1)", "global variables are not allowed"),
    ("(defun f (a b) a) (f 1)", "f expects 2 arguments, got 1"), ("(defun f (a &rest b) a) (f)", r"f expects 1\+ arguments, got 0"),
    ("(let ((x 1)) (defun f () 1))", "top level"), ("(let ((x 1)) (defrule r :hard (task) t))", "top level"),
    ("((list 1 2) 3)", "illegal function call"), ("(:hard 1)", "keyword"), ("(\"system\" 1)", "illegal function call"),
])
def test_every_malformed_form_is_refused_with_a_message_that_names_the_problem(src, message):
    with pytest.raises(LispCompileError, match=message):
        evaluate(src)


@pytest.mark.parametrize("source, message", [
    (None, "must be text"), (42, "must be text"), ("(a) " * 40, "too many top-level forms"),
    ("(" + "a " * 4500 + ")", "too many tokens|too long"), ("(a (b", "unexpected end|unclosed|missing"), ("#'", "end")])
def test_the_reader_refuses_oversized_or_truncated_programs(source, message):
    with pytest.raises(LispSyntaxError, match=message):
        read_all(source)


def test_read_one_wants_exactly_one_expression():
    assert to_str(read_one("(+ 1 2)")) == "(+ 1 2)"
    with pytest.raises(LispSyntaxError, match="exactly one expression, got 2"):
        read_one("1 2")


@pytest.mark.parametrize("ast", [{"a": 1}, ["car", None], b"bytes", object, lambda: 1])
def test_python_objects_smuggled_into_the_tree_are_not_compiled(ast):
    """Only the reader builds trees, but the compiler doesn't trust that."""
    from lisp_engine.compiler import Compiler, Scope
    with pytest.raises(LispCompileError, match="cannot compile"):
        Compiler({}, {}).compile(ast, Scope([], None))


# --------------------------------------------------------------------------- scopes
@pytest.mark.parametrize("src, expected", [
    ("(let ((a 1)) (let ((b 2)) (let ((c 3)) (let ((d 4)) (list a b c d)))))", "(1 2 3 4)"),
    ("(let ((a 1)) (let ((b 2)) (let ((c 3)) (let ((d 4)) (setq a 10 c 30) (list a b c d)))))", "(10 2 30 4)"),
    ("(let ((a 1)) (let ((b 2)) (let ((c 3)) (funcall (lambda (d) (+ a b c d)) 4))))", "10"),
    ("(let ((n 0)) (mapcar (lambda (x) (let ((y x)) (let ((z y)) (setq n (+ n z))))) '(1 2 3)) n)", "6"),
    ("(funcall (funcall (funcall (lambda (a) (lambda (b) (lambda (c) (list a b c)))) 1) 2) 3)", "(1 2 3)"),
    ("(let ((x 1)) (let ((x 2)) (setq x 3)) x)", "1"),
    ("(let (x) x)", "nil"), ("(progn)", "nil"), ("(or)", "nil"), ("(case 5 (1 2))", "nil"), ("(setq)", "nil"),
    ("(defun f (x) \"doc\" x) (f 2)", "2"), ("((lambda (x) \"doc\" x) 2)", "2"),
])
def test_deeply_nested_scopes_read_and_write_the_right_variable(src, expected):
    assert to_str(evaluate(src)) == expected


# --------------------------------------------------------------------------- calls that only fail at run time
@pytest.mark.parametrize("src, message", [
    ("(funcall (lambda (a b) a) 1)", "expected 2 arguments, got 1"),
    ("(funcall (lambda (a &rest b) a))", "expected at least 1 arguments, got 0"),
    ("(defun f (a) a) (apply #'f '(1 2 3))", "f: expected 1 arguments, got 3"),
    ("(mapcar (lambda (a b) a) '(1 2))", "expected 2 arguments, got 1"),
    ("(funcall 'no-such-thing 1)", "undefined function no-such-thing"), ("(apply #'car '(1 2 3))", "wrong number of arguments"),
    ("(funcall :task 1)", "undefined function|not a function"), ("(funcall nil 1)", "not a function"),
    ("(reduce \"max\" '(1 2))", "not a function"), ("(expt 0 -1)", "division by zero"), ("(subseq '(1 2) 1.5)", "must be integers"),
])
def test_bad_calls_through_function_values_are_lisp_errors(src, message):
    with pytest.raises(LispRuntimeError, match=message):
        evaluate(src)


# --------------------------------------------------------------------------- no call shape dodges the budgets
SPINS = {      # an endless recursion hidden in every kind of position
    "if test": "(if (spin n) 1 2)", "cond test": "(cond ((spin n) 1))", "cond body": "(cond (t (spin n)))",
    "case key": "(case (spin n) (1 2))", "case body": "(case 1 (1 (spin n)))", "and": "(and t (spin n))", "or": "(or nil (spin n))",
    "when": "(when t (spin n))", "unless": "(unless nil (spin n))", "let value": "(let ((x (spin n))) x)",
    "let* value": "(let* ((x 1) (y (spin x))) y)", "setq": "(let ((x 1)) (setq x (spin n)))", "progn": "(progn 1 (spin n) 2)",
    "argument": "(list 1 2 (spin n))", "lambda call": "((lambda (x) (spin x)) n)", "funcall": "(funcall #'spin n)",
    "quoted name": "(funcall 'spin n)", "apply": "(apply #'spin (list n))", "mapcar": "(mapcar #'spin (list n))",
    "reduce": "(reduce #'spin2 (list n n))", "every": "(every #'spin (list n))", "some": "(some #'spin (list n))",
    "find-if": "(find-if #'spin (list n))", "sort": "(sort (list 3 1 2) #'spin2)", "sort key": "(sort (list 3 1 2) #'< :key #'spin)",
    "member test": "(member n (list 1 2) :test #'spin2)", "remove-if": "(remove-if #'spin (list n))",
}


@pytest.mark.parametrize("where", SPINS)
def test_endless_recursion_is_stopped_wherever_it_hides(where):
    program = f"(defun spin (n) {SPINS[where]}) (defun spin2 (n k) (spin n)) (spin 1)"
    with pytest.raises(BUDGETS):
        evaluate(program, timeout=2.0)
    with pytest.raises(LispError):
        validate_program(f"(defun spin (n) {SPINS[where]}) (defun spin2 (n k) (spin n)) (defrule r :hard (task) (spin 1))")


def test_the_depth_limit_counts_calls_and_is_exact():
    down = "(defun down (n) (if (= n 0) 'bottom (down (- n 1)))) (down {})"
    assert to_str(evaluate(down.format(99), timeout=2.0)) == "bottom"                     # 100 calls deep
    with pytest.raises(DepthLimitExceeded, match="deeper than 100 calls"):               # not Python's own limit
        evaluate(down.format(100), timeout=2.0)


CALLS = {      # one call per compiled call shape: builtins of 0, 1, 2 and 3+ arguments, with and without a context
    "no arguments": "(+)", "context, none": "(list)", "one": "(not x)", "two": "(eq x x)", "three": "(max x x x)", "context, one": "(reverse (list x))",
    "context, two": "(mapcar #'not (list x))", "context, three": "(mapcar #'eq (list x) (list x))", "variadic": "(append (list x) (list x))",
    "user function": "(id x)", "lambda": "((lambda (y) y) x)", "funcall": "(funcall #'id x)",
}


@pytest.mark.parametrize("shape", CALLS)
@pytest.mark.parametrize("budget, error", [({"max_steps": 400, "timeout": 5.0}, StepLimitExceeded),
                                           ({"max_steps": 10**9, "timeout": 0.0}, EvalTimeout)], ids=["steps", "time"])
def test_every_kind_of_call_is_charged_to_the_step_and_time_budgets(shape, budget, error):
    """A long but finite, non-recursive program made of one call shape only."""
    calls = " ".join([CALLS[shape]] * 100)
    program = f"(defun id (y) y) (let ((x 1)) (mapcar (lambda (ignored) {calls}) '(1 2 3 4 5 6 7 8 9 10)))"
    with pytest.raises(error):
        evaluate(program, **budget)
    assert evaluate(program, max_steps=10**6, timeout=5.0) is not None                  # it only fails for its budget


@pytest.mark.parametrize("call", ["(slot-hour slot)", "(is-peak-window? slot prefs)", "(day-events state slot)"])
def test_domain_primitives_are_charged_too(call):
    """They are recorded for explanations, so they go through call nodes of their own."""
    rule = validate_program(f"(defrule r :hard (task slot state prefs) (progn {' '.join([call] * 60)} t))")
    values = (Task(1, "Essay", "English"), Slot(600, 650, 1, 0, "2027-01-05"), State({}), None, Prefs(), Now(0))
    assert rule.run(values) is True
    with pytest.raises(StepLimitExceeded):
        rule.run(values, max_steps=40)


# --------------------------------------------------------------------------- escapes
@pytest.mark.parametrize("name", ["eval", "compile", "load", "open", "read", "read-from-string", "intern", "symbol-function",
                                  "run-program", "defmacro", "setf", "format", "print"])
def test_a_forbidden_name_is_dead_in_every_position(name):
    refused = [f"({name} 1)", f"#'{name}", f"(function {name})", name, f"(let (({name} 1)) 1)", f"(lambda ({name}) 1)",
               f"(defun {name} (x) x) 1", f"(funcall '{name} 1)", f"(apply '{name} '(1))", f"(mapcar '{name} '(1))",
               f"(funcall (car '({name})) 1)", f"(reduce '{name} '(1 2))", f"({name.upper()} 1)"]
    for src in refused:
        with pytest.raises(LispError):
            evaluate(src)
    assert to_str(evaluate(f"'{name}")) == name                                         # as plain data it is harmless


@pytest.mark.parametrize("src", [
    "(funcall '__import__ \"os\")", "(__class__ 1)", "(funcall 'task.__class__)", "(funcall 'getattr '(1) \"real\")",
    "(еval '(+ 1 2))",                                                                  # Cyrillic е
    "(ｅval 1)", "(funcall \"eval\" 1)", "(funcall 'sb-ext:run-program)", "#.(+ 1 1)", "(quote . x)",
])
def test_look_alikes_attributes_and_strings_reach_nothing(src):
    with pytest.raises(LispError):
        evaluate(src)


@pytest.mark.parametrize("bug", [ZeroDivisionError("x"), TypeError("x"), IndexError("x"), AttributeError("x"), RecursionError()])
def test_a_bug_inside_a_builtin_is_still_a_lisp_error(monkeypatch, bug):
    """Defence in depth: a raw Python exception in a primitive never reaches the scheduler."""
    def broken(*_args):
        raise bug
    rule = validate_program("(defrule r :hard (task slot) (> (slot-hour slot) 1))")
    monkeypatch.setattr(runtime.BUILTINS[intern("slot-hour")], "fn", broken)
    fresh = compile_program("(defrule r :hard (task slot) (> (slot-hour slot) 1))")
    values = (Task(1, "Essay", "English"), Slot(600, 650, 1, 0, "2027-01-05"), State({}), None, Prefs(), Now(0))
    assert rule.run(values) is True                                                     # compiled before the bug
    with pytest.raises(LispError):
        fresh.run(values)


def test_printing_never_shows_a_python_repr():
    for value, text in [(Task(1, "Essay", "English"), "#<"), (State({}), "#<schedule-state>"), (Prefs(), "#<prefs>"),
                        (evaluate("#'car"), "#<function car>"), (evaluate("(lambda (x) x)"), "#<function lambda>")]:
        assert to_str(value).startswith(text) and " at 0x" not in to_str(value)
    assert to_str(SimpleNamespace(secret="hunter2")) == "#<SimpleNamespace>"


# --------------------------------------------------------------------------- a rule that breaks half way through a search
@pytest.fixture
def week():
    day = NOW + timedelta(days=1)
    tasks = [m.TaskSpec(1, "Problem set", 100, deadline=NOW + timedelta(days=3), course="Math"),
             m.TaskSpec(2, "Reading", 50, deadline=NOW + timedelta(days=3), course="History")]
    return tasks, [m.CalendarEvent(id=1, title="Chem Exam", start=day.replace(hour=10), end=day.replace(hour=11))]


# Fine for every task but one, so nothing noticed when the rule was saved.
BREAKS = {"hard": '(defrule breaks :hard (task) (if (string-equal (task-title task) "Problem set") (car 5) t))',
          "soft": '(defrule breaks :soft (task) (if (string-equal (task-title task) "Problem set") (car 5) 10))'}


@pytest.mark.parametrize("kind", BREAKS)
def test_a_rule_that_breaks_mid_search_is_switched_off_and_the_others_still_hold(week, kind):
    tasks, events = week
    after_ten = binding("(defrule after-ten :hard (slot) (>= (slot-hour slot) 10.0))", rid=2)
    rule = compile_program(BREAKS[kind])
    broken = RuleBinding(1, rule.name, rule.kind, 0, rule)
    out = m.optimize(tasks, events, scheduler_config(NOW, TZ, profiles=("recommended",)), rules=[broken, after_ten])
    assert any("breaks" in w for w in out.warnings)
    info = {r["name"]: r["disabled"] for r in out.symbolic["rules"]}
    assert info == {"breaks": True, "after-ten": False} and "car" in out.symbolic["errors"][0]["error"]
    blocks = out.options[0]["blocks"]
    assert {b["task_id"] for b in blocks} == {1, 2} and out.options[0]["unscheduled"] == []
    assert all(int(b["start"][11:13]) >= 10 for b in blocks)


def test_events_with_unusable_times_are_left_out_of_the_rule_view_not_fatal():
    cfg = scheduler_config(NOW, TZ)
    good = m.CalendarEvent(id=1, title="Lab", start=NOW.replace(hour=13), end=NOW.replace(hour=15))
    backwards = m.CalendarEvent(id=2, title="Backwards", start=NOW.replace(hour=15), end=NOW.replace(hour=13))
    nothing = m.CalendarEvent(id=3, title="No times", start=None, end=None)
    by_day = symbolic_policy.index_events([good, backwards, nothing], cfg, NOW.date(), m._to_abs)
    assert [e.title for day in by_day.values() for e in day] == ["Lab"]
