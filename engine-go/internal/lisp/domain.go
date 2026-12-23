package lisp

import (
	"fmt"
	"math"
	"strings"

	"syllabix/engine/internal/py"
)

// What a rule can look at. Times are minutes from local midnight of day 0. Rules reach these values
// only through the accessors below, which check their arguments and can't modify anything.

const minutesPerDay = 1440

// BackToBackMinutes is how close the previous block must end for prev-task to be set.
const BackToBackMinutes = 30

type Task struct {
	ID         int64   `json:"id"`
	Title      string  `json:"title"`
	Course     string  `json:"course"`
	Priority   int     `json:"priority"`
	Difficulty int     `json:"difficulty"`
	Duration   int     `json:"duration"` // remaining minutes, scaled by the student's focus velocity
	Deadline   *int    `json:"deadline"`
	Estimate   int     `json:"estimate"` // the student's own estimate; 0 when unknown
	DependsOn  []int64 `json:"depends_on"`

	deps Value
}

// Prepare must be called before a rule sees the task.
func (t *Task) Prepare() *Task {
	if t.Course == "" {
		t.Course = "General"
	}
	ids := make([]Value, len(t.DependsOn))
	for i, d := range t.DependsOn {
		ids[i] = d
	}
	t.deps = mkList(ids)
	return t
}

func (t *Task) String() string { return fmt.Sprintf("#<task %d %s>", t.ID, brief(t.Title)) }

type Slot struct {
	Start     int    `json:"start"`
	End       int    `json:"end"`
	Weekday   int    `json:"weekday"`    // 0 is Monday
	LoadToday int    `json:"load_today"` // minutes of other study blocks that day
	Date      string `json:"date"`
}

func (s *Slot) day() int { return py.FloorDiv(s.Start, minutesPerDay) }

func (s *Slot) String() string {
	return fmt.Sprintf("#<slot %s %.2fh-%.2fh>", s.Date, float64(py.Mod(s.Start, minutesPerDay))/60, float64(s.End-s.day()*minutesPerDay)/60)
}

type Event struct {
	Title   string `json:"title"`
	Start   int    `json:"start"`
	End     int    `json:"end"`
	AllDay  bool   `json:"all_day"`
	Busy    bool   `json:"busy"`
	Visible bool   `json:"visible"`
}

func (e *Event) String() string { return "#<event " + brief(e.Title) + ">" }

// State is the calendar around a slot.
type State struct{ byDay map[int]Value }

// NewState files the events under every day they touch, up to the end of the horizon.
func NewState(events []Event, horizon int) *State {
	days := map[int][]Value{}
	for i := range events {
		e := &events[i]
		if e.End <= e.Start {
			continue
		}
		last := min(horizon, py.FloorDiv(e.End-1, minutesPerDay)+1)
		for d := max(0, py.FloorDiv(e.Start, minutesPerDay)); d < last; d++ {
			days[d] = append(days[d], e)
		}
	}
	s := &State{map[int]Value{}}
	for d, list := range days {
		s.byDay[d] = mkList(list)
	}
	return s
}

func (*State) String() string { return "#<schedule-state>" }

type Prefs struct {
	WorkStart    int `json:"work_start"`
	WorkEnd      int `json:"work_end"`
	PeakStart    int `json:"peak_start"`
	PeakEnd      int `json:"peak_end"`
	MaxDaily     int `json:"max_daily_minutes"`
	BlockMinutes int `json:"block_minutes"`
}

func (*Prefs) String() string { return "#<prefs>" }

type Now struct{ Minutes int }

func (*Now) String() string { return "#<now>" }

// Profile is the student's learned velocity (log multipliers) and energy in each of the 24 hours.
type Profile struct {
	Global float64            `json:"global_log"`
	Course map[string]float64 `json:"course_log"`
	Size   map[string]float64 `json:"size_log"`
	Energy []float64          `json:"energy"`
}

func (*Profile) String() string { return "#<user-profile>" }

// DefaultProfile is what rules see before there is any telemetry.
func DefaultProfile() *Profile {
	p := &Profile{Energy: make([]float64, 24)}
	for h := range p.Energy {
		p.Energy[h] = 0.75
	}
	return p
}

