"""Random but reproducible Lisp programs, from a plain ``random.Random``, to compare the two rule
engines (Python and the Go sidecar) on equal terms. Most programs are well-typed enough to get
somewhere; some mix types, blow a budget or are damaged text, because errors must match too."""
import random

INTS = ["0", "1", "2", "3", "-1", "7", "-12", "10.", "+4", "256", "257", "2147483648", "9007199254740993", "9223372036854775807",
        "-9223372036854775808", "18446744073709551616", "18446744073709551617", "123456789012345678901234567890", "9" * 100]
RATIOS = ["1/2", "-7/3", "22/7", "10/4", "9/3", "1/18446744073709551617", "123456789/1000"]
FLOATS = ["0.5", "2.5", "3.5", "-1.5", "0.1", "1.0", "-0.0", "19.0", "1e3", "1.5d2", "2f-1", ".5", "5.e0", "1e16", "1e-7", "1e308", "5e-324",
          "1e999", "-1e999", "3.141592653589793", "9007199254740993.0", "18446744073709551616.0"]
STRINGS = ["", "Math", "MATH", "history", "Exam review", "  padded  ", "a\\\\b", 'say \\"hi\\"', "ΦΥΣΙΚΉ ΣΑΣ", "Straße", "İstanbul", "ŉ ﬁ ǅ", "日本語", "🧪 lab",
           "e\u0301\u00a0x", "line\nbreak", "x" * 60]
SYMBOLS = ["foo", ":p1", ":mon", "string", "nil", "t", "&rest", "car", "x-1", ":a"]
NAMES = ["a", "b", "xs", "n", "acc", "f", "list", "task"]

# argument types: n number, i integer, s string or symbol, S string, l list, a alist, x anything, p/q/r function of one/two/three
# arguments; * means "and any number more like the last", ? marks an optional argument
CALLS = {
    "+": "n*", "-": "n*", "*": "n*", "/": "n*", "floor": "nn?", "ceiling": "nn?", "truncate": "nn?", "round": "nn?", "mod": "nn", "rem": "nn",
    "abs": "n", "min": "n*", "max": "n*", "1+": "n", "1-": "n", "expt": "ni", "sqrt": "n", "float": "n", "signum": "n",
    "=": "n*", "<": "n*", ">": "n*", "<=": "n*", ">=": "n*", "/=": "n*", "zerop": "n", "plusp": "n", "minusp": "n", "evenp": "i", "oddp": "i",
    "numberp": "x", "integerp": "x", "floatp": "x", "rationalp": "x", "stringp": "x", "symbolp": "x", "keywordp": "x", "listp": "x",
    "consp": "x", "atom": "x", "functionp": "x", "not": "x", "null": "x", "identity": "x", "eq": "xx", "eql": "xx", "equal": "xx", "equalp": "xx",
    "string=": "ss", "string-equal": "ss", "cons": "xl", "list": "x*", "car": "l", "first": "l", "cdr": "l", "rest": "l", "second": "l",
    "third": "l", "fourth": "l", "nth": "il", "nthcdr": "il", "last": "l", "butlast": "l", "length": "l", "append": "l*", "reverse": "l",
    "member": "xl", "assoc": "xa", "find": "xl", "position": "xl", "count": "xl", "remove": "xl", "remove-duplicates": "l",
    "funcall": "px", "apply": "pl", "mapcar": "pl", "remove-if-not": "pl", "remove-if": "pl", "reduce": "ql", "every": "pl", "some": "pl",
    "notany": "pl", "count-if": "pl", "find-if": "pl", "sort": "lq", "string-downcase": "s", "string-upcase": "s", "string": "s", "search": "SS",
    "concatenate": "'S*", "subseq": "Sii?", "string-trim": "SS"}
KEYWORDS = {"member": (":test", ":key"), "assoc": (":test",), "find": (":test", ":key"), "position": (":test", ":key"), "count": (":test", ":key"),
            "remove": (":test", ":key"), "remove-duplicates": (":test", ":key"), "remove-if": (":key",), "remove-if-not": (":key",),
            "reduce": (":initial-value", ":key"), "sort": (":key",)}
