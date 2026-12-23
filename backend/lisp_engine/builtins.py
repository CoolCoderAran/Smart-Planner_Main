"""The Common Lisp subset: arithmetic, comparison, equality, lists, higher-order functions
and strings. Everything is pure: no I/O, no global state, no access to Python objects.

Semantics follow Common Lisp where it matters for rules: ``nil`` is the only false value
(``0`` and ``""`` are true), ``(/ 1 2)`` is the ratio ``1/2``, ``=`` compares numbers only,
``eql`` is type-sensitive, ``equal`` compares lists and strings structurally. Functions that
return multiple values in CL (``floor``, ``round``...) return their primary value. Strings
can't be modified here, so ``eq`` and ``eql`` compare them by value (CL leaves that open).
"""
import math
from fractions import Fraction
from itertools import chain

from .errors import DepthLimitExceeded, LispRuntimeError
from .reader import Symbol, brief, intern
from .runtime import (Builtin, Closure, apply_fn, as_list, as_string, builtin,
                      exact, lisp_bool, mk_list)

_NUM = (int, float, Fraction)


def _n(x, who):
    if type(x) in _NUM:
        return x
    raise LispRuntimeError(f"{who}: {brief(x)} is not a number")


# ---------------------------------------------------------------------------
# Arithmetic
# ---------------------------------------------------------------------------

@builtin("+", 0, None)
def _add(*args):
    if len(args) == 2:
        a, b = args
        if type(a) in _NUM and type(b) in _NUM:
            return exact(a + b, "+")
    total = 0
    for a in args:
        total = exact(total + _n(a, "+"), "+")
    return total


@builtin("-", 1, None)
def _sub(*args):
    first = _n(args[0], "-")
    if len(args) == 1:
        return -first
    for a in args[1:]:
        first = exact(first - _n(a, "-"), "-")
    return first


@builtin("*", 0, None)
def _mul(*args):
    total = 1
    for a in args:
        total = exact(total * _n(a, "*"), "*")
    return total


def _div2(a, b):
    if b == 0:
        raise LispRuntimeError("/: division by zero")
    if type(a) is float or type(b) is float:
        return a / b
    return exact(Fraction(a) / Fraction(b), "/")


@builtin("/", 1, None)
def _div(*args):
    vals = [_n(a, "/") for a in args]
    if len(vals) == 1:
        return _div2(1, vals[0])
    out = vals[0]
    for b in vals[1:]:
        out = _div2(out, b)
    return out


def _int_div(name, fn):
    def impl(a, b=1):
        a, b = _n(a, name), _n(b, name)
        if b == 0:
            raise LispRuntimeError(f"{name}: division by zero")
        q = a / b if (type(a) is float or type(b) is float) else Fraction(a) / Fraction(b)
        if type(q) is float and not math.isfinite(q):
            raise LispRuntimeError(f"{name}: the result is not a finite number")
        return exact(int(fn(q)), name)
    impl.__name__ = name
    builtin(name, 1, 2)(impl)


_int_div("floor", math.floor)
_int_div("ceiling", math.ceil)
_int_div("truncate", math.trunc)
_int_div("round", round)        # Python rounds half to even, exactly like CL ROUND


@builtin("mod", 2)
def _mod(a, b):
    a, b = _n(a, "mod"), _n(b, "mod")
    if b == 0:
        raise LispRuntimeError("mod: division by zero")
    return exact(a % b, "mod")


@builtin("rem", 2)
def _rem(a, b):
    a, b = _n(a, "rem"), _n(b, "rem")
    if b == 0:
        raise LispRuntimeError("rem: division by zero")
    if type(a) is not float and type(b) is not float:
        return exact(a - b * int(Fraction(a) / Fraction(b)), "rem")
    if math.isinf(a):
        raise LispRuntimeError("rem: the result is not a finite number")
    return math.fmod(a, b)


@builtin("abs", 1)
def _abs(a):
    return abs(_n(a, "abs"))


