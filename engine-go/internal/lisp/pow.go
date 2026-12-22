package lisp

import (
	"math"
	"math/big"
	"sync"
)

const powPrec = 160 // bits

var ln2 = sync.OnceValue(func() *big.Float { return logRatio(bigFloat(2)) })

func bigFloat(x float64) *big.Float { return new(big.Float).SetPrec(powPrec).SetFloat64(x) }

// exactPow is x**y for finite x > 0 and y, correctly rounded. math.Pow can be off by several units in
// the last place; the C library behind Python's ** practically never is.
func exactPow(x, y float64) float64 {
	if magnitude := y * math.Log2(x); magnitude > 1100 {
		return math.Inf(1)
	} else if magnitude < -1200 {
		return 0
	}
	if y == math.Trunc(y) && math.Abs(y) <= 1024 {
		result, square := bigFloat(1), bigFloat(x)
		for n := int(math.Abs(y)); n > 0; n >>= 1 {
			if n&1 == 1 {
				result.Mul(result, square)
			}
			square.Mul(square, square)
		}
		if y < 0 {
			result.Quo(bigFloat(1), result)
		}
		z, _ := result.Float64()
		return z
	}
	mantissa, exponent := math.Frexp(x)
	t := logRatio(bigFloat(mantissa))
	t.Add(t, new(big.Float).Mul(ln2(), bigFloat(float64(exponent))))
	t.Mul(t, bigFloat(y))
	z, _ := exp(t).Float64()
	return z
}

// logRatio is ln(m) for m between 1/2 and 2, from the series 2 atanh((m-1)/(m+1)).
func logRatio(m *big.Float) *big.Float {
	one := bigFloat(1)
	z := new(big.Float).Quo(new(big.Float).Sub(m, one), new(big.Float).Add(m, one))
	square := new(big.Float).Mul(z, z)
	sum := new(big.Float).Copy(z)
	for n, power := 3, new(big.Float).Copy(z); n < 2*powPrec/3; n += 2 {
		power.Mul(power, square)
		sum.Add(sum, new(big.Float).Quo(power, bigFloat(float64(n))))
	}
	return sum.Mul(sum, bigFloat(2))
}

func exp(t *big.Float) *big.Float {
	const halvings = 8
	quotient, _ := new(big.Float).Quo(t, ln2()).Float64()
	k := math.Round(quotient)
	r := new(big.Float).Sub(t, new(big.Float).Mul(ln2(), bigFloat(k)))
	r.SetMantExp(r, -halvings)
	sum, term := bigFloat(1), bigFloat(1)
	for n := 1.0; n < 20; n++ {
		term.Mul(term, r)
		term.Quo(term, bigFloat(n))
		sum.Add(sum, term)
	}
	for range halvings {
		sum.Mul(sum, sum)
	}
	return sum.SetMantExp(sum, int(k))
}
