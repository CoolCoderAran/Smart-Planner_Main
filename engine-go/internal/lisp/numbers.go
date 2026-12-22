package lisp

import (
	"math"
	"math/big"

	"syllabix/engine/internal/py"
)

// Results of exact arithmetic beyond this are a resource attack, not a schedule.
var maxInt = new(big.Int).Lsh(big.NewInt(1), 64)

func isNumber(x Value) bool {
	switch x.(type) {
	case int64, float64, *big.Int, *big.Rat:
		return true
	}
	return false
}

func number(x Value, who string) Value {
	if !isNumber(x) {
		fail(RuntimeError, "%s: %s is not a number", who, brief(x))
	}
	return x
}

func normInt(z *big.Int) Value {
	if z.IsInt64() {
		return z.Int64()
	}
	return z
}

func normRat(r *big.Rat) Value {
	if r.IsInt() {
		return normInt(new(big.Int).Set(r.Num()))
	}
	return r
}

// exact refuses integers and ratios that have grown too large. Without the limit a handful of steps
// could build numbers with millions of digits.
func exact(x Value, who string) Value {
	switch x := x.(type) {
	case *big.Int:
		if x.CmpAbs(maxInt) > 0 {
			fail(RuntimeError, "%s: integer result is too large", who)
		}
	case *big.Rat:
		if x.Denom().Cmp(maxInt) > 0 || x.Num().CmpAbs(maxInt) > 0 {
			fail(RuntimeError, "%s: ratio result is too large", who)
		}
	}
	return x
}

func toFloat(x Value) float64 {
	switch x := x.(type) {
	case float64:
		return x
	case int64:
		return float64(x)
	case *big.Int:
		f, _ := x.Float64()
		return f
	case *big.Rat:
		f, _ := x.Float64()
		return f
	}
	panic("not a number")
}

func toRat(x Value) *big.Rat {
	switch x := x.(type) {
	case int64:
		return new(big.Rat).SetInt64(x)
	case *big.Int:
		return new(big.Rat).SetInt(x)
	case *big.Rat:
		return x
	case float64:
		return new(big.Rat).SetFloat64(x)
	}
	panic("not a number")
}

// floats converts both operands when either is a float.
func floats(a, b Value) (x, y float64, ok bool) {
	x, fa := a.(float64)
	y, fb := b.(float64)
	switch {
	case fa && fb:
		return x, y, true
	case fa:
		return x, toFloat(b), true
	case fb:
		return toFloat(a), y, true
	}
	return 0, 0, false
}

func add(a, b Value) Value {
	if x, ok := a.(int64); ok {
		if y, ok := b.(int64); ok {
			if s := x + y; (s > x) == (y > 0) {
				return s
			}
		}
	}
	if x, y, ok := floats(a, b); ok {
		return x + y
	}
	return normRat(new(big.Rat).Add(toRat(a), toRat(b)))
}

func neg(a Value) Value {
	switch a := a.(type) {
	case float64:
		return -a
	case int64:
		if a != math.MinInt64 {
			return -a
		}
	}
	return normRat(new(big.Rat).Neg(toRat(a)))
}

func sub(a, b Value) Value {
	if x, y, ok := floats(a, b); ok {
		return x - y
	}
	return add(a, neg(b))
}

func mul(a, b Value) Value {
	if x, ok := a.(int64); ok {
		if y, ok := b.(int64); ok && x > -1<<31 && x < 1<<31 && y > -1<<31 && y < 1<<31 {
			return x * y
		}
	}
	if x, y, ok := floats(a, b); ok {
		return x * y
	}
	return normRat(new(big.Rat).Mul(toRat(a), toRat(b)))
}

func isZero(a Value) bool {
	switch a := a.(type) {
	case int64:
		return a == 0
	case float64:
		return a == 0
	}
	return false
}

func nonZero(b Value, who string) {
	if isZero(b) {
		fail(RuntimeError, "%s: division by zero", who)
	}
}

func div(a, b Value) Value {
	nonZero(b, "/")
	if x, y, ok := floats(a, b); ok {
		return x / y
	}
	return exact(normRat(new(big.Rat).Quo(toRat(a), toRat(b))), "/")
}

// compare orders two numbers exactly (no rounding of integers to floats); ok is false for NaN.
func compare(a, b Value) (order int, ok bool) {
	x, fa := a.(float64)
	y, fb := b.(float64)
	i, ia := a.(int64)
	j, ib := b.(int64)
	const safe = 1 << 53
	switch {
	case ia && ib:
		return sign(i > j, i < j), true
	case fa && ib && j >= -safe && j <= safe:
		y, fb = float64(j), true
	case ia && fb && i >= -safe && i <= safe:
		x, fa = float64(i), true
	}
	if fa && math.IsNaN(x) || fb && math.IsNaN(y) {
		return 0, false
	}
	switch {
	case fa && fb:
		return sign(x > y, x < y), true
	case fa && math.IsInf(x, 0):
		return sign(x > 0, x < 0), true
	case fb && math.IsInf(y, 0):
		return sign(y < 0, y > 0), true
	}
	return toRat(a).Cmp(toRat(b)), true
}

func sign(positive, negative bool) int {
	switch {
	case positive:
		return 1
	case negative:
		return -1
	}
	return 0
}

