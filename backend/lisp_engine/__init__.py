"""Syllabix symbolic engine: a sandboxed, closure-compiled Common Lisp subset for scheduling rules.

Pure Python, no dependencies, no I/O. Typical use::

    from lisp_engine import validate_program
    rule = validate_program('''
      (defrule no-late-math :hard "No math after 7 PM." (task slot)
        (not (and (string-equal (task-course task) "Math")
                  (>= (slot-hour slot) 19.0))))''')
    rule.allows((task, slot, state, prev_task, prefs, now))   # -> bool, sub-millisecond
    rule.explain(values)["message"]   # "Blocked by rule `no-late-math`: ... slot-hour 19.5 >= 19.0"

Supported: defun, defrule, lambda (+ &rest), let, let*, if, cond, case, when, unless, and, or,
progn, setq (locals only), quote, function/#', plus the builtins in builtins.py and the
Syllabix primitives in domain.py.
"""
from .errors import (BudgetExceeded, DepthLimitExceeded, EvalTimeout, ForbiddenSymbolError, LispCompileError,
                     LispError, LispRuntimeError, LispSyntaxError, LispTypeError, MemoryLimitExceeded,
                     StepLimitExceeded)
from .reader import Symbol, intern, pretty, read_all, read_one, to_str
from .runtime import BUILTINS, Ctx
from .compiler import Compiler, Scope
from .domain import Event, Now, Prefs, Slot, State, Task, UserProfile
from .rules import (BACK_TO_BACK_MINUTES, STANDARD_PARAMS, CompiledRule, RuleBinding, clear_caches,
                    compile_cached, compile_program, rule_for, validate_program)


def evaluate(source, max_steps=10_000, timeout=0.005):
    """Evaluate a standalone expression program (helpers + one final expression). For tests,
    docs and the REPL-style API; rules go through validate_program."""
    from .reader import read_all as _read
    from .rules import _DEFUN
    forms = _read(source)
    if not forms:
        return None
    fns, arity = {}, {}
    probe = Compiler(fns, arity)
    defuns = [f for f in forms if type(f) is tuple and f[0] is _DEFUN]
    exprs = [f for f in forms if not (type(f) is tuple and f[0] is _DEFUN)]
    for f in defuns:
        _names, nreq, rest = probe._params(f[2], f)
        arity[f[1]] = (nreq, rest)
    comp = Compiler(fns, arity)
    for f in defuns:
        comp.compile_defun(f)
    body = comp.compile_body(exprs, Scope([], None))
    ctx = Ctx(fns, max_steps=max_steps, timeout=timeout)
    try:
        return body([None], ctx)
    except LispError:
        raise
    except RecursionError:
        raise DepthLimitExceeded("expression recursed too deeply") from None
    except (ArithmeticError, TypeError, ValueError, IndexError, KeyError, AttributeError) as exc:
        raise LispRuntimeError(f"{type(exc).__name__}: {exc}") from None


__all__ = [
    "BudgetExceeded", "DepthLimitExceeded", "EvalTimeout", "ForbiddenSymbolError", "LispCompileError",
    "LispError", "LispRuntimeError", "LispSyntaxError", "LispTypeError", "MemoryLimitExceeded",
    "StepLimitExceeded", "Symbol", "intern", "pretty", "read_all", "read_one", "to_str", "BUILTINS",
    "Ctx", "Event", "Now", "Prefs", "Slot", "State", "Task", "UserProfile", "BACK_TO_BACK_MINUTES", "STANDARD_PARAMS",
    "CompiledRule", "RuleBinding", "clear_caches", "compile_cached", "compile_program", "rule_for",
    "validate_program", "evaluate",
]
