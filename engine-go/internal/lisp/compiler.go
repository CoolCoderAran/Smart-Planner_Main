package lisp

import (
	"fmt"
	"slices"
	"strings"

	"syllabix/engine/internal/py"
)

// The compiler turns forms into nested Go closures. Variables become (depth, index) addresses,
// function names are resolved, and unknown names, wrong argument counts, forbidden symbols and wrong
// parameter types are errors here, so a saved rule can't fail on them later.

const (
	symQuote     = Symbol("quote")
	symFunction  = Symbol("function")
	symIf        = Symbol("if")
	symCond      = Symbol("cond")
	symCase      = Symbol("case")
	symAnd       = Symbol("and")
	symOr        = Symbol("or")
	symWhen      = Symbol("when")
	symUnless    = Symbol("unless")
	symLet       = Symbol("let")
	symLetStar   = Symbol("let*")
	symLambda    = Symbol("lambda")
	symProgn     = Symbol("progn")
	symSetq      = Symbol("setq")
	symDefun     = Symbol("defun")
	symDefrule   = Symbol("defrule")
	symDeclare   = Symbol("declare")
	symOtherwise = Symbol("otherwise")
	symRest      = Symbol("&rest")
)

type special func(c compiler, form *List, args []Value, sc *scope) node

var specialForms map[Symbol]special

func init() {
	specialForms = map[Symbol]special{
		symQuote: compiler.quote, symFunction: compiler.function, symIf: compiler.ifForm, symCond: compiler.cond,
		symCase: compiler.caseForm, symAnd: compiler.and, symOr: compiler.or, symWhen: compiler.when,
		symUnless: compiler.unless, symLet: compiler.let, symLetStar: compiler.letStar, symLambda: compiler.lambda,
		symProgn: compiler.progn, symSetq: compiler.setq,
		symDefun: func(_ compiler, form *List, _ []Value, _ *scope) node {
			bad(form, "defun is only allowed at the top level of a rule program")
			return nil
		},
		symDefrule: func(_ compiler, form *List, _ []Value, _ *scope) node {
			bad(form, "defrule is only allowed at the top level of a rule program")
			return nil
		},
	}
}

// Common Lisp operators the sandbox never offers, refused with a clearer error than "undefined function".
var forbidden = func() map[Symbol]bool {
	out := map[Symbol]bool{}
	for _, name := range strings.Fields(`
		eval load compile compile-file open close with-open-file read read-line read-char read-from-string write print
		princ prin1 format run-program shell system intern find-symbol symbol-function symbol-value fdefinition set setf
		defvar defparameter defconstant defmacro define-symbol-macro defclass defmethod defgeneric defstruct makunbound
		fmakunbound require provide in-package defpackage quit exit sleep get-universal-time random make-instance
		slot-value coerce make-array make-string make-list make-hash-table gethash eval-when macrolet symbol-macrolet the
		locally load-time-value unwind-protect catch throw tagbody go block return-from handler-case ignore-errors loop do
		do* dotimes dolist labels flet`) {
		out[Symbol(name)] = true
	}
	return out
}()

type scope struct {
	names  []Symbol
	parent *scope
	types  map[Symbol]string // of the rule's parameters
}

func (s *scope) lookup(name Symbol) (depth, index int, ok bool) {
	for ; s != nil; s = s.parent {
		for i := len(s.names) - 1; i >= 0; i-- {
			if s.names[i] == name {
				return depth, i, true
			}
		}
		depth++
	}
	return 0, 0, false
}

func (s *scope) typeOf(name Symbol) string {
	for ; s != nil; s = s.parent {
		if slices.Contains(s.names, name) {
			return s.types[name]
		}
	}
	return ""
}

func constant(v Value) node { return func(*env, *Machine) Value { return v } }

func variable(depth, index int) node {
	switch depth {
	case 0:
		return func(e *env, _ *Machine) Value { return e.vals[index] }
	case 1:
		return func(e *env, _ *Machine) Value { return e.up.vals[index] }
	}
	return func(e *env, _ *Machine) Value {
		for range depth {
			e = e.up
		}
		return e.vals[index]
	}
}

