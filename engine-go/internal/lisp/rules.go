package lisp

import (
	"crypto/sha256"
	"fmt"
	"math"
	"slices"
	"strings"
	"sync"

	"syllabix/engine/internal/py"
)

// EngineVersion must match rules.ENGINE_VERSION in the Python engine.
const EngineVersion = "1"

const softCap = 1000 // a soft rule can move the score by at most this much

var standardParams = []string{"task", "slot", "state", "prev-task", "prefs", "now", "user-profile"}

var paramTypes = map[string]string{
	"task": "task", "slot": "slot", "state": "state", "prev-task": "task?", "prefs": "prefs", "now": "now", "user-profile": "profile",
}

// Rule is a compiled (defun ...)* (defrule ...) program. It is immutable and safe for concurrent use.
type Rule struct {
	Name      string   `json:"name"`
	Kind      string   `json:"kind"` // "hard" (nil forbids the slot) or "soft" (returns a score)
	Doc       string   `json:"doc"`
	Params    []string `json:"params"`
	UsesState bool     `json:"uses_state"`
	UsesPrev  bool     `json:"-"`

	params []int // positions in Inputs
	body   node
	fns    map[Symbol]*Closure
	forms  []Value
}

// Inputs holds what the parameters of a rule are bound to, in the order of standardParams.
type Inputs [7]Value

func NewInputs(task *Task, slot *Slot, state *State, prev *Task, prefs *Prefs, now *Now, profile *Profile) *Inputs {
	in := &Inputs{nil, slot, state, nil, prefs, now, profile}
	in.Set(task, prev)
	return in
}

// Set changes the task and the one scheduled right before it (nil when there is none).
func (in *Inputs) Set(task, prev *Task) {
	in[0], in[3] = task, nil
	if prev != nil {
		in[3] = prev
	}
}

// Compile reads and compiles a rule program. The error is always an *Error.
func Compile(source string) (rule *Rule, err error) {
	defer catch(&err)
	return compileProgram(source), nil
}

var cache = struct {
	sync.Mutex
	rules map[[32]byte]*Rule
}{rules: map[[32]byte]*Rule{}}

const cacheSize = 1024

// CompileCached is Compile for the rules that come with every request.
func CompileCached(source string) (*Rule, error) {
	key := sha256.Sum256([]byte(source))
	cache.Lock()
	rule := cache.rules[key]
	cache.Unlock()
	if rule != nil {
		return rule, nil
	}
	rule, err := Compile(source)
	if err != nil {
		return nil, err
	}
	cache.Lock()
	defer cache.Unlock()
	if len(cache.rules) >= cacheSize {
		clear(cache.rules)
	}
	cache.rules[key] = rule
	return rule, nil
}

func compileProgram(source string) *Rule {
	forms := readAll(source)
	if len(forms) == 0 {
		fail(CompileError, "the program is empty")
	}
	var defuns, rules []*List
	for _, f := range forms {
		switch {
		case headIs(f, symDefun):
			defuns = append(defuns, f.(*List))
		case headIs(f, symDefrule):
			rules = append(rules, f.(*List))
		default:
			if l, ok := f.(*List); ok {
				if head, ok := l.items[0].(Symbol); ok {
					notForbidden(head)
				}
			}
			fail(CompileError, "top-level forms must be (defun ...) or (defrule ...), got %s", py.Head(Print(f, unlimited), 80))
		}
	}
	if len(rules) != 1 {
		fail(CompileError, "a rule program must contain exactly one defrule (found %d)", len(rules))
	}
	c := compiler{map[Symbol]*Closure{}}
	c.defuns(defuns)

	items := rules[0].items
	if len(items) < 5 {
		fail(CompileError, `defrule syntax: (defrule name :hard|:soft ["doc"] (params...) body...)`)
	}
	name, ok := items[1].(Symbol)
	if !ok || !ruleName(string(name)) {
		fail(CompileError, "rule name must be a kebab-case symbol like no-late-math, got %s", brief(items[1]))
	}
	kind, _ := items[2].(Symbol)
	if kind != ":hard" && kind != ":soft" {
		fail(CompileError, "rule kind must be :hard or :soft, got %s", brief(items[2]))
	}
	r := &Rule{Name: string(name), Kind: string(kind[1:]), Params: []string{}, fns: c.fns, forms: forms}
	rest := items[3:]
	if doc, ok := rest[0].(string); ok {
		r.Doc, rest = py.Head(doc, 300), rest[1:]
	}
	if len(rest) < 2 {
		fail(CompileError, "defrule needs a parameter list and a body")
	}
	params, isList := rest[0].(*List)
	if !isList && rest[0] != nil {
		fail(CompileError, "defrule parameter list must be a list like (task slot)")
	}
	sc := &scope{types: map[Symbol]string{}}
	if isList {
		for _, p := range params.items {
			s, _ := p.(Symbol)
			i := slices.Index(standardParams, string(s))
			if i < 0 {
				fail(CompileError, "unknown rule parameter %s; use any of: %s", brief(p), strings.Join(standardParams, ", "))
			}
			if slices.Contains(r.Params, string(s)) {
				fail(CompileError, "duplicate rule parameter %s", s)
			}
			r.Params, r.params = append(r.Params, string(s)), append(r.params, i)
			sc.names, sc.types[s] = append(sc.names, s), paramTypes[string(s)]
		}
	}
	r.UsesState, r.UsesPrev = slices.Contains(r.Params, "state"), slices.Contains(r.Params, "prev-task")
	last := rest[len(rest)-1]
	if r.Kind == "soft" {
		_, text := last.(string)
		s, symbol := last.(Symbol)
		if text || last == Value(true) || symbol && s.keyword() {
			fail(TypeError, "soft rule %s must return a number, not %s", name, brief(last))
		}
	}
	r.body = c.body(rest[1:], sc)
	return r
}

