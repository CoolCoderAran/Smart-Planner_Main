"""Grammar-based fuzzing of the sandboxed Lisp engine: random S-expressions built from every
builtin, special form, the Syllabix primitives and hostile atoms. Whatever the program, the
engine returns a value or raises a LispError subclass (never a Python TypeError / IndexError /
RecursionError ...), stays inside its time budget, and compiled rules evaluate to the right type."""
import time
from fractions import Fraction

from hypothesis import given
from hypothesis import strategies as st

from lisp_engine import BUILTINS, LispError, Now, Prefs, Slot, State, Task, evaluate, to_str, validate_program
from lisp_engine.compiler import FORBIDDEN

NAMES = sorted(b.name for b in BUILTINS.values())
SPECIAL = ["if", "cond", "case", "when", "unless", "and", "or", "let", "let*", "progn", "setq", "quote", "function",
           "lambda", "funcall", "apply"]
HOSTILE = sorted(s.name for s in FORBIDDEN)[:12] + ["__import__", "os", "sys", "cl:car", "#.", "#'", "&rest", ":p1", ":mon"]
ATOMS = st.one_of(
    st.integers(-10 ** 6, 10 ** 6).map(str), st.floats(-1e6, 1e6, allow_nan=False).map(lambda f: f"{f:.3f}"),
    st.sampled_from(["nil", "t", "0", "1/3", "-2", ":p1", ":tue", "'x", "'(1 2 3)", "()", '"exam"', '"Math"', '""', "x", "y",
                     "task", "slot", "state", "prefs", "now", "prev-task", "user-profile"]),
    st.sampled_from(NAMES), st.sampled_from(HOSTILE),
    st.text(alphabet="abc\"\\ ()'#;:|`,", max_size=6).map(lambda s: f'"{s}"'))


def forms(max_depth=4):
    return st.recursive(ATOMS, lambda children: st.tuples(st.sampled_from(NAMES + SPECIAL), st.lists(children, max_size=4))
                        .map(lambda t: "(" + " ".join([t[0], *t[1]]) + ")"), max_leaves=24)


VALUES = (Task(1, "Problem set", "Math", priority=1, duration=90, deadline=3000), Slot(19 * 60, 19 * 60 + 50, 1, 120, "2027-01-05"),
          State({}), None, Prefs(), Now(0))


@given(forms())
def test_any_expression_returns_or_raises_a_lisp_error_within_budget(src):
    t0 = time.perf_counter()
    try:
        to_str(evaluate(src, max_steps=5_000, timeout=0.05))
    except LispError:
        pass
    assert time.perf_counter() - t0 < 2.0, src


@given(forms(), st.sampled_from([":hard", ":soft"]))
def test_any_rule_body_compiles_or_is_rejected_and_never_crashes_at_runtime(body, kind):
    src = f"(defrule fuzz-rule {kind} (task slot state prev-task prefs now) {body})"
    try:
        rule = validate_program(src)
    except LispError:
        return
    try:
        if kind == ":hard":
            assert rule.allows(VALUES) in (True, False)
        else:
            score = rule.score(VALUES)
            assert isinstance(score, float) and abs(score) <= 1000.0            # soft scores are capped
        assert isinstance(rule.explain(VALUES)["message"], str)
    except LispError:
        pass


@given(st.lists(forms(max_depth=2), min_size=1, max_size=4))
def test_helper_defuns_with_random_bodies_never_escape_the_sandbox(bodies):
    defuns = " ".join(f"(defun helper-{i} (x) {b})" for i, b in enumerate(bodies))
    try:
        evaluate(defuns + " (helper-0 1)", max_steps=5_000, timeout=0.05)
    except LispError:
        pass


# --------------------------------------------------------------------------- differential: exact arithmetic
OPS = {"+": lambda a, b: a + b, "-": lambda a, b: a - b, "*": lambda a, b: a * b, "/": lambda a, b: Fraction(a) / b,
       "max": max, "min": min}


@st.composite
def arithmetic(draw, depth=3):
    """(source, exact value or ZeroDivisionError) for a random well-typed integer/ratio expression."""
    if depth == 0 or draw(st.integers(0, 3)) == 0:
        n = draw(st.integers(-50, 50))
        return str(n), Fraction(n)
    op = draw(st.sampled_from(sorted(OPS)))
    a_src, a = draw(arithmetic(depth - 1))
    b_src, b = draw(arithmetic(depth - 1))
    if isinstance(a, ZeroDivisionError) or isinstance(b, ZeroDivisionError):
        value = ZeroDivisionError()
    elif op == "/" and b == 0:
        value = ZeroDivisionError()
    else:
        value = Fraction(OPS[op](a, b))
    return f"({op} {a_src} {b_src})", value


@given(arithmetic())
def test_exact_rational_arithmetic_matches_an_independent_oracle(case):
    src, expected = case
    if isinstance(expected, ZeroDivisionError):
        try:
            evaluate(src)
        except LispError:
            return
        raise AssertionError(f"{src} should be a division by zero")
    got = evaluate(src)
    assert Fraction(got) == expected, src
    assert type(got) is (int if expected.denominator == 1 else Fraction), (src, got)   # ratios normalise like CL