@builtin("min", 1, None)
def _min(*args):
    return min(_n(a, "min") for a in args)


@builtin("max", 1, None)
def _max(*args):
    return max(_n(a, "max") for a in args)


@builtin("1+", 1)
def _inc(a):
    return exact(_n(a, "1+") + 1, "1+")


@builtin("1-", 1)
def _dec(a):
    return exact(_n(a, "1-") - 1, "1-")


@builtin("expt", 2)
def _expt(a, b):
    a, b = _n(a, "expt"), _n(b, "expt")
    if type(b) is int and type(a) in (int, Fraction):
        if abs(b) > 256:
            raise LispRuntimeError("expt: exponent is too large")
        if a == 0 and b < 0:
            raise LispRuntimeError("expt: division by zero")
        return exact(Fraction(a) ** b, "expt")
    try:
        result = float(a) ** float(b)
    except OverflowError:
        raise LispRuntimeError("expt: result is too large") from None
    except ZeroDivisionError:
        raise LispRuntimeError("expt: division by zero") from None
    if type(result) is complex:
        raise LispRuntimeError("expt: root of a negative number (complex numbers are not supported)")
    return result


@builtin("sqrt", 1)
def _sqrt(a):
    a = _n(a, "sqrt")
    if a < 0:
        raise LispRuntimeError("sqrt: negative argument (complex numbers are not supported)")
    return math.sqrt(a)


@builtin("float", 1)
def _float(a):
    return float(_n(a, "float"))


@builtin("signum", 1)
def _signum(a):
    a = _n(a, "signum")
    sign = (a > 0) - (a < 0)
    if type(a) is not float:
        return sign
    return float(sign) if a == a else a


# ---------------------------------------------------------------------------
# Numeric comparisons (traced: they are what explanations are made of)
# ---------------------------------------------------------------------------

def _chain(name, op):
    def impl(*args):
        if len(args) == 2:
            a, b = args
            if type(a) in _NUM and type(b) in _NUM:
                return True if op(a, b) else None
        vals = [_n(a, name) for a in args]
        for x, y in zip(vals, vals[1:]):
            if not op(x, y):
                return None
        return True
    impl.__name__ = name
    builtin(name, 1, None, trace=True)(impl)


_chain("=", lambda a, b: a == b)
_chain("<", lambda a, b: a < b)
_chain(">", lambda a, b: a > b)
_chain("<=", lambda a, b: a <= b)
_chain(">=", lambda a, b: a >= b)


@builtin("/=", 1, None, trace=True)
def _neq(*args):
    vals = [a for a in args if _n(a, "/=") == a]        # NaN differs from everything, even itself
    return lisp_bool(len(set(vals)) == len(vals))


for _name, _pred in (("zerop", lambda a: a == 0), ("plusp", lambda a: a > 0), ("minusp", lambda a: a < 0)):
    builtin(_name, 1, trace=True)(lambda a, _p=_pred, _w=_name: lisp_bool(_p(_n(a, _w))))


@builtin("evenp", 1, trace=True)
def _evenp(a):
    if type(a) is not int:
        raise LispRuntimeError(f"evenp: {brief(a)} is not an integer")
    return lisp_bool(a % 2 == 0)


@builtin("oddp", 1, trace=True)
def _oddp(a):
    if type(a) is not int:
        raise LispRuntimeError(f"oddp: {brief(a)} is not an integer")
    return lisp_bool(a % 2 == 1)


# ---------------------------------------------------------------------------
# Type predicates, logic, equality
# ---------------------------------------------------------------------------