func bad(form Value, format string, args ...any) {
	fail(CompileError, "%s in %s", fmt.Sprintf(format, args...), py.Head(Print(form, unlimited), 120))
}

func proper(form Value, what string) []Value {
	switch form := form.(type) {
	case nil:
		return nil
	case *List:
		return form.items
	}
	bad(form, "%s must be a list", what)
	return nil
}

func checkName(x Value, what string) Symbol {
	name, ok := x.(Symbol)
	if !ok || name.keyword() {
		fail(CompileError, "%s must be a symbol, got %s", what, brief(x))
	}
	notForbidden(name)
	return name
}

func notForbidden(name Symbol) {
	if forbidden[name] {
		fail(ForbiddenSymbol, "%s is not allowed", name)
	}
}

func headIs(form Value, name Symbol) bool {
	l, ok := form.(*List)
	return ok && l.items[0] == Value(name)
}

// compiler compiles the forms of one program. fns holds its defuns; they are all there, still without
// a body, before the first one is compiled, so calls can be checked and functions can call each other.
type compiler struct{ fns map[Symbol]*Closure }

func (c compiler) compile(x Value, sc *scope) node {
	switch x := x.(type) {
	case Symbol:
		if x.keyword() {
			return constant(x)
		}
		notForbidden(x)
		depth, index, ok := sc.lookup(x)
		if !ok {
			fail(CompileError, "unbound variable %s", x)
		}
		return variable(depth, index)
	case *List:
		return c.form(x, sc)
	}
	return constant(x)
}

func (c compiler) compileAll(forms []Value, sc *scope) []node {
	nodes := make([]node, len(forms))
	for i, f := range forms {
		nodes[i] = c.compile(f, sc)
	}
	return nodes
}

func (c compiler) body(forms []Value, sc *scope) node {
	var kept []Value
	for _, f := range forms {
		if !headIs(f, symDeclare) {
			kept = append(kept, f)
		}
	}
	nodes := c.compileAll(kept, sc)
	switch len(nodes) {
	case 0:
		return constant(nil)
	case 1:
		return nodes[0]
	}
	last := nodes[len(nodes)-1]
	nodes = nodes[:len(nodes)-1]
	return func(e *env, m *Machine) Value {
		for _, n := range nodes {
			n(e, m)
		}
		return last(e, m)
	}
}

func (c compiler) form(form *List, sc *scope) node {
	args := form.items[1:]
	if headIs(form.items[0], symLambda) {
		head := form.items[0].(*List)
		fn, nodes := c.lambda(head, head.items[1:], sc), c.compileAll(args, sc)
		return func(e *env, m *Machine) Value { return m.call(e, nodes, fn(e, m).(*Closure).invoke) }
	}
	head, ok := form.items[0].(Symbol)
	if !ok {
		bad(form, "illegal function call (head is %s)", brief(form.items[0]))
	}
	if compileSpecial := specialForms[head]; compileSpecial != nil {
		return compileSpecial(c, form, args, sc)
	}
	notForbidden(head)
	if head.keyword() {
		bad(form, "illegal function call: %s is a keyword", head)
	}
	if f := c.fns[head]; f != nil {
		return c.userCall(f, form, args, sc)
	}
	if b := builtins[head]; b != nil {
		return c.builtinCall(b, form, args, sc)
	}
	if _, _, ok := sc.lookup(head); ok {
		bad(form, "undefined function %s (use funcall to call a function held in a variable)", head)
	}
	bad(form, "undefined function %s", head)
	return nil
}

// call evaluates the arguments and passes them on. They live on the machine's stack until fn returns.
func (m *Machine) call(e *env, nodes []node, fn func(*Machine, []Value) Value) Value {
	base := len(m.stack)
	for _, n := range nodes {
		v := n(e, m)
		m.stack = append(m.stack, v)
	}
	result := fn(m, m.stack[base:len(m.stack):len(m.stack)])
	m.stack = m.stack[:base]
	return result
}

