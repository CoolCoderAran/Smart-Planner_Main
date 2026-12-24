"""Every builtin of the rule language, one table: the core Common Lisp subset (results checked against
CL semantics) and every scheduling-domain accessor, each with its refusals. A registry guard fails the
moment a builtin is added without a case here. (Reader, special forms, closures, budgets and the
sandbox live in test_lisp_engine.py.)"""
import math

import pytest

from lisp_engine import LispCompileError, LispError, LispRuntimeError, evaluate, to_str, validate_program
from lisp_engine.domain import DAY, Event, Now, Prefs, Slot, State, Task, UserProfile
from lisp_engine.reader import read_all
from lisp_engine.runtime import BUILTINS

CORE = [
    # arithmetic: exact ratios, float contagion, CL rounding + sign conventions
    ("(*)", "1"), ("(* 2 1/2)", "1"), ("(* 2 0.5)", "1.0"), ("(+)", "0"), ("(+ 1/2 0.5)", "1.0"),
    ("(- 5 1 1)", "3"), ("(- 1/2)", "-1/2"), ("(/ 2)", "1/2"), ("(/ 1.0 4)", "0.25"),
    ("(1+ 1/2)", "3/2"), ("(1- 0)", "-1"), ("(1- 1/2)", "-1/2"),
    ("(abs -3)", "3"), ("(abs -1/2)", "1/2"), ("(abs -2.5)", "2.5"),
    ("(signum -4)", "-1"), ("(signum 0)", "0"), ("(signum 9)", "1"), ("(signum -2.5)", "-1.0"), ("(signum 0.0)", "0.0"),
    ("(mod 7 -2)", "-1"), ("(mod -7.5 2)", "0.5"),                                   # mod: sign of the divisor
    ("(rem 7 2)", "1"), ("(rem -7 2)", "-1"), ("(rem 7 -2)", "1"), ("(rem -7.5 2)", "-1.5"), ("(rem 7/2 1)", "1/2"),  # rem: of the dividend
    ("(floor -7 2)", "-4"), ("(floor 2.9)", "2"), ("(ceiling 7 2)", "4"), ("(ceiling -7 2)", "-3"), ("(ceiling 2.1)", "3"),
    ("(truncate -7 2)", "-3"), ("(truncate 2.9)", "2"),
    ("(round 3.5)", "4"), ("(round -2.5)", "-2"), ("(round 7 2)", "4"),             # round half to even
    ("(expt 2 10)", "1024"), ("(expt 2 -1)", "1/2"), ("(expt 4 1/2)", "2.0"), ("(expt 0 0)", "1"),
    ("(sqrt 16)", "4.0"), ("(float 1/2)", "0.5"), ("(min 3 1/2 2.0)", "1/2"), ("(max 1)", "1"),
    # comparison
    ("(< 1 2 2)", "nil"), ("(< 1/3 0.34)", "t"), ("(<= 1 1 2)", "t"), ("(<= 2 1)", "nil"), ("(> 3 2 1)", "t"), ("(> 3 3)", "nil"), ("(>= 3 3 1)", "t"), ("(= 1/2 0.5)", "t"),
    ("(/= 1 2 3)", "t"), ("(/= 1 2 1)", "nil"), ("(/= 5)", "t"), ("(/= 1 1.0)", "nil"),
    # number predicates
    ("(evenp -2)", "t"), ("(oddp -3)", "t"), ("(oddp 0)", "nil"), ("(zerop 0.0)", "t"), ("(minusp -1/2)", "t"), ("(plusp 0)", "nil"),
    # type predicates
    ("(atom 1)", "t"), ("(atom '(1))", "nil"), ("(atom nil)", "t"), ("(consp '(1))", "t"), ("(consp nil)", "nil"),
    ("(listp nil)", "t"), ("(listp 1)", "nil"), ("(null nil)", "t"), ("(null 0)", "nil"),
    ("(numberp 1/2)", "t"), ("(numberp \"1\")", "nil"), ("(integerp 4/2)", "t"), ("(integerp 2.0)", "nil"),
    ("(floatp 1.0)", "t"), ("(floatp 1)", "nil"), ("(rationalp 1/3)", "t"), ("(rationalp 1)", "t"), ("(rationalp 0.5)", "nil"),
    ("(stringp \"\")", "t"), ("(stringp 'a)", "nil"), ("(symbolp 'a)", "t"), ("(symbolp nil)", "t"), ("(symbolp :k)", "t"),
    ("(symbolp \"a\")", "nil"), ("(keywordp :p1)", "t"), ("(keywordp 'a)", "nil"),
    ("(functionp #'car)", "t"), ("(functionp (lambda (x) x))", "t"), ("(functionp 'car)", "nil"),
    # equality
    ("(eq 'a 'a)", "t"), ("(eq :k :k)", "t"), ("(eql 1/2 1/2)", "t"), ("(equal \"a\" \"a\")", "t"), ("(equal \"a\" \"A\")", "nil"),
    ("(equalp \"a\" \"A\")", "t"), ("(equalp 1 1.0)", "t"), ("(equalp '(1 \"X\") '(1.0 \"x\"))", "t"), ("(not nil)", "t"),
    # list accessors
    ("(car nil)", "nil"), ("(cdr nil)", "nil"), ("(cdr '(1 2 3))", "(2 3)"), ("(first '(1 2))", "1"), ("(rest '(1 2))", "(2)"), ("(second '(1 2))", "2"),
    ("(third '(1 2 3 4))", "3"), ("(fourth '(1 2))", "nil"), ("(fourth '(1 2 3 4))", "4"), ("(nth 0 '(a))", "a"),
    ("(nthcdr 0 '(1 2))", "(1 2)"), ("(nthcdr 1 '(1 2 3))", "(2 3)"), ("(nthcdr 9 '(1 2))", "nil"),
    ("(last '(1 2 3))", "(3)"), ("(last '())", "nil"), ("(butlast '(1 2 3))", "(1 2)"), ("(butlast '(1))", "nil"),
    # list construction
    ("(cons 1 nil)", "(1)"), ("(list)", "nil"), ("(list 1 \"a\" :k)", "(1 \"a\" :k)"), ("(append)", "nil"),
    ("(reverse nil)", "nil"), ("(length nil)", "0"), ("(subseq '(1 2 3 4) 1 3)", "(2 3)"), ("(subseq \"hello\" 1)", "\"ello\""),
    # searching (:test is called as (test item element); :key applies to elements)
    ("(member 2 '(1 2 3))", "(2 3)"), ("(member 9 '(1))", "nil"), ("(find 9 '(1 2))", "nil"),
    ("(assoc 'b '((a 1) (b 2)))", "(b 2)"), ("(assoc 'z '((a 1)))", "nil"), ("(assoc 'b '(nil (b 2)))", "(b 2)"),
    ("(assoc \"x\" '((\"X\" 1)) :test #'string-equal)", "(\"X\" 1)"),
    ("(position 3 '(1 2 3 4))", "2"), ("(position 9 '(1 2))", "nil"), ("(position 2 '((1) (2)) :key #'car)", "1"),
    ("(position 2.0 '(1 2 3) :test #'=)", "1"),
    ("(count 1 '(1 2 1 1))", "3"), ("(count 'x '())", "0"), ("(count 2 '((2) (3) (2)) :key #'car)", "2"),
    ("(find-if #'evenp '(1 3 4 6))", "4"), ("(find-if #'evenp '(1 3))", "nil"),
    ("(count-if #'evenp '(1 2 3 4))", "2"), ("(count-if #'evenp '())", "0"),
    ("(search \"z\" \"abc\")", "nil"), ("(search '(2 3) '(1 2 3))", "1"), ("(search '(9) '(1 2 3))", "nil"),
    # filtering
    ("(remove 1 '(1 2 1 3))", "(2 3)"), ("(remove 1 '(1 1))", "nil"), ("(remove 3 '(1 2 3 4) :test #'<)", "(1 2 3)"),
    ("(remove-if #'evenp nil)", "nil"), ("(remove-if-not #'stringp '(1 \"a\" b))", "(\"a\")"),
    ("(remove-duplicates '(1 2 1 3 2))", "(1 3 2)"),                                # CL drops the earlier duplicate
    ("(remove-duplicates '((1 a) (1 b) (2 c)) :key #'car)", "((1 b) (2 c))"),     # :key on both sides
    ("(remove-duplicates '(\"a\" \"A\") :test #'string-equal)", "(\"A\")"),
    ("(remove-duplicates '(1 2 3) :test #'<)", "(3)"), ("(remove-duplicates '())", "nil"),
    ("(length (remove-duplicates '(\"Math\" \"math\" \"CS\") :test #'string-equal))", "2"),
    # higher-order
    ("(mapcar #'1+ nil)", "nil"), ("(reduce #'- '(10 1 2))", "7"), ("(reduce #'+ '((1) (2)) :key #'car)", "3"),
    ("(every #'evenp '())", "t"), ("(every #'< '(1 2) '(2 1))", "nil"), ("(some #'evenp '(1 3))", "nil"),
    ("(notany #'minusp '(1 2 3))", "t"), ("(notany #'minusp '(1 -2))", "nil"), ("(notany #'> '(1 2) '(2 3))", "t"),
    ("(sort '((2 b) (1 a)) #'< :key #'car)", "((1 a) (2 b))"),
    ("(apply #'max '(3 1 2))", "3"), ("(funcall #'list 1 2)", "(1 2)"),
    ("(identity \"x\")", "\"x\""), ("(mapcar #'identity '(1 2))", "(1 2)"),
    # strings (symbols are read in lower case)
    ("(string \"x\")", "\"x\""), ("(string 'abc)", "\"abc\""), ("(string-upcase \"Math 101\")", "\"MATH 101\""),
    ("(string-downcase \"MiXeD\")", "\"mixed\""), ("(string-equal \"a\" \"b\")", "nil"),
    ("(string= \"a\" \"a\")", "t"), ("(string= \"a\" \"A\")", "nil"), ("(concatenate 'string \"a\" \"\" \"b\")", "\"ab\""),
    ("(string-trim \" \" \"  hi there  \")", "\"hi there\""), ("(string-trim \"-*\" \"*-x-*\")", "\"x\""),
    ("(string-trim \"\" \" a \")", "\" a \""),
]