builtin("numberp", 1)(lambda x: lisp_bool(type(x) in _NUM))
builtin("integerp", 1)(lambda x: lisp_bool(type(x) is int))
builtin("floatp", 1)(lambda x: lisp_bool(type(x) is float))
builtin("rationalp", 1)(lambda x: lisp_bool(type(x) in (int, Fraction)))
builtin("stringp", 1)(lambda x: lisp_bool(type(x) is str))
builtin("symbolp", 1)(lambda x: lisp_bool(x is None or x is True or type(x) is Symbol))
builtin("keywordp", 1)(lambda x: lisp_bool(type(x) is Symbol and x.name.startswith(":")))
builtin("listp", 1)(lambda x: lisp_bool(x is None or type(x) is tuple))
builtin("consp", 1)(lambda x: lisp_bool(type(x) is tuple))
builtin("atom", 1)(lambda x: lisp_bool(type(x) is not tuple))
builtin("functionp", 1)(lambda x: lisp_bool(type(x) in (Closure, Builtin)))
builtin("not", 1)(lambda x: True if x is None else None)
builtin("null", 1)(lambda x: True if x is None else None)
builtin("identity", 1)(lambda x: x)


def eql(a, b):
    ta = type(a)
    if ta is not type(b):
        return False
    return a == b if ta in (int, float, Fraction, str) else a is b


def equal(ctx, a, b, depth=0):
    if type(a) is tuple and type(b) is tuple:
        return a is b or _same_elements(ctx, equal, a, b, depth)
    return eql(a, b)


def equalp(ctx, a, b, depth=0):
    if type(a) in _NUM and type(b) in _NUM:
        return a == b
    if type(a) is str and type(b) is str:
        return a.lower() == b.lower()
    if type(a) is tuple and type(b) is tuple:
        return a is b or _same_elements(ctx, equalp, a, b, depth)
    return eql(a, b)


def _same_elements(ctx, same, a, b, depth):
    """Compare two lists, paying for every pair: lists that share their parts can stand for
    exponentially many elements."""
    if len(a) != len(b):
        return False
    if depth >= ctx.max_depth:
        raise DepthLimitExceeded(f"lists nested deeper than {ctx.max_depth} levels can't be compared")
    for x, y in zip(a, b):
        ctx.charge(1)
        if not same(ctx, x, y, depth + 1):
            return False
    return True


builtin("eq", 2, trace=True)(lambda a, b: lisp_bool(eql(a, b)))
builtin("eql", 2, trace=True)(lambda a, b: lisp_bool(eql(a, b)))
builtin("equal", 2, ctx=True, trace=True)(lambda ctx, a, b: lisp_bool(equal(ctx, a, b)))
builtin("equalp", 2, ctx=True, trace=True)(lambda ctx, a, b: lisp_bool(equalp(ctx, a, b)))


@builtin("string=", 2, trace=True)
def _string_eq(a, b):
    return lisp_bool(_designator(a, "string=") == _designator(b, "string="))


@builtin("string-equal", 2, trace=True)
def _string_equal(a, b):
    return lisp_bool(_designator(a, "string-equal").lower() == _designator(b, "string-equal").lower())


def _designator(x, who):
    if type(x) is str:
        return x
    if type(x) is Symbol:
        return x.name.lstrip(":")
    raise LispRuntimeError(f"{who}: {brief(x)} is not a string")


# ---------------------------------------------------------------------------
# Lists
# ---------------------------------------------------------------------------

@builtin("cons", 2, ctx=True)
def _cons(ctx, a, b):
    if b is not None and type(b) is not tuple:
        raise LispRuntimeError("cons: the second argument must be a list (dotted pairs are not supported)")
    ctx.alloc(1 + (len(b) if b else 0))
    return (a,) + (b or ())


@builtin("list", 0, None, ctx=True)
def _list(ctx, *args):
    ctx.alloc(len(args))
    return args if args else None


def _car(x, who="car"):
    return as_list(x, who)[0] if x is not None else None


def _cdr(x, who="cdr"):
    rest = as_list(x, who)[1:]
    return rest if rest else None


builtin("car", 1)(_car)
builtin("first", 1)(lambda x: _car(x, "first"))
builtin("cdr", 1)(_cdr)
builtin("rest", 1)(lambda x: _cdr(x, "rest"))


