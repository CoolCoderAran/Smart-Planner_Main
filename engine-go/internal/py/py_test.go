package py

import (
	"crypto/sha256"
	"fmt"
	"math"
	"math/big"
	"strings"
	"testing"
)

// Every expected value and digest below was printed by CPython 3.13 (Unicode 15.1).

func digest(write func(add func(format string, args ...any))) string {
	h := sha256.New()
	write(func(format string, args ...any) { fmt.Fprintf(h, format, args...) })
	return fmt.Sprintf("%x", h.Sum(nil))
}

func same(t *testing.T, what, got, want string) {
	t.Helper()
	if got != want {
		t.Errorf("%s: got %s, want %s", what, got, want)
	}
}

func TestRandomMatchesCPython(t *testing.T) {
	for _, c := range []struct {
		seed          string
		a, b          float64
		seven, one, k int
		choice        int
		last          float64
	}{
		{"0", 0.8444218515250481, 0.7579544029403025, 3, 0, 265, 261, 0.48592769656281265},
		{"1", 0.13436424411240122, 0.8474337369372327, 6, 0, 261, 60, 0.49543508709194095},
		{"-1", 0.13436424411240122, 0.8474337369372327, 6, 0, 261, 60, 0.49543508709194095},
		{"2147483647", 0.3177580158172969, 0.8173550078299876, 1, 0, 905, 170, 0.007476983883386801},
		{"18446744073709563961", 0.0006128515938171875, 0.9096583904676042, 2, 0, 679, 249, 0.9782327611079829},
		{"10000000000000000000000000000000000000000", 0.34753796566513817, 0.7605339873511711, 1, 0, 509, 89, 0.9293583189586112},
	} {
		seed, _ := new(big.Int).SetString(c.seed, 10)
		r := NewRandom(seed)
		got := []any{r.Float64(), r.Float64(), r.Below(7), r.Below(1), r.Below(1000), r.Below(300), r.Float64()}
		if want := []any{c.a, c.b, c.seven, c.one, c.k, c.choice, c.last}; fmt.Sprint(got) != fmt.Sprint(want) {
			t.Errorf("seed %s: got %v, want %v", c.seed, got, want)
		}
	}
	r := NewRandom(big.NewInt(5))
	same(t, "a long run", digest(func(add func(string, ...any)) {
		for i := 1; i <= 5000; i++ {
			x := FloatRepr(r.Float64())
			add("%s %d\n", x, r.Below(i))
		}
	}), "409c2fbd4c7e9b61f5526dfdff4ef15eaee3ffc30b9b54faedcb4b872e320a19")
}