CORE_ERRORS = [
    ("(/ 1 0)", "/: division by zero"), ("(floor 1 0)", "floor: division by zero"), ("(round 1 0)", "round: division by zero"),
    ("(mod 1 0)", "mod: division by zero"), ("(rem 1 0)", "rem: division by zero"), ("(rem 1.5 0)", "rem: division by zero"),
    ("(sqrt -1)", "sqrt: negative argument"), ("(expt 2 100000)", "expt: exponent is too large"),
    ("(= 1 \"1\")", "=: \"1\" is not a number"), ("(/= 1 \"2\")", "/=: \"2\" is not a number"), ("(abs \"x\")", "abs: \"x\" is not a number"),
    ("(1- nil)", "1-: nil is not a number"), ("(signum 'a)", "signum: a is not a number"), ("(float \"1\")", "float: \"1\" is not a number"),
    ("(evenp 1.0)", "evenp: 1.0 is not an integer"), ("(oddp 1.5)", "oddp: 1.5 is not an integer"),
    ("(nth -1 '(a))", "nth: -1 is not a valid index"), ("(nthcdr -1 '(1))", "nthcdr: -1 is not a valid index"),
    ("(nthcdr 1.5 '(1))", "nthcdr: 1.5 is not a valid index"), ("(nthcdr 1 5)", "nthcdr: 5 is not a list"),
    ("(car 5)", "car: 5 is not a list"), ("(length 5)", "length: 5 is not a list"), ("(last 5)", "last: 5 is not a list"),
    ("(butlast \"abc\")", "butlast: \"abc\" is not a list"), ("(assoc 1 '(1 2))", "assoc: 1 is not a list"),
    ("(subseq \"abc\" 2 9)", "subseq: index out of range"), ("(funcall #'cons 1 2)", "cons"),
    ("(position 1 '(1) :bogus 2)", "position: unknown keyword argument :bogus"),
    ("(remove 1 '(1) :from-end t)", "remove: unknown keyword argument :from-end"),
    ("(count 1 '(1) :test)", "count: odd number of keyword arguments"),
    ("(remove-duplicates '(1) :key)", "remove-duplicates: odd number of keyword arguments"),
    ("(remove-duplicates 5)", "remove-duplicates: 5 is not a list"), ("(find-if #'evenp 7)", "find-if: 7 is not a list"),
    ("(count-if 5 '(1))", "5 is not a function"), ("(notany 1 '(1))", "1 is not a function"), ("(mapcar 5 '(1))", "5 is not a function"),
    ("(reduce #'+ 5)", "reduce: 5 is not a list"), ("(apply #'+ 1)", "apply: 1 is not a list"),
    ("(sort '(1 \"a\") #'<)", "<: \"a\" is not a number"), ("(string-upcase 5)", "string-upcase: 5 is not a string"),
    ("(string-trim 1 \"x\")", "string-trim: 1 is not a string"), ("(string-trim \" \" 5)", "string-trim: 5 is not a string"),
    ("(concatenate 'list '(1) '(2))", "concatenate"), ("(expt 2.0 2000)", "expt"), ("(expt 0 -1)", "expt: division by zero"),
    ("(expt 0.0 -1)", "expt: division by zero"), ("(sort '(" + "1 " * 501 + ") #'<)", "sort: list is too long"),
]


