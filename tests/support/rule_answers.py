"""What the Python rule engine says, which is the reference for the one in Go (engine-go/internal/lisp).

The parity tests put the same questions to a running engine. For everybody who only works on one of the two, a part of
the answers is on file: tests/unit/test_go_answers.py makes sure that the file still says what Python says, and
engine-go/internal/lisp/answers_test.go that Go says the same. So neither can drift without a failing test in its own
language. After a change of the rule language that is meant to be one::

    python tests/support/rule_answers.py
"""
import contextlib
import json
import os
import random
import sys

if __name__ == "__main__":
    sys.path[:0] = [os.path.join(os.path.dirname(__file__), *up) for up in (("..",), ("..", "..", "backend"))]

import lisp_engine
import lisp_engine.runtime as runtime
import symbolic_policy
from lisp_engine import LispError, Now, Prefs, Slot, State, Task, UserProfile, compile_program, to_str, validate_program
from lisp_engine import Event as RuleEvent
from support.lisp_programs import programs, random_rule
from support.samples import RULES as SAMPLE_RULES
from support.weeks import COURSES, RULES, TITLES

FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "engine-go", "internal", "lisp", "testdata", "python_answers.json")
DAY = 1440


@contextlib.contextmanager
def all_the_time_it_needs():
    """Without the 5 ms a rule has. Whether they are over depends on the machine, and so would the answer."""
    limits = runtime.Ctx.__init__.__defaults__
    runtime.Ctx.__init__.__defaults__ = tuple(60 if x == runtime.TIMEOUT_SECONDS else x for x in limits)
    try:
        yield
    finally:
        runtime.Ctx.__init__.__defaults__ = limits


def problem_of(exc):
    return {"code": exc.code, "class": type(exc).__name__, "message": str(exc)}


