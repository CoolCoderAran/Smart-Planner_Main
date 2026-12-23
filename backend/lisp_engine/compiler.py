"""Compile S-expressions into nested Python closures ``node(env, ctx) -> value``.

* Variables are resolved at compile time to ``(depth, index)`` lexical addresses; a runtime
  frame is a Python list whose last element is the parent frame.
* Function names are resolved at compile time (Lisp-2: functions and variables live in
  separate namespaces). Unknown functions, wrong builtin arity, unbound variables and
  forbidden symbols are compile errors, so a saved rule can't fail on any of them later.
* Builtin calls are specialised by argument count; each application costs one step.
* There is no path from Lisp to Python: no ``eval``, no attribute access, no imports, no
  global variables, no I/O. The only callables are the registered builtins and closures.
"""
from fractions import Fraction

from .errors import ForbiddenSymbolError, LispCompileError, LispTypeError
from .reader import FUNCTION, QUOTE, Symbol, brief, intern, to_str
from .runtime import BUILTINS, Closure
from . import builtins as _builtins  # noqa: F401  (registers the standard library)
from . import domain as _domain      # noqa: F401  (registers Syllabix primitives)

FORBIDDEN = frozenset(intern(n) for n in (
    "eval", "load", "compile", "compile-file", "open", "close", "with-open-file", "read", "read-line",
    "read-char", "read-from-string", "write", "print", "princ", "prin1", "format", "run-program",
    "shell", "system", "intern", "find-symbol", "symbol-function", "symbol-value", "fdefinition",
    "set", "setf", "defvar", "defparameter", "defconstant", "defmacro", "define-symbol-macro",
    "defclass", "defmethod", "defgeneric", "defstruct", "makunbound", "fmakunbound", "require",
    "provide", "in-package", "defpackage", "quit", "exit", "sleep", "get-universal-time",
    "random", "make-instance", "slot-value", "coerce", "make-array", "make-string", "make-list",
    "make-hash-table", "gethash", "eval-when", "macrolet", "symbol-macrolet", "the", "locally",
    "load-time-value", "unwind-protect", "catch", "throw", "tagbody", "go", "block", "return-from",
    "handler-case", "ignore-errors", "loop", "do", "do*", "dotimes", "dolist", "labels", "flet",
))

S = intern
_IF, _COND, _CASE, _AND, _OR, _WHEN, _UNLESS = S("if"), S("cond"), S("case"), S("and"), S("or"), S("when"), S("unless")
_LET, _LETSTAR, _LAMBDA, _PROGN, _SETQ = S("let"), S("let*"), S("lambda"), S("progn"), S("setq")
_DEFUN, _DEFRULE, _DECLARE, _OTHERWISE, _REST = S("defun"), S("defrule"), S("declare"), S("otherwise"), S("&rest")

SPECIAL_FORMS = frozenset({QUOTE, FUNCTION, _IF, _COND, _CASE, _AND, _OR, _WHEN, _UNLESS, _LET, _LETSTAR,
                           _LAMBDA, _PROGN, _SETQ, _DEFUN, _DEFRULE})


class Scope:
    __slots__ = ("names", "parent", "types")

    def __init__(self, names, parent=None, types=None):
        self.names = names
        self.parent = parent
        self.types = types      # name -> static type tag, for the rule's parameter frame

    def lookup(self, sym):
        depth, scope = 0, self
        while scope is not None:
            names = scope.names
            for i in range(len(names) - 1, -1, -1):
                if names[i] is sym:
                    return depth, i
            depth += 1
            scope = scope.parent
        return None

    def type_of(self, sym):
        scope = self
        while scope is not None:
            if sym in scope.names:
                return scope.types.get(sym) if scope.types else None
            scope = scope.parent
        return None


def _const(value):
    return lambda env, ctx: value


