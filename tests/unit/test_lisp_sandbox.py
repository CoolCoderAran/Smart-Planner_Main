"""The Lisp sandbox under pressure, one level below test_lisp_engine.py: every malformed special
form is refused with a message a student can act on, no call shape can dodge the step, depth or
time budgets, nothing forbidden is reachable at run time, and a rule that breaks in the middle of
a search is switched off instead of breaking the schedule."""
import json
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest

import mcts_scheduler as m
import symbolic_policy
from lisp_engine import (DepthLimitExceeded, EvalTimeout, LispCompileError, LispError, LispRuntimeError, LispSyntaxError,
                         Now, Prefs, RuleBinding, Slot, State, StepLimitExceeded, Task, compile_program, evaluate, intern,
                         UserProfile, read_all, read_one, reader, rules, runtime, to_str, validate_program)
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
    ("(" + "a " * 4500 + ")", "too long"), ("(" + "()" * 2000 + ")", "too many tokens"), ("(a (b", "unexpected end"), ("#'", "end")])
def test_the_reader_refuses_oversized_or_truncated_programs(source, message):
    with pytest.raises(LispSyntaxError, match=message):
        read_all(source)


def test_the_reader_has_a_rule_for_every_character():
    """Otherwise a pasted emoji or control character would be a crash instead of a message."""
    assert [c for c in map(chr, range(sys.maxunicode + 1)) if not reader._TOKEN.match(c)] == []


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
    ("(floor 1e999)", "floor: the result is not a finite number"), ("(ceiling (- 1e999 1e999))", "not a finite number"),
    ("(truncate -1e999 2)", "not a finite number"), ("(round 1e308 1e-9)", "not a finite number"), ("(rem 1e999 2)", "not a finite number"),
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
    "recorded, one": "(oddp x)", "recorded, two": "(= x x)", "recorded, three": "(< 0 x 2)",
}


@pytest.mark.parametrize("shape", CALLS)
@pytest.mark.parametrize("budget, error", [({"max_steps": 100, "timeout": 5.0}, StepLimitExceeded),
                                           ({"max_steps": 10**9, "timeout": 0.0}, EvalTimeout)], ids=["steps", "time"])
