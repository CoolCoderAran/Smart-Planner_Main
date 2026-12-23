package lisp

import (
	"math"
	"math/big"
	"slices"
	"strings"
	"unicode/utf8"

	"syllabix/engine/internal/py"
)

// The standard library: arithmetic, comparison, equality, lists, higher-order functions, strings.
// Everything is pure. nil is the only false value; (/ 1 2) is the ratio 1/2; eq and eql are
// type-sensitive and compare strings by value; equal compares lists structurally.

const variadic = -1

var builtins = map[Symbol]*Builtin{}

type builtinFn = func(m *Machine, args []Value) Value

func def(name string, minArgs, maxArgs int, fn builtinFn) *Builtin {
	b := &Builtin{name: name, min: minArgs, max: maxArgs, fn: fn}
	builtins[Symbol(name)] = b
	return b
}

// traced builtins are what explanations are made of.
func defTraced(name string, minArgs, maxArgs int, fn builtinFn) {
	def(name, minArgs, maxArgs, fn).traced = true
}

func init() {
	defineArithmetic()
	defineComparisons()
	definePredicates()
	defineLists()
	defineSearches()
	defineHigherOrder()
	defineStrings()
}

func defineArithmetic() {
	def("+", 0, variadic, func(_ *Machine, args []Value) Value {
		if len(args) == 2 && isNumber(args[0]) && isNumber(args[1]) {
			return exact(add(args[0], args[1]), "+")
		}
		var total Value = int64(0)
		for _, a := range args {
			total = exact(add(total, number(a, "+")), "+")
		}
		return total
	})
	def("-", 1, variadic, func(_ *Machine, args []Value) Value {
		total := number(args[0], "-")
		if len(args) == 1 {
			return neg(total)
		}
		for _, a := range args[1:] {
			total = exact(sub(total, number(a, "-")), "-")
		}
		return total
	})
	def("*", 0, variadic, func(_ *Machine, args []Value) Value {
		var total Value = int64(1)
		for _, a := range args {
			total = exact(mul(total, number(a, "*")), "*")
		}
		return total
	})
	def("/", 1, variadic, func(_ *Machine, args []Value) Value {
		for _, a := range args {
			number(a, "/")
		}
		if len(args) == 1 {
			return div(int64(1), args[0])
		}
		total := args[0]
		for _, a := range args[1:] {
			total = div(total, a)
		}
		return total
	})
	for _, how := range []string{"floor", "ceiling", "truncate", "round"} {
		def(how, 1, 2, func(_ *Machine, args []Value) Value {
			if len(args) == 1 {
				return divide(how, args[0], int64(1))
			}
			return divide(how, args[0], args[1])
		})
	}
	def("mod", 2, 2, func(_ *Machine, args []Value) Value { return mod(number(args[0], "mod"), number(args[1], "mod")) })
	def("rem", 2, 2, func(_ *Machine, args []Value) Value { return rem(number(args[0], "rem"), number(args[1], "rem")) })
	def("abs", 1, 1, func(_ *Machine, args []Value) Value { return abs(number(args[0], "abs")) })
	extreme := func(name string, want int) {
		def(name, 1, variadic, func(_ *Machine, args []Value) Value {
			best := number(args[0], name)
			for _, a := range args[1:] {
				if order, ok := compare(number(a, name), best); ok && order == want {
					best = a
				}
			}
			return best
		})
	}
	extreme("min", -1)
	extreme("max", 1)
	def("1+", 1, 1, func(_ *Machine, args []Value) Value { return exact(add(number(args[0], "1+"), int64(1)), "1+") })
	def("1-", 1, 1, func(_ *Machine, args []Value) Value { return exact(sub(number(args[0], "1-"), int64(1)), "1-") })
	def("expt", 2, 2, func(_ *Machine, args []Value) Value { return expt(number(args[0], "expt"), number(args[1], "expt")) })
	def("sqrt", 1, 1, func(_ *Machine, args []Value) Value {
		if order, ok := compare(number(args[0], "sqrt"), int64(0)); ok && order < 0 {
			fail(RuntimeError, "sqrt: negative argument (complex numbers are not supported)")
		}
		return math.Sqrt(toFloat(args[0]))
	})
	def("float", 1, 1, func(_ *Machine, args []Value) Value { return toFloat(number(args[0], "float")) })
	def("signum", 1, 1, func(_ *Machine, args []Value) Value {
		order, ok := compare(number(args[0], "signum"), int64(0))
		if _, isFloat := args[0].(float64); !isFloat {
			return int64(order)
		} else if !ok {
			return args[0] // NaN
		}
		return float64(order)
	})
}