// wholeFloat converts a float that holds a whole number.
func wholeFloat(x float64, who string) Value {
	if math.IsInf(x, 0) || math.IsNaN(x) {
		fail(RuntimeError, "%s: the result is not a finite number", who)
	}
	if math.Abs(x) < 1<<62 {
		return int64(x)
	}
	z, _ := new(big.Float).SetFloat64(x).Int(nil)
	return exact(normInt(z), who)
}

// floorRat is the floor of a ratio, and what is left of it.
func floorRat(q *big.Rat) (floor, rest *big.Int) {
	return new(big.Int).DivMod(q.Num(), q.Denom(), new(big.Int)) // Euclidean: a floor, because the denominator is positive
}

func roundRat(q *big.Rat, how string) Value {
	z, rest := floorRat(q)
	up := false
	switch how {
	case "ceiling":
		up = rest.Sign() > 0
	case "truncate":
		up = rest.Sign() > 0 && q.Sign() < 0
	case "round": // half to even
		half := new(big.Int).Lsh(rest, 1).Cmp(q.Denom())
		up = half > 0 || half == 0 && z.Bit(0) == 1
	}
	if up {
		z.Add(z, big.NewInt(1))
	}
	return normInt(z)
}

// divide implements floor, ceiling, truncate and round: the whole part of a / b.
func divide(how string, a, b Value) Value {
	number(a, how)
	number(b, how)
	nonZero(b, how)
	if x, y, ok := floats(a, b); ok {
		q := x / y
		switch how {
		case "floor":
			q = math.Floor(q)
		case "ceiling":
			q = math.Ceil(q)
		case "truncate":
			q = math.Trunc(q)
		default:
			q = math.RoundToEven(q)
		}
		return wholeFloat(q, how)
	}
	if x, ok := a.(int64); ok && b == Value(int64(1)) {
		return x
	}
	return exact(roundRat(new(big.Rat).Quo(toRat(a), toRat(b)), how), how)
}

func mod(a, b Value) Value {
	nonZero(b, "mod")
	x, ia := a.(int64)
	y, ib := b.(int64)
	if ia && ib && y != -1 {
		return int64(py.Mod(int(x), int(y)))
	}
	if x, y, ok := floats(a, b); ok {
		m := math.Mod(x, y)
		if m != 0 {
			if (y < 0) != (m < 0) {
				m += y
			}
			return m
		}
		return math.Copysign(0, y)
	}
	return exact(remainder(a, b, "floor"), "mod")
}

func rem(a, b Value) Value {
	nonZero(b, "rem")
	if x, y, ok := floats(a, b); ok {
		if math.IsInf(x, 0) {
			fail(RuntimeError, "rem: the result is not a finite number")
		}
		return math.Mod(x, y)
	}
	return exact(remainder(a, b, "truncate"), "rem")
}

// remainder is a - b * q, where q is a / b rounded as told.
func remainder(a, b Value, how string) Value {
	q := roundRat(new(big.Rat).Quo(toRat(a), toRat(b)), how)
	return normRat(new(big.Rat).Sub(toRat(a), new(big.Rat).Mul(toRat(b), toRat(q))))
}

func abs(a Value) Value {
	if x, ok := a.(float64); ok {
		return math.Abs(x)
	}
	if order, _ := compare(a, int64(0)); order < 0 {
		return neg(a)
	}
	return a
}

func expt(a, b Value) Value {
	_, floatBase := a.(float64)
	n, small := b.(int64)
	_, large := b.(*big.Int)
	if (small || large) && !floatBase {
		if large || n > 256 || n < -256 {
			fail(RuntimeError, "expt: exponent is too large")
		}
		if n < 0 {
			nonZero(a, "expt")
		}
		r := toRat(a)
		e := big.NewInt(max(n, -n))
		num, den := new(big.Int).Exp(r.Num(), e, nil), new(big.Int).Exp(r.Denom(), e, nil)
		if n < 0 {
			num, den = den, num
			if den.Sign() < 0 {
				num.Neg(num)
				den.Neg(den)
			}
		}
		if den.IsInt64() && den.Int64() == 1 {
			return exact(normInt(num), "expt")
		}
		if den.Cmp(maxInt) > 0 || num.CmpAbs(maxInt) > 0 {
			fail(RuntimeError, "expt: ratio result is too large")
		}
		return normRat(new(big.Rat).SetFrac(num, den))
	}
	return pow(toFloat(a), toFloat(b))
}

// pow is Python's float ** float: the special cases of C, but overflow, a negative power of zero and
// complex results are errors.
func pow(x, y float64) Value {
	z := math.Pow(x, y)
	if x == 0 || y == 0 || !finite(x) || !finite(y) {
		if x == 0 && y < 0 && finite(y) {
			fail(RuntimeError, "expt: division by zero")
		}
		return z
	}
	size := exactPow(math.Abs(x), y)
	if math.IsInf(size, 0) {
		fail(RuntimeError, "expt: result is too large")
	}
	if x < 0 && y != math.Floor(y) {
		fail(RuntimeError, "expt: root of a negative number (complex numbers are not supported)")
	}
	return math.Copysign(size, z)
}

func finite(x float64) bool { return !math.IsInf(x, 0) && !math.IsNaN(x) }