RANDOM_PROGRAMS, RANDOM_RULES = 80, 40
CORNER_CASES = [
    # malformed and truncated
    "", " ; only a comment", "(", ")", "(+ 1 2", "(+ 1 2))", '"open', "(car '(1 2)", "'", "#'", "(quote)", "(1 2 3)", "((lambda (x) x))", "(let ((x)) x)",
    "(if)", "(cond (1))", "(cond 5)", "(let x x)", "(lambda)", "(defun f)", "(defun f (x) x)", "(defun f (x x) x) (f 1)", "(defun car (x) x)", "(case)",
    "(setq y 1)", "(let ((t 1)) t)", "(let ((nil 1)) nil)", "(let ((:k 1)) 1)", "(unknown 1)", "undefined-variable", "(car)", "(car 1 2)", "(car 5)", "(+ 1 nil)",
    "(+ 1 \"2\")", "#(1 2)", "#\\a", "a::b", "|x|", "`(1 ,2)", "1.2.3", "1/0", "..", "(1 . 2)", "\u0663", "\x1c", "1e", "+", "-", "1+", "(1+ 1)",
    # attempts to get out
    "(eval '(+ 1 2))", "(load \"/etc/passwd\")", "(run-program \"ls\")", "(sb-ext:run-program \"ls\")", "#.(+ 1 2)", "(format t \"x\")", "(open \"x\")", "(setf x 1)",
    "(defmacro f (x) x)", "(loop)", "(funcall 'eval '(+ 1 2))", "(apply #'eval '((+ 1 2)))", "(symbol-function 'car)", "(intern \"X\")", "(read-from-string \"1\")",
    "(__import__ \"os\")", "(car.__class__ 1)", "(funcall \"car\" '(1))", "(let ((eval 1)) eval)", "(funcall 'no-such-function 1)",
    # every limit, just within and just beyond
    "(" * 64 + ")" * 64, "(list " * 63 + "1" + ")" * 63, "(list " * 64 + "1" + ")" * 64, "(+ " + "1 " * 3990 + ")", "(+ " + "1 " * 4000 + ")", "1 " * 32, "1 " * 33,
    "x" * 8000, "x" * 8001, "9" * 100, "9" * 101, "'" * 70 + "x",
    "(defun f (n) (if (<= n 0) 0 (+ 1 (f (- n 1))))) (f 98)", "(defun f (n) (if (<= n 0) 0 (+ 1 (f (- n 1))))) (f 99)",
    "(defun f (n) (if (<= n 0) 0 (+ 1 (f (- n 1))))) (f 100)", "(defun f (n) (if (= n 0) 0 (f n))) (f 1)", "(defun f (n) (+ (f n) (f n))) (f 1)",
    "(defun f (n) (if (< n 2) n (+ (f (- n 1)) (f (- n 2))))) (f 15)", "(defun f (n) (if (< n 2) n (+ (f (- n 1)) (f (- n 2))))) (f 25)",
    "(defun g (l n) (if (= n 0) (length l) (g (append l l) (- n 1)))) (g '(1 2 3 4) 13)", "(defun g (l n) (if (= n 0) (length l) (g (append l l) (- n 1)))) (g '(1 2 3 4) 20)",
    # numbers
    "(* 4294967296 4294967296)", "(* 4294967296 4294967297)", "(expt 2 64)", "(expt 2 65)", "(expt 2 0.5)", "(expt -8 1/3)", "(expt 0 -1)", "(expt 2 1000000)",
    "(/ 1 3)", "(/ 7)", "(/ 6 3)", "(/ 1 0)", "(/ 1.0 0)", "(floor 7 2)", "(floor -7 2)", "(round 5/2)", "(round 7/2)", "(round -5/2)", "(round 0.5)", "(truncate -7 2)",
    "(ceiling 7 2)", "(mod -7 2)", "(rem -7 2)", "(mod 5.5 -2)", "(floor 1e999)", "(rem 1e999 2)", "(sqrt -1)", "(sqrt 16)", "(= 1 1.0)", "(eql 1 1.0)",
    "(equalp 1 1.0)", "(+ 0.1 0.2)", "(+ 0.1 0.2 0.3 -0.6)", "(+ -0.0 -0.0)", "(max 1 1.0)", "(max 1.0 1)", "(min)", "(< 1 2 3)", "(< 1 3 2)", "(/= 1 2 1)",
    "(abs -1/2)", "(signum -3)", "(signum 0.0)", "(1- 1/2)", "(float 1/3)", "(evenp 1.5)", "(- 5)", "(-)", "(*)", "(+)", "1.0d0", "1.5e3", "100.", "-0.0",
    "(* 1e308 10)", "(- 1e999 1e999)", "123456789012345678901234567890", "(+ 9007199254740993 0.0)",
    # text, lists, functions
    '(string-downcase "ΦΥΣΙΚΉ ΣΑΣ")', '(string-upcase "straße ŉ ﬁ")', '(string-equal "Straße" "STRASSE")', '(string-equal "İ" "i")', '(search "" "abc")', '(search "ü" "Prüfung")',
    '(subseq "日本語" 1 2)', '(subseq "abc" 2 1)', '(subseq "abc" 0 9)', "(subseq '(1 2 3) 1)", '(length "🧪é")', '(string-trim " x" "  x y x ")', "(concatenate 'string \"a\" \"b\")",
    "(concatenate 'list '(1) '(2))", '(string= "a" \'a)', "(string 'abc)", "'Foo", "(eq 'foo 'FOO)", '"a\\"b\\\\c"', "(list 1 \"two\" 'three :four 5.0 1/2 nil t)",
    "(sort '(3 1 2) #'<)", "(sort '(3 1 2) (lambda (a b) t))", "(sort '(\"b\" \"a\") #'<)", "(sort '((2 a) (1 b) (2 c)) #'< :key #'first)", "(reduce #'+ '())",
    "(reduce #'- '(1 2 3) :initial-value 10)", "(member 2 '(1 2 3))", '(member "a" \'("a"))', "(member 1.0 '(1) :test #'=)", "(assoc 'b '((a 1) (b 2)))", "(assoc 1 '(1 2))",
    "(remove-duplicates '(1 2 1 3))", "(nth -1 '(1))", "(nth 5 '(1))", "(nthcdr 1 '(1 2))", "(last '())", "(append '(1) 2)", "(append 1)", "(apply #'+ 1)", "(apply #'+ '(1 2))",
    "(mapcar #'+ '(1 2))", "(mapcar (lambda (x &rest r) r) '(1 2))", "((lambda (&rest xs) xs) 1 2 3)", "(every #'evenp '())", "(some #'evenp '(1 3))", "(find-if #'plusp '(-1 2))",
    "(count 1 '(1 2 1))", "(position 9 '(1 2))", "(case 2 ((1 2) 'low) (t 'high))", "(case \"a\" (\"a\" 1))", "(case 1 (t 0) (1 1))", "(and)", "(or)", "(and 1 nil 2)", "(when nil 1)",
    "(unless nil 1 2)", "(let* ((a 1) (b (+ a 1))) (setq a 5) (list a b))", "(funcall (let ((n 0)) (lambda () (setq n (+ n 1)) n)))", "#'car", "(lambda (x) x)", "(eq #'car #'car)",
    "(equal '(1 (2)) '(1 (2)))", "(eq '(1) '(1))", "(eq nil '())", "(car nil)", "(cdr '(1))", "(second '(1))", "(listp nil)", "(atom nil)", "(functionp 'car)", "(keywordp :a)",
    # special forms with a part missing or too much
    "(function)", "(function (lambda (x) (* x x)))", "#'no-such-thing", "(cond ())", "(cond (nil 1))", "(case 1 ())", "(case 1 2)", "(when)", "(unless)", "(let)", "(let (x) x)", "(let ((x 1 2)) x)",
    "(let ((x 1) (x 2)) x)", "(lambda (&rest) 1)", "(lambda (&rest a b) 1)", "(lambda (&key a) 1)", "(let ((x 1)) (setq x))", "(let ((x 1)) (defun f () 1))",
    "(let ((x 1)) (defrule r :hard (task) t))", "(defun f () 1) (defun f () 2)", '(defun f (x) "What it does." x) (f 1)', "(:hard 1)", "(let ((f #'car)) (f '(1)))",
    # calls with too few or too many arguments, found when the program is read or when it runs
    "(defun f (a b) a) (f 1)", "(defun f (a &rest b) a) (f)", "(subseq \"abc\")", "(subseq \"abc\" 1 2 3)", "(funcall (lambda (a &rest b) a))", "(funcall #'car)", "(funcall #'max)",
    "(defun f (x) x) (funcall 'f 1)", "(defun f (x) (* 2 x)) (mapcar #'f '(1 2))", "(funcall (lambda (x) (functionp x)) (lambda () 1))",
    # what the tables of every function have besides
    "(identity 1)", "(floatp 1.0)", "(symbolp 'a)", "(symbolp 5)", "(evenp 18446744073709551616)", "(oddp -18446744073709551615)", "(eql 18446744073709551616 18446744073709551616)",
    '(equalp "ABC" "abc")', "(equalp '(1 \"X\") '(1.0 \"x\"))", "(equalp '(1 2) '(1 3))", "(equal '(1 2) '(1 2 3))", '(reverse "Straße")', "(nth 18446744073709551616 '(1))",
    "(count 1 '(1) :test)", "(remove 1 '(1) :from-end t)", "(find 2 '((1 a) (2 b)) :key #'car)", "(position 2.0 '(1 2) :test #'=)", "(search '(2 3) '(1 2 3))", "(search '(9) '(1 2))",
    "(let ((x '(" + "1 " * 126 + "))) (length (sort (append x x x) #'<)))", "(let ((x '(" + "1 " * 126 + "))) (sort (append x x x x) #'<))",
    "(defun nest (n x) (if (= n 0) x (nest (- n 1) (list (list x))))) (equal (nest 40 1) (nest 40 1))", "(defun nest (n x) (if (= n 0) x (nest (- n 1) (list (list x))))) (equal (nest 60 1) (nest 60 1))",
    "(stringp 1)", '(stringp "x")', "(null nil)", "(null '(1))", "(equal '(1 2) '(1 2))", "(let ((x '(1 2))) (equal x x))", "(append '(1 2) nil)", "(append nil nil)", "(assoc 1 '((1 a) (2 b)))",
    "(assoc 3 '((1 a) (2 b)))", "(remove 1 '(1 2 1))", '(subseq "abc" 18446744073709551616)', '(subseq "abc" 0 18446744073709551616)', "(defun nest (n x) (if (= n 0) x (nest (- n 1) (list (list x))))) (nest 60 1)",
    # not a number, infinite, too large
    "(/= 1e999 1 -1e999)", "(/= 1e999 2 1e999)", "(/= (- 1e999 1e999) 1 (- 1e999 1e999))", "(> 1e999 1/3)", "(< -1e999 18446744073709551616)", "(floor 1e30)", "(round 1e300)", "(ceiling 2.5)", "(truncate -2.5)",
    "(mod 7/2 2)", "(mod 18446744073709551616 10)", "(rem 5.5 2)", "(rem 1e999 2)", "(abs -2.5)", "(- 1.5)", "(expt -2 -3)", "(expt -1/2 -3)",
    "(signum (- 1e999 1e999))", "(/= (- 1e999 1e999) 1 2)", "(/= 1 2)", "(/= 1 1.0)", "(/= 1 2.5 1/3)", "(/= 1.5 2.5 1.5)", "(< 1 (- 1e999 1e999))", "(< 5 1e999)", "(> 5 -1e999)", "(< 1/3 -1e999)", "(expt 0.0 -1)", "(expt 0 -1/2)",
    "(expt 10.0 400)", "(expt 2.0 2000)", "(expt 2.0 -2000)", "(expt 2 1e999)", "(expt 1/2 1100.5)", "(rem 7/2 -3/2)", "(rem -7/2 3/2)", "(/ 1 -2)", "(+ 1/3 0.5)", "(* 18446744073709551616 0.5)", "(max 1/3 0.3)",
]