func defineComparisons() {
	chain := func(name string, holds func(order int) bool) {
		defTraced(name, 1, variadic, func(_ *Machine, args []Value) Value {
			for _, a := range args {
				number(a, name)
			}
			for i := 1; i < len(args); i++ {
				if order, ok := compare(args[i-1], args[i]); !ok || !holds(order) {
					return nil
				}
			}
			return true
		})
	}
	chain("=", func(order int) bool { return order == 0 })
	chain("<", func(order int) bool { return order < 0 })
	chain(">", func(order int) bool { return order > 0 })
	chain("<=", func(order int) bool { return order <= 0 })
	chain(">=", func(order int) bool { return order >= 0 })
	defTraced("/=", 1, variadic, func(_ *Machine, args []Value) Value {
		for _, a := range args {
			number(a, "/=")
		}
		if len(args) == 2 {
			order, ok := compare(args[0], args[1])
			return asBool(!ok || order != 0)
		}
		seen := map[string]bool{}
		for _, a := range args {
			var key string
			if x, isFloat := a.(float64); isFloat && !finite(x) {
				if math.IsNaN(x) {
					continue // differs from everything
				}
				key = py.FloatRepr(x)
			} else {
				key = toRat(a).String()
			}
			if seen[key] {
				return nil
			}
			seen[key] = true
		}
		return true
	})
	against0 := func(name string, want int) {
		defTraced(name, 1, 1, func(_ *Machine, args []Value) Value {
			order, ok := compare(number(args[0], name), int64(0))
			return asBool(ok && order == want)
		})
	}
	against0("zerop", 0)
	against0("plusp", 1)
	against0("minusp", -1)
	parity := func(name string, want uint) {
		defTraced(name, 1, 1, func(_ *Machine, args []Value) Value {
			switch a := args[0].(type) {
			case int64:
				return asBool(uint(a&1) == want)
			case *big.Int:
				return asBool(a.Bit(0) == want)
			}
			fail(RuntimeError, "%s: %s is not an integer", name, brief(args[0]))
			return nil
		})
	}
	parity("evenp", 0)
	parity("oddp", 1)
}

func definePredicates() {
	is := func(name string, test func(x Value) bool) {
		def(name, 1, 1, func(_ *Machine, args []Value) Value { return asBool(test(args[0])) })
	}
	isInt := func(x Value) bool {
		switch x.(type) {
		case int64, *big.Int:
			return true
		}
		return false
	}
	isList := func(x Value) bool { _, ok := x.(*List); return ok }
	is("numberp", isNumber)
	is("integerp", isInt)
	is("floatp", func(x Value) bool { _, ok := x.(float64); return ok })
	is("rationalp", func(x Value) bool { _, ok := x.(*big.Rat); return ok || isInt(x) })
	is("stringp", func(x Value) bool { _, ok := x.(string); return ok })
	is("symbolp", func(x Value) bool { _, ok := x.(Symbol); return ok || x == nil || x == Value(true) })
	is("keywordp", func(x Value) bool { s, ok := x.(Symbol); return ok && s.keyword() })
	is("listp", func(x Value) bool { return x == nil || isList(x) })
	is("consp", isList)
	is("atom", func(x Value) bool { return !isList(x) })
	is("functionp", func(x Value) bool {
		switch x.(type) {
		case *Closure, *Builtin:
			return true
		}
		return false
	})
	is("not", func(x Value) bool { return x == nil })
	is("null", func(x Value) bool { return x == nil })
	def("identity", 1, 1, func(_ *Machine, args []Value) Value { return args[0] })

	defTraced("eq", 2, 2, func(_ *Machine, args []Value) Value { return asBool(eql(args[0], args[1])) })
	defTraced("eql", 2, 2, func(_ *Machine, args []Value) Value { return asBool(eql(args[0], args[1])) })
	defTraced("equal", 2, 2, func(m *Machine, args []Value) Value { return asBool(m.equal(args[0], args[1], false, 0)) })
	defTraced("equalp", 2, 2, func(m *Machine, args []Value) Value { return asBool(m.equal(args[0], args[1], true, 0)) })
}

