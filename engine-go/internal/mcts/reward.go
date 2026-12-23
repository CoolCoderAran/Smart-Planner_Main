package mcts

import (
	"math"

	"syllabix/engine/internal/py"
)

// The parts of the reward, each between 0 and 1, in the order they are summed up.
const (
	deadlineScore = iota
	prereqScore
	peakScore
	balanceScore
	churnScore
	earlinessScore
	calibrationScore
	rulesScore // only with soft rules
	allScores
)

const rulesWeight = 0.30 // the other weights sum up to 1

type scores [allScores]float64

// profile is a way to weigh the parts of the reward against each other.
type profile struct {
	weights scores
	bias    [3]float64 // how often a rollout uses the earliest, peak and balanced strategies
}

// The weights are those of PROFILES and RESCUE_PROFILES in backend/mcts_scheduler.py:
// deadline, prereq, peak, balance, churn, earliness, calibration.
var profiles = map[string]profile{
	"recommended":          {scores{0.36, 0.15, 0.10, 0.12, 0.13, 0.08, 0.06}, [3]float64{0.4, 0.3, 0.3}},
	"balanced_pacing":      {scores{0.37, 0.15, 0.08, 0.27, 0.05, 0.03, 0.05}, [3]float64{0.15, 0.15, 0.7}},
	"front_loaded":         {scores{0.36, 0.15, 0.08, 0.04, 0.03, 0.28, 0.06}, [3]float64{0.7, 0.2, 0.1}},
	"rescue_minimal_churn": {scores{0.36, 0.15, 0.03, 0.04, 0.37, 0.02, 0.03}, [3]float64{0.6, 0.1, 0.3}},
	"rescue_protected":     {scores{0.32, 0.15, 0.06, 0.33, 0.06, 0.02, 0.06}, [3]float64{0.2, 0.1, 0.7}},
	"rescue_sprint":        {scores{0.55, 0.15, 0.05, 0.02, 0.03, 0.15, 0.05}, [3]float64{0.8, 0.1, 0.1}},
}

// evaluate scores a complete schedule.
func (p *problem) evaluate(s *state, weights *scores) (reward float64, c scores) {
	late, placed, last, unmoved := 0, 0, 0, 0
	var gained, possible float64
	for i := range s.blocks {
		b := &s.blocks[i]
		t, length := &p.tasks[b.task], int(b.end-b.start)
		placed += length
		if int(b.end) > t.deadline {
			late += length
		}
		if b.chunk == 0 {
			p.first[b.task] = b.start
		}
		for _, x := range t.near {
			if x.from == b.start && x.to == b.end {
				unmoved++
			}
		}
		gained += float64(t.weight * p.energy(b))
		possible += t.weight
		last = max(last, int(b.end))
	}
	done := 1 - min(1, float64(late+p.minutes-placed)/float64(max(1, p.minutes)))
	c[deadlineScore] = done * done * done

	// every block of a task starts after its prerequisites are complete
	edges, violations := 0, 0
	for t := range p.tasks {
		if s.progress[t] == 0 {
			continue
		}
		for _, d := range p.tasks[t].deps {
			edges++
			if !p.done(s, d) || s.lastEnd[d] > p.first[t] {
				violations++
			}
		}
	}
	c[prereqScore] = 1
	if edges > 0 {
		c[prereqScore] = 1 - float64(violations)/float64(edges)
	}

	c[peakScore] = 1
	if possible != 0 {
		c[peakScore] = gained / possible
	}
	c[balanceScore] = 1
	if len(s.blocks) > 0 {
		c[balanceScore] = p.balance(s, min(p.cfg.HorizonDays, last/day+1))
	}
	c[churnScore] = 1
	if p.near > 0 {
		c[churnScore] = 1 - float64(p.near-unmoved)/float64(p.near)
	}

	// earliness is the share of the time until the deadline that is left as slack; calibration asks
	// for more slack the less reliable the student's estimates are
	var early, calm py.Sum
	dated := 0
	for t := range p.tasks {
		x, end := &p.tasks[t], int(s.lastEnd[t])
		due := p.horizonEnd
		if x.deadline != forever {
			due = x.deadline
			dated++
		}
		if !p.done(s, t) {
			continue // scores nothing
		}
		if window := due - p.cfg.Now; window > 0 {
			early.Add(max(0, min(1, float64(due-end)/float64(window))))
		}
		if x.deadline != forever {
			calm.Add(max(0, min(1, float64(x.deadline-end)/x.slack)))
		}
	}
	c[earlinessScore], c[calibrationScore] = 1, 1
	if len(p.tasks) > 0 {
		c[earlinessScore] = early.Value() / float64(len(p.tasks))
	}
	if dated > 0 {
		c[calibrationScore] = calm.Value() / float64(dated)
	}

	n := rulesScore
	if weights[rulesScore] > 0 {
		c[rulesScore] = p.policy.component(s)
		n++
	}
	var sum, all py.Sum
	for i := range n {
		sum.Add(float64(weights[i] * c[i]))
		all.Add(weights[i])
	}
	return sum.Value() / all.Value(), c
}

// energy is how much of a block falls into peak hours or, once the student's energy curve is known,
// the mean energy at its start and middle.
func (p *problem) energy(b *block) float64 {
	start, end := int(b.start), int(b.end)
	if curve := p.cfg.EnergyCurve; len(curve) > 0 {
		return (curve[start%day/60] + curve[(start+end)/2%day/60]) / 2
	}
	return float64(p.peakMinutes(start, end)) / float64(max(1, end-start))
}

func (p *problem) peakMinutes(start, end int) int {
	midnight := start / day * day
	return max(0, min(end, midnight+p.cfg.PeakEnd)-max(start, midnight+p.cfg.PeakStart))
}

// balance is 1 when all working days up to the last planned one are equally loaded.
func (p *problem) balance(s *state, days int) float64 {
	n, total := 0, 0
	for d := range days {
		if len(p.free[d]) > 0 {
			n++
			total += int(s.load[d])
		}
	}
	if n < 2 || total == 0 {
		return 1
	}
	mean := float64(total) / float64(n)
	var squares py.Sum
	for d := range days {
		if len(p.free[d]) > 0 {
			x := float64(s.load[d]) - mean
			squares.Add(float64(x * x))
		}
	}
	return 1 / (1 + math.Sqrt(squares.Value()/float64(n))/mean)
}