# One question to every function that looks at the task, the slot, the calendar or the student.
ACCESSOR_RULES = [f"(defrule r {kind} ({params}) {body})" for kind, params, body in (
    (":soft", "task", "(+ (* 100 (task-difficulty task)) (* 10 (task-priority-level task)) (length (task-depends-on task)))"),
    (":soft", "task now", "(or (task-due-in-hours task now) -1)"), (":soft", "task user-profile", "(calibrated-duration task user-profile)"),
    (":soft", "slot user-profile", "(* (user-velocity user-profile) (user-energy-at-hour slot user-profile))"), (":soft", "slot user-profile", "(user-energy-at-hour slot user-profile)"),
    (":soft", "slot", "(+ (slot-end-hour slot) (slot-minutes slot) (slot-days-from-today slot))"), (":soft", "state slot", "(slot-load-today state slot)"),
    (":soft", "prefs", "(+ (prefs-work-start prefs) (prefs-work-end prefs) (prefs-peak-start prefs) (prefs-peak-end prefs) (prefs-max-daily-minutes prefs) (prefs-block-minutes prefs))"),
    (":soft", "state slot", "(reduce #'+ (mapcar (lambda (e) (- (event-end-hour e) (event-start-hour e))) (day-events state slot)))"),
    (":soft", "state slot", "(reduce #'max (mapcar (lambda (e) (minutes-since-event-end e slot)) (day-events state slot)) :initial-value 0)"),
    (":hard", "state slot", "(notany #'all-day-busy? (day-events state slot))"), (":hard", "state slot", "(every #'calendar-visible? (day-events state slot))"),
    (":hard", "state slot", '(not (some (lambda (e) (search "exam" (string-downcase (event-title e)))) (day-events state slot)))'),
    (":hard", "task", '(not (search "e" (task-title task)))'), (":hard", "slot", "(member (slot-day-of-week slot) '(:mon :wed :fri))"), (":hard", "slot", '(equal (slot-date slot) "2027-01-04")'),
    (":hard", "task", "(not (plusp (task-priority-level task)))"), (":hard", "task", "(context-switch? nil task)"),
    (":hard", "slot prefs", "(is-peak-window? slot prefs)"), (":hard", "task prev-task", "(not (context-switch? prev-task task))"), (":hard", "task", "(eq (task-priority task) :p1)"),
    # and what each of them looks like in a message
    (":hard", "task", "(car task)"), (":hard", "slot", "(car slot)"), (":hard", "state", "(car state)"), (":hard", "prefs", "(car prefs)"), (":hard", "now", "(car now)"),
    (":hard", "user-profile", "(car user-profile)"), (":hard", "state slot", "(mapcar #'car (day-events state slot))"),
    (":hard", "task", "(setq task nil)"), (":hard", "slot", "(slot-hour nil)"), (":hard", '', "nil"),
)]


