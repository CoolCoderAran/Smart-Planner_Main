// Package mcts plans study blocks with a Monte Carlo tree search. It is a port of
// backend/mcts_scheduler.py and backend/symbolic_policy.py, which stay the reference: the same
// request, seed and number of iterations lead to the same random draws, the same floating-point
// operations in the same order (products are converted explicitly, so that no processor fuses them
// with an addition) and therefore the same plan. tests/integration/test_go_engine_parity.py holds it
// to that.
package mcts

import (
	"encoding/json"
	"fmt"
	"math/big"
	"time"

	"syllabix/engine/internal/lisp"
)

const (
	day      = 1440
	minChunk = 15
)

// Limits on what a request may ask for. They are far above what the app sends.
const (
	maxTasks  = 2000
	maxChunks = 20_000
	maxEvents = 5000
	maxRules  = 100
	maxTime   = 1 << 40 // minutes; keeps sums far from overflowing
)

// Request is a scheduling problem. All times are wall-clock minutes from local midnight of day0, so
// the caller, who knows time zones and daylight saving, decides what time is unavailable.
type Request struct {
	Tasks    []Task       `json:"tasks"`
	Busy     [][2]int     `json:"busy"`     // start and end of unavailable time, before buffers are added
	Existing [][3]int64   `json:"existing"` // task id, start and end of the study blocks on the calendar now
	Events   []lisp.Event `json:"events"`   // the calendar as rules see it
	Rules    []Rule       `json:"rules"`
	Config   Config       `json:"config"`
	Explain  bool         `json:"explain"` // add a proof trace to every plan
}

type Task struct {
	ID         int64   `json:"id"`
	Title      string  `json:"title"`
	Course     string  `json:"course"`
	Minutes    int     `json:"minutes"` // work left, scaled by the student's focus velocity
	Deadline   *int    `json:"deadline"`
	Release    *int    `json:"release"` // not before this
	Priority   int     `json:"priority"`
	Difficulty int     `json:"difficulty"`
	DependsOn  []int64 `json:"depends_on"`
	Estimate   int     `json:"estimate"` // the student's own estimate; 0 when there is none
}

type Rule struct {
	Name     string `json:"name"`
	Priority int    `json:"priority"`
	Code     string `json:"code"`
}

// Config has the fields of SchedulerConfig. There are no defaults here: the Python side knows them.
type Config struct {
	Day0              string        `json:"day0"` // YYYY-MM-DD
	Now               int           `json:"now"`
	HorizonDays       int           `json:"horizon_days"`
	WorkStart         int           `json:"work_start"`
	WorkEnd           int           `json:"work_end"`
	WorkDays          []int         `json:"work_days"` // 0 is Monday
	PeakStart         int           `json:"peak_start"`
	PeakEnd           int           `json:"peak_end"`
	BufferMinutes     int           `json:"buffer_minutes"`
	BlockMinutes      int           `json:"block_minutes"`
	MaxDailyMinutes   int           `json:"max_daily_minutes"`
	SlotMinutes       int           `json:"slot_minutes"`
	LeadMinutes       int           `json:"lead_minutes"`
	Iterations        int           `json:"iterations"`     // for all profiles together
	TimeBudgetMS      int           `json:"time_budget_ms"` // for all profiles together
	Seed              json.Number   `json:"seed"`
	ChurnHorizonHours int           `json:"churn_horizon_hours"`
	Exploration       float64       `json:"exploration"`
	MaxBranchingTasks int           `json:"max_branching_tasks"`
	Profiles          []string      `json:"profiles"`
	VelocityCV        float64       `json:"velocity_cv"`
	EnergyCurve       []float64     `json:"energy_curve"` // none, or one value for each hour
	PriorityFirst     bool          `json:"priority_first"`
	UserProfile       *lisp.Profile `json:"user_profile"`
}

// Invalid is an error in the request itself.
type Invalid string

func (e Invalid) Error() string { return string(e) }

func invalid(format string, args ...any) error { return Invalid(fmt.Sprintf(format, args...)) }

