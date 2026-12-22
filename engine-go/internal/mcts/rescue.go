package mcts

import (
	"context"
	"errors"
	"log"
	"math"
	"runtime/debug"
	"slices"
	"sync"
	"time"

	"syllabix/engine/internal/lisp"
)

// RescueRequest asks for the three "Rescue My Week" plans. Its config has the student's own limits;
// each plan bends them in its own way, like crisis_recovery.propose.
type RescueRequest struct {
	Request
	SustainableMinutes int `json:"sustainable_minutes"` // of study a day; 0 when unknown
}

type RescueReply struct {
	LispEngine string        `json:"lisp_engine"`
	Plans      []*RescuePlan `json:"plans"` // minimal churn, protected, sprint
	Cycles     [][]int64     `json:"cycles"`
	ElapsedMS  float64       `json:"elapsed_ms"`
}

type RescuePlan struct {
	Key   string `json:"key"`
	Label string `json:"label"`
	*Plan
	Rules         *RuleReport `json:"rules,omitempty"`
	Metrics       Metrics     `json:"metrics"`
	ParetoOptimal bool        `json:"pareto_optimal"`
	Overridden    []string    `json:"overridden_rules"` // soft rules that are not looked at
	Deferred      []Leftover  `json:"deferred"`         // optional work that no longer fits
}

// Metrics are what the plans are compared by.
type Metrics struct {
	MissedMinutes    int `json:"missed_minutes"` // due in the days planned, but late or without a slot
	DeadlinesMissed  int `json:"deadlines_missed"`
	P1Missed         int `json:"p1_missed"`
	MovedBlocks      int `json:"moved_blocks"`
	PeakDailyMinutes int `json:"peak_daily_minutes"`
	Blocks           int `json:"blocks"`
}

type Leftover struct {
	TaskID  int64 `json:"task_id"`
	Minutes int   `json:"minutes"`
}

// Rescue searches the three plans side by side; they share nothing but the compiled rules.
func Rescue(ctx context.Context, r *RescueRequest) (*RescueReply, error) {
	started := time.Now()
	r.Config.PriorityFirst = false
	if err := r.validate(); err != nil {
		return nil, err
	}
	sustainable := r.SustainableMinutes
	if sustainable == 0 {
		sustainable = int(math.RoundToEven(0.75 * float64(r.Config.MaxDailyMinutes)))
	}
	plans := []*RescuePlan{
		{Key: "minimal_churn", Label: "Minimal Churn"}, {Key: "protected", Label: "Protected Sleep & Buffer"}, {Key: "sprint", Label: "Sprint Mode"},
	}
	requests := make([]Request, len(plans))
	for i := range requests {
		requests[i] = r.Request // the slices are shared, and only read
	}
	churn, protected, sprint := &requests[0], &requests[1], &requests[2]
	churn.Config.Profiles, churn.Config.ChurnHorizonHours = []string{"rescue_minimal_churn"}, r.Config.HorizonDays*24
	protected.Config.Profiles = []string{"rescue_protected"}
	protected.Config.MaxDailyMinutes = max(60, min(r.Config.MaxDailyMinutes, sustainable))
	protected.Config.BufferMinutes = min(45, r.Config.BufferMinutes+10)
	sprint.Config.Profiles, sprint.Config.PriorityFirst = []string{"rescue_sprint"}, true
	sprint.Rules = nil
	for _, x := range r.Rules {
		rule, err := lisp.CompileCached(x.Code)
		if err != nil {
			return nil, invalid("rule %q: %v", x.Name, err)
		}
		if rule.Kind == "hard" {
			sprint.Rules = append(sprint.Rules, x)
		} else {
			plans[2].Overridden = append(plans[2].Overridden, x.Name)
		}
	}

	out := &RescueReply{LispEngine: lisp.EngineVersion, Plans: plans}
	errs := make([]error, len(plans))
	var wg sync.WaitGroup
	for i, x := range plans {
		wg.Go(func() {
			defer func() { // net/http only looks after its own goroutine
				if x := recover(); x != nil {
					log.Printf("panic: %v\n%s", x, debug.Stack())
					errs[i] = errors.New("internal error")
				}
			}()
			p, err := newProblem(ctx, &requests[i])
			if err != nil {
				errs[i] = err
				return
			}
			solution, err := p.solve(ctx, started, r.Explain)
			if err != nil {
				errs[i] = err
				return
			}
			x.Plan, x.Rules = solution.Plans[0], solution.Rules
			x.Metrics = p.metrics(x.Plan, r.Existing)
			if x.Key == "protected" {
				x.Deferred = p.optional(x.Plan)
			}
			if i == 0 {
				out.Cycles = solution.Cycles
			}
		})
	}
	wg.Wait()
	for _, err := range errs {
		if err != nil {
			return nil, err
		}
	}
	for _, x := range plans {
		x.ParetoOptimal = !slices.ContainsFunc(plans, func(other *RescuePlan) bool { return other.Metrics.dominates(x.Metrics) })
		if x.Overridden == nil {
			x.Overridden = []string{}
		}
		if x.Deferred == nil {
			x.Deferred = []Leftover{}
		}
	}
	out.ElapsedMS = math.Round(time.Since(started).Seconds()*1e5) / 100
	return out, nil
}

func (p *problem) metrics(plan *Plan, calendar [][3]int64) Metrics {
	s := plan.state
	m := Metrics{Blocks: len(s.blocks)}
	missed := make([]bool, len(p.tasks))
	planned := map[[2]int64]bool{}
	for _, b := range s.blocks {
		t := &p.tasks[b.task]
		if int(b.end) > t.deadline {
			missed[b.task] = true
		} else if t.deadline <= p.horizonEnd {
			m.MissedMinutes -= int(b.end - b.start)
		}
		planned[[2]int64{t.ID, int64(b.start)}] = true
	}
	for i := range p.tasks {
		t := &p.tasks[i]
		if t.deadline > p.horizonEnd {
			continue // nothing is missed when work that is not due yet gets no slot
		}
		m.MissedMinutes += t.Minutes
		if missed[i] || !p.done(s, i) {
			m.DeadlinesMissed++
			if t.Priority == 1 {
				m.P1Missed++
			}
		}
	}
	for _, b := range calendar {
		if !planned[[2]int64{b[0], b[1]}] {
			m.MovedBlocks++
		}
	}
	m.PeakDailyMinutes = int(slices.Max(s.load))
	return m
}

// dominates: as good in every respect the student cares about, and better in one.
func (m Metrics) dominates(o Metrics) bool {
	return m.MissedMinutes <= o.MissedMinutes && m.MovedBlocks <= o.MovedBlocks && m.PeakDailyMinutes <= o.PeakDailyMinutes &&
		(m.MissedMinutes < o.MissedMinutes || m.MovedBlocks < o.MovedBlocks || m.PeakDailyMinutes < o.PeakDailyMinutes)
}

// optional lists work without a deadline or of low priority that the plan leaves out.
func (p *problem) optional(plan *Plan) []Leftover {
	var out []Leftover
	for i := range p.tasks {
		t := &p.tasks[i]
		if p.done(plan.state, i) || t.Priority < 3 && t.deadline != forever {
			continue
		}
		left := t.minutes
		for _, m := range t.chunks[:plan.state.progress[i]] {
			left -= m
		}
		out = append(out, Leftover{t.ID, left})
	}
	return out
}
