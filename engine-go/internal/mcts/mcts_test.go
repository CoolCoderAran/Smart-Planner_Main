package mcts

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math"
	"math/big"
	"math/rand/v2"
	"os"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"syllabix/engine/internal/lisp"
	"syllabix/engine/internal/py"
)

// That plans are the same as Python's is checked by tests/integration/test_go_engine_parity.py. The
// tests here need nothing but Go: they check what must hold for any plan.

const (
	noLateMath = `(defrule no-late-math :hard "No math after 7 PM." (task slot)
		(not (and (string-equal (task-course task) "Math") (>= (slot-hour slot) 19.0))))`
	shortDays        = "(defrule short-days :hard (state slot) (<= (+ (slot-load-today state slot) (slot-minutes slot)) 120))"
	neverMath        = `(defrule never-math :hard (task) (not (string-equal (task-course task) "Math")))`
	afternoonHistory = `(defrule afternoon-history :soft (task slot) (if (and (string-equal (task-course task) "History") (>= (slot-hour slot) 15)) 40 0))`
	fewerSwitches    = "(defrule fewer-switches :soft (task prev-task) (if (context-switch? prev-task task) -40 0))"
	breaksOnTask3    = "(defrule fragile :hard (task) (if (= (task-id task) 3) (car 5) t))"
	noScoreForTask3  = "(defrule picky :soft (task) (if (= (task-id task) 3) (task-title task) 10))"
	takesLong        = "(defun wait (n) (if (> n 0) (wait (- n 1)) t)) (defrule takes-long :hard (task) (wait 90))"
)

func rules(sources ...string) []Rule {
	out := make([]Rule, len(sources))
	for i, code := range sources {
		out[i] = Rule{Name: strings.Fields(code)[1], Priority: 10 * i, Code: code}
	}
	return out
}

func number(n int) *int { return &n }

// week is a request with ordinary settings: a Monday, 8 AM.
func week(tasks ...Task) *Request {
	return &Request{Tasks: tasks, Config: Config{
		Day0: "2027-01-04", Now: 480, HorizonDays: 7, WorkStart: 540, WorkEnd: 1320, WorkDays: []int{0, 1, 2, 3, 4, 5, 6}, PeakStart: 540, PeakEnd: 720,
		BufferMinutes: 10, BlockMinutes: 50, MaxDailyMinutes: 240, SlotMinutes: 15, LeadMinutes: 15, Iterations: 90, TimeBudgetMS: 10_000, Seed: "7",
		ChurnHorizonHours: 48, Exploration: 0.7, MaxBranchingTasks: 4, Profiles: []string{"recommended", "balanced_pacing", "front_loaded"}, VelocityCV: 0.25,
	}}
}

func randomWeek(seed uint64) *Request {
	rng := rand.New(rand.NewPCG(seed, 0))
	pick := func(values ...int) int { return values[rng.IntN(len(values))] }
	r := week()
	c := &r.Config
	c.Now, c.HorizonDays, c.WorkStart = rng.IntN(day), pick(1, 3, 7, 14), pick(0, 510, 540, 840)
	c.WorkEnd = min(day, c.WorkStart+pick(120, 480, 720, 900))
	c.BufferMinutes, c.BlockMinutes, c.MaxDailyMinutes, c.SlotMinutes = pick(10, 15, 30), pick(25, 50, 90), pick(45, 120, 240, 480), pick(5, 15, 30)
	c.Seed, c.PriorityFirst = json.Number(fmt.Sprint(rng.Uint64())), rng.IntN(4) == 0
	if rng.IntN(3) == 0 {
		c.WorkDays = []int{1, 3, 5}
	}
	if rng.IntN(2) == 0 {
		for range 24 {
			c.EnergyCurve = append(c.EnergyCurve, rng.Float64())
		}
	}
	for i := range pick(0, 1, 5, 12, 25) {
		t := Task{ID: int64(i + 1), Title: fmt.Sprintf("Task %d", i), Course: []string{"Math", "History", "Physics"}[rng.IntN(3)], Minutes: pick(0, 15, 50, 95, 300), Priority: rng.IntN(5), Difficulty: rng.IntN(5)}
		if rng.IntN(3) > 0 {
			t.Deadline = number(rng.IntN(10*day) - day)
		}
		if rng.IntN(5) == 0 {
			t.Release = number(rng.IntN(4 * day))
		}
		for range pick(0, 0, 1, 2) {
			t.DependsOn = append(t.DependsOn, int64(rng.IntN(30))) // some don't exist, some make cycles
		}
		r.Tasks = append(r.Tasks, t)
		if rng.IntN(3) == 0 {
			start := int64(rng.IntN(5 * day))
			r.Existing = append(r.Existing, [3]int64{t.ID, start, start + int64(c.BlockMinutes)})
		}
	}
	for range pick(0, 3, 15) {
		start := rng.IntN(8*day) - day
		end := start + pick(0, 30, 60, 180, day)
		r.Busy = append(r.Busy, [2]int{start, end})
		r.Events = append(r.Events, lisp.Event{Title: "Lecture", Start: start, End: end, Busy: true, Visible: true})
	}
	all := rules(noLateMath, shortDays, afternoonHistory, fewerSwitches, breaksOnTask3)
	rng.Shuffle(len(all), func(i, j int) { all[i], all[j] = all[j], all[i] })
	r.Rules = all[:rng.IntN(len(all)+1)]
	return r
}