func (p *Profile) multiplier(course string, estimate int) float64 {
	key := strings.Join(py.Fields(py.Lower(course)), " ")
	if key == "" {
		key = "general"
	}
	size := "deep"
	if estimate <= 30 {
		size = "short"
	} else if estimate <= 60 {
		size = "medium"
	}
	excess := func(scopes map[string]float64, name string) float64 {
		if x, ok := scopes[name]; ok {
			return x - p.Global
		}
		return 0
	}
	mu := p.Global + excess(p.Course, key) + excess(p.Size, size)
	return min(2.5, max(0.5, math.Exp(mu)))
}

func want[T any](x Value, who, what string) T {
	v, ok := x.(T)
	if !ok {
		fail(RuntimeError, "%s: expected a %s, got %s", who, what, brief(x))
	}
	return v
}

func init() {
	accessor := func(name string, types []string, fn builtinFn) *Builtin {
		b := def(name, len(types), len(types), fn)
		b.types = types
		return b
	}
	ofTask := func(name string, get func(t *Task) Value) {
		accessor(name, []string{"task"}, func(_ *Machine, args []Value) Value { return get(want[*Task](args[0], name, "task")) })
	}
	ofSlot := func(name string, get func(s *Slot) Value) {
		accessor(name, []string{"slot"}, func(_ *Machine, args []Value) Value { return get(want[*Slot](args[0], name, "slot")) })
	}
	ofEvent := func(name string, traced bool, get func(e *Event) Value) {
		accessor(name, []string{"event"}, func(_ *Machine, args []Value) Value {
			return get(want[*Event](args[0], name, "event"))
		}).traced = traced
	}
	ofPrefs := func(name string, get func(p *Prefs) Value) {
		accessor(name, []string{"prefs"}, func(_ *Machine, args []Value) Value { return get(want[*Prefs](args[0], name, "prefs")) })
	}

	level := func(t *Task) int {
		if t.Priority >= 1 && t.Priority <= 3 {
			return t.Priority
		}
		return 4
	}
	priorities := []Value{nil, Symbol(":p1"), Symbol(":p2"), Symbol(":p3"), Symbol(":p4")}
	ofTask("task-priority", func(t *Task) Value { return priorities[level(t)] })
	ofTask("task-priority-level", func(t *Task) Value { return int64(level(t)) })
	ofTask("task-duration", func(t *Task) Value { return int64(t.Duration) })
	ofTask("task-depends-on", func(t *Task) Value { return t.deps })
	ofTask("task-course", func(t *Task) Value { return t.Course })
	ofTask("task-title", func(t *Task) Value { return t.Title })
	ofTask("task-id", func(t *Task) Value { return t.ID })
	ofTask("task-difficulty", func(t *Task) Value { return int64(t.Difficulty) })
	accessor("task-due-in-hours", []string{"task", "now"}, func(_ *Machine, args []Value) Value {
		t, now := want[*Task](args[0], "task-due-in-hours", "task"), want[*Now](args[1], "task-due-in-hours", "now")
		if t.Deadline == nil {
			return nil
		}
		return float64(*t.Deadline-now.Minutes) / 60
	})
	accessor("context-switch?", []string{"task?", "task?"}, func(_ *Machine, args []Value) Value {
		if args[0] == nil || args[1] == nil {
			return nil
		}
		a, b := want[*Task](args[0], "context-switch?", "task"), want[*Task](args[1], "context-switch?", "task")
		return asBool(py.Lower(py.Strip(a.Course)) != py.Lower(py.Strip(b.Course)))
	}).traced = true

	ofSlot("slot-hour", func(s *Slot) Value { return float64(s.Start-s.day()*minutesPerDay) / 60 })
	ofSlot("slot-end-hour", func(s *Slot) Value { return float64(s.End-s.day()*minutesPerDay) / 60 })
	ofSlot("slot-minutes", func(s *Slot) Value { return int64(s.End - s.Start) })
	weekdays := []Value{Symbol(":mon"), Symbol(":tue"), Symbol(":wed"), Symbol(":thu"), Symbol(":fri"), Symbol(":sat"), Symbol(":sun")}
	ofSlot("slot-day-of-week", func(s *Slot) Value { return weekdays[s.Weekday] })
	ofSlot("slot-days-from-today", func(s *Slot) Value { return int64(s.day()) })
	ofSlot("slot-date", func(s *Slot) Value { return s.Date })
	accessor("slot-load-today", []string{"state", "slot"}, func(_ *Machine, args []Value) Value {
		want[*State](args[0], "slot-load-today", "schedule state")
		return int64(want[*Slot](args[1], "slot-load-today", "slot").LoadToday)
	})
	accessor("is-peak-window?", []string{"slot", "prefs"}, func(_ *Machine, args []Value) Value {
		s, p := want[*Slot](args[0], "is-peak-window?", "slot"), want[*Prefs](args[1], "is-peak-window?", "prefs")
		minute := s.Start - s.day()*minutesPerDay
		return asBool(p.PeakStart <= minute && minute < p.PeakEnd)
	}).traced = true

	accessor("day-events", []string{"state", "slot"}, func(_ *Machine, args []Value) Value {
		state, s := want[*State](args[0], "day-events", "schedule state"), want[*Slot](args[1], "day-events", "slot")
		return state.byDay[s.day()]
	})
	ofEvent("event-title", false, func(e *Event) Value { return e.Title })
	ofEvent("event-start-hour", false, func(e *Event) Value { return float64(py.Mod(e.Start, minutesPerDay)) / 60 })
	ofEvent("event-end-hour", false, func(e *Event) Value {
		return float64(e.End-py.FloorDiv(e.Start, minutesPerDay)*minutesPerDay) / 60
	})
	accessor("minutes-since-event-end", []string{"event", "slot"}, func(_ *Machine, args []Value) Value {
		e, s := want[*Event](args[0], "minutes-since-event-end", "event"), want[*Slot](args[1], "minutes-since-event-end", "slot")
		return int64(s.Start - e.End)
	})
	ofEvent("all-day-busy?", true, func(e *Event) Value { return asBool(e.AllDay && e.Busy) })
	ofEvent("calendar-visible?", true, func(e *Event) Value { return asBool(e.Visible) })

	accessor("calibrated-duration", []string{"task", "profile"}, func(_ *Machine, args []Value) Value {
		t, p := want[*Task](args[0], "calibrated-duration", "task"), want[*Profile](args[1], "calibrated-duration", "user profile")
		estimate := t.Estimate
		if estimate == 0 {
			estimate = t.Duration
		}
		return int64(math.RoundToEven(float64(estimate) * p.multiplier(t.Course, estimate)))
	})
	accessor("user-energy-at-hour", []string{"slot", "profile"}, func(_ *Machine, args []Value) Value {
		s, p := want[*Slot](args[0], "user-energy-at-hour", "slot"), want[*Profile](args[1], "user-energy-at-hour", "user profile")
		return p.Energy[(s.Start-s.day()*minutesPerDay)/60%24]
	})
	accessor("user-velocity", []string{"profile"}, func(_ *Machine, args []Value) Value {
		return py.Round(math.Exp(want[*Profile](args[0], "user-velocity", "user profile").Global), 3)
	})

	hours := func(name string, get func(p *Prefs) int) {
		ofPrefs(name, func(p *Prefs) Value { return float64(get(p)) / 60 })
	}
	hours("prefs-peak-start", func(p *Prefs) int { return p.PeakStart })
	hours("prefs-peak-end", func(p *Prefs) int { return p.PeakEnd })
	hours("prefs-work-start", func(p *Prefs) int { return p.WorkStart })
	hours("prefs-work-end", func(p *Prefs) int { return p.WorkEnd })
	ofPrefs("prefs-max-daily-minutes", func(p *Prefs) Value { return int64(p.MaxDaily) })
	ofPrefs("prefs-block-minutes", func(p *Prefs) Value { return int64(p.BlockMinutes) })
}
