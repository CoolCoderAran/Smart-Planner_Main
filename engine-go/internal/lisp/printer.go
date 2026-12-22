package lisp

import (
	"fmt"
	"math"
	"math/big"
	"strconv"
	"strings"

	"syllabix/engine/internal/py"
)

const (
	maxPrintChars = 200 // how much of a value an error message quotes
	maxPrintDepth = 100
	unlimited     = -1 // only for forms straight from the reader: runtime lists can share their parts
)

// Print writes a value the way a Lisp REPL would, cut to limit characters.
func Print(x Value, limit int) string {
	p := printer{room: limit + 1}
	if limit == unlimited {
		p.room = math.MaxInt
	}
	p.print(x, 0)
	s := p.out.String()
	if limit == unlimited || py.Len(s) <= limit {
		return s
	}
	return py.Head(s, limit-1) + "…"
}

func brief(x Value) string { return Print(x, maxPrintChars) }

type printer struct {
	out  strings.Builder
	room int // characters left
}

func (p *printer) write(s string) {
	p.out.WriteString(s)
	p.room -= py.Len(s)
}

func (p *printer) print(x Value, depth int) {
	l, ok := x.(*List)
	if !ok {
		p.write(printAtom(x))
		return
	}
	if depth >= maxPrintDepth {
		p.write("...")
		return
	}
	if len(l.items) == 2 && (l.items[0] == symQuote || l.items[0] == symFunction) {
		if l.items[0] == symQuote {
			p.write("'")
		} else {
			p.write("#'")
		}
		p.print(l.items[1], depth+1)
		return
	}
	p.write("(")
	for i, item := range l.items {
		if p.room <= 0 {
			return
		}
		if i > 0 {
			p.write(" ")
		}
		p.print(item, depth+1)
	}
	p.write(")")
}

func printAtom(x Value) string {
	switch x := x.(type) {
	case nil:
		return "nil"
	case bool:
		return "t"
	case Symbol:
		return string(x)
	case string:
		return `"` + strings.NewReplacer(`\`, `\\`, `"`, `\"`).Replace(x) + `"`
	case int64:
		return strconv.FormatInt(x, 10)
	case float64:
		return py.FloatRepr(x)
	case *big.Int:
		return x.String()
	case *big.Rat:
		return x.String()
	case fmt.Stringer:
		return x.String()
	}
	return fmt.Sprintf("#<%T>", x)
}

// How many arguments stay on the first line of a form whose body is indented.
var headerArgs = map[Value]int{
	symDefrule: 3, symDefun: 2, symLambda: 1, symLet: 1, symLetStar: 1, symWhen: 1, symUnless: 1, symProgn: 0, symCond: 0, symCase: 1,
}

// pretty is the readable multi-line rendering of a program.
func pretty(form Value, indent int) string {
	const width = 72
	flat := Print(form, unlimited)
	l, ok := form.(*List)
	if !ok || py.Len(flat)+indent <= width || len(l.items) < 2 ||
		len(l.items) == 2 && (l.items[0] == symQuote || l.items[0] == symFunction) {
		return flat
	}
	head := Print(l.items[0], unlimited)
	var lines []string
	if keep, ok := keptArgs(l.items[0]); ok {
		n := min(1+keep, len(l.items))
		first := []string{head}
		for _, a := range l.items[1:n] {
			first = append(first, Print(a, unlimited))
		}
		lines = append(lines, "("+strings.Join(first, " "))
		for _, sub := range l.items[n:] {
			lines = append(lines, strings.Repeat(" ", indent+2)+pretty(sub, indent+2))
		}
		return strings.Join(lines, "\n") + ")"
	}
	inner := indent + py.Len(head) + 2
	lines = append(lines, "("+head+" "+pretty(l.items[1], inner))
	for _, sub := range l.items[2:] {
		lines = append(lines, strings.Repeat(" ", inner)+pretty(sub, inner))
	}
	return strings.Join(lines, "\n") + ")"
}

func keptArgs(head Value) (int, bool) {
	s, ok := head.(Symbol)
	if !ok {
		return 0, false
	}
	n, ok := headerArgs[s]
	return n, ok
}
