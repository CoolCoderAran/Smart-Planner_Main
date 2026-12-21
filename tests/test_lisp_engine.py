"""Syllabix Lisp engine: evaluator correctness, sandboxing, rules, explanations, latency.

    python -m pytest tests/test_lisp_engine.py -q
"""
import time
from fractions import Fraction

import pytest

from lisp_engine import (DepthLimitExceeded, EvalTimeout, Event, ForbiddenSymbolError, LispCompileError,
                         LispError, LispRuntimeError, LispSyntaxError, LispTypeError, MemoryLimitExceeded, Now,
                         Prefs, Slot, State, StepLimitExceeded, Task, compile_cached, evaluate, intern,
                         read_all, to_str, validate_program)


def ev(src, **kw):
    return to_str(evaluate(src, **kw))


# ---------------------------------------------------------------------------
# Reader / printer
# ---------------------------------------------------------------------------

def test_reader_atoms_and_lists():
    forms = read_all("(a :key \"s\\\"q\" 1 -2.5 3/6 'x #'car ()) ; comment\n nil t")
    assert to_str(forms[0]) == "(a :key \"s\\\"q\" 1 -2.5 1/2 'x #'car nil)"
    assert forms[1] is None and forms[2] is True
    assert intern("FOO") is intern("foo")          # case-insensitive, interned


@pytest.mark.parametrize("src", ["(+ 1 2", ")", "\"open", "`(a ,b)", "(" * 70 + ")" * 70])
def test_reader_rejects_malformed(src):
    with pytest.raises(LispSyntaxError):
        read_all(src)


@pytest.mark.parametrize("src", ["#.(+ 1 2)", "#x1F", "(sb-ext:run-program \"ls\")", "(cl-user::foo)"])
def test_reader_rejects_dangerous_syntax(src):
    with pytest.raises(ForbiddenSymbolError):
        read_all(src)


def test_reader_size_limit():
    with pytest.raises(LispSyntaxError):
        read_all("(list " + "1 " * 5000 + ")")


# ---------------------------------------------------------------------------
# Evaluator correctness
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("src, expected", [
    ("(+ 1 2 3)", "6"),
    ("(- 10)", "-10"),
    ("(/ 1 2)", "1/2"),
    ("(/ 6 3)", "2"),
    ("(* 1.5 2)", "3.0"),
    ("(mod -7 3)", "2"),
    ("(floor 7 2)", "3"),
    ("(round 2.5)", "2"),
    ("(max 3 9 4)", "9"),
    ("(< 1 2 3)", "t"),
    ("(< 1 3 2)", "nil"),
    ("(= 1 1.0)", "t"),
    ("(eql 1 1.0)", "nil"),
    ("(equal '(1 (2 \"x\")) (list 1 (list 2 \"x\")))", "t"),
    ("(string-equal \"MATH\" \"math\")", "t"),
    ("(if 0 'yes 'no)", "yes"),                  # 0 is true in Lisp
    ("(if '() 'yes 'no)", "no"),                 # () is nil
    ("(eq nil '())", "t"),
    ("(and 1 2 3)", "3"),
    ("(or nil nil 7)", "7"),
    ("(and)", "t"),
    ("(not 5)", "nil"),
    ("(let ((x 1) (y 2)) (+ x y))", "3"),
    ("(let ((x 1)) (let ((x 2) (y x)) (list x y)))", "(2 1)"),   # let binds in parallel
    ("(let* ((x 2) (y (* x 3)) (x (+ x y))) (list x y))", "(8 6)"),  # let* is sequential
    ("(cond ((> 1 2) 'a) ((= 1 1) 'b) (t 'c))", "b"),
    ("(cond ((+ 1 2)))", "3"),                   # test-only clause returns the test value
    ("(case :tue ((:mon :tue) 'early) (otherwise 'late))", "early"),
    ("(case 9 (1 'one) (t 'other))", "other"),
    ("(when (> 2 1) 'a 'b)", "b"),
    ("(unless (> 2 1) 'a)", "nil"),
    ("(mapcar (lambda (x) (* x x)) '(1 2 3))", "(1 4 9)"),
    ("(mapcar #'+ '(1 2 3) '(10 20))", "(11 22)"),
    ("(remove-if-not #'evenp '(1 2 3 4 5 6))", "(2 4 6)"),
    ("(remove-if (lambda (x) (> x 2)) '(1 2 3 4))", "(1 2)"),
    ("(reduce #'+ '(1 2 3 4))", "10"),
    ("(reduce #'max '(3 9 2) :initial-value 10)", "10"),
    ("(reduce #'+ '())", "0"),
    ("(every #'plusp '(1 2 3))", "t"),
    ("(some (lambda (x) (and (> x 2) x)) '(1 5 7))", "5"),
    ("(member \"cs\" '(\"Math\" \"CS\") :test #'string-equal)", "(\"CS\")"),
    ("(find 3 '((1 a) (3 b)) :key #'car)", "(3 b)"),
    ("(sort '(3 1 2) #'<)", "(1 2 3)"),
    ("(append '(1) nil '(2 3))", "(1 2 3)"),
    ("(reverse '(1 2 3))", "(3 2 1)"),
    ("(cons 0 '(1 2))", "(0 1 2)"),
    ("(cdr '(1))", "nil"),
    ("(nth 5 '(1 2))", "nil"),
    ("(length \"exam\")", "4"),
    ("(search \"exam\" (string-downcase \"Final EXAM\"))", "6"),
    ("(concatenate 'string \"a\" \"b\")", "\"ab\""),
    ("(apply #'+ 1 2 '(3 4))", "10"),
    ("(funcall (lambda (&rest xs) (length xs)) 1 2 3)", "3"),
    ("((lambda (x) (* 2 x)) 21)", "42"),
])
def test_evaluator(src, expected):
    assert ev(src) == expected


