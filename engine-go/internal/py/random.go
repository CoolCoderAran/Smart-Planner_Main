package py

import "math/big"

// Random is random.Random(seed) for an integer seed: the same Mersenne Twister, seeded the same way,
// so a search makes the same choices in both engines.
type Random struct {
	mt  [624]uint32
	pos int
}

func NewRandom(seed *big.Int) *Random {
	abs := new(big.Int).Abs(seed)
	var key []uint32
	for mask := big.NewInt(0xffffffff); abs.Sign() > 0; abs.Rsh(abs, 32) {
		key = append(key, uint32(new(big.Int).And(abs, mask).Uint64()))
	}
	if len(key) == 0 {
		key = []uint32{0}
	}
	r := &Random{pos: 624}
	r.mt[0] = 19650218
	for i := 1; i < 624; i++ {
		r.mt[i] = 1812433253*(r.mt[i-1]^r.mt[i-1]>>30) + uint32(i)
	}
	i, j := 1, 0
	for k := max(624, len(key)); k > 0; k-- {
		r.mt[i] = (r.mt[i] ^ (r.mt[i-1]^r.mt[i-1]>>30)*1664525) + key[j] + uint32(j)
		if i++; i == 624 {
			r.mt[0], i = r.mt[623], 1
		}
		if j++; j == len(key) {
			j = 0
		}
	}
	for k := 623; k > 0; k-- {
		r.mt[i] = (r.mt[i] ^ (r.mt[i-1]^r.mt[i-1]>>30)*1566083941) - uint32(i)
		if i++; i == 624 {
			r.mt[0], i = r.mt[623], 1
		}
	}
	r.mt[0] = 0x80000000
	return r
}

func (r *Random) uint32() uint32 {
	if r.pos == 624 {
		for i := range r.mt {
			y := r.mt[i]&0x80000000 | r.mt[(i+1)%624]&0x7fffffff
			r.mt[i] = r.mt[(i+397)%624] ^ y>>1 ^ (y&1)*0x9908b0df
		}
		r.pos = 0
	}
	y := r.mt[r.pos]
	r.pos++
	y ^= y >> 11
	y ^= y << 7 & 0x9d2c5680
	y ^= y << 15 & 0xefc60000
	return y ^ y>>18
}

// Float64 is random.random().
func (r *Random) Float64() float64 {
	a, b := r.uint32()>>5, r.uint32()>>6
	return (float64(a)*67108864 + float64(b)) / 9007199254740992
}

// Below is random.randrange(n), and the index random.choice picks from n items.
func (r *Random) Below(n int) int {
	bits := 0
	for v := n; v > 0; v >>= 1 {
		bits++
	}
	for {
		if v := int(r.uint32() >> (32 - bits)); v < n {
			return v
		}
	}
}
