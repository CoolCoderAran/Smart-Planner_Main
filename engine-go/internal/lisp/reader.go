package lisp

import (
	"math/big"
	"strconv"
	"strings"

	"syllabix/engine/internal/py"
)

// Reader limits. The token limit also bounds the size of the syntax tree.
const (
	MaxSourceChars = 8000
	MaxTokens      = 4000
	MaxDepth       = 64
	MaxForms       = 32
	MaxNumberChars = 100
)

// Value is a Lisp value:
//
//	nil                              nil, the empty list, false
//	bool (only true)                 t
//	int64, *big.Int                  integers (*big.Int only when int64 is too small)
//	*big.Rat                         ratios (never a whole number)
//	float64, string, Symbol
//	*List                            a proper list with at least one item, never modified
//	*Closure, *Builtin               functions
//	*Task, *Slot, *Event, ...        what a rule looks at (domain.go)
type Value = any

// Symbol is a lower-case name; keywords start with a colon.
type Symbol string

func (s Symbol) keyword() bool { return s[0] == ':' }

// List is compared by identity (eq), like a cons in Common Lisp.
type List struct{ items []Value }

func mkList(items []Value) Value {
	if len(items) == 0 {
		return nil
	}
	return &List{items}
}

type tokenKind uint8

const (
	tokOpen tokenKind = iota
	tokClose
	tokQuote
	tokFunction
	tokString
	tokAtom
)

type token struct {
	kind tokenKind
	text string
	pos  int
}

func tokenize(src []rune) []token {
	if len(src) > MaxSourceChars {
		fail(SyntaxError, "program is too long (%d characters; max %d)", len(src), MaxSourceChars)
	}
	var out []token
	for pos := 0; pos < len(src); {
		kind, end := tokAtom, pos+1
		switch c := src[pos]; {
		case py.IsSpace(c):
			pos++
			continue
		case c == ';':
			for pos < len(src) && src[pos] != '\n' {
				pos++
			}
			continue
		case c == '(':
			kind = tokOpen
		case c == ')':
			kind = tokClose
		case c == '\'':
			kind = tokQuote
		case c == '#':
			end = min(pos+2, len(src))
			if text := string(src[pos:end]); text != "#'" {
				fail(ForbiddenSymbol, "reader macro %s is not allowed (only #' is supported; #. read-time eval is forbidden)", py.Repr(text))
			}
			kind = tokFunction
		case c == '`' || c == ',':
			fail(SyntaxError, "backquote and comma are not supported")
		case c == '"':
			kind = tokString
			for end < len(src) && src[end] != '"' {
				if src[end] == '\\' {
					end++
				}
				end++
			}
			if end >= len(src) {
				fail(SyntaxError, "unterminated string")
			}
			end++
		default:
			for end < len(src) && !py.IsSpace(src[end]) && !strings.ContainsRune("()'\";`,", src[end]) {
				end++
			}
		}
		out = append(out, token{kind, string(src[pos:end]), pos})
		if len(out) > MaxTokens {
			fail(SyntaxError, "program has too many tokens (max %d)", MaxTokens)
		}
		pos = end
	}
	return out
}

func digits(s string) int {
	n := 0
	for n < len(s) && s[n] >= '0' && s[n] <= '9' {
		n++
	}
	return n
}

type numberKind uint8

const (
	notNumber numberKind = iota
	integer
	ratio
	float
)

// numberSyntax recognises 12, 12., 1/3, 1.5, .5 and 2e3 (d and f mark an exponent too).
func numberSyntax(s string) numberKind {
	if s != "" && (s[0] == '+' || s[0] == '-') {
		s = s[1:]
	}
	whole := digits(s)
	s = s[whole:]
	if whole > 0 && (s == "" || s == ".") {
		return integer
	}
	if whole > 0 && s[0] == '/' {
		if n := digits(s[1:]); n > 0 && n == len(s)-1 {
			return ratio
		}
		return notNumber
	}
	if strings.HasPrefix(s, ".") {
		n := digits(s[1:])
		if whole+n == 0 {
			return notNumber
		}
		s = s[1+n:]
	} else if whole == 0 {
		return notNumber
	}
	if s == "" {
		return float
	}
	if !strings.ContainsRune("eEdDfF", rune(s[0])) {
		return notNumber
	}
	s = s[1:]
	if s != "" && (s[0] == '+' || s[0] == '-') {
		s = s[1:]
	}
	if n := digits(s); n > 0 && n == len(s) {
		return float
	}
	return notNumber
}