UNARY = ["identity", "not", "1+", "abs", "car", "length", "numberp", "evenp", "string-upcase", "list", "-"]
BINARY = ["+", "*", "-", "<", ">", "<=", "=", "eql", "equal", "equalp", "cons", "list", "max", "string-equal", "mod"]
RETURNS = {"n": ["+", "-", "*", "/", "floor", "round", "mod", "rem", "abs", "min", "max", "1+", "expt", "sqrt", "length", "count", "reduce", "position", "signum",
                 "truncate", "ceiling", "float", "1-", "count-if", "search"],
           "i": ["floor", "round", "length", "count", "ceiling", "1+", "position", "truncate"],
           "S": ["string-upcase", "string-downcase", "concatenate", "subseq", "string-trim", "string", "reverse"],
           "l": ["list", "cons", "append", "reverse", "cdr", "mapcar", "remove", "remove-if", "remove-if-not", "sort", "remove-duplicates", "last",
                 "butlast", "nthcdr", "member", "subseq"]}


class _Writer:
    """Writes one program. ``scope`` holds the variables that may be used at this point, ``defuns`` the functions."""

    def __init__(self, rng):
        self.rng = rng
        self.scope = []
        self.defuns = {}

    def literal(self, kind):
        rng = self.rng
        if kind == "i":
            return rng.choice(INTS[:12] if rng.random() < 0.8 else INTS)
        if kind == "n":
            return rng.choice([self.literal("i"), self.literal("i"), rng.choice(RATIOS), rng.choice(FLOATS)])
        if kind in "sS":
            return ("'" + rng.choice(SYMBOLS)) if kind == "s" and rng.random() < 0.2 else f'"{rng.choice(STRINGS)}"'
        if kind == "a":
            return "'(" + " ".join(f"({self.datum()} {self.datum()})" for _ in range(rng.randrange(4))) + ")"
        if kind == "l":
            return "'(" + " ".join(self.datum() for _ in range(rng.randrange(6))) + ")"
        return rng.choice(["nil", "t", "'" + self.datum(), self.literal("n"), self.literal("S"), "#'" + rng.choice(UNARY)])

    def datum(self, depth=0):
        rng = self.rng
        if depth < 2 and rng.random() < 0.15:
            return "(" + " ".join(self.datum(depth + 1) for _ in range(rng.randrange(4))) + ")"
        return rng.choice([rng.choice(INTS[:8]), rng.choice(RATIOS), rng.choice(FLOATS), rng.choice(SYMBOLS), f'"{rng.choice(STRINGS)}"'])

    def with_vars(self, names, make):
        self.scope.append(names)
        try:
            return make()
        finally:
            self.scope.pop()

    def function(self, arity, depth):
        rng = self.rng
        if rng.random() < 0.5:
            name = rng.choice(UNARY if arity == 1 else BINARY)
            return rng.choice(["#'", "#'", "'"]) + name
        names = rng.sample(NAMES, arity)
        rest = [" &rest " + n for n in NAMES if n not in names][:1] if rng.random() < 0.1 else []
        return self.with_vars(names, lambda: f"(lambda ({' '.join(names)}{''.join(rest)}) {self.expr('x', depth - 1)})")

    def argument(self, kind, depth):
        rng = self.rng
        if kind == "'":
            return "'string" if rng.random() < 0.97 else "'list"
        if kind in "pqr":
            return self.function("pqr".index(kind) + 1, depth)
        return self.expr("x" if rng.random() < 0.04 else kind, depth)

    def call(self, name, depth):
        rng, out, signature = self.rng, [name], CALLS[name]
        i = 0
        while i < len(signature):
            kind, mark = signature[i], signature[i + 1:i + 2]
            if mark == "*":
                out += [self.argument(kind, depth) for _ in range(rng.choice([1, 2, 2, 2, 3, 4]))]
            elif mark != "?" or rng.random() < 0.5:
                out.append(self.argument(kind, depth))
            i += 2 if mark in ("*", "?") and mark else 1
        if name in KEYWORDS and rng.random() < 0.35:
            for key in rng.sample(KEYWORDS[name], rng.randrange(1, len(KEYWORDS[name]) + 1)):
                out += [key, self.function(1 if key == ":key" else 2, depth) if key != ":initial-value" else self.expr("n", depth)]
        if rng.random() < 0.01:
            out.append(self.expr("x", depth))
        return "(" + " ".join(out) + ")"

    def expr(self, kind="x", depth=4):
        rng = self.rng
        variables = [v for names in self.scope for v in names]
        roll = rng.random()
        if variables and roll < 0.25:
            return rng.choice(variables)
        if depth <= 0 or roll < 0.35:
            return self.literal(kind)
        if roll < 0.75:
            return self.call(rng.choice(RETURNS.get(kind) or list(CALLS)), depth - 1)
        if roll < 0.80 and self.defuns:
            name = rng.choice(sorted(self.defuns))
            return f"({name} {' '.join(self.expr('n', depth - 1) for _ in range(self.defuns[name]))})"
        return self.special(kind, depth - 1)

    def special(self, kind, depth):
        rng, e = self.rng, self.expr
        form = rng.randrange(13)
        if form == 0:
            return f"(if {e('x', depth)} {e(kind, depth)}{' ' + e(kind, depth) if rng.random() < 0.8 else ''})"
        if form == 1:
            return "(cond " + " ".join(f"({e('x', depth)} {e(kind, depth)})" for _ in range(rng.randrange(1, 4))) + f" (t {e(kind, depth)}))"
        if form == 2:
            clauses = " ".join(f"({rng.choice([self.datum(), '(' + self.datum() + ' ' + self.datum() + ')'])} {e(kind, depth)})" for _ in range(rng.randrange(3)))
            return f"(case {e('x', depth)} {clauses} ({rng.choice(['t', 'otherwise'])} {e(kind, depth)}))"
        if form in (3, 4):
            return f"({'and' if form == 3 else 'or'} {' '.join(e(kind, depth) for _ in range(rng.randrange(4)))})"
        if form == 5:
            return f"({rng.choice(['when', 'unless'])} {e('x', depth)} {e(kind, depth)})"
        if form in (6, 7, 8):
            names = rng.sample(NAMES, rng.randrange(1, 4))
            values = [e(rng.choice("nnlSx"), depth) for _ in names]
            body = self.with_vars(names, lambda: self.expr(kind, depth))
            return f"({rng.choice(['let', 'let*'])} ({' '.join(f'({n} {v})' for n, v in zip(names, values))}) {body})"
        if form == 9:
            return f"(progn {e('x', depth)} {e(kind, depth)})"
        if form == 10 and self.scope:
            return f"(setq {rng.choice(self.scope[-1])} {e(kind, depth)})"
        if form == 11:
            return f"({self.function(1, depth)} {e('n', depth)})" if rng.random() < 0.5 else f"(funcall {self.function(2, depth)} {e('n', depth)} {e('n', depth)})"
        return self.call("list", depth)

    def defun(self):
        rng = self.rng
        name = rng.choice(["helper", "twice", "loop1", "go2", "Fn"])
        if name in self.defuns:
            return ""
        names = rng.sample(NAMES, rng.choice([1, 1, 2]))
        self.defuns[name] = len(names)
        n = names[0]
        if rng.random() < 0.5:       # a recursion that ends, or runs into the depth or step limit
            step = rng.choice([f"(- {n} 1)", f"(- {n} 1)", f"(1- {n})", n, f"(1+ {n})", f"(/ {n} 2)"])
            again = f"({name} {' '.join([step, *names[1:]])})"
            base = self.with_vars(names, lambda: self.expr("n", 1))
            return f"(defun {name} ({' '.join(names)}) (if (<= {n} 0) {base} {rng.choice([again, f'(+ 1 {again})', f'(+ {again} {again})'])}))\n"
        return f"(defun {name} ({' '.join(names)}) {self.with_vars(names, lambda: self.expr('n', 3))})\n"