def test_every_kind_of_call_is_charged_to_the_step_and_time_budgets(shape, budget, error):
    """A long program made of one call shape only, without a loop: nothing but these calls themselves can notice."""
    call = CALLS[shape]
    fit = min(3900 // len(re.findall(r"[()']|[^\s()']+", call)), 7900 // (len(call) + 1))           # as many as a program may have
    program = f"(defun id (y) y) (let ((x 1)) {' '.join([call] * fit)} x)"
    with pytest.raises(error):
        evaluate(program, **budget)
    assert evaluate(program, max_steps=10**6, timeout=5.0) == 1                         # it only fails for its budget


@pytest.mark.parametrize("call", ["(slot-hour slot)", "(is-peak-window? slot prefs)", "(day-events state slot)"])
def test_domain_primitives_are_charged_too(call):
    """They are recorded for explanations, so they go through call nodes of their own."""
    rule = validate_program(f"(defrule r :hard (task slot state prefs) (progn {' '.join([call] * 60)} t))")
    values = (Task(1, "Essay", "English"), Slot(600, 650, 1, 0, "2027-01-05"), State({}), None, Prefs(), Now(0))
    assert rule.run(values) is True
    with pytest.raises(StepLimitExceeded):
        rule.run(values, max_steps=40)


# --------------------------------------------------------------------------- no single step does unbounded work
DOUBLE = "(defun d (x n) (if (= n 0) x (d (append x x) (- n 1)))) "
POWER = "(defun f (x n) (if (= n 0) x (f {} (- n 1)))) "


def shared(name, levels=40):
    """let* bindings of a list with 2**levels elements made of a few dozen cells."""
    pairs = [f"({name}0 (list 1 1))"] + [f"({name}{i} (list {name}{i - 1} {name}{i - 1}))" for i in range(1, levels)]
    return " ".join(pairs)


HOSTILE = {      # each of these used to hang a worker, exhaust its memory or raise a raw Python error
    "print a shared list": f"(let* ({shared('x')}) (+ 1 x39))",
    "compare shared lists": f"(let* ({shared('x')} {shared('y')}) (equal x39 y39))",
    "compare shared lists loosely": f"(let* ({shared('x')} {shared('y')}) (equalp x39 y39))",
    "square a ratio": POWER.format("(* x x)") + "(f 1/3 60)", "add up ratios": POWER.format("(+ x (/ 1 x))") + "(f 3/2 60)",
    "subtract ratios": POWER.format("(- x (/ 1 x))") + "(f 7/2 60)", "square by dividing": POWER.format("(/ x (/ 1 x))") + "(f 3 60)",
    "nested powers": "(expt (expt (expt 1/3 256) 256) 256)", "a huge number": "(= 1 " + "9" * 5000 + ")",
    "a huge ratio": "(= 1 1/" + "9" * 5000 + ")", "multiply a long list": DOUBLE + "(apply #'* (d (list 18446744073709551557/18446744073709551533) 13))",
    "append many lists": DOUBLE + "(let* ((big (d (list 1) 13)) (l (mapcar (lambda (e) big) big))) (apply #'append l))",
    "join many strings": DOUBLE + "(defun s (x n) (if (= n 0) x (s (concatenate 'string x x) (- n 1)))) (let* ((big (d (list 1) 13)) "
                                  "(str (s \"\U0001F600\" 13)) (l (cons 'string (mapcar (lambda (e) str) big)))) (apply #'concatenate l))",
    "copy rest arguments": DOUBLE + "(defun r (&rest xs) xs) (let ((big (d (list 1) 13))) (mapcar (lambda (e) (apply #'r big)) big))",
    "remove duplicates": DOUBLE + "(remove-duplicates (append (mapcar (lambda (x) (list x)) (d (list 1) 13)) (list 3)))",
    "search a list": DOUBLE + "(search (append (d (list 1) 12) (list 2)) (d (list 1) 13))",
    "round infinity": "(round 1e999)", "root of a negative number": "(expt -8 0.5)", "zero to a negative power": "(expt 0.0 -1)",
}
CHILD = """
import json, resource, sys, time
resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
sys.path.insert(0, sys.argv[1])
from lisp_engine import LispError, evaluate
out = {}
for name, src in json.load(sys.stdin).items():
    t0 = time.process_time()
    try:
        out[name] = ["accepted", ""]
        evaluate(src)
    except LispError as exc:
        out[name] = [exc.code, str(exc)]
    except BaseException as exc:
        out[name] = ["raw " + type(exc).__name__, str(exc)[:200]]
    out[name].append(time.process_time() - t0)
print(json.dumps(out))
"""


def test_programs_that_blow_up_inside_one_step_are_stopped_at_once():
    """In a process of its own, so a regression ends in a timeout instead of taking the test run down."""
    backend = os.path.join(os.path.dirname(__file__), "..", "..", "backend")
    run = subprocess.run([sys.executable, "-c", CHILD, backend], input=json.dumps(HOSTILE), capture_output=True, text=True,
                         timeout=30, env={k: v for k, v in os.environ.items() if not k.startswith("COV")})
    assert run.returncode == 0, run.stderr[-600:]
    results = json.loads(run.stdout)
    assert set(results) == set(HOSTILE)
    for name, (code, message, seconds) in results.items():
        assert code in {"RUNTIME_ERROR", "STEP_LIMIT", "MEMORY_LIMIT", "TIMEOUT", "DEPTH_LIMIT", "SYNTAX_ERROR"}, (name, code, message)
        assert len(message) < 300 and seconds < 0.5, (name, message, seconds)


NUMBERS = " ".join(str(i) for i in range(300))


@pytest.mark.parametrize("call, expected", [
    ("(member 299 xs)", "(299)"), ("(find 299 xs)", "299"), ("(position 299 xs)", "299"), ("(count 299 xs)", "1"),
    ("(length (remove 299 xs))", "299"), ("(assoc 299 (mapcar #'list xs))", "(299)"), ("(search '(299) xs)", "299"),
    ("(length (remove-duplicates xs))", "300"), ("(equal xs ys)", "t"), ("(equalp xs ys)", "t"), ("(apply #'max (append xs xs xs xs xs xs xs xs))", "299"),
])
def test_builtins_pay_for_the_elements_they_look_at(call, expected):
    program = f"(let ((xs '({NUMBERS})) (ys '({NUMBERS}))) {call})"
    assert to_str(evaluate(program, max_steps=10**6, timeout=5.0)) == expected
    with pytest.raises(StepLimitExceeded):
        evaluate(program, max_steps=290, timeout=5.0)


def test_lists_too_deep_to_compare_or_print_are_refused_not_a_python_recursion_error():
    deep = "(reduce (lambda (acc i) (list acc)) '(" + NUMBERS + "))"
    with pytest.raises(DepthLimitExceeded, match="deeper than 100 levels"):
        evaluate(f"(equal {deep} {deep})", timeout=5.0)
    assert to_str(evaluate(deep, timeout=5.0)) == "(" * 100 + "..." + ")" * 100


def test_an_error_message_quotes_a_big_value_only_in_part():
    with pytest.raises(LispRuntimeError) as err:
        evaluate(f"(+ 1 '({NUMBERS}))")
    assert str(err.value).startswith("+: (0 1 2 3 ") and str(err.value).endswith("… is not a number") and len(str(err.value)) < 230


THOUSAND = ("(defrule thousand :hard (task) (and (= 1 (task-id task)) (= 1000 (length (mapcar (lambda (i) (+ i 1)) '("
            + " ".join(map(str, range(1000))) + "))))))")
ANY_TASK = (Task(1, "Essay", "English"), Slot(600, 650, 1, 0, "2027-01-05"), State({}), None, Prefs(), Now(0))


def test_waiting_for_the_processor_does_not_count_against_a_rule():
    """The time budget is CPU time. In wall time a rule that needs a fraction of a millisecond took several
    times its 5 ms whenever the server was busy, and the scheduler switched it off."""
    rule = compile_program("(defrule tiny :hard (task) (= 1 (task-id task)))")
    body = rule.body

    def other_work_comes_first(frame, ctx):
        threading.Event().wait(0.02)
        ctx.checkpoint()
        return body(frame, ctx)
    rule.body = other_work_comes_first
    assert rule.allows(ANY_TASK) is True


def test_a_pause_in_the_middle_of_a_rule_does_not_count_either(monkeypatch):
    """The clock also runs while Python collects garbage: 17 ms with 400,000 objects in memory, during
    whichever rule happens to be running. It gets a second chance; a rule that is slow every time doesn't."""
    rule = compile_program(THOUSAND)
    clock = SimpleNamespace(now=0.0, reads=0, pauses=set(), step=0.0)

    def thread_time():
        clock.reads += 1
        clock.now += clock.step + (0.017 if clock.reads in clock.pauses else 0)
        return clock.now
    monkeypatch.setattr(runtime, "thread_time", thread_time)
    clock.pauses = {3}
    assert rule.allows(ANY_TASK) is True
    clock.reads, trace = 0, []
    assert rule.run(ANY_TASK, trace=trace) is True and clock.now > 0.03
    assert len(trace) == 2                                         # nothing is left of the first attempt
    clock.step, clock.reads, clock.pauses = 0.003, 0, set()
    with pytest.raises(EvalTimeout):
        rule.allows(ANY_TASK)
    assert clock.reads == 6                                        # two attempts, then it is given up


# --------------------------------------------------------------------------- answers that don't depend on Python's internals
@pytest.mark.parametrize("src, expected", [
    ("(eq \"Math\" \"Math\")", "t"), ("(eql (string-upcase \"math\") \"MATH\")", "t"), ("(eq \"a\" \"a\")", "t"), ("(eq \"a\" 'a)", "nil"),
    ("(member \"Math\" '(\"Art\" \"Math\"))", "(\"Math\")"), ("(case \"Math\" (\"Art\" 1) (\"Math\" 2))", "2"),
    ("(eq '(1) '(1))", "nil"), ("(let ((x '(1))) (eq x x))", "t"), ("(eql 1e999 1e999)", "t"),
    ("(sort '((1 a) (0 b) (1 c) (0 d)) #'< :key #'car)", "((0 b) (0 d) (1 a) (1 c))"),                          # stable
    ("(sort '((1 a) (0 b) (1 c) (0 d)) #'<= :key #'car)", "((0 d) (0 b) (1 c) (1 a))"),                         # sloppy, but always the same
    ("(let ((calls 0)) (sort '(4 3 2 1) (lambda (a b) (setq calls (+ calls 1)) (< a b))) calls)", "5"),
    ("(+ 1 ٣)", None), ("(let ((ß 1)) ß)", None),                                                              # ASCII digits and names only
    # floats without a value to round, and NaN, which equals nothing
    ("(signum (- 1e999 1e999))", "nan"), ("(/= (- 1e999 1e999) 1 2)", "t"), ("(let ((x (- 1e999 1e999))) (/= x x 1))", "t"),
    ("(let ((l '(1 2))) (eq l (apply (lambda (&rest xs) xs) l)))", "nil"),
])
def test_results_are_defined_by_the_language_not_by_object_identity_or_the_sort_in_use(src, expected):
    if expected is None:
        with pytest.raises(LispSyntaxError, match="invalid symbol"):
            evaluate(src)
    else:
        assert to_str(evaluate(src)) == expected


def test_two_threads_reading_a_new_name_get_the_same_symbol(monkeypatch):
    """Two symbols of one name would make a valid rule fail with "unbound variable"."""
    both_inside = threading.Barrier(2)

    class Slow(reader.Symbol):
        __slots__ = ()

        def __init__(self, name):
            try:
                both_inside.wait(0.3)       # both threads get here together only without the lock
            except threading.BrokenBarrierError:
                pass
            super().__init__(name)
    monkeypatch.setattr(reader, "Symbol", Slow)
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(intern, ["a-name-nobody-used-before"] * 2)
    assert first is second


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
    monkeypatch.setattr(runtime.BUILTINS[intern("identity")], "fn", broken)
    with pytest.raises(LispError):
        evaluate("(identity 1)")


def test_compiled_rules_do_not_pile_up_in_memory():
    kept = rules._LRU(2)
    for name in ("first", "second"):
        kept.put(name, name.upper())
    assert kept.get("first") == "FIRST"                                                 # used last, so "second" has to go
    kept.put("third", "THIRD")
    assert [kept.get(name) for name in ("first", "second", "third")] == ["FIRST", None, "THIRD"]


def test_printing_never_shows_a_python_repr():
    for value, text in [(Task(1, "Essay", "English"), "#<"), (State({}), "#<schedule-state>"), (Prefs(), "#<prefs>"),
                        (UserProfile(), "#<user-profile>"), (evaluate("#'car"), "#<function car>"), (evaluate("(lambda (x) x)"), "#<function lambda>")]:
        assert to_str(value).startswith(text) and " at 0x" not in to_str(value)
    assert repr(read_one("(>= hour 19)")) == "(>=, hour, 19)"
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
    assert [e.title for e in symbolic_policy.rule_events([good, backwards, nothing], cfg, NOW.date(), m._to_abs)] == ["Lab"]