func symbolSyntax(s string) bool {
	s = strings.TrimPrefix(s, ":")
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || strings.IndexByte("!$%&*+-./<=>?@^_~", c) >= 0) {
			return false
		}
	}
	return s != ""
}

func parseInt(s string) *big.Int {
	n, _ := new(big.Int).SetString(strings.TrimPrefix(s, "+"), 10)
	return n
}

func atom(tok string) Value {
	kind := numberSyntax(tok)
	if kind != notNumber && len(tok) > MaxNumberChars {
		fail(SyntaxError, "number is too long (max %d characters)", MaxNumberChars)
	}
	switch kind {
	case integer:
		return normInt(parseInt(strings.TrimSuffix(tok, ".")))
	case ratio:
		num, den, _ := strings.Cut(tok, "/")
		d := parseInt(den)
		if d.Sign() == 0 {
			fail(SyntaxError, "division by zero in ratio %s", tok)
		}
		return normRat(new(big.Rat).SetFrac(parseInt(num), d))
	case float:
		x, _ := strconv.ParseFloat(strings.NewReplacer("d", "e", "D", "e", "f", "e", "F", "e").Replace(tok), 64)
		return x // out of range: infinity, as in Python
	}
	if tok[0] == '|' {
		fail(SyntaxError, "escaped |symbols| are not supported")
	}
	if strings.Contains(tok[1:], ":") {
		fail(ForbiddenSymbol, "package-qualified symbol %s is not allowed", tok)
	}
	if !symbolSyntax(tok) {
		fail(SyntaxError, "invalid symbol %s", py.Repr(tok))
	}
	switch name := strings.ToLower(tok); name {
	case "nil":
		return nil
	case "t":
		return true
	default:
		return Symbol(name)
	}
}

func unescape(raw string) string {
	raw = raw[1 : len(raw)-1]
	if !strings.Contains(raw, `\`) {
		return raw
	}
	var b strings.Builder
	escaped := false
	for _, r := range raw {
		if r == '\\' && !escaped {
			escaped = true
			continue
		}
		escaped = false
		b.WriteRune(r)
	}
	return b.String()
}

type parser struct {
	tokens []token
	next   int
}

func (p *parser) read(depth int) Value {
	if depth > MaxDepth {
		fail(SyntaxError, "expressions are nested too deeply (max %d)", MaxDepth)
	}
	if p.next >= len(p.tokens) {
		fail(SyntaxError, "unexpected end of program (missing ')')")
	}
	tok := p.tokens[p.next]
	p.next++
	switch tok.kind {
	case tokOpen:
		var items []Value
		for {
			if p.next >= len(p.tokens) {
				fail(SyntaxError, "unexpected end of program (missing ')')")
			}
			if p.tokens[p.next].kind == tokClose {
				p.next++
				return mkList(items)
			}
			items = append(items, p.read(depth+1))
		}
	case tokClose:
		fail(SyntaxError, "unexpected ')' at offset %d", tok.pos)
	case tokQuote:
		return &List{[]Value{symQuote, p.read(depth + 1)}}
	case tokFunction:
		return &List{[]Value{symFunction, p.read(depth + 1)}}
	case tokString:
		return unescape(tok.text)
	}
	return atom(tok.text)
}

// readAll reads every top-level form.
func readAll(source string) []Value {
	p := parser{tokens: tokenize([]rune(source))}
	var forms []Value
	for p.next < len(p.tokens) {
		forms = append(forms, p.read(0))
		if len(forms) > MaxForms {
			fail(SyntaxError, "program has too many top-level forms (max %d)", MaxForms)
		}
	}
	return forms
}