@pytest.mark.parametrize("src, expected", CORE)
def test_core_builtin(src, expected):
    assert to_str(evaluate(src)) == expected


@pytest.mark.parametrize("src, message", CORE_ERRORS)
def test_core_builtin_refusals_are_clean_lisp_errors(src, message):
    with pytest.raises(LispRuntimeError) as err:
        evaluate(src)
    assert message in str(err.value)


def test_arity_is_checked_when_the_rule_is_compiled_not_when_it_runs():
    for src in ("(max)", "(car)", "(cons 1)", "(nthcdr 1)", "(string-trim \"x\")", "(1+ 1 2)"):
        with pytest.raises(LispCompileError):
            evaluate(src)


def test_float_overflow_is_clamped_in_scores_and_nan_is_refused():
    vals = (Task(1, "x", "Math"), Slot(600, 650, 1, 0, "2027-01-05"), State({}), None, Prefs(), Now(0), None)
    assert validate_program("(defrule huge :soft (task slot) (* 1e308 10))").score(vals) == 1000.0
    assert validate_program("(defrule tiny :soft (task slot) (- 0 (* 1e308 10)))").score(vals) == -1000.0
    with pytest.raises(LispError, match="NaN"):
        validate_program("(defrule nan :soft (task slot) (- (* 1e308 10) (* 1e308 10)))")


