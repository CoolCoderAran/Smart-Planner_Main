package mcts

import (
	"cmp"
	"context"
	"math"
	"slices"
	"time"

	"syllabix/engine/internal/lisp"
	"syllabix/engine/internal/py"
)

// Solution is the reply to a Request: a plan for every profile that was asked for.
type Solution struct {
	LispEngine string      `json:"lisp_engine"`
	Plans      []*Plan     `json:"plans"`
	Iterations int         `json:"iterations"`
	Cycles     [][]int64   `json:"cycles"` // tasks that wait for each other and so can't be planned
	Rules      *RuleReport `json:"rules,omitempty"`
	ElapsedMS  float64     `json:"elapsed_ms"`
}

type Plan struct {
	Profile    string     `json:"profile"`
	Reward     float64    `json:"reward"`
	Components Components `json:"components"`
	Iterations int        `json:"iterations"`
	Blocks     [][3]int   `json:"blocks"`               // task id, start and end, in the order they were placed
	Notes      []Note     `json:"notes,omitempty"`      // soft rules at work
	RuleScore  float64    `json:"rule_score,omitempty"` // their sum
	Trace      []Step     `json:"trace,omitempty"`      // why every block is where it is

	state *state
}

type Components struct {
	Calibration float64  `json:"calibration"`
	Deadline    float64  `json:"deadline"`
	Prereq      float64  `json:"prereq"`
	Peak        float64  `json:"peak"`
	Balance     float64  `json:"balance"`
	Churn       float64  `json:"churn"`
	Earliness   float64  `json:"earliness"`
	Rules       *float64 `json:"rules,omitempty"`
}

// Solve searches a plan for every profile in turn, within the iterations and time budget they share.
// It gives up with an error when ctx ends.
func Solve(ctx context.Context, r *Request) (*Solution, error) {
	started := time.Now()
	p, err := newProblem(ctx, r)
	if err != nil {
		return nil, err
	}
	return p.solve(ctx, started, r.Explain)
}

func (p *problem) solve(ctx context.Context, started time.Time, explain bool) (out *Solution, err error) {
	defer func() {
		if x := recover(); x != nil {
			gone, ok := x.(aborted)
			if !ok {
				panic(x)
			}
			out, err = nil, gone.error
		}
	}()
	seed, err := p.cfg.seed()
	if err != nil {
		return nil, err
	}
	x := search{ctx: ctx, problem: p, rng: py.NewRandom(seed), seeds: p.seeds(), sim: p.emptyState()}
	x.sim.reused = true
	out = &Solution{LispEngine: lisp.EngineVersion, Cycles: p.cycles()}
	budget := time.Duration(p.cfg.TimeBudgetMS) * time.Millisecond
	for i, name := range p.cfg.Profiles {
		share := len(p.cfg.Profiles) - i
		now := time.Now()
		plan := x.run(name, max(1, (p.cfg.Iterations-out.Iterations)/share), now.Add((budget-now.Sub(started))/time.Duration(share)))
		out.Iterations += plan.Iterations
		if p.policy != nil && len(p.policy.soft) > 0 {
			plan.Notes = p.policy.notes(plan.state)
			plan.RuleScore = p.policy.softTotal(plan.state)
		}
		out.Plans = append(out.Plans, plan)
	}
	if p.policy != nil {
		out.Rules = p.policy.report()
	}
	if explain {
		for _, plan := range out.Plans {
			plan.Trace = p.trace(plan)
		}
	}
	out.ElapsedMS = math.Round(time.Since(started).Seconds()*1e5) / 100
	return out, nil
}

type search struct {
	*problem
	ctx   context.Context
	rng   *py.Random
	seeds []*state
	sim   *state // the rollout at hand
}

type node struct {
	state    *state
	parent   *node
	children []*node
	untried  []action
	visits   int
	value    float64
}

type action struct {
	task int
	how  strategy
}

func (x *search) node(s *state, parent *node) *node {
	n := &node{state: s, parent: parent}
	rest := x.cfg.MaxBranchingTasks
	for rank := range s.urgent.all() {
		if rest == 0 {
			break
		}
		rest--
		for _, how := range x.strategies {
			n.untried = append(n.untried, action{x.byRank[rank], how})
		}
	}
	return n
}