def _nth_of(i, x, who):
    lst = as_list(x, who)
    return lst[i] if i < len(lst) else None


builtin("second", 1)(lambda x: _nth_of(1, x, "second"))
builtin("third", 1)(lambda x: _nth_of(2, x, "third"))
builtin("fourth", 1)(lambda x: _nth_of(3, x, "fourth"))


@builtin("nth", 2)
def _nth(i, x):
    if type(i) is not int or i < 0:
        raise LispRuntimeError(f"nth: {brief(i)} is not a valid index")
    return _nth_of(i, x, "nth")


@builtin("nthcdr", 2)
def _nthcdr(i, x):
    if type(i) is not int or i < 0:
        raise LispRuntimeError(f"nthcdr: {brief(i)} is not a valid index")
    return as_list(x, "nthcdr")[i:] or None


@builtin("last", 1)
def _last(x):
    lst = as_list(x, "last")
    return lst[-1:] or None


@builtin("butlast", 1)
def _butlast(x):
    return as_list(x, "butlast")[:-1] or None


@builtin("length", 1)
def _length(x):
    if type(x) is str:
        return len(x)
    return len(as_list(x, "length"))


@builtin("append", 0, None, ctx=True)
def _append(ctx, *lists):
    parts = [x for x in (as_list(x, "append") for x in lists) if x]
    ctx.alloc(sum(map(len, parts)))         # before building it: the result may not fit in memory
    return parts[0] if len(parts) == 1 else tuple(chain.from_iterable(parts)) or None


@builtin("reverse", 1, ctx=True)
def _reverse(ctx, x):
    if type(x) is str:
        ctx.alloc(len(x))
        return x[::-1]
    lst = as_list(x, "reverse")
    ctx.alloc(len(lst))
    return lst[::-1] or None


def _kwargs(args, nfixed, allowed, who):
    rest = args[nfixed:]
    if len(rest) % 2:
        raise LispRuntimeError(f"{who}: odd number of keyword arguments")
    opts = {}
    for k, v in zip(rest[::2], rest[1::2]):
        if type(k) is not Symbol or k.name not in allowed:
            raise LispRuntimeError(f"{who}: unknown keyword argument {brief(k)}")
        opts[k.name] = v
    return args[:nfixed], opts


def _tester(ctx, opts):
    test, key = opts.get(":test"), opts.get(":key")

    def keyed(x):
        return apply_fn(key, (x,), ctx) if key is not None else x
    if test is None:
        def match(item, x):
            ctx.charge(1)
            return eql(item, keyed(x))
        return match
    return lambda item, x: apply_fn(test, (item, keyed(x)), ctx) is not None


@builtin("member", 2, None, ctx=True, trace=True)
def _member(ctx, *args):
    (item, lst), opts = _kwargs(args, 2, {":test", ":key"}, "member")
    lst = as_list(lst, "member")
    match = _tester(ctx, opts)
    for i, x in enumerate(lst):
        if match(item, x):
            return lst[i:]
    return None


@builtin("assoc", 2, None, ctx=True)
def _assoc(ctx, *args):
    (item, alist), opts = _kwargs(args, 2, {":test"}, "assoc")
    match = _tester(ctx, opts)
    for pair in as_list(alist, "assoc"):
        if pair is not None and match(item, as_list(pair, "assoc")[0]):
            return pair
    return None


@builtin("find", 2, None, ctx=True)
def _find(ctx, *args):
    (item, lst), opts = _kwargs(args, 2, {":test", ":key"}, "find")
    match = _tester(ctx, opts)
    for x in as_list(lst, "find"):
        if match(item, x):
            return x
    return None


@builtin("position", 2, None, ctx=True)
def _position(ctx, *args):
    (item, lst), opts = _kwargs(args, 2, {":test", ":key"}, "position")
    match = _tester(ctx, opts)
    for i, x in enumerate(as_list(lst, "position")):
        if match(item, x):
            return i
    return None