# --------------------------------------------------------------------------- the scheduling domain
TASK = Task(7, "Lab report", "Chem", priority=1, difficulty=3, duration=90, deadline=600 + 24 * 60, deps=(3, 4), estimate=60)
LOW = Task(8, "Reading", "", priority=9)
SLOT = Slot(DAY + 14 * 60, DAY + 14 * 60 + 50, 1, 120, "2027-01-05")
PEAK = Slot(DAY + 11 * 60, DAY + 11 * 60 + 30, 1)
LECTURE = Event("Chem Lecture", DAY + 9 * 60, DAY + 10 * 60 + 30)
HOLIDAY = Event("Holiday", DAY, 2 * DAY, all_day=True, busy=True, visible=False)
OVERNIGHT = Event("Night shift", DAY + 22 * 60, 2 * DAY + 2 * 60)
STATE = State({1: (LECTURE, HOLIDAY, OVERNIGHT)})
PREV = Task(2, "Essay", "History")
PREFS = Prefs(work_start=480, work_end=1320, peak_start=600, peak_end=780, max_daily=300, block_minutes=45)
NOW = Now(600)
PROFILE = UserProfile(global_log=math.log(1.5), course_log={"chem": math.log(2.0)}, energy=[h / 24 for h in range(24)])
CONTEXT = (TASK, SLOT, STATE, PREV, PREFS, NOW, PROFILE)
PARAMS = "(task slot state prev-task prefs now user-profile)"

DOMAIN = [
    ("(task-priority task)", ":p1"), ("(task-priority-level task)", "1"), ("(task-duration task)", "90"),
    ("(task-due-in-hours task now)", "24.0"), ("(task-depends-on task)", "(3 4)"), ("(task-course task)", "\"Chem\""),
    ("(task-title task)", "\"Lab report\""), ("(task-id task)", "7"), ("(task-difficulty task)", "3"),
    ("(context-switch? prev-task task)", "t"),
    ("(slot-hour slot)", "14.0"), ("(slot-end-hour slot)", str(14 + 50 / 60)), ("(slot-minutes slot)", "50"),
    ("(slot-day-of-week slot)", ":tue"), ("(slot-days-from-today slot)", "1"), ("(slot-date slot)", "\"2027-01-05\""),
    ("(slot-load-today state slot)", "120"), ("(is-peak-window? slot prefs)", "nil"),
    ("(length (day-events state slot))", "3"),
    ("(let ((e (first (day-events state slot)))) (and e (event-title e)))", "\"Chem Lecture\""),
    ("(let ((e (first (day-events state slot)))) (and e (event-start-hour e)))", "9.0"),
    ("(let ((e (first (day-events state slot)))) (and e (event-end-hour e)))", "10.5"),
    ("(let ((e (third (day-events state slot)))) (and e (event-end-hour e)))", "26.0"),                   # past midnight: hours from its own day
    ("(let ((e (first (day-events state slot)))) (and e (minutes-since-event-end e slot)))", "210"),
    ("(let ((e (second (day-events state slot)))) (and e (all-day-busy? e)))", "t"), ("(let ((e (first (day-events state slot)))) (and e (all-day-busy? e)))", "nil"),
    ("(let ((e (second (day-events state slot)))) (and e (calendar-visible? e)))", "nil"), ("(let ((e (first (day-events state slot)))) (and e (calendar-visible? e)))", "t"),
    ("(calibrated-duration task user-profile)", "120"),                             # 60m estimate x learned 2.0 for Chem
    ("(user-energy-at-hour slot user-profile)", str(14 / 24)), ("(user-velocity user-profile)", "1.5"),
    ("(prefs-work-start prefs)", "8.0"), ("(prefs-work-end prefs)", "22.0"), ("(prefs-peak-start prefs)", "10.0"),
    ("(prefs-peak-end prefs)", "13.0"), ("(prefs-max-daily-minutes prefs)", "300"), ("(prefs-block-minutes prefs)", "45"),
]


