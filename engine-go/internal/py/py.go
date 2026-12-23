// Package py reproduces the details of CPython that results of the Python engine depend on:
// floor division, float text, compensated sums, half-even rounding, text case and whitespace,
// repr() and the random module's generator. The Python code is the reference; parity is checked by
// tests/integration/test_go_engine_parity.py.
package py

import (
	"math"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

// FloorDiv is a // b.
func FloorDiv(a, b int) int {
	q := a / b
	if a%b != 0 && (a < 0) != (b < 0) {
		q--
	}
	return q
}

// Mod is a % b: the result has the sign of b.
func Mod(a, b int) int {
	m := a % b
	if m != 0 && (m < 0) != (b < 0) {
		m += b
	}
	return m
}

// CeilTo rounds v up to a multiple of step.
func CeilTo(v, step int) int { return -FloorDiv(-v, step) * step }

// Sum adds floats like the built-in sum() of Python 3.12 and later (Neumaier's compensated sum).
type Sum struct{ total, comp float64 }

func (s *Sum) Add(x float64) {
	t := s.total + x
	if math.Abs(s.total) >= math.Abs(x) {
		s.comp += (s.total - t) + x
	} else {
		s.comp += (x - t) + s.total
	}
	s.total = t
}

func (s *Sum) Value() float64 {
	if s.comp != 0 && !math.IsInf(s.comp, 0) && !math.IsNaN(s.comp) {
		return s.total + s.comp
	}
	return s.total
}

// Round is round(x, digits): correct rounding of the exact binary value, ties to even.
func Round(x float64, digits int) float64 {
	if math.IsInf(x, 0) || math.IsNaN(x) {
		return x
	}
	out, _ := strconv.ParseFloat(strconv.FormatFloat(x, 'f', digits, 64), 64)
	return out
}

// FloatRepr is repr(x).
func FloatRepr(x float64) string {
	switch {
	case math.IsNaN(x):
		return "nan"
	case math.IsInf(x, 1):
		return "inf"
	case math.IsInf(x, -1):
		return "-inf"
	}
	s := strconv.FormatFloat(x, 'e', -1, 64) // shortest digits, as d.ddde±xx
	mantissa, exponent, _ := strings.Cut(s, "e")
	exp, _ := strconv.Atoi(exponent)
	if exp < -4 || exp >= 16 {
		return s
	}
	if out := strconv.FormatFloat(x, 'f', -1, 64); strings.Contains(out, ".") || mantissa == "" {
		return out
	}
	return strconv.FormatFloat(x, 'f', 1, 64)
}

// PlusG is f"{x:+g}".
func PlusG(x float64) string {
	s := strconv.FormatFloat(x, 'g', 6, 64)
	if strings.HasPrefix(s, "-") {
		return s
	}
	return "+" + s
}

// IsSpace is str.isspace() of one character (and \s in a regular expression).
func IsSpace(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }

// Strip is s.strip().
func Strip(s string) string { return strings.TrimFunc(s, IsSpace) }

// Fields is s.split().
func Fields(s string) []string { return strings.FieldsFunc(s, IsSpace) }

// Len is len(s): characters, not bytes.
func Len(s string) int { return utf8.RuneCountInString(s) }

// Head is s[:n].
func Head(s string, n int) string {
	if len(s) <= n {
		return s
	}
	for i := range s {
		if n == 0 {
			return s[:i]
		}
		n--
	}
	return s
}

// Repr is repr(s).
func Repr(s string) string {
	quote := '\''
	if strings.ContainsRune(s, '\'') && !strings.ContainsRune(s, '"') {
		quote = '"'
	}
	var b strings.Builder
	b.WriteRune(quote)
	for _, r := range s {
		switch {
		case r == quote || r == '\\':
			b.WriteByte('\\')
			b.WriteRune(r)
		case r == '\t':
			b.WriteString(`\t`)
		case r == '\n':
			b.WriteString(`\n`)
		case r == '\r':
			b.WriteString(`\r`)
		case unicode.IsPrint(r):
			b.WriteRune(r)
		case r <= 0xff:
			b.WriteString(`\x` + hex(r, 2))
		case r <= 0xffff:
			b.WriteString(`\u` + hex(r, 4))
		default:
			b.WriteString(`\U` + hex(r, 8))
		}
	}
	b.WriteRune(quote)
	return b.String()
}

func hex(r rune, width int) string {
	s := strconv.FormatInt(int64(r), 16)
	return strings.Repeat("0", width-len(s)) + s
}

// Lower is s.lower().
func Lower(s string) string {
	if isASCII(s) {
		return strings.ToLower(s)
	}
	runes := []rune(s)
	var b strings.Builder
	b.Grow(len(s))
	for i, r := range runes {
		switch {
		case r == 'Σ':
			b.WriteRune(lowerSigma(runes, i))
		case r == 'İ':
			b.WriteString("i̇")
		case inRanges(r, newerCased):
			b.WriteRune(r)
		default:
			b.WriteRune(unicode.ToLower(r))
		}
	}
	return b.String()
}

// Upper is s.upper().
func Upper(s string) string {
	if isASCII(s) {
		return strings.ToUpper(s)
	}
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		if special, ok := upperSpecial[r]; ok {
			b.WriteString(special)
		} else if inRanges(r, newerCased) || inRanges(r, newerUpper) {
			b.WriteRune(r)
		} else {
			b.WriteRune(unicode.ToUpper(r))
		}
	}
	return b.String()
}

func isASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] >= utf8.RuneSelf {
			return false
		}
	}
	return true
}

func inRanges(r rune, ranges [][2]rune) bool {
	for _, x := range ranges {
		if r >= x[0] && r <= x[1] {
			return true
		}
	}
	return false
}

// lowerSigma applies the Final_Sigma rule: ς at the end of a word, σ elsewhere.
func lowerSigma(runes []rune, i int) rune {
	j := i - 1
	for j >= 0 && caseIgnorable(runes[j]) {
		j--
	}
	if j < 0 || !cased(runes[j]) {
		return 'σ'
	}
	for j = i + 1; j < len(runes) && caseIgnorable(runes[j]); j++ {
	}
	if j < len(runes) && cased(runes[j]) {
		return 'σ'
	}
	return 'ς'
}

func cased(r rune) bool {
	return unicode.In(r, unicode.Lu, unicode.Ll, unicode.Lt, unicode.Other_Lowercase, unicode.Other_Uppercase)
}

func caseIgnorable(r rune) bool {
	return strings.ContainsRune("'.:\u00b7\u0387\u055f\u05f4\u2018\u2019\u2024\u2027\ufe13\ufe52\ufe55\uff07\uff0e\uff1a", r) ||
		unicode.In(r, unicode.Mn, unicode.Me, unicode.Cf, unicode.Lm, unicode.Sk)
}