@builtin("count", 2, None, ctx=True)
def _count(ctx, *args):
    (item, lst), opts = _kwargs(args, 2, {":test", ":key"}, "count")
    match = _tester(ctx, opts)
    return sum(1 for x in as_list(lst, "count") if match(item, x))


@builtin("remove", 2, None, ctx=True)
def _remove(ctx, *args):
    (item, lst), opts = _kwargs(args, 2, {":test", ":key"}, "remove")
    match = _tester(ctx, opts)
    out = tuple(x for x in as_list(lst, "remove") if not match(item, x))
    ctx.alloc(len(out))
    return out or None


@builtin("remove-duplicates", 1, None, ctx=True)
def _remove_duplicates(ctx, *args):
    """As in CL: ``:key`` applies to both elements of every comparison, ``:test`` is called as
    (test earlier later), and of two matching elements the earlier one is dropped."""
    (lst,), opts = _kwargs(args, 1, {":test", ":key"}, "remove-duplicates")
    test, key = opts.get(":test"), opts.get(":key")
    items = as_list(lst, "remove-duplicates")
    keys = [apply_fn(key, (x,), ctx) if key is not None else x for x in items]
    if test is None:
        def same(a, b):
            ctx.charge(1)
            return eql(a, b)
    else:
        def same(a, b):
            return apply_fn(test, (a, b), ctx) is not None
    n = len(items)
    out = [items[i] for i in range(n) if not any(same(keys[i], keys[j]) for j in range(i + 1, n))]
    ctx.alloc(len(out))
    return mk_list(out)


# ---------------------------------------------------------------------------
# Higher-order functions
# ---------------------------------------------------------------------------

@builtin("funcall", 1, None, ctx=True)
def _funcall(ctx, f, *args):
    return apply_fn(f, args, ctx)


@builtin("apply", 2, None, ctx=True)
def _apply(ctx, f, *args):
    spread = tuple(args[:-1]) + as_list(args[-1], "apply")
    return apply_fn(f, spread, ctx)


@builtin("mapcar", 2, None, ctx=True)
def _mapcar(ctx, f, *lists):
    seqs = [as_list(x, "mapcar") for x in lists]
    n = min(len(s) for s in seqs)
    ctx.alloc(n)
    if len(seqs) == 1:
        return mk_list(apply_fn(f, (x,), ctx) for x in seqs[0])
    return mk_list(apply_fn(f, tuple(s[i] for s in seqs), ctx) for i in range(n))


def _filter(name, keep_if_true):
    def impl(ctx, *args):
        (f, lst), opts = _kwargs(args, 2, {":key"}, name)
        key = opts.get(":key")
        out = []
        for x in as_list(lst, name):
            probe = apply_fn(key, (x,), ctx) if key is not None else x
            if (apply_fn(f, (probe,), ctx) is not None) == keep_if_true:
                out.append(x)
        ctx.alloc(len(out))
        return mk_list(out)
    impl.__name__ = name
    builtin(name, 2, None, ctx=True)(impl)


_filter("remove-if-not", True)
_filter("remove-if", False)


@builtin("reduce", 2, None, ctx=True)
def _reduce(ctx, *args):
    (f, lst), opts = _kwargs(args, 2, {":initial-value", ":key"}, "reduce")
    items = as_list(lst, "reduce")
    key = opts.get(":key")
    if key is not None:
        items = tuple(apply_fn(key, (x,), ctx) for x in items)
    if ":initial-value" in opts:
        acc = opts[":initial-value"]
    elif items:
        acc, items = items[0], items[1:]
    else:
        return apply_fn(f, (), ctx)
    for x in items:
        acc = apply_fn(f, (acc, x), ctx)
    return acc


@builtin("every", 2, None, ctx=True)
def _every(ctx, f, *lists):
    seqs = [as_list(x, "every") for x in lists]
    for i in range(min(len(s) for s in seqs)):
        if apply_fn(f, tuple(s[i] for s in seqs), ctx) is None:
            return None
    return True


