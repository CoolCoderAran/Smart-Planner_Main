"""S-expression reader and printer.

Data model (shared by the compiler and every builtin):

* ``nil`` / ``()``  -> ``None``      (the only false value, as in Common Lisp)
* ``t``             -> ``True``
* proper lists      -> non-empty ``tuple`` (immutable, so quoted data is safe to share)
* symbols           -> interned :class:`Symbol` (case-insensitive like the CL reader;
  stored lower-case). Keywords are symbols whose name starts with ``:``.
* integers, floats, ratios (``1/3`` -> ``fractions.Fraction``), strings (``str``).

The reader is a sandbox boundary: it rejects read-time evaluation (``#.``), every other
``#`` dispatch except ``#'``, backquote/comma, ``|escaped|`` symbols and package-qualified
symbols (``sb-ext:run-program``), and it caps size, token count and nesting depth.
"""
import re
import threading
import weakref
from fractions import Fraction

from .errors import ForbiddenSymbolError, LispSyntaxError

MAX_SOURCE_CHARS = 8000
MAX_TOKENS = 4000
MAX_DEPTH = 64
MAX_FORMS = 32
MAX_NUMBER_CHARS = 100
MAX_PRINT_CHARS = 200      # how much of a value an error message quotes
MAX_PRINT_DEPTH = 100


class Symbol:
    __slots__ = ("name", "__weakref__")

    def __init__(self, name):
        self.name = name

    @property
    def is_keyword(self):
        return self.name.startswith(":")

    def __repr__(self):
        return self.name


# Weak interning: symbols only live while some compiled program or datum references them, so
# reading many distinct names over time can't grow memory without bound.
_SYMBOLS = weakref.WeakValueDictionary()
_INTERN_LOCK = threading.Lock()


def intern(name):
    name = name.lower()
    sym = _SYMBOLS.get(name)
    if sym is None:
        with _INTERN_LOCK:      # two threads must never end up with two symbols of the same name
            sym = _SYMBOLS.get(name)
            if sym is None:
                sym = Symbol(name)
                _SYMBOLS[name] = sym
    return sym


QUOTE = intern("quote")
FUNCTION = intern("function")

_TOKEN = re.compile(
    r"""(?P<ws>\s+)
      | (?P<comment>;[^\n]*)
      | (?P<open>\()
      | (?P<close>\))
      | (?P<fquote>\#')
      | (?P<hash>\#.?)
      | (?P<quote>')
      | (?P<backquote>[`,])
      | (?P<string>"(?:\\.|[^"\\])*")
      | (?P<badstring>")
      | (?P<atom>[^\s()'";`,]+)
    """,
    re.VERBOSE | re.DOTALL,
)
_INT = re.compile(r"[+-]?[0-9]+\.?$")
_RATIO = re.compile(r"[+-]?[0-9]+/[0-9]+$")
_FLOAT = re.compile(r"[+-]?([0-9]+\.[0-9]*|\.[0-9]+|[0-9]+)([eEdDfF][+-]?[0-9]+)?$")
_SYMBOL_OK = re.compile(r":?[a-zA-Z0-9!$%&*+\-./<=>?@^_~]+$")


def _tokens(text):
    if len(text) > MAX_SOURCE_CHARS:
        raise LispSyntaxError(f"program is too long ({len(text)} characters; max {MAX_SOURCE_CHARS})")
    out = []
    pos = 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if m is None:  # pragma: no cover - the atom alternative matches everything else
            raise LispSyntaxError(f"unexpected character at offset {pos}")
        kind = m.lastgroup
        if kind == "hash":
            raise ForbiddenSymbolError(
                f"reader macro {m.group()!r} is not allowed (only #' is supported; #. read-time eval is forbidden)"
            )
        if kind == "backquote":
            raise LispSyntaxError("backquote and comma are not supported")
        if kind == "badstring":
            raise LispSyntaxError("unterminated string")
        if kind not in ("ws", "comment"):
            out.append((kind, m.group(), pos))
            if len(out) > MAX_TOKENS:
                raise LispSyntaxError(f"program has too many tokens (max {MAX_TOKENS})")
        pos = m.end()
    return out


def _atom(token):
    if len(token) > MAX_NUMBER_CHARS and (_FLOAT.match(token) or _RATIO.match(token)):
        raise LispSyntaxError(f"number is too long (max {MAX_NUMBER_CHARS} characters)")
    if _INT.match(token):
        return int(token.rstrip("."))
    if _RATIO.match(token):
        num, den = token.split("/")
        if int(den) == 0:
            raise LispSyntaxError(f"division by zero in ratio {token}")
        value = Fraction(int(num), int(den))
        return value.numerator if value.denominator == 1 else value
    if _FLOAT.match(token):
        return float(re.sub(r"[dDfF]", "e", token))
    if token.startswith("|"):
        raise LispSyntaxError("escaped |symbols| are not supported")
    if "::" in token or ":" in token[1:]:
        raise ForbiddenSymbolError(f"package-qualified symbol {token} is not allowed")
    if not _SYMBOL_OK.match(token):
        raise LispSyntaxError(f"invalid symbol {token!r}")
    lowered = token.lower()
    if lowered == "nil":
        return None
    if lowered == "t":
        return True
    return intern(lowered)