def damaged(rng, text):
    """``text`` after a random typing accident."""
    i, j = sorted(rng.randrange(len(text) + 1) for _ in range(2))
    return rng.choice([
        text[:i], text[i:], text[:i] + text[min(j, i + 3):], text[:i] + text[i:j] + text[i:], text[:i] + rng.choice("()'\"`,;#|\\: \u00a0é") + text[i:],
        text[:i] + rng.choice(["#.", "#'", "eval ", "sb-ext:run-program", "1/0", "a::b", "|x|", "\u0663", "1" * 101, "setf", "#\\a", "nil", "\x1c"]) + text[i:]])


def random_program(rng):
    """Helper functions and expressions, for :func:`lisp_engine.evaluate`."""
    w = _Writer(rng)
    source = "".join(w.defun() for _ in range(rng.choice([0, 0, 1, 2])))
    source += "\n".join(w.expr(rng.choice("nnlSx"), rng.choice([2, 3, 4, 5])) for _ in range(rng.choice([1, 1, 1, 2])))
    return damaged(rng, source) if rng.random() < 0.15 else source


# ---------------------------------------------------------------------------- rules
PARAMS = {"task": ["(task-priority task)", "(task-priority-level task)", "(task-duration task)", "(task-depends-on task)", "(task-course task)",
                   "(task-title task)", "(task-id task)", "(task-difficulty task)", "task"],
          "slot": ["(slot-hour slot)", "(slot-end-hour slot)", "(slot-minutes slot)", "(slot-day-of-week slot)", "(slot-days-from-today slot)",
                   "(slot-date slot)", "slot"],
          "prefs": ["(prefs-peak-start prefs)", "(prefs-peak-end prefs)", "(prefs-work-start prefs)", "(prefs-work-end prefs)",
                    "(prefs-max-daily-minutes prefs)", "(prefs-block-minutes prefs)"],
          "user-profile": ["(user-velocity user-profile)"], "prev-task": ["prev-task", "(if prev-task (task-id prev-task) 0)"], "now": ["now"], "state": ["state"]}
