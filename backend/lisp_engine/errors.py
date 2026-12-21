"""Error hierarchy for the Syllabix Lisp engine.

Every failure a rule can cause is a :class:`LispError`; callers never see a raw Python
exception from rule code. ``code`` is a stable machine-readable tag for the API.
"""


class LispError(Exception):
    code = "LISP_ERROR"


class LispSyntaxError(LispError):
    """The source text is not a well-formed S-expression program."""
    code = "SYNTAX_ERROR"


class LispCompileError(LispError):
    """Well-formed, but not a valid program (unknown function, bad arity, unbound variable...)."""
    code = "COMPILE_ERROR"


class ForbiddenSymbolError(LispCompileError):
    """The program names something the sandbox never allows (eval, open, packages, #. ...)."""
    code = "FORBIDDEN_SYMBOL"


class LispTypeError(LispCompileError):
    """A static type check failed, e.g. ``(slot-hour task)``."""
    code = "TYPE_ERROR"


class LispRuntimeError(LispError):
    """The program failed while running (wrong argument type, division by zero...)."""
    code = "RUNTIME_ERROR"


class BudgetExceeded(LispRuntimeError):
    code = "BUDGET_EXCEEDED"


class StepLimitExceeded(BudgetExceeded):
    code = "STEP_LIMIT"


class EvalTimeout(BudgetExceeded):
    code = "TIMEOUT"


class DepthLimitExceeded(BudgetExceeded):
    code = "DEPTH_LIMIT"


class MemoryLimitExceeded(BudgetExceeded):
    code = "MEMORY_LIMIT"