func (x *search) run(name string, iterations int, until time.Time) *Plan {
	style := profiles[name]
	if x.policy != nil && len(x.policy.soft) > 0 {
		style.weights[rulesScore] = rulesWeight
	}
	var best *state
	var parts scores
	top := -1.
	consider := func(s *state) float64 {
		reward, c := x.evaluate(s, &style.weights)
		if reward > top+1e-12 {
			if top, parts, best = reward, c, s; s.reused {
				best = x.finished(s)
			}
		}
		return reward
	}
	for _, s := range x.seeds {
		consider(s)
	}

	root := x.node(x.initialState(), nil)
	done := 0
	for ; done < iterations && time.Now().Before(until); done++ {
		if err := x.ctx.Err(); err != nil {
			panic(aborted{err})
		}
		n := root
		for len(n.untried) == 0 && len(n.children) > 0 {
			n = n.promising(x.cfg.Exploration)
		}
		if len(n.untried) > 0 {
			i := x.rng.Below(len(n.untried))
			a := n.untried[i]
			n.untried = slices.Delete(n.untried, i, i+1)
			s := x.clone(n.state)
			x.place(s, a.task, a.how)
			child := x.node(s, n)
			n.children = append(n.children, child)
			n = child
		}
		x.sim.set(n.state)
		x.rollout(style.bias)
		reward := consider(x.sim)
		for ; n != nil; n = n.parent {
			n.visits++
			n.value += reward
		}
	}

	plan := &Plan{Profile: name, Reward: top, Iterations: done, Blocks: make([][3]int, len(best.blocks)), state: best}
	for i, b := range best.blocks {
		plan.Blocks[i] = [3]int{int(x.tasks[b.task].ID), int(b.start), int(b.end)}
	}
	plan.Components = Components{
		Calibration: parts[calibrationScore], Deadline: parts[deadlineScore], Prereq: parts[prereqScore], Peak: parts[peakScore],
		Balance: parts[balanceScore], Churn: parts[churnScore], Earliness: parts[earlinessScore],
	}
	if style.weights[rulesScore] > 0 {
		plan.Components.Rules = &parts[rulesScore]
	}
	return plan
}

// promising is the child with the highest upper confidence bound. The logarithm is rounded because its
// last digit depends on the library, and it can decide a tie.
func (n *node) promising(exploration float64) *node {
	log := py.Round(math.Log(float64(n.visits)), 12)
	var best *node
	top := 0.
	for _, c := range n.children {
		visits := float64(c.visits)
		if bound := c.value/visits + float64(exploration*math.Sqrt(log/visits)); best == nil || bound > top {
			best, top = c, bound
		}
	}
	return best
}

// rollout completes the simulated schedule with random choices that favour urgent tasks.
func (x *search) rollout(bias [3]float64) {
	s := x.sim
	for s.left > 0 {
		var t int
		if x.rng.Float64() < 0.75 {
			t = x.byRank[s.urgent.first()]
		} else {
			t = s.open.nth(x.rng.Below(s.left))
		}
		x.place(s, t, x.draw(bias))
	}
}

func (x *search) draw(bias [3]float64) strategy {
	if len(x.strategies) > len(bias) && x.rng.Float64() < 0.30 {
		return byRules
	}
	r, sum := x.rng.Float64(), 0.
	for i, share := range bias {
		if sum += share; r <= sum {
			return strategy(i)
		}
	}
	return earliest
}

// seeds are schedules made without chance, which no result can be worse than.
func (p *problem) seeds() []*state {
	var out []*state
	for _, how := range p.strategies {
		out = append(out, p.greedy(p.initialState(), how))
	}
	if len(p.existing) > 0 {
		out = append(out, p.keepExisting())
	}
	return out
}

func (p *problem) greedy(s *state, how strategy) *state {
	for s.left > 0 {
		p.place(s, p.byRank[s.urgent.first()], how)
	}
	return s
}

// keepExisting leaves the blocks on the calendar where they are, if they still fit, and fills up.
func (p *problem) keepExisting() *state {
	s := p.initialState()
	blocks := make([][]existing, len(p.tasks))
	for _, b := range p.existing {
		blocks[b.task] = append(blocks[b.task], b)
	}
	for _, t := range p.topological() {
		if !p.done(s, t) && !p.unlocked(s, t) {
			continue // a prerequisite is incomplete
		}
		slices.SortStableFunc(blocks[t], func(a, b existing) int { return cmp.Compare(a.start, b.start) })
		for _, b := range blocks[t] {
			if p.done(s, t) || b.start < p.readyTime(s, t) || b.start >= p.horizonEnd {
				break
			}
			d, length := b.start/day, b.end-b.start
			interval := slices.IndexFunc(s.free[d], func(x span) bool { return int(x.from) <= b.start && b.end <= int(x.to) })
			if interval < 0 || length != p.tasks[t].chunks[s.progress[t]] || int(s.load[d])+length > p.cfg.MaxDailyMinutes {
				break
			}
			if p.hasHardRules() {
				if c := p.policy.candidate(s, t, d, length, b.start); !p.policy.allows(&c, b.start) {
					break // a rule forbids this block now: find it another place
				}
			}
			p.commit(s, t, d, interval, b.start, length, kept)
		}
	}
	return p.greedy(s, earliest)
}

// topological lists the tasks by urgency, but prerequisites first.
func (p *problem) topological() []int {
	order, seen := make([]int, 0, len(p.tasks)), make([]bool, len(p.tasks))
	var visit func(t int)
	visit = func(t int) {
		if seen[t] {
			return
		}
		seen[t] = true
		for _, d := range p.tasks[t].deps {
			visit(d)
		}
		order = append(order, t)
	}
	for _, t := range p.byRank {
		visit(t)
	}
	return order
}