func eql(a, b Value) bool {
	switch x := a.(type) {
	case *big.Int:
		y, ok := b.(*big.Int)
		return ok && x.Cmp(y) == 0
	case *big.Rat:
		y, ok := b.(*big.Rat)
		return ok && x.Cmp(y) == 0
	}
	return a == b
}

// equal pays for every pair it looks at: lists that share their parts can stand for exponentially many.
// Loose comparison (equalp) ignores number types and letter case.
func (m *Machine) equal(a, b Value, loose bool, depth int) bool {
	if loose {
		if isNumber(a) && isNumber(b) {
			order, ok := compare(a, b)
			return ok && order == 0
		}
		if x, ok := a.(string); ok {
			if y, ok := b.(string); ok {
				return py.Lower(x) == py.Lower(y)
			}
		}
	}
	x, ok := a.(*List)
	y, both := b.(*List)
	if !ok || !both {
		return eql(a, b)
	}
	if x == y {
		return true
	}
	if len(x.items) != len(y.items) {
		return false
	}
	if depth >= MaxCallDepth {
		fail(DepthLimit, "lists nested deeper than %d levels can't be compared", MaxCallDepth)
	}
	for i := range x.items {
		m.charge(1)
		if !m.equal(x.items[i], y.items[i], loose, depth+1) {
			return false
		}
	}
	return true
}

// sublist is items[from:to] of a list; the whole list is the list itself, not a copy.
func sublist(l Value, from, to int) Value {
	items := asList(l, "")
	if from >= to {
		return nil
	}
	if from == 0 && to == len(items) {
		return l
	}
	return &List{items[from:to:to]}
}

func defineLists() {
	def("cons", 2, 2, func(m *Machine, args []Value) Value {
		rest, isList := args[1].(*List)
		if !isList && args[1] != nil {
			fail(RuntimeError, "cons: the second argument must be a list (dotted pairs are not supported)")
		}
		items := []Value{args[0]}
		if isList {
			m.alloc(1 + len(rest.items))
			return &List{append(items, rest.items...)}
		}
		m.alloc(1)
		return &List{items}
	})
	def("list", 0, variadic, func(m *Machine, args []Value) Value {
		m.alloc(len(args))
		return mkList(slices.Clone(args))
	})
	nth := func(x Value, i int, who string) Value {
		if items := asList(x, who); i < len(items) {
			return items[i]
		}
		return nil
	}
	for i, names := range [][]string{{"car", "first"}, {"second"}, {"third"}, {"fourth"}} {
		for _, name := range names {
			def(name, 1, 1, func(_ *Machine, args []Value) Value { return nth(args[0], i, name) })
		}
	}
	for _, name := range []string{"cdr", "rest"} {
		def(name, 1, 1, func(_ *Machine, args []Value) Value { return sublist(args[0], 1, len(asList(args[0], name))) })
	}
	// index accepts any whole number that isn't negative; huge ones are past every end.
	index := func(x Value, who string) int {
		switch i := x.(type) {
		case int64:
			if i >= 0 {
				return int(min(i, math.MaxInt32))
			}
		case *big.Int:
			if i.Sign() > 0 {
				return math.MaxInt32
			}
		}
		fail(RuntimeError, "%s: %s is not a valid index", who, brief(x))
		return 0
	}
	def("nth", 2, 2, func(_ *Machine, args []Value) Value {
		i := index(args[0], "nth")
		return nth(args[1], i, "nth")
	})
	def("nthcdr", 2, 2, func(_ *Machine, args []Value) Value {
		i := index(args[0], "nthcdr")
		return sublist(args[1], i, len(asList(args[1], "nthcdr")))
	})
	def("last", 1, 1, func(_ *Machine, args []Value) Value {
		n := len(asList(args[0], "last"))
		return sublist(args[0], max(0, n-1), n)
	})
	def("butlast", 1, 1, func(_ *Machine, args []Value) Value {
		return sublist(args[0], 0, len(asList(args[0], "butlast"))-1)
	})
	def("length", 1, 1, func(_ *Machine, args []Value) Value {
		if s, ok := args[0].(string); ok {
			return int64(py.Len(s))
		}
		return int64(len(asList(args[0], "length")))
	})
	def("append", 0, variadic, func(m *Machine, args []Value) Value {
		var parts []Value
		total := 0
		for _, a := range args {
			if n := len(asList(a, "append")); n > 0 {
				parts = append(parts, a)
				total += n
			}
		}
		m.alloc(total)
		if len(parts) == 1 {
			return parts[0]
		}
		out := make([]Value, 0, total)
		for _, p := range parts {
			out = append(out, p.(*List).items...)
		}
		return mkList(out)
	})
	def("reverse", 1, 1, func(m *Machine, args []Value) Value {
		if s, ok := args[0].(string); ok {
			runes := []rune(s)
			m.alloc(len(runes))
			slices.Reverse(runes)
			return string(runes)
		}
		items := slices.Clone(asList(args[0], "reverse"))
		m.alloc(len(items))
		slices.Reverse(items)
		return mkList(items)
	})
}