// check holds a plan against the request, with nothing but its blocks.
func check(t *testing.T, r *Request, plan *Plan) {
	t.Helper()
	c := &r.Config
	byID, planned, end := map[int64]*Task{}, map[int64]int{}, map[int64]int{}
	for i := range r.Tasks {
		if r.Tasks[i].Minutes > 0 {
			byID[r.Tasks[i].ID] = &r.Tasks[i]
		}
	}
	size := func(x *Task) (n int) {
		for _, m := range splitChunks(x.Minutes, c.BlockMinutes, c.MaxDailyMinutes) {
			n += m
		}
		return n
	}
	active := func(name string) bool {
		return slices.ContainsFunc(r.Rules, func(x Rule) bool { return x.Name == name })
	}
	load := make([]int, c.HorizonDays)
	for _, b := range plan.Blocks { // in the order they were placed
		id, from, to := int64(b[0]), b[1], b[2]
		x, d, clock := byID[id], b[1]/day, b[1]%day
		if x == nil || to <= from || to > (d+1)*day {
			t.Fatalf("no such block: %v", b)
		}
		if from < c.Now+c.LeadMinutes || x.Release != nil && from < *x.Release || clock < c.WorkStart || clock+to-from > c.WorkEnd || !slices.Contains(c.WorkDays, d%7) {
			t.Errorf("%v is outside the time available", b)
		}
		if load[d] += to - from; load[d] > c.MaxDailyMinutes {
			t.Errorf("day %d has %d minutes", d, load[d])
		}
		if from < end[id] {
			t.Errorf("%v comes before the task's previous block", b)
		}
		for _, dep := range x.DependsOn {
			if need := byID[dep]; need != nil && (planned[dep] != size(need) || end[dep] > from) {
				t.Errorf("%v starts before task %d is complete", b, dep)
			}
		}
		planned[id], end[id] = planned[id]+to-from, to
		if active("no-late-math") && x.Course == "Math" && clock >= 19*60 {
			t.Errorf("%v breaks no-late-math", b)
		}
		if active("short-days") && load[d] > 120 {
			t.Errorf("%v breaks short-days", b)
		}
	}
	for id, n := range planned {
		if n > size(byID[id]) {
			t.Errorf("task %d has %d minutes planned of %d", id, n, byID[id].Minutes)
		}
	}
	blocks := slices.Clone(plan.Blocks)
	for _, b := range r.Busy {
		if b[1] > b[0] {
			blocks = append(blocks, [3]int{-1, b[0], b[1]})
		}
	}
	slices.SortFunc(blocks, func(a, b [3]int) int { return a[1] - b[1] })
	busyUntil, blockUntil := -9999, -9999
	for _, b := range blocks {
		if b[0] >= 0 && b[1] < max(busyUntil, blockUntil)+c.BufferMinutes || b[0] < 0 && b[1] < blockUntil+c.BufferMinutes {
			t.Errorf("%v overlaps what is before it, or leaves no break", b)
		}
		if b[0] >= 0 {
			blockUntil = b[2]
		} else {
			busyUntil = max(busyUntil, b[2])
		}
	}
	if plan.Reward < 0 || plan.Reward > 1 {
		t.Errorf("reward %v", plan.Reward)
	}
}