def run(body, values=CONTEXT):
    return validate_program(f"(defrule probe :hard {PARAMS} {body})").run(values)


@pytest.mark.parametrize("src, expected", DOMAIN)
def test_domain_builtin(src, expected):
    assert to_str(run(src)) == expected


@pytest.mark.parametrize("values, src, expected", [
    ((LOW, PEAK, STATE, None, PREFS, NOW, PROFILE), "(task-priority task)", ":p4"),
    ((LOW, PEAK, STATE, None, PREFS, NOW, PROFILE), "(task-priority-level task)", "4"),
    ((LOW, PEAK, STATE, None, PREFS, NOW, PROFILE), "(task-course task)", "\"General\""),
    ((LOW, PEAK, STATE, None, PREFS, NOW, PROFILE), "(task-due-in-hours task now)", "nil"),
    ((LOW, PEAK, STATE, None, PREFS, NOW, PROFILE), "(task-depends-on task)", "nil"),
    ((LOW, PEAK, STATE, None, PREFS, NOW, PROFILE), "(context-switch? prev-task task)", "nil"),     # no previous block
    ((LOW, PEAK, STATE, Task(3, "x", " GENERAL "), PREFS, NOW, PROFILE), "(context-switch? prev-task task)", "nil"),
    ((LOW, PEAK, STATE, None, PREFS, NOW, PROFILE), "(is-peak-window? slot prefs)", "t"),
    ((LOW, PEAK, State({}), None, PREFS, NOW, PROFILE), "(day-events state slot)", "nil"),
    ((LOW, PEAK, STATE, None, PREFS, NOW, PROFILE), "(calibrated-duration task user-profile)", "0"),   # nothing to scale
    ((TASK, SLOT, STATE, None, PREFS, NOW, UserProfile(global_log=5.0)), "(calibrated-duration task user-profile)", "150"),  # capped 2.5x
])
def test_domain_edge_cases(values, src, expected):
    assert to_str(run(src, values)) == expected


@pytest.mark.parametrize("body", ["(task-course slot)", "(slot-hour task)", "(prefs-work-start now)", "(task-due-in-hours task slot)",
                                  "(user-velocity prefs)", "(day-events slot state)", "(slot-hour nil)", "(day-events state nil)"])
def test_domain_types_are_checked_at_compile_time(body):
    with pytest.raises(LispCompileError):
        validate_program(f"(defrule probe :hard {PARAMS} {body})")


@pytest.mark.parametrize("body, message", [
    ("(task-course (first (list slot)))", "task-course: expected a task"),
    ("(event-title (first (list task)))", "event-title: expected a event"),
    ("(slot-hour (identity now))", "slot-hour: expected a slot"),
])
def test_domain_types_are_checked_at_run_time_when_they_cant_be_known_statically(body, message):
    with pytest.raises(LispRuntimeError, match=message):
        run(body)


def test_a_rule_that_would_crash_on_an_empty_day_is_refused_when_saved():
    with pytest.raises(LispRuntimeError, match="while testing on a sample"):
        validate_program(f"(defrule probe :hard {PARAMS} (event-title (first (day-events state slot))))")


# --------------------------------------------------------------------------- registry guard
def _heads(sources):
    out = set()

    def walk(form):
        if isinstance(form, tuple) and form:
            if getattr(form[0], "name", None):
                out.add(form[0].name)
            for f in form:
                walk(f)
    for src in sources:
        for form in read_all(src):
            walk(form)
    return out


def test_every_builtin_has_a_case_in_this_file():
    names = {sym.name for sym in BUILTINS}
    covered = _heads([s for s, _ in CORE] + [s for s, _ in CORE_ERRORS] + [s for s, _ in DOMAIN])
    missing = sorted(names - covered)
    assert not missing, f"builtins without a test case here: {missing}"