def _unescape(raw):
    return re.sub(r"\\(.)", r"\1", raw[1:-1], flags=re.DOTALL)


def read_all(text):
    """Read every top-level form in ``text``."""
    if not isinstance(text, str):
        raise LispSyntaxError("program must be text")
    tokens = _tokens(text)
    forms = []
    i = 0

    def read(depth):
        nonlocal i
        if depth > MAX_DEPTH:
            raise LispSyntaxError(f"expressions are nested too deeply (max {MAX_DEPTH})")
        if i >= len(tokens):
            raise LispSyntaxError("unexpected end of program (missing ')')")
        kind, value, pos = tokens[i]
        i += 1
        if kind == "open":
            items = []
            while True:
                if i >= len(tokens):
                    raise LispSyntaxError("unexpected end of program (missing ')')")
                if tokens[i][0] == "close":
                    i += 1
                    return tuple(items) if items else None
                items.append(read(depth + 1))
        if kind == "close":
            raise LispSyntaxError(f"unexpected ')' at offset {pos}")
        if kind == "quote":
            return (QUOTE, read(depth + 1))
        if kind == "fquote":
            return (FUNCTION, read(depth + 1))
        if kind == "string":
            return _unescape(value)
        return _atom(value)

    while i < len(tokens):
        forms.append(read(0))
        if len(forms) > MAX_FORMS:
            raise LispSyntaxError(f"program has too many top-level forms (max {MAX_FORMS})")
    return forms


def read_one(text):
    forms = read_all(text)
    if len(forms) != 1:
        raise LispSyntaxError(f"expected exactly one expression, got {len(forms)}")
    return forms[0]


# ---------------------------------------------------------------------------
# Printer
# ---------------------------------------------------------------------------

def _float_str(x):
    if x != x or x in (float("inf"), float("-inf")):
        return repr(x)
    s = repr(x)
    return s if ("." in s or "e" in s) else s + ".0"


def to_str(x, limit=None):
    """Print a value the way a Lisp REPL would (lower-case symbols), cut to ``limit`` characters.
    Lists can share their parts, so an unlimited print of a small runtime value may be endless:
    only print values that came straight from the reader without a limit."""
    out = []
    _print(x, out, limit + 1 if limit is not None else float("inf"), 0)
    text = "".join(out)
    return text if limit is None or len(text) <= limit else text[:limit - 1] + "…"


def brief(x):
    """``x`` for an error message."""
    return to_str(x, MAX_PRINT_CHARS)


def _print(x, out, room, depth):
    """Append the text of ``x`` to ``out`` until ``room`` characters are used; returns what is left."""
    if type(x) is not tuple:
        out.append(_print_atom(x))
        return room - len(out[-1])
    if depth >= MAX_PRINT_DEPTH:
        out.append("...")
        return room - 3
    if len(x) == 2 and (x[0] is QUOTE or x[0] is FUNCTION):
        out.append("'" if x[0] is QUOTE else "#'")
        return _print(x[1], out, room - len(out[-1]), depth + 1)
    out.append("(")
    room -= 1
    for i, item in enumerate(x):
        if room <= 0:
            return room
        if i:
            out.append(" ")
            room -= 1
        room = _print(item, out, room, depth + 1)
    out.append(")")
    return room - 1


def _print_atom(x):
    if x is None:
        return "nil"
    if x is True:
        return "t"
    t = type(x)
    if t is Symbol:
        return x.name
    if t is str:
        return '"' + x.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if t is int:
        return str(x)
    if t is float:
        return _float_str(x)
    if t is Fraction:
        return f"{x.numerator}/{x.denominator}"
    describe = getattr(x, "lisp_repr", None)
    if describe is not None:
        return describe()
    return f"#<{t.__name__}>"


_BODY_INDENT = {"defrule", "defun", "lambda", "let", "let*", "when", "unless", "progn", "cond", "case"}


def pretty(form, width=72, indent=0):
    """Readable multi-line rendering for showing a compiled rule to the student."""
    flat = to_str(form)
    if len(flat) + indent <= width or type(form) is not tuple or len(form) < 2:
        return flat
    if form[0] in (QUOTE, FUNCTION) and len(form) == 2:
        return flat
    head = to_str(form[0])
    pad = " " * (indent + 2)
    if type(form[0]) is Symbol and form[0].name in _BODY_INDENT:
        # keep the "header" args on the first line: name/kind/params for defrule & defun, bindings for let
        keep = {"defrule": 3, "defun": 2, "lambda": 1, "let": 1, "let*": 1, "when": 1, "unless": 1,
                "progn": 0, "cond": 0, "case": 1}[form[0].name]
        first = [head] + [to_str(a) for a in form[1:1 + keep]]
        lines = ["(" + " ".join(first)]
        for sub in form[1 + keep:]:
            lines.append(pad + pretty(sub, width, indent + 2))
        return "\n".join(lines) + ")"
    lines = ["(" + head + " " + pretty(form[1], width, indent + len(head) + 2)]
    sub_pad = " " * (indent + len(head) + 2)
    for sub in form[2:]:
        lines.append(sub_pad + pretty(sub, width, indent + len(head) + 2))
    return "\n".join(lines) + ")"