func (c compiler) userCall(f *Closure, form *List, args []Value, sc *scope) node {
	if len(args) < f.nreq || !f.rest && len(args) != f.nreq {
		plus := ""
		if f.rest {
			plus = "+"
		}
		bad(form, "%s expects %d%s arguments, got %d", f.name, f.nreq, plus, len(args))
	}
	nodes, invoke := c.compileAll(args, sc), f.invoke
	return func(e *env, m *Machine) Value { return m.call(e, nodes, invoke) }
}

func (c compiler) builtinCall(b *Builtin, form *List, args []Value, sc *scope) node {
	n := len(args)
	if n < b.min || b.max >= 0 && n > b.max {
		expected := fmt.Sprint(b.min)
		if b.max < 0 {
			expected += "..n"
		} else if b.max != b.min {
			expected += fmt.Sprintf("..%d", b.max)
		}
		bad(form, "%s expects %s arguments, got %d", b.name, expected, n)
	}
	typecheck(b, args, sc)
	nodes := c.compileAll(args, sc)
	if !b.traced {
		return func(e *env, m *Machine) Value {
			m.charge(1)
			return m.call(e, nodes, b.fn)
		}
	}
	return func(e *env, m *Machine) Value {
		m.charge(1)
		return m.call(e, nodes, func(m *Machine, args []Value) Value {
			result := b.fn(m, args)
			if m.tracing {
				m.trace = append(m.trace, record{form, slices.Clone(args), result})
			}
			return result
		})
	}
}

func typecheck(b *Builtin, args []Value, sc *scope) {
	for i, want := range b.types[:min(len(args), len(b.types))] {
		name, ok := args[i].(Symbol)
		if !ok {
			if args[i] == nil && !strings.HasSuffix(want, "?") {
				fail(TypeError, "(%s ...) needs a %s as argument %d, not nil", b.name, want, i+1)
			}
			continue
		}
		want, have := strings.TrimSuffix(want, "?"), strings.TrimSuffix(sc.typeOf(name), "?")
		if have != "" && have != want {
			fail(TypeError, "(%s ...) needs a %s as argument %d, but %s is the rule's %s", b.name, want, i+1, name, have)
		}
	}
}

// ---- special forms

func (c compiler) quote(form *List, args []Value, _ *scope) node {
	if len(args) != 1 {
		bad(form, "quote takes exactly one argument")
	}
	return constant(args[0])
}

func (c compiler) function(form *List, args []Value, sc *scope) node {
	if len(args) != 1 {
		bad(form, "function takes exactly one argument")
	}
	if headIs(args[0], symLambda) {
		target := args[0].(*List)
		return c.lambda(target, target.items[1:], sc)
	}
	name := checkName(args[0], "function name")
	if f := c.fns[name]; f != nil {
		return constant(f)
	}
	b := builtins[name]
	if b == nil {
		bad(form, "undefined function %s", name)
	}
	return constant(b)
}

func (c compiler) ifForm(form *List, args []Value, sc *scope) node {
	if len(args) != 2 && len(args) != 3 {
		bad(form, "if takes a test, a then-form and an optional else-form")
	}
	nodes := append(c.compileAll(args, sc), constant(nil))
	test, then, other := nodes[0], nodes[1], nodes[2]
	return func(e *env, m *Machine) Value {
		if test(e, m) != nil {
			return then(e, m)
		}
		return other(e, m)
	}
}

func (c compiler) cond(form *List, args []Value, sc *scope) node {
	type clause struct{ test, body node }
	var clauses []clause
	for _, a := range args {
		items := proper(a, "cond clause")
		if len(items) == 0 {
			bad(form, "empty cond clause")
		}
		cl := clause{test: c.compile(items[0], sc)}
		if len(items) > 1 {
			cl.body = c.body(items[1:], sc)
		}
		clauses = append(clauses, cl)
	}
	return func(e *env, m *Machine) Value {
		for _, cl := range clauses {
			if v := cl.test(e, m); v != nil {
				if cl.body == nil {
					return v
				}
				return cl.body(e, m)
			}
		}
		return nil
	}
}