def test_closures_capture_and_mutate_their_environment():
    src = """(defun make-counter ()
               (let ((n 0)) (lambda () (setq n (+ n 1)))))
             (let ((c1 (make-counter)) (c2 (make-counter)))
               (funcall c1) (funcall c1) (funcall c2)
               (list (funcall c1) (funcall c2)))"""
    assert ev(src) == "(3 2)"


def test_defun_recursion_and_mutual_recursion():
    src = """(defun fact (n) (if (<= n 1) 1 (* n (fact (- n 1)))))
             (defun my-even (n) (if (= n 0) t (my-odd (- n 1))))
             (defun my-odd (n) (if (= n 0) nil (my-even (- n 1))))
             (list (fact 10) (my-even 10) (my-odd 7))"""
    assert ev(src) == "(3628800 t t)"


def test_ratios_and_floats():
    assert evaluate("(+ 1/3 1/6)") == Fraction(1, 2)
    assert evaluate("(+ 1/2 1/2)") == 1 and type(evaluate("(+ 1/2 1/2)")) is int


# ---------------------------------------------------------------------------
# Sandbox
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("src", [
    "(eval '(+ 1 2))", "(open \"/etc/passwd\")", "(load \"x.lisp\")", "(run-program \"ls\")",
    "(setf x 1)", "(defvar *x* 1)", "(defmacro m () 1)", "(loop for i from 1 to 10 collect i)",
    "(read-from-string \"(+ 1 2)\")", "(intern \"FOO\")", "(symbol-function 'car)", "(format t \"hi\")",
])
def test_forbidden_symbols_are_rejected_at_compile_time(src):
    with pytest.raises(ForbiddenSymbolError):
        evaluate(src)


@pytest.mark.parametrize("src, err", [
    ("(undefined-fn 1)", "undefined function"),
    ("(car 1 2)", "expects 1 arguments"),
    ("x", "unbound variable"),
    ("(let ((f #'car)) (f '(1)))", "use funcall"),
    ("(setq y 1)", "not a local variable"),
    ("(1 2 3)", "illegal function call"),
])
def test_compile_errors(src, err):
    with pytest.raises(LispCompileError, match=err):
        evaluate(src)