type options map[Symbol]Value

// keywords splits off the :key value pairs behind the first n arguments.
func keywords(args []Value, n int, who string, allowed ...Symbol) ([]Value, options) {
	rest := args[n:]
	if len(rest)%2 != 0 {
		fail(RuntimeError, "%s: odd number of keyword arguments", who)
	}
	opts := options{}
	for i := 0; i < len(rest); i += 2 {
		k, ok := rest[i].(Symbol)
		if !ok || !slices.Contains(allowed, k) {
			fail(RuntimeError, "%s: unknown keyword argument %s", who, brief(rest[i]))
		}
		opts[k] = rest[i+1]
	}
	return args[:n], opts
}

// keyed applies the :key function, if there is one.
func (o options) keyed(m *Machine, x Value) Value {
	if key := o[":key"]; key != nil {
		return m.apply(key, x)
	}
	return x
}

func (o options) matches(m *Machine, item, x Value) bool {
	if test := o[":test"]; test != nil {
		return m.apply(test, item, o.keyed(m, x)) != nil
	}
	m.charge(1)
	return eql(item, o.keyed(m, x))
}

func defineSearches() {
	search := func(name string, traced bool, found func(list Value, i int) Value, allowed ...Symbol) {
		b := def(name, 2, variadic, func(m *Machine, args []Value) Value {
			fixed, opts := keywords(args, 2, name, allowed...)
			for i, x := range asList(fixed[1], name) {
				if opts.matches(m, fixed[0], x) {
					return found(fixed[1], i)
				}
			}
			return nil
		})
		b.traced = traced
	}
	search("member", true, func(l Value, i int) Value { return sublist(l, i, len(l.(*List).items)) }, ":test", ":key")
	search("find", false, func(l Value, i int) Value { return l.(*List).items[i] }, ":test", ":key")
	search("position", false, func(_ Value, i int) Value { return int64(i) }, ":test", ":key")
	def("assoc", 2, variadic, func(m *Machine, args []Value) Value {
		fixed, opts := keywords(args, 2, "assoc", ":test")
		for _, pair := range asList(fixed[1], "assoc") {
			if pair != nil && opts.matches(m, fixed[0], asList(pair, "assoc")[0]) {
				return pair
			}
		}
		return nil
	})
	def("count", 2, variadic, func(m *Machine, args []Value) Value {
		fixed, opts := keywords(args, 2, "count", ":test", ":key")
		n := int64(0)
		for _, x := range asList(fixed[1], "count") {
			if opts.matches(m, fixed[0], x) {
				n++
			}
		}
		return n
	})
	def("remove", 2, variadic, func(m *Machine, args []Value) Value {
		fixed, opts := keywords(args, 2, "remove", ":test", ":key")
		var out []Value
		for _, x := range asList(fixed[1], "remove") {
			if !opts.matches(m, fixed[0], x) {
				out = append(out, x)
			}
		}
		m.alloc(len(out))
		return mkList(out)
	})
	// Of two matching elements the earlier one is dropped, as in Common Lisp.
	def("remove-duplicates", 1, variadic, func(m *Machine, args []Value) Value {
		fixed, opts := keywords(args, 1, "remove-duplicates", ":test", ":key")
		items := asList(fixed[0], "remove-duplicates")
		keys := make([]Value, len(items))
		for i, x := range items {
			keys[i] = opts.keyed(m, x)
		}
		delete(opts, ":key")
		var out []Value
		for i, x := range items {
			if !slices.ContainsFunc(keys[i+1:], func(later Value) bool { return opts.matches(m, keys[i], later) }) {
				out = append(out, x)
			}
		}
		m.alloc(len(out))
		return mkList(out)
	})
	defTraced("search", 2, 2, func(m *Machine, args []Value) Value {
		if needle, ok := args[0].(string); ok {
			if text, ok := args[1].(string); ok {
				i := strings.Index(text, needle)
				if i < 0 {
					return nil
				}
				return int64(utf8.RuneCountInString(text[:i]))
			}
		}
		needle, list := asList(args[0], "search"), asList(args[1], "search")
	next:
		for i := 0; i <= len(list)-len(needle); i++ {
			for j, item := range needle {
				m.charge(1)
				if !eql(item, list[i+j]) {
					continue next
				}
			}
			return int64(i)
		}
		return nil
	})
}