def outcome(source):
    """The value of a program or its error, and what it cost."""
    made = []

    class Spy(runtime.Ctx):
        __slots__ = ()

        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            made.append(self)
    real, lisp_engine.Ctx = lisp_engine.Ctx, Spy
    try:
        out = {"value": to_str(lisp_engine.evaluate(source, timeout=60), 4000)}
    except LispError as exc:
        out = {"value": "", "error": problem_of(exc)}
    finally:
        lisp_engine.Ctx = real
    return dict(out, steps=made[0].steps if made else 0, cells=made[0].cells if made else 0)


BAD_RULES = [
    "", "(+ 1 2)", "(defrule)", "(defrule x :hard (task) t) (defrule y :hard (task) t)", "(defrule Bad_Name :hard (task) t)", "(defrule x :medium (task) t)",
    "(defrule x :hard (nothing) t)", "(defrule x :hard (task task) t)", "(defrule x :hard task t)", "(defrule x :hard (task))", "(defrule x :soft (task) t)",
    '(defrule x :hard "Only a comment." (task))',
    '(defrule x :soft (task) "text")', "(defrule x :soft (task) :keyword)", "(defrule x :hard (task) (slot-hour task))", "(defrule x :hard (slot) (task-course slot))",
    "(defrule x :hard (task) (slot-hour slot))", "(defrule x :soft (task) (task-title task))", "(defrule x :soft (task) (/ 1 0))", "(defrule x :hard (prev-task) (task-id prev-task))",
    "(defrule x :hard (task) (eval task))", "(eval 1)", "(defun task (x) x) (defrule x :hard (task) t)", "(defun f (x) (f x)) (defrule x :hard (task) (f 1))",
    "(defrule x :hard (task) (is-peak-window? task task))", '(defrule x :hard "No math after 7 PM." (task slot) (not (and (string-equal (task-course task) "Math"',
    "(defrule x :hard (state) (day-events state))", "(defrule x :soft () 1e999)", "(defrule x :soft () -1e999)", "(defrule x :soft () (- 1e999 1e999))",
]