// ruleName matches ^[a-z][a-z0-9-]{0,62}$.
func ruleName(s string) bool {
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !(c >= 'a' && c <= 'z' || i > 0 && (c >= '0' && c <= '9' || c == '-')) {
			return false
		}
	}
	return len(s) >= 1 && len(s) <= 63
}

// Canonical is the compiled program, pretty-printed.
func (r *Rule) Canonical() string {
	out := make([]string, len(r.forms))
	for i, f := range r.forms {
		out[i] = pretty(f, 0)
	}
	return strings.Join(out, "\n")
}

func (m *Machine) run(r *Rule, in *Inputs, tracing bool) Value {
	vals := make([]Value, len(r.params))
	for i, p := range r.params {
		vals[i] = in[p]
	}
	m.start(r.fns, tracing)
	return r.body(&env{vals: vals}, m)
}

// Allows tells whether a hard rule accepts the slot.
func (m *Machine) Allows(r *Rule, in *Inputs) (ok bool, err error) {
	defer catch(&err)
	return m.run(r, in, false) != nil, nil
}

// Score is a soft rule's score for the slot.
func (m *Machine) Score(r *Rule, in *Inputs) (delta float64, err error) {
	defer catch(&err)
	return r.delta(m.run(r, in, false)), nil
}

func (r *Rule) delta(v Value) float64 {
	if v == nil {
		return 0
	}
	if !isNumber(v) {
		fail(RuntimeError, "soft rule %s must return a number or nil, got %s", r.Name, brief(v))
	}
	x := toFloat(v)
	if math.IsNaN(x) {
		fail(RuntimeError, "soft rule %s returned NaN", r.Name)
	}
	return max(-softCap, min(softCap, x))
}

// Explanation is a verdict with the comparisons it rests on.
type Explanation struct {
	Allowed  bool // hard rules
	Delta    float64
	Message  string
	Evidence []string
}

// Explain runs the rule again and records its comparisons.
func (m *Machine) Explain(r *Rule, in *Inputs) (out Explanation, err error) {
	defer catch(&err)
	result := m.run(r, in, true)
	out.Evidence = evidence(m.trace)
	detail := strings.Join(out.Evidence, "; ")
	switch {
	case r.Kind == "soft":
		out.Delta = r.delta(result)
		out.Message = "Rule `" + r.Name + "` " + py.PlusG(out.Delta)
	case result == nil:
		out.Message = "Blocked by rule `" + r.Name + "`"
		if detail == "" && r.Doc != "" {
			out.Message += " (" + r.Doc + ")"
		}
	default:
		out.Allowed = true
		out.Message = "Allowed by rule `" + r.Name + "`"
	}
	if detail != "" {
		out.Message += ": " + detail
	}
	return out, nil
}

var infix = map[Symbol]string{
	"=": "=", "/=": "/=", "<": "<", ">": ">", "<=": "<=", ">=": ">=", "eq": "=", "eql": "=", "equal": "=", "equalp": "=",
	"string=": "=", "string-equal": "=",
}

func label(form, value Value) string {
	v := Print(value, 40)
	switch f := form.(type) {
	case Symbol:
		if f.keyword() {
			return v
		}
		return string(f) + " " + v
	case *List:
		if headIs(f, symQuote) {
			return v
		}
		if !slices.ContainsFunc(f.items, func(x Value) bool { _, ok := x.(Symbol); return !ok }) {
			return string(f.items[0].(Symbol)) + " " + v // an accessor: "slot-hour 19.5"
		}
		return Print(f, 36) + " = " + v
	}
	return v
}