@pytest.mark.parametrize("src", [
    "(+ 1 \"a\")", "(+ 1 t)", "(/ 1 0)", "(car 5)", "(funcall 42)", "(funcall \"__import__\" \"os\")",
    "(cons 1 2)", "(expt 10 1000)", "(* 99999999999 99999999999 99999999999)",
])
def test_runtime_errors_are_lisp_errors(src):
    with pytest.raises(LispRuntimeError):
        evaluate(src)


def test_unbounded_recursion_hits_the_depth_limit():
    with pytest.raises(DepthLimitExceeded):
        evaluate("(defun loop-forever (n) (loop-forever (+ n 1))) (loop-forever 0)")


def test_exponential_recursion_hits_the_step_limit():
    with pytest.raises(StepLimitExceeded):
        # generous timeout so the step budget, not the clock, is what stops it
        evaluate("(defun fib (n) (if (< n 2) n (+ (fib (- n 1)) (fib (- n 2))))) (fib 30)", timeout=5.0)


def test_step_budget_is_exactly_enforced():
    evaluate("(reduce #'+ (mapcar #'1+ '(1 2 3)))", max_steps=10)        # small program fits
    with pytest.raises(StepLimitExceeded):
        evaluate("(mapcar (lambda (x) (+ x 1)) '(1 2 3 4 5 6 7 8 9 10))", max_steps=10)


def test_wall_clock_timeout():
    with pytest.raises(EvalTimeout):
        evaluate("(defun fib (n) (if (< n 2) n (+ (fib (- n 1)) (fib (- n 2))))) (fib 25)",
                 max_steps=10_000_000, timeout=0.002)


def test_memory_budget():
    with pytest.raises(MemoryLimitExceeded):
        evaluate("""(defun grow (xs n) (if (= n 0) xs (grow (append xs xs) (- n 1))))
                    (length (grow '(1 2 3 4) 20))""")


def test_no_access_to_python():
    # Strings and symbols are data; there is no attribute access, import or eval anywhere.
    for src in ["(funcall '__import__ \"os\")", "(funcall (quote system) \"ls\")"]:
        with pytest.raises(LispError):
            evaluate(src)


# ---------------------------------------------------------------------------
# Rules: defrule validation, static types, explanations
# ---------------------------------------------------------------------------

NO_LATE_MATH = """(defrule no-late-math :hard "No math after 7 PM." (task slot)
  (not (and (string-equal (task-course task) "Math") (>= (slot-hour slot) 19.0))))"""


def values(course="Math", hour=19.5, priority=1, prev=None, load=0, weekday=1):
    task = Task(1, "Problem set", course, priority=priority, duration=120, deadline=3000)
    start = int(hour * 60)
    slot = Slot(start, start + 50, weekday, load, "2027-01-05")
    return (task, slot, State({}), prev, Prefs(), Now(0))


def test_hard_rule_allows_and_blocks():
    rule = validate_program(NO_LATE_MATH)
    assert (rule.name, rule.kind, rule.params) == ("no-late-math", "hard", ("task", "slot"))
    assert rule.allows(values(hour=9.0))
    assert rule.allows(values(course="History", hour=20.0))
    assert not rule.allows(values(hour=19.5))


def test_explanation_names_the_rule_and_the_evidence():
    info = validate_program(NO_LATE_MATH).explain(values(hour=19.5))
    assert info["allowed"] is False
    assert info["message"] == 'Blocked by rule `no-late-math`: task-course "Math" = "Math"; slot-hour 19.5 >= 19.0'


def test_soft_rule_scores_and_explains():
    rule = validate_program("""(defrule morning-stem :soft (task slot prefs)
      (cond ((and (eq (task-priority task) :p1) (is-peak-window? slot prefs)) 25)
            (t 0)))""")
    assert rule.score(values(hour=9.5)) == 25.0
    assert rule.score(values(hour=15.0)) == 0.0
    assert (rule.explain(values(hour=9.5))["message"]
            == "Rule `morning-stem` +25: task-priority :p1 = :p1; is-peak-window?")