def _var(depth, idx):
    if depth == 0:
        return lambda env, ctx: env[idx]
    if depth == 1:
        return lambda env, ctx: env[-1][idx]
    if depth == 2:
        return lambda env, ctx: env[-1][-1][idx]

    def node(env, ctx):
        for _ in range(depth):
            env = env[-1]
        return env[idx]
    return node


def _err(msg, form=None):
    return LispCompileError(msg + (f" in {to_str(form)[:120]}" if form is not None else ""))


def _proper(form, what):
    if form is None:
        return ()
    if type(form) is not tuple:
        raise _err(f"{what} must be a list", form)
    return form


def _check_name(sym, what):
    if type(sym) is not Symbol or sym.is_keyword:
        raise LispCompileError(f"{what} must be a symbol, got {brief(sym)}")
    if sym in FORBIDDEN:
        raise ForbiddenSymbolError(f"{sym.name} is not allowed")
    return sym


class Compiler:
    """Compiles the forms of one program. ``fns`` is the program's (shared, runtime) function
    table; ``fn_arity`` holds ``name -> (nreq, rest)`` for every defun, collected up front so
    calls can be checked and mutual recursion works."""

    def __init__(self, fns, fn_arity):
        self.fns = fns
        self.fn_arity = fn_arity

    # -- entry points --------------------------------------------------------
    def compile(self, x, scope):
        t = type(x)
        if t is Symbol:
            if x.is_keyword:
                return _const(x)
            if x in FORBIDDEN:
                raise ForbiddenSymbolError(f"{x.name} is not allowed")
            addr = scope.lookup(x) if scope is not None else None
            if addr is None:
                raise LispCompileError(f"unbound variable {x.name}")
            return _var(*addr)
        if t is tuple:
            return self.compile_form(x, scope)
        if x is None or x is True or t in (int, float, str, Fraction):
            return _const(x)
        raise _err(f"cannot compile {brief(x)}")

    def compile_body(self, forms, scope):
        forms = [f for f in forms if not (type(f) is tuple and f[0] is _DECLARE)]
        if not forms:
            return _const(None)
        nodes = [self.compile(f, scope) for f in forms]
        if len(nodes) == 1:
            return nodes[0]
        *init, last = nodes

        def progn(env, ctx):
            for n in init:
                n(env, ctx)
            return last(env, ctx)
        return progn

    # -- forms ---------------------------------------------------------------
    def compile_form(self, form, scope):
        head = form[0]
        args = form[1:]
        if type(head) is Symbol:
            if head in SPECIAL_FORMS:
                return getattr(self, "_sf_" + head.name.replace("*", "_star"))(form, args, scope)
            if head in FORBIDDEN:
                raise ForbiddenSymbolError(f"{head.name} is not allowed")
            if head.is_keyword:
                raise _err(f"illegal function call: {head.name} is a keyword", form)
            if head in self.fn_arity:
                return self._user_call(head, form, args, scope)
            b = BUILTINS.get(head)
            if b is not None:
                return self._builtin_call(b, form, args, scope)
            if scope is not None and scope.lookup(head) is not None:
                raise _err(f"undefined function {head.name} (use funcall to call a function held in a variable)",
                           form)
            raise _err(f"undefined function {head.name}", form)
        if type(head) is tuple and head[0] is _LAMBDA:
            fn = self._sf_lambda(head, head[1:], scope)
            argnodes = [self.compile(a, scope) for a in args]
            return lambda env, ctx: fn(env, ctx).invoke([a(env, ctx) for a in argnodes], ctx)
        raise _err(f"illegal function call (head is {brief(head)})", form)

    def _user_call(self, name, form, args, scope):
        nreq, rest = self.fn_arity[name]
        if len(args) < nreq or (not rest and len(args) != nreq):
            raise _err(f"{name.name} expects {nreq}{'+' if rest else ''} arguments, got {len(args)}", form)
        argnodes = [self.compile(a, scope) for a in args]
        fns = self.fns
        return lambda env, ctx: fns[name].invoke([a(env, ctx) for a in argnodes], ctx)

    def _builtin_call(self, b, form, args, scope):
        n = len(args)
        if n < b.min or (b.max is not None and n > b.max):
            expected = f"{b.min}" if b.max == b.min else f"{b.min}..{b.max if b.max is not None else 'n'}"
            raise _err(f"{b.name} expects {expected} arguments, got {n}", form)
        if b.argtypes and scope is not None:
            self._typecheck(b, args, scope, form)
        nodes = [self.compile(a, scope) for a in args]
        f = b.fn
        if b.trace:
            return _traced(f, b.ctx, nodes, form)
        if b.ctx:
            if n == 1:
                (a,) = nodes

                def node(env, ctx):
                    ctx.steps += 1
                    if ctx.steps > ctx.check_at:
                        ctx.checkpoint()
                    return f(ctx, a(env, ctx))
                return node
            if n == 2:
                a, c = nodes

                def node(env, ctx):
                    ctx.steps += 1
                    if ctx.steps > ctx.check_at:
                        ctx.checkpoint()
                    return f(ctx, a(env, ctx), c(env, ctx))
                return node

            def node(env, ctx):
                ctx.steps += 1
                if ctx.steps > ctx.check_at:
                    ctx.checkpoint()
                return f(ctx, *[x(env, ctx) for x in nodes])
            return node
        if n == 0:
            def node(env, ctx):
                ctx.steps += 1
                if ctx.steps > ctx.check_at:
                    ctx.checkpoint()
                return f()
            return node
        if n == 1:
            (a,) = nodes

            def node(env, ctx):
                ctx.steps += 1
                if ctx.steps > ctx.check_at:
                    ctx.checkpoint()
                return f(a(env, ctx))
            return node
        if n == 2:
            a, c = nodes

            def node(env, ctx):
                ctx.steps += 1
                if ctx.steps > ctx.check_at:
                    ctx.checkpoint()
                return f(a(env, ctx), c(env, ctx))
            return node

        def node(env, ctx):
            ctx.steps += 1
            if ctx.steps > ctx.check_at:
                ctx.checkpoint()
            return f(*[x(env, ctx) for x in nodes])
        return node

    def _typecheck(self, b, args, scope, form):
        for i, (arg, want) in enumerate(zip(args, b.argtypes)):
            if type(arg) is not Symbol:
                if arg is None and not want.endswith("?"):
                    raise LispTypeError(f"({b.name} ...) needs a {want} as argument {i + 1}, not nil")
                continue
            have = scope.type_of(arg)
            if have is None:
                continue
            if have.rstrip("?") != want.rstrip("?"):
                raise LispTypeError(
                    f"({b.name} ...) needs a {want.rstrip('?')} as argument {i + 1}, "
                    f"but {arg.name} is the rule's {have.rstrip('?')}"
                )

    # -- special forms -------------------------------------------------------
    def _sf_quote(self, form, args, scope):
        if len(args) != 1:
            raise _err("quote takes exactly one argument", form)
        return _const(args[0])

    def _sf_function(self, form, args, scope):
        if len(args) != 1:
            raise _err("function takes exactly one argument", form)
        target = args[0]
        if type(target) is tuple and target[0] is _LAMBDA:
            return self._sf_lambda(target, target[1:], scope)
        _check_name(target, "function name")
        if target in self.fn_arity:
            fns = self.fns
            return lambda env, ctx: fns[target]
        b = BUILTINS.get(target)
        if b is None:
            raise _err(f"undefined function {target.name}", form)
        return _const(b)

    def _sf_if(self, form, args, scope):
        if len(args) not in (2, 3):
            raise _err("if takes a test, a then-form and an optional else-form", form)
        test = self.compile(args[0], scope)
        then = self.compile(args[1], scope)
        other = self.compile(args[2], scope) if len(args) == 3 else _const(None)
        return lambda env, ctx: then(env, ctx) if test(env, ctx) is not None else other(env, ctx)

    def _sf_cond(self, form, args, scope):
        clauses = []
        for clause in args:
            clause = _proper(clause, "cond clause")
            if not clause:
                raise _err("empty cond clause", form)
            test = self.compile(clause[0], scope)
            body = self.compile_body(clause[1:], scope) if len(clause) > 1 else None
            clauses.append((test, body))

        def node(env, ctx):
            for test, body in clauses:
                v = test(env, ctx)
                if v is not None:
                    return v if body is None else body(env, ctx)
            return None
        return node

    def _sf_case(self, form, args, scope):
        if not args:
            raise _err("case needs a key form", form)
        from .builtins import eql
        key = self.compile(args[0], scope)
        clauses, default = [], None
        for clause in args[1:]:
            clause = _proper(clause, "case clause")
            if not clause:
                raise _err("empty case clause", form)
            keys, body = clause[0], self.compile_body(clause[1:], scope)
            if keys is True or keys is _OTHERWISE:
                default = body
                continue
            keys = keys if type(keys) is tuple else (keys,)
            clauses.append((keys, body))

        def node(env, ctx):
            k = key(env, ctx)
            for keys, body in clauses:
                for candidate in keys:
                    if eql(candidate, k):
                        return body(env, ctx)
            return default(env, ctx) if default is not None else None
        return node

    def _sf_and(self, form, args, scope):
        nodes = [self.compile(a, scope) for a in args]
        if not nodes:
            return _const(True)

        def node(env, ctx):
            v = True
            for n in nodes:
                v = n(env, ctx)
                if v is None:
                    return None
            return v
        return node

    def _sf_or(self, form, args, scope):
        nodes = [self.compile(a, scope) for a in args]

        def node(env, ctx):
            for n in nodes:
                v = n(env, ctx)
                if v is not None:
                    return v
            return None
        return node

    def _sf_when(self, form, args, scope):
        if not args:
            raise _err("when needs a test", form)
        test, body = self.compile(args[0], scope), self.compile_body(args[1:], scope)
        return lambda env, ctx: body(env, ctx) if test(env, ctx) is not None else None

    def _sf_unless(self, form, args, scope):
        if not args:
            raise _err("unless needs a test", form)
        test, body = self.compile(args[0], scope), self.compile_body(args[1:], scope)
        return lambda env, ctx: body(env, ctx) if test(env, ctx) is None else None

    def _sf_progn(self, form, args, scope):
        return self.compile_body(args, scope)

    def _bindings(self, form, args):
        if not args:
            raise _err("missing binding list", form)
        out = []
        for b in _proper(args[0], "binding list"):
            if type(b) is Symbol:
                out.append((_check_name(b, "variable"), None))
                continue
            b = _proper(b, "binding")
            if len(b) not in (1, 2):
                raise _err("a binding is (name value)", form)
            out.append((_check_name(b[0], "variable"), b[1] if len(b) == 2 else None))
        return out

    def _sf_let(self, form, args, scope):
        bindings = self._bindings(form, args)
        names = [n for n, _ in bindings]
        if len(set(names)) != len(names):
            raise _err("duplicate variable in let", form)
        inits = [self.compile(init, scope) for _, init in bindings]
        body = self.compile_body(args[1:], Scope(names, scope))

        def node(env, ctx):
            frame = [i(env, ctx) for i in inits]
            frame.append(env)
            return body(frame, ctx)
        return node

    def _sf_let_star(self, form, args, scope):
        bindings = self._bindings(form, args)
        inner = Scope([], scope)
        inits = []
        for name, init in bindings:
            inits.append(self.compile(init, inner))
            inner.names.append(name)
        body = self.compile_body(args[1:], inner)
        n = len(inits)

        def node(env, ctx):
            frame = [None] * n
            frame.append(env)
            for i, init in enumerate(inits):
                frame[i] = init(frame, ctx)
            return body(frame, ctx)
        return node

    def _params(self, params, form):
        names, rest = [], False
        items = list(_proper(params, "parameter list"))
        i = 0
        while i < len(items):
            p = items[i]
            if p is _REST:
                if i != len(items) - 2:
                    raise _err("&rest must be followed by exactly one name", form)
                names.append(_check_name(items[i + 1], "parameter"))
                rest = True
                break
            if type(p) is Symbol and p.name.startswith("&"):
                raise _err(f"{p.name} is not supported (only &rest)", form)
            names.append(_check_name(p, "parameter"))
            i += 1
        if len(set(names)) != len(names):
            raise _err("duplicate parameter", form)
        return names, (len(names) - 1 if rest else len(names)), rest

    def _sf_lambda(self, form, args, scope, name="lambda"):
        if not args:
            raise _err("lambda needs a parameter list", form)
        names, nreq, rest = self._params(args[0], form)
        body_forms = args[1:]
        if len(body_forms) > 1 and type(body_forms[0]) is str:
            body_forms = body_forms[1:]
        body = self.compile_body(body_forms, Scope(names, scope))

        def node(env, ctx):
            ctx.alloc(1)
            return Closure(name, nreq, rest, body, env)
        return node

    def _sf_setq(self, form, args, scope):
        if len(args) % 2:
            raise _err("setq needs variable/value pairs", form)
        pairs = []
        for var, value in zip(args[::2], args[1::2]):
            _check_name(var, "setq target")
            addr = scope.lookup(var) if scope is not None else None
            if addr is None:
                raise _err(f"setq: {var.name} is not a local variable (global variables are not allowed)", form)
            if scope.type_of(var) is not None:
                raise _err(f"setq: the rule parameter {var.name} is read-only", form)
            pairs.append((addr, self.compile(value, scope)))

        def node(env, ctx):
            v = None
            for (depth, idx), value in pairs:
                v = value(env, ctx)
                frame = env
                for _ in range(depth):
                    frame = frame[-1]
                frame[idx] = v
            return v
        return node

    def _sf_defun(self, form, args, scope):
        raise _err("defun is only allowed at the top level of a rule program", form)

    def _sf_defrule(self, form, args, scope):
        raise _err("defrule is only allowed at the top level of a rule program", form)

    def compile_defun(self, form):
        """Compile a top-level (defun name (params) body...) into a Closure in ``self.fns``."""
        name = form[1]
        names, nreq, rest = self._params(form[2], form)
        body_forms = form[3:]
        if len(body_forms) > 1 and type(body_forms[0]) is str:
            body_forms = body_forms[1:]
        body = self.compile_body(body_forms, Scope(names, None))
        self.fns[name] = Closure(name.name, nreq, rest, body, None)