func (r *Request) validate() error {
	c := &r.Config
	for _, x := range []struct {
		name       string
		value      int
		least, max int
	}{
		{"number of tasks", len(r.Tasks), 0, maxTasks}, {"number of busy times", len(r.Busy), 0, 2 * maxEvents},
		{"number of existing blocks", len(r.Existing), 0, maxEvents}, {"number of events", len(r.Events), 0, maxEvents},
		{"number of rules", len(r.Rules), 0, maxRules},
		{"now", c.Now, 0, day - 1}, {"horizon_days", c.HorizonDays, 1, 366}, {"work_start", c.WorkStart, 0, day}, {"work_end", c.WorkEnd, 0, day},
		{"peak_start", c.PeakStart, 0, day}, {"peak_end", c.PeakEnd, 0, day}, {"buffer_minutes", c.BufferMinutes, 10, day},
		{"block_minutes", c.BlockMinutes, 1, day}, {"max_daily_minutes", c.MaxDailyMinutes, 0, day}, {"slot_minutes", c.SlotMinutes, 1, day},
		{"lead_minutes", c.LeadMinutes, 0, 366 * day}, {"iterations", c.Iterations, 1, 20_000}, {"time_budget_ms", c.TimeBudgetMS, 0, 10_000},
		{"churn_horizon_hours", c.ChurnHorizonHours, 0, 366 * 24}, {"max_branching_tasks", c.MaxBranchingTasks, 1, 100},
		{"number of profiles", len(c.Profiles), 1, 10},
	} {
		if x.value < x.least || x.value > x.max {
			return invalid("%s must be between %d and %d, not %d", x.name, x.least, x.max, x.value)
		}
	}
	for _, d := range c.WorkDays {
		if d < 0 || d > 6 {
			return invalid("work_days must be 0 to 6, not %d", d)
		}
	}
	for _, name := range c.Profiles {
		if _, ok := profiles[name]; !ok {
			return invalid("no such profile: %q", name)
		}
	}
	if n := len(c.EnergyCurve); n != 0 && n != 24 {
		return invalid("energy_curve needs 24 values, not %d", n)
	}
	if c.UserProfile == nil {
		c.UserProfile = lisp.DefaultProfile()
	}
	if n := len(c.UserProfile.Energy); n != 24 {
		return invalid("user_profile.energy needs 24 values, not %d", n)
	}
	inRange := func(v int) bool { return v > -maxTime && v < maxTime }
	chunks := 0
	for i := range r.Tasks {
		t := &r.Tasks[i]
		if t.Minutes > maxChunks*minChunk || chunks > maxChunks {
			return invalid("too much work to plan")
		}
		chunks += max(0, t.Minutes)/max(minChunk, min(c.BlockMinutes, c.MaxDailyMinutes)) + 1
		if t.Deadline != nil && !inRange(*t.Deadline) || t.Release != nil && !inRange(*t.Release) {
			return invalid("task %d: deadline or release is out of range", t.ID)
		}
	}
	for _, b := range r.Busy {
		if !inRange(b[0]) || !inRange(b[1]) || b[1] < b[0] {
			return invalid("busy time %v is out of range", b)
		}
	}
	return nil
}

func (c *Config) seed() (*big.Int, error) {
	seed, ok := new(big.Int).SetString(string(c.Seed), 10)
	if !ok || len(c.Seed) > 100 {
		return nil, invalid("seed must be an integer")
	}
	return seed, nil
}

// calendar returns the dates that slots of a plan can fall on, and the weekday of the first.
func (c *Config) calendar() (dates []string, weekday int, err error) {
	first, err := time.Parse(time.DateOnly, c.Day0)
	if err != nil {
		return nil, 0, invalid("day0 must be a date like 2026-01-31")
	}
	for d := range c.HorizonDays + 1 {
		dates = append(dates, first.AddDate(0, 0, d).Format(time.DateOnly))
	}
	return dates, (int(first.Weekday()) + 6) % 7, nil
}