func TestNumberText(t *testing.T) {
	for want, x := range map[string]float64{
		"0.1": 0.1, "1e+16": 1e16, "1000000000000000.0": 1e15, "1.2345678901234568e+17": 123456789012345680, "1e-05": 1e-5, "0.0001": 0.0001,
		"5e-324": 5e-324, "1.7976931348623157e+308": math.MaxFloat64, "-0.0": math.Copysign(0, -1), "1e+22": 1e22, "100.0": 100, "-2.5e-07": -2.5e-7,
		"0.3333333333333333": 1. / 3, "inf": math.Inf(1), "-inf": math.Inf(-1), "nan": math.NaN(),
	} {
		same(t, "repr", FloatRepr(x), want)
	}
	for want, x := range map[string]float64{
		"+25": 25, "-2.5": -2.5, "+0.333333": 1. / 3, "+1e-05": 1e-5, "+1e+06": 999999.5, "+1000": 1000, "+123457": 123456.789, "+0": 0,
		"-0": math.Copysign(0, -1), "+0.000123457": 0.00012345678,
	} {
		same(t, "+g", PlusG(x), want)
	}
	for s, want := range map[string]string{
		"it's": `"it's"`, `say "hi"`: `'say "hi"'`, `it's "x"`: `'it\'s "x"'`, "tab\there\n": `'tab\there\n'`,
		"\x00\x7f\u00a0\u2028": `'\x00\x7f\xa0\u2028'`, "日本 🧪": "'日本 🧪'", `\`: `'\\'`, "\r\U000e0001": `'\r\U000e0001'`,
	} {
		same(t, "repr", Repr(s), want)
	}
}

func TestRounding(t *testing.T) {
	for _, c := range []struct {
		x      float64
		digits int
		want   float64
	}{
		{2.675, 2, 2.67}, {0.5, 0, 0}, {1.5, 0, 2}, {0.15, 1, 0.1}, {0.25, 1, 0.2}, {0.35, 1, 0.3}, {-1.005, 2, -1}, {1234.5678, 3, 1234.568},
		{0.1234567890125, 12, 0.123456789012}, {1e300, 2, 1e300}, {5e-324, 9, 0}, {0.9999999995, 9, 0.999999999}, {math.Inf(-1), 2, math.Inf(-1)},
	} {
		if got := Round(c.x, c.digits); got != c.want {
			t.Errorf("round(%v, %d) = %v, want %v", c.x, c.digits, got, c.want)
		}
	}
	// What the tree search compares: log(visits) rounded to 12 digits. The C library and Go agree on it far
	// beyond the most iterations a request may ask for (the first difference is at 46927).
	same(t, "logarithms", digest(func(add func(string, ...any)) {
		for n := 1; n <= 20000; n++ {
			add("%s\n", FloatRepr(Round(math.Log(float64(n)), 12)))
		}
	}), "a65ea686e434e12c0005108dc812ccfc53dcfd262aafc3f9468f33c19be1b749")
}

func TestSumIsCompensated(t *testing.T) {
	tenth := []float64{0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1}
	for _, c := range []struct {
		xs   []float64
		want float64
	}{{tenth, 1}, {[]float64{1e16, 1, -1e16}, 1}, {[]float64{0.1, 0.2, 0.3, -0.6}, 2.7755575615628914e-17}, {[]float64{1e308, 1e308, -1e308}, math.Inf(1)}, {nil, 0}} {
		var s Sum
		for _, x := range c.xs {
			s.Add(x)
		}
		if s.Value() != c.want {
			t.Errorf("sum(%v) = %v, want %v", c.xs, s.Value(), c.want)
		}
	}
}

func TestIntegerDivisionFloors(t *testing.T) {
	for _, c := range [][4]int{{7, 2, 3, 1}, {-7, 2, -4, 1}, {7, -2, -4, -1}, {-7, -2, 3, -1}, {-6, 3, -2, 0}, {0, 5, 0, 0}} {
		if q, m := FloorDiv(c[0], c[1]), Mod(c[0], c[1]); q != c[2] || m != c[3] {
			t.Errorf("divmod(%d, %d) = %d, %d", c[0], c[1], q, m)
		}
	}
	for _, c := range [][3]int{{0, 15, 0}, {1, 15, 15}, {15, 15, 15}, {-20, 15, -15}, {481, 5, 485}} {
		if got := CeilTo(c[0], c[1]); got != c[2] {
			t.Errorf("CeilTo(%d, %d) = %d", c[0], c[1], got)
		}
	}
}

func TestTextCaseMatchesCPython(t *testing.T) {
	everyRune := func(f func(string) string) string {
		return digest(func(add func(string, ...any)) {
			for r := rune(0); r <= 0x10ffff; r++ {
				if r < 0xd800 || r >= 0xe000 {
					add("%s\n", f(string(r)))
				}
			}
		})
	}
	same(t, "lower", everyRune(Lower), "df5f2dce2f27c6135470af16d1fb16abb665a21ddc29386b62030008b01a2429")
	same(t, "upper", everyRune(Upper), "31df9533e296f889b13a6f5495e9048bf2ae24bd9ffb6717512398ab53abbb9a")

	// the final sigma depends on its neighbours
	letters := []rune("ΣΣσaA.'1 -İßŉ\u0301\u00adʰ:日")
	r := NewRandom(big.NewInt(3))
	same(t, "words with sigma", digest(func(add func(string, ...any)) {
		for range 20000 {
			var word strings.Builder
			for range 1 + r.Below(6) {
				word.WriteRune(letters[r.Below(len(letters))])
			}
			add("%s|%s\n", Lower(word.String()), Upper(word.String()))
		}
	}), "38276cae442c50926f5e5596087e62294d43033527c4e344b2910784512ace89")
}

func TestWhitespaceAndSlices(t *testing.T) {
	same(t, "strip", Strip("\x1c\u00a0 a b \u2003\u0085"), "a b")
	same(t, "split", strings.Join(Fields(" a\x1fb\u3000 c "), "|"), "a|b|c")
	same(t, "s[:n]", Head("日本語", 2)+Head("abc", 5)+Head("é", 0), "日本abc")
	same(t, "s[:n]", Head("é", 1)+Head("日本", 9)+Head("", 0), "é日本") // fewer characters than n, more bytes
	if Len("日本 🧪") != 4 {
		t.Error("Len counts characters")
	}
}