// transpose returns the shortest list's length and a function that collects the i-th items.
func transpose(lists []Value, who string) (n int, row func(i int) []Value) {
	seqs := make([][]Value, len(lists))
	for i, l := range lists {
		seqs[i] = asList(l, who)
		if i == 0 || len(seqs[i]) < n {
			n = len(seqs[i])
		}
	}
	return n, func(i int) []Value {
		out := make([]Value, len(seqs))
		for j, s := range seqs {
			out[j] = s[i]
		}
		return out
	}
}

func some(m *Machine, args []Value) Value {
	n, row := transpose(args[1:], "some")
	for i := range n {
		if v := m.apply(args[0], row(i)...); v != nil {
			return v
		}
	}
	return nil
}

func defineHigherOrder() {
	def("funcall", 1, variadic, func(m *Machine, args []Value) Value { return m.apply(args[0], args[1:]...) })
	def("apply", 2, variadic, func(m *Machine, args []Value) Value {
		last := len(args) - 1
		return m.apply(args[0], append(slices.Clone(args[1:last]), asList(args[last], "apply")...)...)
	})
	def("mapcar", 2, variadic, func(m *Machine, args []Value) Value {
		n, row := transpose(args[1:], "mapcar")
		m.alloc(n)
		out := make([]Value, n)
		for i := range out {
			out[i] = m.apply(args[0], row(i)...)
		}
		return mkList(out)
	})
	filter := func(name string, keep bool) {
		def(name, 2, variadic, func(m *Machine, args []Value) Value {
			fixed, opts := keywords(args, 2, name, ":key")
			var out []Value
			for _, x := range asList(fixed[1], name) {
				if (m.apply(fixed[0], opts.keyed(m, x)) != nil) == keep {
					out = append(out, x)
				}
			}
			m.alloc(len(out))
			return mkList(out)
		})
	}
	filter("remove-if-not", true)
	filter("remove-if", false)
	def("reduce", 2, variadic, func(m *Machine, args []Value) Value {
		fixed, opts := keywords(args, 2, "reduce", ":initial-value", ":key")
		items := slices.Clone(asList(fixed[1], "reduce"))
		for i := range items {
			items[i] = opts.keyed(m, items[i])
		}
		acc, given := opts[":initial-value"]
		if !given {
			if len(items) == 0 {
				return m.apply(fixed[0])
			}
			acc, items = items[0], items[1:]
		}
		for _, x := range items {
			acc = m.apply(fixed[0], acc, x)
		}
		return acc
	})
	def("every", 2, variadic, func(m *Machine, args []Value) Value {
		n, row := transpose(args[1:], "every")
		for i := range n {
			if m.apply(args[0], row(i)...) == nil {
				return nil
			}
		}
		return true
	})
	def("some", 2, variadic, some)
	def("notany", 2, variadic, func(m *Machine, args []Value) Value { return asBool(some(m, args) == nil) })
	def("count-if", 2, 2, func(m *Machine, args []Value) Value {
		n := int64(0)
		for _, x := range asList(args[1], "count-if") {
			if m.apply(args[0], x) != nil {
				n++
			}
		}
		return n
	})
	def("find-if", 2, 2, func(m *Machine, args []Value) Value {
		for _, x := range asList(args[1], "find-if") {
			if m.apply(args[0], x) != nil {
				return x
			}
		}
		return nil
	})
	// A stable binary insertion, comparison for comparison the same as in builtins.py.
	def("sort", 2, variadic, func(m *Machine, args []Value) Value {
		fixed, opts := keywords(args, 2, "sort", ":key")
		items := asList(fixed[0], "sort")
		if len(items) > 500 {
			fail(RuntimeError, "sort: list is too long to sort inside a rule")
		}
		m.alloc(len(items))
		var out, keys []Value
		for _, x := range items {
			k := opts.keyed(m, x)
			lo, hi := 0, len(out)
			for lo < hi {
				mid := (lo + hi) / 2
				if m.apply(fixed[1], k, keys[mid]) != nil {
					hi = mid
				} else {
					lo = mid + 1
				}
			}
			out, keys = slices.Insert(out, lo, x), slices.Insert(keys, lo, k)
		}
		return mkList(out)
	})
}