def world(rng):
    """Random task, slots, calendar and profile for a rule to look at."""
    tasks = [dict(id=rng.choice([-2, i, i * 7]), title=rng.choice(TITLES), course=rng.choice(COURSES), priority=rng.choice([0, 1, 2, 3, 4, 9]),
                  difficulty=rng.randrange(1, 4), duration=rng.choice([0, 15, 50, 95, 610]), deadline=rng.choice([None, -100, 700, 5000, 20160]),
                  depends_on=rng.sample(range(9), rng.choice([0, 0, 1, 3])), estimate=rng.choice([0, 25, 60, 90])) for i in range(1, 4)]
    slots = []
    for _ in range(5):
        start = rng.choice([0, 540, 1170, 1439, 3 * DAY + 900, 6 * DAY + 1200, rng.randrange(7 * DAY)])
        slots.append(dict(start=start, end=start + rng.choice([15, 50, 90, 700]), weekday=rng.randrange(7), load_today=rng.choice([0, 50, 230, 400]),
                          date=rng.choice(["2027-01-04", ""]), prev_task=rng.choice([None, 0, 1, 2])))
    events = []
    for _ in range(rng.choice([0, 1, 3, 12])):
        start = rng.randrange(-1500, 8 * DAY)
        events.append(dict(title=rng.choice(["Calculus EXAM", "Gym", "", "Exam: Φυσική Σ", "x" * 250]), start=start, end=start + rng.choice([0, 15, 60, DAY, 3000]),
                           all_day=rng.random() < 0.2, busy=rng.random() < 0.7, visible=rng.random() < 0.8))
    profile = None if rng.random() < 0.3 else dict(global_log=rng.uniform(-1, 1), course_log={"math": rng.uniform(-1, 1), "física": 0.3},
                                                   size_log={"deep": 0.2, "short": -0.3}, energy=[round(rng.random(), 3) for _ in range(24)])
    return dict(tasks=tasks, slots=slots, events=events, profile=profile, now=rng.choice([0, 480, 1000]), horizon_days=7,
                prefs=dict(work_start=540, work_end=1260, peak_start=rng.choice([540, 555]), peak_end=720, max_daily_minutes=240, block_minutes=50))