@builtin("some", 2, None, ctx=True)
def _some(ctx, f, *lists):
    seqs = [as_list(x, "some") for x in lists]
    for i in range(min(len(s) for s in seqs)):
        r = apply_fn(f, tuple(s[i] for s in seqs), ctx)
        if r is not None:
            return r
    return None


@builtin("notany", 2, None, ctx=True)
def _notany(ctx, f, *lists):
    return True if _some(ctx, f, *lists) is None else None


@builtin("count-if", 2, ctx=True)
def _count_if(ctx, f, lst):
    return sum(1 for x in as_list(lst, "count-if") if apply_fn(f, (x,), ctx) is not None)


@builtin("find-if", 2, ctx=True)
def _find_if(ctx, f, lst):
    for x in as_list(lst, "find-if"):
        if apply_fn(f, (x,), ctx) is not None:
            return x
    return None


@builtin("sort", 2, None, ctx=True)
def _sort(ctx, *args):
    """Stable. A binary insertion of its own rather than ``sorted``: the calls to the predicate (so the
    steps, and the order a sloppy predicate like ``<=`` gives) must not depend on the Python version."""
    (lst, pred), opts = _kwargs(args, 2, {":key"}, "sort")
    key = opts.get(":key")
    items = as_list(lst, "sort")
    if len(items) > 500:
        raise LispRuntimeError("sort: list is too long to sort inside a rule")
    ctx.alloc(len(items))
    out, keys = [], []
    for x in items:
        k = apply_fn(key, (x,), ctx) if key is not None else x
        lo, hi = 0, len(out)
        while lo < hi:
            mid = (lo + hi) // 2
            if apply_fn(pred, (k, keys[mid]), ctx) is not None:
                hi = mid
            else:
                lo = mid + 1
        out.insert(lo, x)
        keys.insert(lo, k)
    return mk_list(out)


# ---------------------------------------------------------------------------
# Strings
# ---------------------------------------------------------------------------

@builtin("string-downcase", 1)
def _downcase(s):
    return _designator(s, "string-downcase").lower()


@builtin("string-upcase", 1)
def _upcase(s):
    return _designator(s, "string-upcase").upper()


@builtin("string", 1)
def _string(x):
    return _designator(x, "string")


@builtin("search", 2, ctx=True, trace=True)
def _search(ctx, needle, haystack):
    """Index of ``needle`` in ``haystack`` (strings or lists), or nil."""
    if type(needle) is str and type(haystack) is str:
        i = haystack.find(needle)
        return i if i >= 0 else None
    n, h = as_list(needle, "search"), as_list(haystack, "search")
    for i in range(len(h) - len(n) + 1):
        for j, item in enumerate(n):
            ctx.charge(1)
            if not eql(item, h[i + j]):
                break
        else:
            return i
    return None


_STRING = intern("string")


@builtin("concatenate", 1, None, ctx=True)
def _concatenate(ctx, kind, *parts):
    if kind is not _STRING:
        raise LispRuntimeError("concatenate: only 'string is supported")
    parts = [as_string(p, "concatenate") for p in parts]
    ctx.alloc(sum(map(len, parts)))
    return "".join(parts)


@builtin("subseq", 2, 3)
def _subseq(seq, start, end=None):
    if type(start) is not int or (end is not None and type(end) is not int):
        raise LispRuntimeError("subseq: indexes must be integers")
    if type(seq) is str:
        if not 0 <= start <= len(seq) or (end is not None and not start <= end <= len(seq)):
            raise LispRuntimeError("subseq: index out of range")
        return seq[start:end]
    lst = as_list(seq, "subseq")
    if not 0 <= start <= len(lst) or (end is not None and not start <= end <= len(lst)):
        raise LispRuntimeError("subseq: index out of range")
    return lst[start:end] or None


@builtin("string-trim", 2)
def _string_trim(chars, s):
    return as_string(s, "string-trim").strip(as_string(chars, "string-trim"))