def _traced(f, wants_ctx, nodes, form):
    """A call whose (form, args, result) is recorded when ``ctx.trace`` is a list. Costs one
    attribute check when not tracing."""
    if not wants_ctx and len(nodes) == 2:
        a, c = nodes

        def node(env, ctx):
            ctx.steps += 1
            if ctx.steps > ctx.check_at:
                ctx.checkpoint()
            x = a(env, ctx)
            y = c(env, ctx)
            r = f(x, y)
            if ctx.trace is not None:
                ctx.trace.append((form, (x, y), r))
            return r
        return node
    if not wants_ctx and len(nodes) == 1:
        (a,) = nodes

        def node(env, ctx):
            ctx.steps += 1
            if ctx.steps > ctx.check_at:
                ctx.checkpoint()
            x = a(env, ctx)
            r = f(x)
            if ctx.trace is not None:
                ctx.trace.append((form, (x,), r))
            return r
        return node

    def node(env, ctx):
        ctx.steps += 1
        if ctx.steps > ctx.check_at:
            ctx.checkpoint()
        vals = [x(env, ctx) for x in nodes]
        r = f(ctx, *vals) if wants_ctx else f(*vals)
        if ctx.trace is not None:
            ctx.trace.append((form, tuple(vals), r))
        return r
    return node