def findings(rule, w):
    """What the rule makes of every task of ``world`` in every slot."""
    tasks = [Task(t["id"], t["title"], t["course"], t["priority"], t["difficulty"], t["duration"], t["deadline"], t["depends_on"], t["estimate"]) for t in w["tasks"]]
    events = [RuleEvent(e["title"], e["start"], e["end"], e["all_day"], e["busy"], e["visible"]) for e in w["events"] if e["end"] > e["start"]]
    state, p, u = State(symbolic_policy.by_day(events, 7)), w["prefs"], w["profile"]
    prefs = Prefs(p["work_start"], p["work_end"], p["peak_start"], p["peak_end"], p["max_daily_minutes"], p["block_minutes"])
    profile = UserProfile(u["global_log"], u["course_log"], u["size_log"], u["energy"]) if u else UserProfile()
    out = []
    for i, task in enumerate(tasks):
        found, verdicts, strongest, inputs = dict(task=i, rule=0, checked=0, blocked=0, min=0, max=0), [], 0, []
        for k, s in enumerate(w["slots"]):
            inputs.append((task, Slot(s["start"], s["end"], s["weekday"], s["load_today"], s["date"]), state,
                           None if s["prev_task"] is None else tasks[s["prev_task"]], prefs, Now(w["now"]), profile))
            try:
                verdict = rule.allows(inputs[-1]) if rule.kind == "hard" else rule.score(inputs[-1])
            except LispError as exc:
                found["error"] = problem_of(exc)
                break
            verdicts.append(verdict)
            found["checked"] += 1
            if rule.kind == "hard" and not verdict:
                found["blocked"] += 1
                found.setdefault("slot", k)
            elif rule.kind == "soft" and abs(verdict) > strongest:
                strongest, found["slot"] = abs(verdict), k
        if verdicts:
            found["allowed" if rule.kind == "hard" else "scores"] = verdicts
            if rule.kind == "soft":
                found["min"], found["max"] = min(verdicts), max(verdicts)
        if "slot" in found and "error" not in found:
            found["message"] = rule.explain(inputs[found["slot"]])["message"]
        out.append(found)
    return out


def judge(source, w):
    """Is it a rule, and what does it say about ``world``?"""
    try:
        out = {"valid": True, "rule": validate_program(source).describe()}
    except LispError as exc:
        out = {"valid": False, "error": problem_of(exc)}
    with contextlib.suppress(LispError):
        out["findings"] = findings(compile_program(source), w)          # also rules that validation refuses: they may break here
    return out


def answers():
    """The contents of the file."""
    worlds = [world(random.Random(f"world {i}")) for i in range(20)]
    worlds = [w for w in worlds if w["profile"]][:3] + [w for w in worlds if not w["profile"]][:1]
    for w in worlds:
        w["tasks"][0]["course"] = " "           # counts as "General", which has a velocity of its own
        if w["profile"]:
            w["profile"]["course_log"]["general"] = 0.4
    rules = [*RULES.values(), *SAMPLE_RULES.values(), *BAD_RULES, *ACCESSOR_RULES, *programs(0, RANDOM_RULES, random_rule)]
    with all_the_time_it_needs():
        return {"programs": [dict(outcome(source), source=source) for source in [*CORNER_CASES, *programs(0, RANDOM_PROGRAMS)]
                             if len(source) < 1000],             # (the reader's limits have a test of their own in both languages)
                "worlds": worlds,
                "rules": [dict(judge(source, worlds[i % len(worlds)]), source=source, world=i % len(worlds)) for i, source in enumerate(rules)]}


def write():
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    parts = [f'"{name}": [\n' + ",\n".join(json.dumps(x, ensure_ascii=False, sort_keys=True) for x in items) + "\n]" for name, items in answers().items()]
    with open(FILE, "w", encoding="utf-8") as file:
        file.write("{" + ",\n".join(parts) + "}\n")


if __name__ == "__main__":
    write()