// designator is a string, or the name of a symbol.
func designator(x Value, who string) string {
	switch x := x.(type) {
	case string:
		return x
	case Symbol:
		return strings.TrimLeft(string(x), ":")
	}
	fail(RuntimeError, "%s: %s is not a string", who, brief(x))
	return ""
}

func defineStrings() {
	defTraced("string=", 2, 2, func(_ *Machine, args []Value) Value {
		return asBool(designator(args[0], "string=") == designator(args[1], "string="))
	})
	defTraced("string-equal", 2, 2, func(_ *Machine, args []Value) Value {
		a, b := designator(args[0], "string-equal"), designator(args[1], "string-equal")
		return asBool(a == b || py.Lower(a) == py.Lower(b))
	})
	def("string-downcase", 1, 1, func(_ *Machine, args []Value) Value { return py.Lower(designator(args[0], "string-downcase")) })
	def("string-upcase", 1, 1, func(_ *Machine, args []Value) Value { return py.Upper(designator(args[0], "string-upcase")) })
	def("string", 1, 1, func(_ *Machine, args []Value) Value { return designator(args[0], "string") })
	def("concatenate", 1, variadic, func(m *Machine, args []Value) Value {
		if args[0] != Value(Symbol("string")) {
			fail(RuntimeError, "concatenate: only 'string is supported")
		}
		parts, n := make([]string, len(args)-1), 0
		for i, a := range args[1:] {
			parts[i] = asString(a, "concatenate")
			n += py.Len(parts[i])
		}
		m.alloc(n)
		return strings.Join(parts, "")
	})
	def("subseq", 2, 3, func(_ *Machine, args []Value) Value {
		bound := func(x Value) int {
			switch i := x.(type) {
			case int64:
				return int(max(-1, min(i, math.MaxInt32)))
			case *big.Int:
				return -1 // out of range either way
			}
			fail(RuntimeError, "subseq: indexes must be integers")
			return 0
		}
		start, end := bound(args[1]), math.MaxInt
		if len(args) == 3 && args[2] != nil {
			end = bound(args[2])
		}
		var runes []rune
		text, isText := args[0].(string)
		n := 0
		if isText {
			runes = []rune(text)
			n = len(runes)
		} else {
			n = len(asList(args[0], "subseq"))
		}
		if end == math.MaxInt {
			end = n
		}
		if start < 0 || start > n || end < start || end > n {
			fail(RuntimeError, "subseq: index out of range")
		}
		if isText {
			return string(runes[start:end])
		}
		return sublist(args[0], start, end)
	})
	def("string-trim", 2, 2, func(_ *Machine, args []Value) Value {
		s := asString(args[1], "string-trim")
		return strings.Trim(s, asString(args[0], "string-trim"))
	})
}