def test_context_switch_and_state_primitives():
    rule = validate_program("""(defrule calm :soft (task prev-task state slot)
      (+ (if (context-switch? prev-task task) -40 0)
         (if (> (+ (slot-load-today state slot) (task-duration task)) 240) -100 0)))""")
    other = Task(2, "Essay", "History")
    assert rule.score(values(prev=None, load=0)) == 0
    assert rule.score(values(prev=other, load=0)) == -40
    assert rule.score(values(prev=Task(3, "Quiz", "math"), load=200)) == -100   # same course (case-insensitive)


def test_exam_events_primitive():
    rule = validate_program("""(defrule exam-recovery :hard (slot state)
      (every (lambda (e) (or (not (search "exam" (string-downcase (event-title e))))
                             (< (minutes-since-event-end e slot) 0)
                             (>= (minutes-since-event-end e slot) 30)))
             (day-events state slot)))""")
    exam = Event("Chem Exam", 600, 720)
    state = State({0: (exam,)})
    near = (Task(1), Slot(735, 785, 0), state, None, Prefs(), Now(0))
    later = (Task(1), Slot(750, 800, 0), state, None, Prefs(), Now(0))
    assert not rule.allows(near) and rule.allows(later)


@pytest.mark.parametrize("src, exc, match", [
    ("(defrule x :hard (task slot) (slot-hour task))", LispTypeError, "needs a slot"),
    ("(defrule x :soft (task) \"nice\")", LispTypeError, "must return a number"),
    ("(defrule x :soft (task) (task-course task))", LispRuntimeError, "must return a number"),
    ("(defrule x :medium (task) t)", LispCompileError, ":hard or :soft"),
    ("(defrule Bad_Name :hard (task) t)", LispCompileError, "kebab-case"),
    ("(defrule x :hard (task user) t)", LispCompileError, "unknown rule parameter"),
    ("(defrule x :hard (task) t) (defrule y :hard (task) t)", LispCompileError, "exactly one defrule"),
    ("(defun car (x) x) (defrule x :hard (task) t)", LispCompileError, "redefining a built-in"),
    ("(print 1) (defrule x :hard (task) t)", ForbiddenSymbolError, "print"),
    ("(defrule x :hard (slot) (defun g () 1))", LispCompileError, "top level"),
    ("(defrule x :hard (task) (setq task nil))", LispCompileError, "read-only"),
    ("(defun spin (n) (spin n)) (defrule x :hard (task) (spin 1))", DepthLimitExceeded, "recursion"),
])
def test_invalid_rules_are_rejected_before_saving(src, exc, match):
    with pytest.raises(exc, match=match):
        validate_program(src)


def test_helper_defuns_are_private_to_their_rule():
    a = validate_program("(defun stem? (c) (member c '(\"Math\" \"Physics\") :test #'string-equal))"
                         "(defrule stem-morning :soft (task slot) (if (and (stem? (task-course task)) (< (slot-hour slot) 12)) 25 0))")
    assert a.score(values(hour=9)) == 25.0
    assert set(a.fns) == {intern("stem?")}


def test_compiled_rules_are_cached_by_code():
    assert compile_cached(NO_LATE_MATH) is compile_cached(NO_LATE_MATH)


# ---------------------------------------------------------------------------
# Latency benchmark
# ---------------------------------------------------------------------------

def test_benchmark_1000_rule_evaluations_well_under_50ms():
    hard = validate_program(NO_LATE_MATH)
    soft = validate_program("""(defrule budget :soft (task slot state prev-task)
      (+ (if (> (+ (slot-load-today state slot) (task-duration task)) 240) -100 0)
         (if (context-switch? prev-task task) -40 0)
         (if (and (eq (task-priority task) :p1) (< (slot-hour slot) 12)) 25 0)))""")
    inputs = [values(hour=8 + (i % 13), load=(i * 17) % 300, prev=Task(9, "x", "Art") if i % 2 else None)
              for i in range(1000)]
    best = float("inf")
    for _ in range(3):        # best of 3 to ignore scheduler noise on shared CI machines
        t0 = time.perf_counter()
        for i, v in enumerate(inputs):
            (hard.allows if i % 2 else soft.score)(v)
        best = min(best, time.perf_counter() - t0)
    print(f"\n1,000 rule evaluations: {best * 1000:.2f} ms ({best * 1e6 / 1000:.1f} µs each)")
    assert best < 0.050