func (r record) String() string {
	op, args := r.form.items[0].(Symbol), r.args
	labels := make([]string, len(args))
	for i, a := range args {
		labels[i] = label(r.form.items[i+1], a)
	}
	var text string
	switch {
	case infix[op] != "" && len(args) >= 2:
		text = strings.Join(labels, " "+infix[op]+" ")
	case op == "search" && len(args) == 2:
		text = labels[0] + " found in " + labels[1]
	case op == "member" && len(args) >= 2:
		text = labels[0] + " is in " + labels[1]
	default:
		var shown []string
		for _, a := range args {
			if _, isText := a.(string); isText || isNumber(a) {
				shown = append(shown, Print(a, 40))
			}
		}
		text = string(op)
		if len(shown) > 0 {
			text += " " + strings.Join(shown, ", ")
		}
	}
	if r.result == nil {
		return "not " + text
	}
	return text
}

// evidence is the last three distinct comparisons.
func evidence(trace []record) []string {
	out, seen := []string{}, map[string]bool{}
	for _, r := range trace {
		if text := r.String(); !seen[text] {
			seen[text] = true
			out = append(out, text)
		}
	}
	return out[max(0, len(out)-3):]
}

type sample struct {
	in    *Inputs
	where string
}

// samples are the inputs a rule has to survive before it is saved: with and without a previous task,
// exams, all-day events, mornings, evenings and every kind of task.
var samples = sync.OnceValue(func() []sample {
	due := 2*minutesPerDay + 1380
	mathTask := (&Task{ID: 1, Title: "Problem set 4", Course: "Math", Priority: 1, Difficulty: 3, Duration: 120, Deadline: &due, Estimate: 90}).Prepare()
	essay := (&Task{ID: 2, Title: "Essay draft", Course: "History", Priority: 3, Difficulty: 2, Duration: 90, DependsOn: []int64{1}}).Prepare()
	profile := &Profile{Global: 0.1, Course: map[string]float64{"math": 0.35}, Size: map[string]float64{"deep": 0.2}}
	for h := range 24 {
		profile.Energy = append(profile.Energy, 0.4+0.02*float64(h))
	}
	const day = minutesPerDay
	state := NewState([]Event{
		{Title: "Calculus exam", Start: 600, End: 720, Busy: true, Visible: true}, {Title: "Gym", Start: 1080, End: 1140, Visible: true},
		{Title: "Club meeting", Start: day + 1080, End: day + 1140, Busy: true}, {Title: "Holiday", Start: 2 * day, End: 3 * day, AllDay: true, Busy: true, Visible: true},
	}, 7)
	prefs, now := &Prefs{540, 1260, 540, 720, 240, 50}, &Now{480}
	slots := []*Slot{{540, 590, 0, 0, "day0"}, {735, 785, 0, 120, "day0"}, {day + 1170, day + 1220, 1, 300, "day1"},
		{2*day + 1380, 2*day + 1439, 2, 0, "day2"}, {5*day + 420, 5*day + 470, 5, 50, "day5"}}
	var out []sample
	for _, pair := range [][2]*Task{{mathTask, essay}, {essay, mathTask}} {
		for _, slot := range slots {
			for _, prev := range []*Task{nil, pair[1]} {
				out = append(out, sample{NewInputs(pair[0], slot, state, prev, prefs, now, profile),
					fmt.Sprintf("sample %s task at %.2fh", pair[0].Course, float64(slot.Start%day)/60)})
			}
		}
	}
	return out
})

// Validate compiles a program and tries it on the samples.
func (m *Machine) Validate(source string) (rule *Rule, err error) {
	rule, err = Compile(source)
	if err != nil {
		return nil, err
	}
	for _, s := range samples() {
		if rule.Kind == "hard" {
			_, err = m.Allows(rule, s.in)
		} else {
			_, err = m.Score(rule, s.in)
		}
		if err != nil {
			e := err.(*Error)
			return nil, &Error{e.Code, e.Msg + " (while testing on a " + s.where + ")"}
		}
	}
	return rule, nil
}

// Evaluate runs a standalone program: helper functions and expressions, of which the last is the result.
func (m *Machine) Evaluate(source string) (result Value, err error) {
	defer catch(&err)
	m.Steps, m.Cells = 0, 0
	var defuns []*List
	var exprs []Value
	for _, f := range readAll(source) {
		if headIs(f, symDefun) {
			defuns = append(defuns, f.(*List))
		} else {
			exprs = append(exprs, f)
		}
	}
	c := compiler{map[Symbol]*Closure{}}
	c.defuns(defuns)
	body := c.body(exprs, nil)
	m.start(c.fns, false)
	return body(&env{}, m), nil
}