func solve(t *testing.T, r *Request) *Solution {
	t.Helper()
	out, err := Solve(context.Background(), r)
	if err != nil {
		t.Fatal(err)
	}
	if len(out.Plans) != len(r.Config.Profiles) {
		t.Fatalf("%d plans for %d profiles", len(out.Plans), len(r.Config.Profiles))
	}
	return out
}

func TestEveryPlanKeepsEveryConstraint(t *testing.T) {
	blocks := 0
	for seed := range uint64(400) {
		t.Run(fmt.Sprint(seed), func(t *testing.T) {
			r := randomWeek(seed)
			for _, plan := range solve(t, r).Plans {
				check(t, r, plan)
				blocks += len(plan.Blocks)
			}
		})
	}
	if blocks < 3000 {
		t.Errorf("only %d blocks were planned: the problems are too easy to get right", blocks)
	}
}

func asJSON(t *testing.T, v any) string {
	t.Helper()
	data, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func TestTheSameRequestAlwaysGetsTheSameAnswer(t *testing.T) {
	const problems, workers = 12, 6
	answers := make([][workers]string, problems)
	var wg sync.WaitGroup
	for w := range workers {
		wg.Go(func() {
			for i := range problems {
				i = (i + w) % problems // everybody works on something else
				r := randomWeek(uint64(i))
				r.Explain = true
				out, err := Solve(context.Background(), r)
				if err != nil {
					t.Error(err)
					return
				}
				out.ElapsedMS = 0
				answers[i][w] = asJSON(t, out)
			}
		})
	}
	wg.Wait()
	for i, all := range answers {
		for _, a := range all[1:] {
			if a != all[0] {
				t.Errorf("problem %d has two answers:\n%s\n%s", i, all[0], a)
			}
		}
	}
}

func TestPrerequisitesComeFirst(t *testing.T) {
	r := week(Task{ID: 1, Minutes: 60, Deadline: number(day), DependsOn: []int64{2}}, Task{ID: 2, Minutes: 60, DependsOn: []int64{3, 99}}, Task{ID: 3, Minutes: 100})
	for _, plan := range solve(t, r).Plans {
		check(t, r, plan)
		var order []int
		for _, b := range plan.Blocks {
			order = append(order, b[0])
		}
		if !slices.Equal(slices.Compact(order), []int{3, 2, 1}) {
			t.Errorf("%s: order %v", plan.Profile, order)
		}
	}
}

func TestTasksThatWaitForEachOtherAreReported(t *testing.T) {
	task := func(id int64, deps ...int64) Task { return Task{ID: id, Minutes: 30, DependsOn: deps} }
	for name, c := range map[string]struct {
		tasks  []Task
		cycles [][]int64
		alone  []int64 // can be planned
	}{
		"none":         {[]Task{task(1), task(2, 1), task(3, 1), task(4, 2, 3)}, [][]int64{}, []int64{1, 2, 3, 4}},
		"pair":         {[]Task{task(1, 2), task(2, 1), task(3)}, [][]int64{{1, 2}}, []int64{3}},
		"itself":       {[]Task{task(1, 1), task(2)}, [][]int64{{1}}, []int64{2}},
		"triangle":     {[]Task{task(1, 3), task(2, 1), task(3, 2), task(4, 3), task(5)}, [][]int64{{1, 2, 3}}, []int64{5}},
		"two":          {[]Task{task(1, 2), task(2, 1), task(3, 4, 1), task(4, 3), task(5)}, [][]int64{{1, 2}, {3, 4}}, []int64{5}},
		"finished one": {[]Task{task(1, 2), {ID: 2, Minutes: 0, DependsOn: []int64{1}}}, [][]int64{}, []int64{1}},
	} {
		t.Run(name, func(t *testing.T) {
			out := solve(t, week(c.tasks...))
			if asJSON(t, out.Cycles) != asJSON(t, c.cycles) {
				t.Errorf("cycles %v, want %v", out.Cycles, c.cycles)
			}
			var planned []int64
			for _, b := range out.Plans[0].Blocks {
				planned = append(planned, int64(b[0]))
			}
			if slices.Sort(planned); !slices.Equal(slices.Compact(planned), c.alone) {
				t.Errorf("planned %v, want %v", planned, c.alone)
			}
		})
	}
}

func TestHardRulesPruneSlots(t *testing.T) {
	r := week(Task{ID: 1, Course: "Math", Minutes: 600}, Task{ID: 2, Course: "History", Minutes: 600})
	r.Config.WorkStart = 18 * 60
	free := solve(t, r)
	r.Rules = rules(noLateMath)
	r.Explain = true
	bound := solve(t, r)
	late := func(plan *Plan) (n int) {
		for _, b := range plan.Blocks {
			if b[0] == 1 && b[1]%day >= 19*60 {
				n++
			}
		}
		return n
	}
	if late(free.Plans[0]) == 0 {
		t.Error("without the rule, no math was planned after 7 PM: this proves nothing")
	}
	for _, plan := range bound.Plans {
		if n := late(plan); n != 0 {
			t.Errorf("%s: %d math blocks after 7 PM", plan.Profile, n)
		}
		for _, step := range plan.Trace {
			if !slices.Equal(step.AllowedBy, []string{"no-late-math"}) || !strings.Contains(step.Why, "allowed by no-late-math") {
				t.Errorf("%+v", step)
			}
		}
	}
	x := bound.Rules
	if x.Pruned == 0 || x.Evaluations <= x.Pruned || len(x.Trace) != 1 || x.Trace[0].TaskID != 1 || x.Trace[0].Count != x.Pruned || !strings.HasPrefix(x.Trace[0].Message, "Blocked by rule `no-late-math`") {
		t.Errorf("%+v", x)
	}

	r.Rules = rules(neverMath, noLateMath)
	for _, plan := range solve(t, r).Plans {
		if slices.ContainsFunc(plan.Blocks, func(b [3]int) bool { return b[0] == 1 }) || len(plan.Blocks) == 0 {
			t.Errorf("%s: %v", plan.Profile, plan.Blocks)
		}
	}
}

func TestSoftRulesMoveBlocks(t *testing.T) {
	r := week(Task{ID: 1, Course: "History", Minutes: 50})
	r.Rules = rules(afternoonHistory)
	plan := solve(t, r).Plans[0]
	if len(plan.Blocks) != 1 || plan.Blocks[0][1]%day < 15*60 || plan.RuleScore != 40 || len(plan.Notes) != 1 || plan.Notes[0].Delta != 40 || *plan.Components.Rules <= 0.5 {
		t.Errorf("%+v", plan)
	}
}

func TestABrokenRuleIsSwitchedOffAndReported(t *testing.T) {
	r := week(Task{ID: 1, Minutes: 50}, Task{ID: 3, Minutes: 50})
	r.Rules = rules(breaksOnTask3, shortDays)
	r.Explain = true
	out := solve(t, r)
	if x := out.Rules.Disabled; len(x) != 1 || x[0] != (BrokenRule{"fragile", "LispRuntimeError: car: 5 is not a list"}) {
		t.Errorf("%+v", x)
	}
	if plan := out.Plans[0]; len(plan.Blocks) != 2 || !slices.Equal(plan.Trace[0].AllowedBy, []string{"short-days"}) {
		t.Errorf("%+v", plan)
	}

	// a soft one is out for every task, and the others still count
	r.Rules = rules(noScoreForTask3, afternoonHistory)
	r.Tasks[0].Course = "History"
	out = solve(t, r)
	if x := out.Rules.Disabled; len(x) != 1 || x[0] != (BrokenRule{"picky", `LispRuntimeError: soft rule picky must return a number or nil, got ""`}) {
		t.Errorf("%+v", x)
	}
	for _, plan := range out.Plans {
		if len(plan.Blocks) != 2 || plan.RuleScore != 40 || len(plan.Notes) != 1 || plan.Notes[0].Rule != "afternoon-history" {
			t.Errorf("%+v", plan)
		}
	}
}

// Only so many answers are remembered. Whenever that is, forgetting them must cost time and nothing else.
func TestForgettingAnswersChangesNothing(t *testing.T) {
	search := func(remembered int) (*Solution, string) {
		r := week(Task{ID: 1, Course: "Math", Minutes: 100}, Task{ID: 2, Course: "History", Minutes: 100}, Task{ID: 3, Course: "Physics", Minutes: 50, DependsOn: []int64{1}})
		r.Rules = rules(noLateMath, afternoonHistory, fewerSwitches)
		p, err := newProblem(t.Context(), r)
		if err != nil {
			t.Fatal(err)
		}
		p.policy.hardKnown, p.policy.softKnown = remembered, remembered
		out, err := p.solve(t.Context(), time.Now(), true)
		if err != nil {
			t.Fatal(err)
		}
		for _, plan := range out.Plans { // the limit can be reached just before the plans are described
			for _, b := range p.policy.soft {
				clear(b.score)
			}
			p.policy.forgetTotals()
			if notes := p.policy.notes(plan.state); !slices.Equal(notes, plan.Notes) {
				t.Fatalf("%+v, want %+v", notes, plan.Notes)
			}
		}
		return out, asJSON(t, out.Plans)
	}
	all, want := search(0)
	if len(all.Plans[0].Notes) < 2 {
		t.Fatalf("the soft rules have nothing to say: %+v", all.Plans[0])
	}
	for left := 0; left < all.Rules.Evaluations; left += 211 { // the memory is full after so many more
		if out, got := search(cacheLimit - left); got != want {
			t.Fatalf("after %d of %d answers:\n%s\nwant\n%s", left, out.Rules.Evaluations, got, want)
		}
	}
}

func TestWithoutTimeThereIsStillAPlan(t *testing.T) {
	r := week(Task{ID: 1, Course: "Math", Minutes: 600}, Task{ID: 2, Minutes: 600, DependsOn: []int64{1}})
	r.Rules = rules(noLateMath, fewerSwitches)
	r.Config.TimeBudgetMS = 0
	for _, plan := range solve(t, r).Plans {
		if check(t, r, plan); plan.Iterations != 0 || len(plan.Blocks) != 24 {
			t.Errorf("%d iterations, %d blocks", plan.Iterations, len(plan.Blocks))
		}
	}
}

func TestASearchEndsWhenItsClientLeaves(t *testing.T) {
	big := func() *Request {
		var tasks []Task
		for i := range 500 {
			tasks = append(tasks, Task{ID: int64(i), Course: "Math", Minutes: 100})
		}
		r := week(tasks...)
		r.Config.HorizonDays, r.Config.Iterations = 60, 20_000
		r.Rules = rules(noLateMath, shortDays, afternoonHistory, fewerSwitches)
		return r
	}
	for name, run := range map[string]func(ctx context.Context) error{
		"mcts":   func(ctx context.Context) error { _, err := Solve(ctx, big()); return err },
		"rescue": func(ctx context.Context) error { _, err := Rescue(ctx, &RescueRequest{Request: *big()}); return err },
	} {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
		if err := run(ctx); !errors.Is(err, context.DeadlineExceeded) {
			t.Errorf("%s: %v", name, err)
		}
		cancel()
	}
}

// inTheMiddle is a client who hangs up right after somebody has made sure that they are still there.
type inTheMiddle struct {
	context.Context // over
	asked           int
}

func (c *inTheMiddle) Err() error {
	if c.asked++; c.asked == 1 {
		return nil
	}
	return c.Context.Err()
}

func TestAClientWhoLeavesIsNotTheRulesFault(t *testing.T) {
	over, leave := context.WithCancel(t.Context())
	leave()
	if _, err := Solve(over, week(Task{ID: 1, Minutes: 50})); !errors.Is(err, context.Canceled) { // there are no rules to notice it
		t.Error(err)
	}
	r := week(Task{ID: 1, Minutes: 50})
	r.Rules = rules(takesLong)
	r.Rules[0].Name = "takes-long"
	if x := solve(t, r).Rules; len(x.Disabled) != 0 {
		t.Fatalf("the rule doesn't work: %+v", x)
	}
	ctx := &inTheMiddle{Context: over}
	p, err := newProblem(ctx, r)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := p.solve(ctx, time.Now(), false); !errors.Is(err, context.Canceled) || p.policy.evaluations != 1 || len(p.policy.disabled) != 0 {
		t.Errorf("%v after %d evaluations, %d rules switched off", err, p.policy.evaluations, len(p.policy.disabled))
	}
}

// broken stands for a bug in the search.
type broken struct{ context.Context }

func (broken) Err() error { panic("index out of range") }

func TestABugInRescueCostsOneRequestNotTheEngine(t *testing.T) {
	var written bytes.Buffer
	log.SetOutput(&written)
	defer log.SetOutput(os.Stderr)
	r := &RescueRequest{Request: *week(Task{ID: 1, Minutes: 50})}
	out, err := Rescue(broken{t.Context()}, r)
	if out != nil || err == nil || err.Error() != "internal error" {
		t.Errorf("%+v, %v", out, err)
	}
	if text := written.String(); strings.Count(text, "panic: index out of range") != 3 || !strings.Contains(text, "mcts_test.go") {
		t.Errorf("the log doesn't say where it is: %s", text)
	}
	if out, err := Rescue(t.Context(), r); err != nil || len(out.Plans) != 3 {
		t.Errorf("the next request got %+v, %v", out, err)
	}
}

func TestMoreTasksThanBitsInAWord(t *testing.T) {
	b := make(bitset, 3)
	if b.first() != -1 || b.nth(0) != -1 {
		t.Error("there is something in an empty set")
	}
	for _, i := range []int{130, 0, 63, 64, 5, 191} {
		b.add(i)
	}
	b.remove(5)
	want := []int{0, 63, 64, 130, 191}
	if got := slices.Collect(b.all()); !slices.Equal(got, want) || b.first() != 0 || b.nth(len(want)) != -1 {
		t.Errorf("%v, want %v", got, want)
	}
	for n, x := range want {
		if got := b.nth(n); got != x {
			t.Errorf("no. %d is %d, want %d", n, got, x)
		}
	}

	var tasks []Task
	for i := range 200 {
		x := Task{ID: int64(i), Minutes: 15 + 5*(i%4), Priority: 1 + i%3, Deadline: number((3 + i*7%25) * day)}
		if i >= 130 {
			x.DependsOn = []int64{int64(i - 130), int64(i - 65)}
		}
		tasks = append(tasks, x)
	}
	r := week(tasks...)
	r.Config.HorizonDays, r.Config.MaxDailyMinutes = 28, 480
	for _, plan := range solve(t, r).Plans {
		check(t, r, plan)
		planned := map[int]bool{}
		for _, b := range plan.Blocks {
			planned[b[0]] = true
		}
		if len(planned) != len(tasks) {
			t.Errorf("%s: %d of %d tasks are planned, and there is room for all", plan.Profile, len(planned), len(tasks))
		}
	}
}

func TestAScheduleIsScoredByItsPrerequisites(t *testing.T) {
	p, err := newProblem(t.Context(), week(Task{ID: 1, Minutes: 50}, Task{ID: 2, Minutes: 50, DependsOn: []int64{1}}, Task{ID: 3, Minutes: 50, DependsOn: []int64{1}}))
	if err != nil {
		t.Fatal(err)
	}
	const first, second, third = 0, 1, 2
	score := func(starts map[int]int) float64 {
		s := p.initialState()
		for task := first; task <= third; task++ {
			if start, ok := starts[task]; ok {
				p.commit(s, task, start/day, 0, start, 50, earliest)
			}
		}
		style := profiles["recommended"]
		_, parts := p.evaluate(s, &style.weights)
		return parts[prereqScore]
	}
	for _, c := range []struct {
		starts map[int]int
		want   float64
	}{
		{map[int]int{first: 600, second: day + 600, third: 2*day + 600}, 1},
		{map[int]int{first: day + 600, second: 600, third: 2*day + 600}, 0.5}, // the second comes too early
		{map[int]int{second: 600, third: day + 600}, 0},                       // what they wait for is not planned
		{map[int]int{first: 600}, 1},
	} {
		if got := score(c.starts); got != c.want {
			t.Errorf("%v: %v, want %v", c.starts, got, c.want)
		}
	}
}

func TestStrategiesAreDrawnByTheirShares(t *testing.T) {
	x := search{problem: &problem{strategies: []strategy{earliest, peak, balanced}}, rng: py.NewRandom(big.NewInt(7))}
	const draws = 20_000
	count := func(bias [3]float64) (out [len(strategyNames)]float64) {
		for range draws {
			out[x.draw(bias)] += 1. / draws
		}
		return out
	}
	near := func(got, want [len(strategyNames)]float64) bool {
		for i := range got {
			if math.Abs(got[i]-want[i]) > 0.01 {
				return false
			}
		}
		return true
	}
	if got := count([3]float64{0.5, 0.3, 0.2}); !near(got, [...]float64{0.5, 0.3, 0.2, 0, 0}) {
		t.Errorf("%v", got)
	}
	if got := count([3]float64{0, 0.25, 0.25}); !near(got, [...]float64{0.5, 0.25, 0.25, 0, 0}) { // the rest is the earliest slot's
		t.Errorf("%v", got)
	}
	x.strategies = append(x.strategies, byRules)
	if got := count([3]float64{0.5, 0.3, 0.2}); !near(got, [...]float64{0.35, 0.21, 0.14, 0.3, 0}) {
		t.Errorf("with soft rules: %v", got)
	}
}

func TestRescueOffersThreePlans(t *testing.T) {
	keys := []string{"minimal_churn", "protected", "sprint"}
	total := 0
	for seed := range uint64(60) {
		r := RescueRequest{Request: *randomWeek(seed), SustainableMinutes: []int{0, 100}[seed%2]}
		limit := r.Config.MaxDailyMinutes
		out, err := Rescue(context.Background(), &r)
		if err != nil {
			t.Fatal(err)
		}
		best := false
		for i, x := range out.Plans {
			own := r.Request // what the plan had to keep to
			if x.Key != keys[i] {
				t.Fatalf("plan %d is %s", i, x.Key)
			}
			switch x.Key {
			case "protected":
				own.Config.MaxDailyMinutes = max(60, min(limit, []int{int(0.75*float64(limit) + 0.5), 100}[seed%2]))
				own.Config.BufferMinutes = min(45, r.Config.BufferMinutes+10)
			case "sprint":
				soft := []string{}
				for _, rule := range r.Rules {
					if strings.Contains(rule.Code, ":soft") {
						soft = append(soft, rule.Name)
					}
				}
				if !slices.Equal(x.Overridden, soft) || len(x.Notes) > 0 {
					t.Errorf("%d: %v are overridden, not %v", seed, x.Overridden, soft)
				}
			}
			check(t, &own, x.Plan)
			total += len(x.Blocks)
			m, missed, open := x.Metrics, 0, map[int64]int{} // open: minutes of the work due in these days without a slot in time
			for _, task := range r.Tasks {
				if task.Deadline != nil && *task.Deadline <= own.Config.HorizonDays*day {
					open[task.ID] = task.Minutes
				}
			}
			for _, b := range x.Blocks {
				task := r.Tasks[slices.IndexFunc(r.Tasks, func(t Task) bool { return t.ID == int64(b[0]) })]
				if _, due := open[task.ID]; due && b[2] <= *task.Deadline {
					open[task.ID] -= b[2] - b[1]
				}
			}
			for id, minutes := range open {
				if missed += minutes; minutes == 0 {
					delete(open, id)
				}
			}
			if m.Blocks != len(x.Blocks) || m.MissedMinutes != missed || m.DeadlinesMissed != len(open) ||
				m.PeakDailyMinutes > own.Config.MaxDailyMinutes || m.P1Missed > m.DeadlinesMissed {
				t.Errorf("%d: %s: %+v, but %d minutes of %d tasks are missed", seed, x.Key, m, missed, len(open))
			}
			dominated := false
			for _, y := range out.Plans {
				o := y.Metrics
				dominated = dominated || o != m && o.MissedMinutes <= m.MissedMinutes && o.MovedBlocks <= m.MovedBlocks && o.PeakDailyMinutes <= m.PeakDailyMinutes &&
					[3]int{o.MissedMinutes, o.MovedBlocks, o.PeakDailyMinutes} != [3]int{m.MissedMinutes, m.MovedBlocks, m.PeakDailyMinutes}
			}
			if x.ParetoOptimal == dominated {
				t.Errorf("%d: %s: pareto_optimal is %v", seed, x.Key, x.ParetoOptimal)
			}
			best = best || x.ParetoOptimal
		}
		if !best {
			t.Errorf("%d: every plan is dominated", seed)
		}
	}
	if total < 500 {
		t.Errorf("only %d blocks", total)
	}
}

func TestImpossibleRequestsAreRefused(t *testing.T) {
	task := Task{ID: 1, Minutes: 60}
	for want, change := range map[string]func(r *Request){
		"slot_minutes must be between 1 and 1440, not 0":  func(r *Request) { r.Config.SlotMinutes = 0 },
		"buffer_minutes must be between 10 and 1440":      func(r *Request) { r.Config.BufferMinutes = 9 },
		"horizon_days must be between 1 and 366":          func(r *Request) { r.Config.HorizonDays = 367 },
		"iterations must be between 1 and 20000":          func(r *Request) { r.Config.Iterations = 20_001 },
		"time_budget_ms must be between 0 and 10000":      func(r *Request) { r.Config.TimeBudgetMS = 60_000 },
		"number of profiles must be between 1 and 10":     func(r *Request) { r.Config.Profiles = nil },
		`no such profile: "cheat"`:                        func(r *Request) { r.Config.Profiles = []string{"cheat"} },
		"work_days must be 0 to 6, not 7":                 func(r *Request) { r.Config.WorkDays = []int{7} },
		"day0 must be a date":                             func(r *Request) { r.Config.Day0 = "4 January" },
		"seed must be an integer":                         func(r *Request) { r.Config.Seed = "1.5" },
		"energy_curve needs 24 values, not 1":             func(r *Request) { r.Config.EnergyCurve = []float64{1} },
		"user_profile.energy needs 24 values, not 0":      func(r *Request) { r.Config.UserProfile = &lisp.Profile{} },
		"task 1 is listed twice":                          func(r *Request) { r.Tasks = []Task{task, task} },
		"too much work to plan":                           func(r *Request) { r.Tasks[0].Minutes = 1 << 40 },
		"deadline or release is out of range":             func(r *Request) { r.Tasks[0].Deadline = number(1 << 41) },
		"number of tasks must be between 0 and 2000":      func(r *Request) { r.Tasks = make([]Task, 2001) },
		"is out of range":                                 func(r *Request) { r.Busy = [][2]int{{10, 5}} },
		`rule "x": unexpected end of program`:             func(r *Request) { r.Rules = []Rule{{Name: "x", Code: "(car"}} },
		`two rules are named "x"`:                         func(r *Request) { r.Rules = []Rule{{Name: "x", Code: neverMath}, {Name: "x", Code: noLateMath}} },
		"number of rules must be between 0 and 100":       func(r *Request) { r.Rules = make([]Rule, 101) },
		"number of existing blocks must be between 0 and": func(r *Request) { r.Existing = make([][3]int64, 5001) },
	} {
		r := week(task)
		change(r)
		var refused Invalid
		if _, err := Solve(context.Background(), r); !errors.As(err, &refused) || !strings.Contains(err.Error(), want) {
			t.Errorf("Solve: %v, want %q", err, want)
		}
		r = week(task)
		change(r)
		if _, err := Rescue(context.Background(), &RescueRequest{Request: *r}); want != "number of profiles must be between 1 and 10" && (!errors.As(err, &refused) || !strings.Contains(err.Error(), want)) {
			t.Errorf("Rescue: %v, want %q", err, want)
		}
	}
}

func TestProofTraceReadsWell(t *testing.T) {
	r := week(Task{ID: 1, Title: "Draft", Minutes: 100, Deadline: number(3*day - 1)}, Task{ID: 2, Title: "Final", Minutes: 50, Deadline: number(600), DependsOn: []int64{1}})
	r.Config.Profiles, r.Explain = []string{"front_loaded"}, true
	r.Existing = [][3]int64{{1, 540, 590}, {1, 600, 650}, {2, 660, 710}}
	r.Config.ChurnHorizonHours = 168
	r.Config.Iterations = 1
	for i, step := range solve(t, r).Plans[0].Trace {
		want := []string{
			"The first free slot; 2 days before the deadline; 150 of 240 min that day.",
			"The first free slot; after the task's previous block; 2 days before the deadline; 150 of 240 min that day.",
			`The first free slot; after "Draft" is done; 1.83 h after the deadline, because nothing earlier fits; 150 of 240 min that day.`,
		}[i]
		if step.Why != want {
			t.Errorf("%d: %s\nwant %s", i, step.Why, want)
		}
	}
	for minutes, want := range map[int]string{0: "0 min", 59: "59 min", 60: "1 h", 210: "3.5 h", 2 * day: "2 days", 5*day + 700: "5 days"} {
		if got := duration(minutes); got != want {
			t.Errorf("%d minutes = %q, want %q", minutes, got, want)
		}
	}
}

func BenchmarkSolve(b *testing.B) {
	var tasks []Task
	for i := range 60 {
		tasks = append(tasks, Task{ID: int64(i), Course: []string{"Math", "History", "Physics"}[i%3], Minutes: 50 + 25*(i%5), Deadline: number((2 + i%12) * day), Priority: 1 + i%3})
	}
	r := week(tasks...)
	r.Config.HorizonDays, r.Config.Iterations = 14, 1000
	r.Rules = rules(noLateMath, shortDays, afternoonHistory, fewerSwitches)
	b.ReportAllocs()
	for b.Loop() {
		if _, err := Solve(context.Background(), r); err != nil {
			b.Fatal(err)
		}
	}
}