PAIRS = {("task", "now"): ["(task-due-in-hours task now)"], ("state", "slot"): ["(slot-load-today state slot)", "(day-events state slot)",
         "(mapcar #'event-title (day-events state slot))", "(mapcar #'event-start-hour (day-events state slot))", "(mapcar (lambda (e) (event-end-hour e)) (day-events state slot))",
         "(count-if #'calendar-visible? (day-events state slot))", "(some #'all-day-busy? (day-events state slot))",
         "(mapcar (lambda (e) (minutes-since-event-end e slot)) (day-events state slot))"],
         ("slot", "prefs"): ["(is-peak-window? slot prefs)"], ("task", "prev-task"): ["(context-switch? prev-task task)"],
         ("task", "user-profile"): ["(calibrated-duration task user-profile)"], ("slot", "user-profile"): ["(user-energy-at-hour slot user-profile)"]}


def random_rule(rng):
    """A ``defrule`` whose body is a random expression over what rules can look at."""
    w = _Writer(rng)
    params = rng.sample(sorted(PARAMS), rng.randrange(0, 6))
    facts = [f for p in params for f in PARAMS[p]] + [f for pair, fs in PAIRS.items() if set(pair) <= set(params) for f in fs]
    kind = rng.choice([":hard", ":soft"])
    w.scope = [facts] if facts else []
    helpers = "" if facts else "".join(w.defun() for _ in range(rng.choice([0, 1])))
    if kind == ":hard" or rng.random() < 0.2:
        body = rng.choice([f"(not (and {w.expr('x', 3)} {w.expr('x', 2)}))", f"({rng.choice(['<', '>=', '=', '/='])} {w.expr('n', 2)} {w.expr('n', 2)})", w.expr("x", 4)])
    else:
        body = f"(if {w.expr('x', 3)} {w.expr('n', 2)} {rng.choice(['0', '-5/2', '12.5', 'nil', '-2000'])})"
    doc = rng.choice(["", "", '"Why this rule exists." ', '"Ένα 🧪" '])
    source = f"{helpers}(defrule {rng.choice(['r', 'no-late-math', 'r2-d2'])} {kind} {doc}({' '.join(params)}) {body})"
    return damaged(rng, source) if rng.random() < 0.15 else source


def programs(first, count, make=random_program):
    return [make(random.Random(f"program {seed}")) for seed in range(first, first + count)]
