package lisp

import (
	"time"
)

// Budgets of one evaluation. The step limit is the one that matters and is exact; the clock is only a
// safety net. It is much looser than Python's 5 ms because this is wall time: on a small server the
// kernel may pause the whole process for 50 ms, and a harmless rule must survive that.
const (
	MaxSteps     = 10_000
	MaxCallDepth = 100
	MaxCells     = 50_000
	checkEvery   = 256
	TimeLimit    = 250 * time.Millisecond
)

type env struct {
	vals []Value
	up   *env
}

type node func(e *env, m *Machine) Value

type record struct {
	form   *List
	args   []Value
	result Value
}

// Machine runs programs one after the other, each with a fresh budget. Not for concurrent use.
type Machine struct {
	Steps, Cells int             // used by the last evaluation
	Limit        int             // steps; 0 means MaxSteps
	Time         time.Duration   // 0 means TimeLimit
	Done         <-chan struct{} // stops the evaluation when closed

	checkAt, limit int
	deadline       time.Time
	depth          int
	fns            map[Symbol]*Closure
	stack          []Value // arguments of the calls in progress
	tracing        bool
	trace          []record
}

func (m *Machine) start(fns map[Symbol]*Closure, tracing bool) {
	m.limit = m.Limit
	if m.limit == 0 {
		m.limit = MaxSteps
	}
	m.Steps, m.Cells, m.depth = 0, 0, 0
	m.checkAt = min(checkEvery, m.limit)
	m.deadline = time.Time{}
	m.fns, m.stack, m.tracing, m.trace = fns, m.stack[:0], tracing, nil
}

func (m *Machine) charge(n int) {
	m.Steps += n
	if m.Steps > m.checkAt {
		m.checkpoint()
	}
}

func (m *Machine) checkpoint() {
	if m.Steps > m.limit {
		fail(StepLimit, "rule exceeded the budget of %d evaluation steps", m.limit)
	}
	now := time.Now()
	if m.deadline.IsZero() { // most rules end before they ever look at the clock
		limit := m.Time
		if limit == 0 {
			limit = TimeLimit
		}
		m.deadline = now.Add(limit)
	}
	stopped := false
	select {
	case <-m.Done:
		stopped = true
	default:
	}
	if stopped || !now.Before(m.deadline) {
		fail(Timeout, "rule exceeded its time budget")
	}
	m.checkAt = min(m.Steps+checkEvery, m.limit)
}

func (m *Machine) alloc(n int) {
	m.Cells += n
	if m.Cells > MaxCells {
		fail(MemoryLimit, "rule allocated more than %d cells", MaxCells)
	}
}

// Builtin is a host function. args is only valid during the call.
type Builtin struct {
	name     string
	min, max int // max < 0: any number
	traced   bool
	types    []string // static types of the arguments, "" where any will do
	fn       func(m *Machine, args []Value) Value
}

func (b *Builtin) String() string { return "#<function " + b.name + ">" }

// Closure is a function made by lambda or defun.
type Closure struct {
	name string
	nreq int
	rest bool
	body node
	env  *env
}

func (f *Closure) String() string { return "#<function " + f.name + ">" }

func (f *Closure) invoke(m *Machine, args []Value) Value {
	m.charge(1)
	n := len(args)
	if f.rest && n < f.nreq {
		fail(RuntimeError, "%s: expected at least %d arguments, got %d", f.name, f.nreq, n)
	}
	if !f.rest && n != f.nreq {
		fail(RuntimeError, "%s: expected %d arguments, got %d", f.name, f.nreq, n)
	}
	vals := make([]Value, f.nreq, f.nreq+1)
	copy(vals, args)
	if f.rest {
		extra := args[f.nreq:]
		m.alloc(len(extra))
		vals = append(vals, mkList(append([]Value(nil), extra...)))
	}
	m.depth++
	if m.depth > MaxCallDepth {
		fail(DepthLimit, "recursion deeper than %d calls", MaxCallDepth)
	}
	result := f.body(&env{vals, f.env}, m)
	m.depth--
	return result
}

// apply calls a function designator: a closure, a builtin or the name of a function.
func (m *Machine) apply(f Value, args ...Value) Value {
	switch f := f.(type) {
	case *Closure:
		return f.invoke(m, args)
	case Symbol:
		if target := m.fns[f]; target != nil {
			return target.invoke(m, args)
		}
		b := builtins[f]
		if b == nil {
			fail(RuntimeError, "undefined function %s", f)
		}
		return m.applyBuiltin(b, args)
	case *Builtin:
		return m.applyBuiltin(f, args)
	}
	fail(RuntimeError, "%s is not a function", brief(f))
	return nil
}

func (m *Machine) applyBuiltin(b *Builtin, args []Value) Value {
	n := len(args)
	m.charge(1 + n>>3)
	if n < b.min || b.max >= 0 && n > b.max {
		fail(RuntimeError, "%s: wrong number of arguments (%d)", b.name, n)
	}
	return b.fn(m, args)
}

func asBool(x bool) Value {
	if x {
		return true
	}
	return nil
}

func asList(x Value, who string) []Value {
	switch x := x.(type) {
	case nil:
		return nil
	case *List:
		return x.items
	}
	fail(RuntimeError, "%s: %s is not a list", who, brief(x))
	return nil
}

func asString(x Value, who string) string {
	s, ok := x.(string)
	if !ok {
		fail(RuntimeError, "%s: %s is not a string", who, brief(x))
	}
	return s
}