func (c compiler) caseForm(form *List, args []Value, sc *scope) node {
	if len(args) == 0 {
		bad(form, "case needs a key form")
	}
	type clause struct {
		keys []Value
		body node
	}
	key := c.compile(args[0], sc)
	var clauses []clause
	other := constant(nil)
	for _, a := range args[1:] {
		items := proper(a, "case clause")
		if len(items) == 0 {
			bad(form, "empty case clause")
		}
		body := c.body(items[1:], sc)
		switch keys := items[0].(type) {
		case *List:
			clauses = append(clauses, clause{keys.items, body})
		default:
			if keys == Value(true) || keys == Value(symOtherwise) {
				other = body
			} else {
				clauses = append(clauses, clause{items[:1], body})
			}
		}
	}
	return func(e *env, m *Machine) Value {
		k := key(e, m)
		for _, cl := range clauses {
			for _, candidate := range cl.keys {
				if eql(candidate, k) {
					return cl.body(e, m)
				}
			}
		}
		return other(e, m)
	}
}

func (c compiler) and(_ *List, args []Value, sc *scope) node {
	nodes := c.compileAll(args, sc)
	return func(e *env, m *Machine) Value {
		var v Value = true
		for _, n := range nodes {
			if v = n(e, m); v == nil {
				return nil
			}
		}
		return v
	}
}

func (c compiler) or(_ *List, args []Value, sc *scope) node {
	nodes := c.compileAll(args, sc)
	return func(e *env, m *Machine) Value {
		for _, n := range nodes {
			if v := n(e, m); v != nil {
				return v
			}
		}
		return nil
	}
}

func (c compiler) when(form *List, args []Value, sc *scope) node {
	if len(args) == 0 {
		bad(form, "when needs a test")
	}
	test, body := c.compile(args[0], sc), c.body(args[1:], sc)
	return func(e *env, m *Machine) Value {
		if test(e, m) != nil {
			return body(e, m)
		}
		return nil
	}
}

func (c compiler) unless(form *List, args []Value, sc *scope) node {
	if len(args) == 0 {
		bad(form, "unless needs a test")
	}
	test, body := c.compile(args[0], sc), c.body(args[1:], sc)
	return func(e *env, m *Machine) Value {
		if test(e, m) == nil {
			return body(e, m)
		}
		return nil
	}
}

func (c compiler) progn(_ *List, args []Value, sc *scope) node { return c.body(args, sc) }

func bindings(form *List, args []Value) (names []Symbol, inits []Value) {
	if len(args) == 0 {
		bad(form, "missing binding list")
	}
	for _, b := range proper(args[0], "binding list") {
		if _, ok := b.(Symbol); ok {
			names, inits = append(names, checkName(b, "variable")), append(inits, nil)
			continue
		}
		pair := proper(b, "binding")
		if len(pair) != 1 && len(pair) != 2 {
			bad(form, "a binding is (name value)")
		}
		var init Value
		if len(pair) == 2 {
			init = pair[1]
		}
		names, inits = append(names, checkName(pair[0], "variable")), append(inits, init)
	}
	return names, inits
}

func duplicates(names []Symbol) bool {
	seen := map[Symbol]bool{}
	for _, n := range names {
		if seen[n] {
			return true
		}
		seen[n] = true
	}
	return false
}

func (c compiler) let(form *List, args []Value, sc *scope) node {
	names, values := bindings(form, args)
	if duplicates(names) {
		bad(form, "duplicate variable in let")
	}
	inits, body := c.compileAll(values, sc), c.body(args[1:], &scope{names: names, parent: sc})
	return func(e *env, m *Machine) Value {
		vals := make([]Value, len(inits))
		for i, init := range inits {
			vals[i] = init(e, m)
		}
		return body(&env{vals, e}, m)
	}
}

