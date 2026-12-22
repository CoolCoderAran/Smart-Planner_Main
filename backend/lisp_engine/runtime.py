"""Runtime objects shared by the compiler and the builtins.

Budgets (per evaluation, enforced by :class:`Ctx`):

* **steps**: one step per function application (builtin or user function), plus one per element a
  builtin compares and one per 8 arguments of ``apply``. The dialect has no looping special
  forms, so every unbounded computation goes through applications.
* **time**: checked every ``CHECK_EVERY`` steps. It is this thread's CPU time: on a busy server the
  wall clock runs on while the rule waits, and harmless rules would be switched off.
* **depth**: user-function nesting (also bounds Python recursion).
* **cells**: list/string/closure allocations, so a rule can't build huge structures.
"""
from fractions import Fraction
from time import thread_time

from .errors import (DepthLimitExceeded, EvalTimeout, LispRuntimeError, MemoryLimitExceeded,
                     StepLimitExceeded)
from .reader import Symbol, brief, intern

MAX_STEPS = 10_000
TIMEOUT_SECONDS = 0.005
MAX_DEPTH = 100
MAX_CELLS = 50_000
CHECK_EVERY = 256
MAX_INT = 2 ** 64          # integer results beyond this are a resource attack, not a schedule


class Ctx:
    """Per-evaluation budget + trace sink. Cheap to create (one per rule evaluation)."""
    __slots__ = ("steps", "check_at", "limit", "deadline", "depth", "max_depth", "cells",
                 "max_cells", "trace", "fns")

    def __init__(self, fns, max_steps=MAX_STEPS, timeout=TIMEOUT_SECONDS, max_depth=MAX_DEPTH,
                 max_cells=MAX_CELLS, trace=None):
        self.steps = 0
        self.limit = max_steps
        self.check_at = CHECK_EVERY if CHECK_EVERY < max_steps else max_steps
        self.deadline = thread_time() + timeout
        self.depth = 0
        self.max_depth = max_depth
        self.cells = 0
        self.max_cells = max_cells
        self.trace = trace
        self.fns = fns

    def checkpoint(self):
        if self.steps > self.limit:
            raise StepLimitExceeded(f"rule exceeded the budget of {self.limit} evaluation steps")
        if thread_time() > self.deadline:
            raise EvalTimeout("rule exceeded its time budget")
        nxt = self.steps + CHECK_EVERY
        self.check_at = nxt if nxt < self.limit else self.limit

    def charge(self, n):
        """Count ``n`` steps for work a builtin does itself, without calling a function."""
        self.steps += n
        if self.steps > self.check_at:
            self.checkpoint()

    def alloc(self, n):
        self.cells += n
        if self.cells > self.max_cells:
            raise MemoryLimitExceeded(f"rule allocated more than {self.max_cells} cells")


class Builtin:
    """A host function exposed to Lisp. ``ctx`` builtins receive the Ctx first; ``trace``
    builtins are recorded for glass-box explanations; ``argtypes`` drive static checks."""
    __slots__ = ("name", "fn", "min", "max", "ctx", "trace", "argtypes", "doc")

    def __init__(self, name, fn, min_args, max_args, ctx=False, trace=False, argtypes=None, doc=""):
        self.name = name
        self.fn = fn
        self.min = min_args
        self.max = max_args
        self.ctx = ctx
        self.trace = trace
        self.argtypes = argtypes
        self.doc = doc

    def lisp_repr(self):
        return f"#<function {self.name}>"


BUILTINS = {}


def builtin(name, min_args, max_args=-1, ctx=False, trace=False, argtypes=None):
    """Register ``fn`` under ``name``. ``max_args=-1`` means "same as min", ``None`` variadic."""
    def deco(fn):
        hi = min_args if max_args == -1 else max_args
        BUILTINS[intern(name)] = Builtin(name, fn, min_args, hi, ctx, trace, argtypes, fn.__doc__ or "")
        return fn
    return deco


class Closure:
    __slots__ = ("name", "nreq", "rest", "body", "env")

    def __init__(self, name, nreq, rest, body, env):
        self.name = name
        self.nreq = nreq
        self.rest = rest
        self.body = body
        self.env = env

    def lisp_repr(self):
        return f"#<function {self.name}>"

    def invoke(self, args, ctx):
        ctx.steps += 1
        if ctx.steps > ctx.check_at:
            ctx.checkpoint()
        n = len(args)
        if self.rest:
            if n < self.nreq:
                raise LispRuntimeError(f"{self.name}: expected at least {self.nreq} arguments, got {n}")
            frame = list(args[:self.nreq])
            extra = list(args[self.nreq:])      # a copy: never the very list given to apply
            ctx.alloc(len(extra))
            frame.append(mk_list(extra))
        else:
            if n != self.nreq:
                raise LispRuntimeError(f"{self.name}: expected {self.nreq} arguments, got {n}")
            frame = list(args)
        frame.append(self.env)
        ctx.depth += 1
        if ctx.depth > ctx.max_depth:
            raise DepthLimitExceeded(f"recursion deeper than {ctx.max_depth} calls")
        try:
            return self.body(frame, ctx)
        finally:
            ctx.depth -= 1


def apply_fn(f, args, ctx):
    """Call a function designator (closure, builtin or symbol) from host code."""
    t = type(f)
    if t is Closure:
        return f.invoke(args, ctx)
    if t is Symbol:
        target = ctx.fns.get(f) if ctx.fns else None
        if target is None:
            target = BUILTINS.get(f)
        if target is None:
            raise LispRuntimeError(f"undefined function {f.name}")
        return apply_fn(target, args, ctx)
    if t is Builtin:
        n = len(args)
        ctx.steps += 1 + (n >> 3)
        if ctx.steps > ctx.check_at:
            ctx.checkpoint()
        if n < f.min or (f.max is not None and n > f.max):
            raise LispRuntimeError(f"{f.name}: wrong number of arguments ({n})")
        return f.fn(ctx, *args) if f.ctx else f.fn(*args)
    raise LispRuntimeError(f"{brief(f)} is not a function")


# ---------------------------------------------------------------------------
# Value helpers used by builtins and domain primitives
# ---------------------------------------------------------------------------

NUMBER_TYPES = (int, float, Fraction)


def lisp_bool(x):
    return True if x else None


def mk_list(items):
    t = tuple(items)
    return t if t else None


def as_list(x, who):
    if x is None:
        return ()
    if type(x) is tuple:
        return x
    raise LispRuntimeError(f"{who}: {brief(x)} is not a list")


def as_number(x, who):
    t = type(x)
    if t is int or t is float or t is Fraction:
        return x
    raise LispRuntimeError(f"{who}: {brief(x)} is not a number")


def as_string(x, who):
    if type(x) is str:
        return x
    raise LispRuntimeError(f"{who}: {brief(x)} is not a string")


def exact(x, who):
    """The result of an arithmetic step, reduced and bounded. Exact numbers would otherwise grow
    without limit (squaring 1/3 sixty times takes minutes) inside a handful of steps."""
    t = type(x)
    if t is Fraction:
        if x.denominator == 1:
            x = x.numerator
        elif x.denominator > MAX_INT or not -MAX_INT <= x.numerator <= MAX_INT:
            raise LispRuntimeError(f"{who}: ratio result is too large")
        else:
            return x
    elif t is not int:
        return x
    if not -MAX_INT <= x <= MAX_INT:
        raise LispRuntimeError(f"{who}: integer result is too large")
    return x