func (c compiler) letStar(form *List, args []Value, sc *scope) node {
	names, values := bindings(form, args)
	inner := &scope{parent: sc}
	inits := make([]node, len(values))
	for i, v := range values {
		inits[i] = c.compile(v, inner)
		inner.names = append(inner.names, names[i])
	}
	body := c.body(args[1:], inner)
	return func(e *env, m *Machine) Value {
		frame := &env{make([]Value, len(inits)), e}
		for i, init := range inits {
			frame.vals[i] = init(frame, m)
		}
		return body(frame, m)
	}
}

func parameters(params Value, form *List) (names []Symbol, nreq int, rest bool) {
	items := proper(params, "parameter list")
	for i, p := range items {
		if p == Value(symRest) {
			if i != len(items)-2 {
				bad(form, "&rest must be followed by exactly one name")
			}
			names, rest = append(names, checkName(items[i+1], "parameter")), true
			break
		}
		if s, ok := p.(Symbol); ok && s[0] == '&' {
			bad(form, "%s is not supported (only &rest)", s)
		}
		names = append(names, checkName(p, "parameter"))
	}
	if duplicates(names) {
		bad(form, "duplicate parameter")
	}
	nreq = len(names)
	if rest {
		nreq--
	}
	return names, nreq, rest
}

func (c compiler) functionBody(forms []Value, names []Symbol, sc *scope) node {
	if len(forms) > 1 {
		if _, doc := forms[0].(string); doc {
			forms = forms[1:]
		}
	}
	return c.body(forms, &scope{names: names, parent: sc})
}

func (c compiler) lambda(form *List, args []Value, sc *scope) node {
	if len(args) == 0 {
		bad(form, "lambda needs a parameter list")
	}
	names, nreq, rest := parameters(args[0], form)
	body := c.functionBody(args[1:], names, sc)
	return func(e *env, m *Machine) Value {
		m.alloc(1)
		return &Closure{"lambda", nreq, rest, body, e}
	}
}

func (c compiler) setq(form *List, args []Value, sc *scope) node {
	if len(args)%2 != 0 {
		bad(form, "setq needs variable/value pairs")
	}
	type assignment struct {
		depth, index int
		value        node
	}
	var pairs []assignment
	for i := 0; i < len(args); i += 2 {
		name := checkName(args[i], "setq target")
		depth, index, ok := sc.lookup(name)
		if !ok {
			bad(form, "setq: %s is not a local variable (global variables are not allowed)", name)
		}
		if sc.typeOf(name) != "" {
			bad(form, "setq: the rule parameter %s is read-only", name)
		}
		pairs = append(pairs, assignment{depth, index, c.compile(args[i+1], sc)})
	}
	return func(e *env, m *Machine) Value {
		var v Value
		for _, p := range pairs {
			v = p.value(e, m)
			frame := e
			for range p.depth {
				frame = frame.up
			}
			frame.vals[p.index] = v
		}
		return v
	}
}

// defuns checks the (defun name (params) body...) forms and compiles them.
func (c compiler) defuns(forms []*List) {
	params := make([][]Symbol, len(forms))
	for i, form := range forms {
		if len(form.items) < 3 {
			fail(CompileError, "defun needs a name, a parameter list and a body")
		}
		name := checkName(form.items[1], "function name")
		if builtins[name] != nil || specialForms[name] != nil || slices.Contains(standardParams, string(name)) {
			fail(CompileError, "defun %s: redefining a built-in is not allowed", name)
		}
		if c.fns[name] != nil {
			fail(CompileError, "defun %s is defined twice", name)
		}
		names, nreq, rest := parameters(form.items[2], form)
		params[i], c.fns[name] = names, &Closure{string(name), nreq, rest, nil, nil}
	}
	for i, form := range forms {
		c.fns[form.items[1].(Symbol)].body = c.functionBody(form.items[3:], params[i], nil)
	}
}
