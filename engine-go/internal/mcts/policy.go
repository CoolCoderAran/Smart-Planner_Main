package mcts

import (
	"cmp"
	"context"
	"math"
	"slices"

	"syllabix/engine/internal/lisp"
	"syllabix/engine/internal/py"
)

const (
	cacheLimit = 250_000 // verdicts remembered per kind of rule
	softScale  = 25      // an average of this much per block moves the rules score 3/4 of the way
	maxScan    = 1500    // starts the "rules" strategy looks at for one block
)

// policy asks the student's rules about possible blocks and remembers their answers. A rule that
// breaks is switched off for the rest of the run.
type policy struct {
	ctx         context.Context
	p           *problem
	machine     lisp.Machine
	hard, soft  []*binding // most important first
	hardPrev    bool       // a hard rule looks at the block just before
	softPrev    bool
	window      int // how close that block has to be
	evaluations int
	disabled    []*binding // in the order they broke

	tasks   []*lisp.Task
	dates   []string
	weekday int          // of day 0
	slot    *lisp.Slot   // the one in inputs
	inputs  *lisp.Inputs // what rules get to see of the candidate at hand

	// The answers of all hard and all soft rules together. Emptied whenever the answers of a single
	// rule are, so this shortcut doesn't change the number of evaluations.
	allowed            map[uint64]bool
	total              map[uint64]float64
	hardMask, softMask uint64
	hardKnown          int // answers remembered, by all rules of the kind
	softKnown          int
	emptied            int // how often
}

type binding struct {
	name    string
	rule    *lisp.Rule
	mask    uint64 // the part of a candidate's key this rule can observe
	verdict map[uint64]bool
	score   map[uint64]float64
	pruned  map[int]*pruned // by task
	failure *lisp.Error
}

// pruned counts the different slots a hard rule refused for a task.
type pruned struct {
	count  int
	sample candidate
}

// candidate is a possible place for the next chunk of a task.
type candidate struct {
	task, start, length int
	load                int    // minutes of other blocks that day
	prev, prevEnd       int    // task and end of the last block before it; -1 when there is none
	base                uint64 // the key without start and prev
}

// A key says all that rules can observe of a candidate. From the lowest bit: start (20 bits), task
// (11), whether the chunk is as long as the task's first one (1), load (11), previous task + 1 (12).
const (
	keyBase = 1<<32 - 1
	keyLoad = (1<<11 - 1) << 32
	keyPrev = (1<<12 - 1) << 43
)

func newPolicy(ctx context.Context, p *problem, r *Request, dates []string, weekday int) (*policy, error) {
	c := &r.Config
	y := &policy{
		ctx: ctx, p: p, machine: lisp.Machine{Done: ctx.Done()}, window: c.BufferMinutes + lisp.BackToBackMinutes,
		dates: dates, weekday: weekday, slot: new(lisp.Slot), allowed: map[uint64]bool{}, total: map[uint64]float64{},
	}
	rules := slices.Clone(r.Rules)
	slices.SortStableFunc(rules, func(a, b Rule) int {
		return cmp.Or(cmp.Compare(b.Priority, a.Priority), cmp.Compare(a.Name, b.Name))
	})
	for i, spec := range rules {
		if slices.ContainsFunc(rules[:i], func(other Rule) bool { return other.Name == spec.Name }) {
			return nil, invalid("two rules are named %q", spec.Name)
		}
		rule, err := lisp.CompileCached(spec.Code)
		if err != nil {
			return nil, invalid("rule %q: %v", spec.Name, err)
		}
		b := &binding{name: spec.Name, rule: rule, mask: keyBase, pruned: map[int]*pruned{}}
		if rule.UsesState {
			b.mask |= keyLoad
		}
		if rule.UsesPrev {
			b.mask |= keyPrev
		}
		if rule.Kind == "hard" {
			b.verdict = map[uint64]bool{}
			y.hard, y.hardMask, y.hardPrev = append(y.hard, b), y.hardMask|b.mask, y.hardPrev || rule.UsesPrev
		} else {
			b.score = map[uint64]float64{}
			y.soft, y.softMask, y.softPrev = append(y.soft, b), y.softMask|b.mask, y.softPrev || rule.UsesPrev
		}
	}
	for i := range p.tasks {
		t := &p.tasks[i]
		seen := &lisp.Task{
			ID: t.ID, Title: t.Title, Course: t.Course, Priority: t.Priority, Difficulty: t.Difficulty,
			Duration: t.minutes, Deadline: t.Deadline, Estimate: t.Estimate,
		}
		for _, d := range t.deps {
			seen.DependsOn = append(seen.DependsOn, p.tasks[d].ID)
		}
		y.tasks = append(y.tasks, seen.Prepare())
	}
	prefs := &lisp.Prefs{
		WorkStart: c.WorkStart, WorkEnd: c.WorkEnd, PeakStart: c.PeakStart, PeakEnd: c.PeakEnd,
		MaxDaily: c.MaxDailyMinutes, BlockMinutes: c.BlockMinutes,
	}
	y.inputs = lisp.NewInputs(nil, y.slot, lisp.NewState(r.Events, c.HorizonDays), nil, prefs, &lisp.Now{Minutes: c.Now}, c.UserProfile)
	return y, nil
}

// aborted unwinds a search whose client has gone.
type aborted struct{ error }

// candidate is the next chunk of task t in a free interval of day d; its start is still open. No block
// ends inside a free interval, so the block before it is the same for every start.
func (y *policy) candidate(s *state, t, d, length, from int) candidate {
	c := candidate{task: t, length: length, load: int(s.load[d]), prev: -1, prevEnd: -1}
	if y.hardPrev || y.softPrev {
		c.prev, c.prevEnd = s.lastBefore(from)
	}
	y.setBase(&c)
	return c
}

func (y *policy) setBase(c *candidate) {
	c.base = uint64(c.task)<<20 | uint64(c.load)<<32
	if c.length != y.p.tasks[c.task].chunks[0] {
		c.base |= 1 << 31
	}
}

// lastBefore is the last block that ends before a minute: its task and end, or -1.
func (s *state) lastBefore(minute int) (task, end int) {
	task, end = -1, -1
	for i := range s.blocks {
		if e := int(s.blocks[i].end); e <= minute && e > end {
			task, end = int(s.blocks[i].task), e
		}
	}
	return task, end
}

// previous is the task of the block right before the candidate, or -1.
func (y *policy) previous(c *candidate) int {
	if c.prevEnd >= c.start-y.window {
		return c.prev
	}
	return -1
}

func (y *policy) key(c *candidate) uint64 {
	return c.base | uint64(c.start) | uint64(y.previous(c)+1)<<43
}

// show puts a candidate in front of the rules.
func (y *policy) show(c *candidate) {
	if err := y.ctx.Err(); err != nil {
		panic(aborted{err})
	}
	d := c.start / day
	*y.slot = lisp.Slot{Start: c.start, End: c.start + c.length, Weekday: (y.weekday + d) % 7, LoadToday: c.load, Date: y.dates[d]}
	var prev *lisp.Task
	if t := y.previous(c); t >= 0 {
		prev = y.tasks[t]
	}
	y.inputs.Set(y.tasks[c.task], prev)
}

// disable switches a broken rule off.
func (y *policy) disable(b *binding, err error) {
	if gone := y.ctx.Err(); gone != nil {
		panic(aborted{gone}) // it isn't the rule's fault
	}
	b.failure = err.(*lisp.Error)
	y.disabled = append(y.disabled, b)
	y.forgetTotals()
}

func (y *policy) forgetTotals() {
	clear(y.allowed)
	clear(y.total)
	y.emptied++
}

// allows tells whether every hard rule accepts the candidate at this start.
func (y *policy) allows(c *candidate, start int) bool {
	c.start = start
	key, emptied := y.key(c), y.emptied
	ok, known := y.allowed[key&y.hardMask]
	if known {
		return ok
	}
	ok = y.ask(c, key)
	if y.emptied == emptied {
		y.allowed[key&y.hardMask] = ok
	}
	return ok
}

func (y *policy) ask(c *candidate, key uint64) bool {
	shown := false
	for _, b := range y.hard {
		if b.failure != nil {
			continue
		}
		ok, known := b.verdict[key&b.mask]
		if !known {
			if !shown {
				y.show(c)
				shown = true
			}
			y.evaluations++
			var err error
			if ok, err = y.machine.Allows(b.rule, y.inputs); err != nil {
				y.disable(b, err)
				continue
			}
			if y.hardKnown > cacheLimit {
				for _, b := range y.hard {
					clear(b.verdict)
				}
				y.hardKnown = 0
				y.forgetTotals()
			}
			b.verdict[key&b.mask] = ok
			y.hardKnown++
			if !ok {
				if x := b.pruned[c.task]; x != nil {
					x.count++
				} else {
					b.pruned[c.task] = &pruned{1, *c}
				}
			}
		}
		if !ok {
			return false
		}
	}
	return true
}

// score is what the soft rules make of the candidate at this start, summed up.
func (y *policy) score(c *candidate, start int) float64 {
	c.start = start
	key, emptied := y.key(c), y.emptied
	sum, known := y.total[key&y.softMask]
	if known {
		return sum
	}
	shown := false
	for _, b := range y.soft {
		if b.failure != nil {
			continue
		}
		delta, known := b.score[key&b.mask]
		if !known {
			if !shown {
				y.show(c)
				shown = true
			}
			var ok bool
			if delta, ok = y.judge(b); !ok {
				continue
			}
			if y.softKnown > cacheLimit {
				for _, b := range y.soft {
					clear(b.score)
				}
				y.softKnown = 0
				y.forgetTotals()
			}
			b.score[key&b.mask] = delta
			y.softKnown++
		}
		sum += delta
	}
	if y.emptied == emptied {
		y.total[key&y.softMask] = sum
	}
	return sum
}

// judge asks a soft rule about the candidate it was shown. A rule that breaks has no answer and is switched off.
func (y *policy) judge(b *binding) (delta float64, ok bool) {
	y.evaluations++
	delta, err := y.machine.Score(b.rule, y.inputs)
	if err != nil {
		y.disable(b, err)
	}
	return delta, err == nil
}

// bestSpot is the "rules" strategy: the allowed slot with the highest score, the earliest of equals.
func (y *policy) bestSpot(s *state, t, length, ready, firstDay, lastDay int) (best spot, found bool) {
	step, deadline := y.p.cfg.SlotMinutes, y.p.tasks[t].deadline
	top, scanned := 0., 0
	for d := firstDay; d <= lastDay; d++ {
		if int(s.load[d])+length > y.p.cfg.MaxDailyMinutes {
			continue
		}
		for i, x := range s.free[d] {
			start, last := py.CeilTo(max(int(x.from), ready), step), int(x.to)-length
			if start > last || scanned >= maxScan {
				continue
			}
			c := y.candidate(s, t, d, length, int(x.from))
			for ; start <= last && scanned < maxScan; start += step {
				scanned++
				if start+length > deadline || len(y.hard) > 0 && !y.allows(&c, start) {
					continue
				}
				if score := y.score(&c, start); !found || score > top {
					best, top, found = spot{d, i, start}, score, true
				}
			}
		}
	}
	return best, found
}

// timeline calls visit for every block of a schedule in order of time. The candidate is only valid
// during the call.
func (y *policy) timeline(s *state, visit func(i int, c *candidate)) {
	order := y.p.ordered[:0]
	for i := range s.blocks {
		order = append(order, uint64(s.blocks[i].start)<<32|uint64(i))
	}
	slices.Sort(order)
	y.p.ordered = order
	c := candidate{prev: -1, prevEnd: -1}
	for _, x := range order {
		i := int(uint32(x))
		b := &s.blocks[i]
		c.task, c.start, c.length = int(b.task), int(b.start), int(b.end-b.start)
		c.load = int(s.load[c.start/day]) - c.length
		y.setBase(&c)
		visit(i, &c)
		c.prev, c.prevEnd = c.task, int(b.end)
	}
}

func (y *policy) softTotal(s *state) float64 {
	var sum py.Sum
	if len(y.soft) > 0 {
		y.timeline(s, func(_ int, c *candidate) { sum.Add(y.score(c, c.start)) })
	}
	return sum.Value()
}

// component maps the soft total to 0..1; one half is neutral.
func (y *policy) component(s *state) float64 {
	n := len(s.blocks)
	if n == 0 {
		return 0.5
	}
	return 0.5 + float64(0.5*py.Round(math.Tanh(y.softTotal(s)/float64(n)/softScale), 9))
}

// Note says how a soft rule judges a block of a plan.
type Note struct {
	Block   int     `json:"block"` // index into the plan's blocks
	Rule    string  `json:"rule"`
	Delta   float64 `json:"delta"`
	Message string  `json:"message"`
}

// notes lists the soft rules that reward or penalise a block.
func (y *policy) notes(s *state) []Note {
	out := []Note{}
	y.timeline(s, func(i int, c *candidate) {
		key := y.key(c)
		y.show(c)
		for _, b := range y.soft {
			if b.failure != nil {
				continue
			}
			delta, known := b.score[key&b.mask]
			if !known { // forgotten since the search, see cacheLimit
				delta, _ = y.judge(b)
			}
			if delta == 0 {
				continue
			}
			message := "Rule `" + b.name + "` " + py.PlusG(delta)
			if e, err := y.machine.Explain(b.rule, y.inputs); err == nil {
				message = e.Message
			}
			out = append(out, Note{i, b.name, py.Round(delta, 2), message})
		}
	})
	return out
}

// RuleReport is what the rules did during a search.
type RuleReport struct {
	Evaluations int           `json:"evaluations"`
	Pruned      int           `json:"pruned_candidates"`
	Trace       []PrunedSlots `json:"trace"` // the most restrictive hard rules
	Disabled    []BrokenRule  `json:"disabled"`
}

type PrunedSlots struct {
	Rule    string `json:"rule"`
	TaskID  int64  `json:"task_id"`
	Count   int    `json:"pruned_candidates"`
	Example int    `json:"example_start"`
	Message string `json:"message"`
}

type BrokenRule struct {
	Rule  string `json:"rule"`
	Error string `json:"error"`
}

func (y *policy) report() *RuleReport {
	out := &RuleReport{Evaluations: y.evaluations, Trace: []PrunedSlots{}, Disabled: []BrokenRule{}}
	for _, b := range y.disabled {
		out.Disabled = append(out.Disabled, BrokenRule{b.name, b.failure.Class() + ": " + b.failure.Msg})
	}
	type refusal struct {
		*binding
		*pruned
	}
	var all []refusal
	for _, b := range y.hard {
		for _, x := range b.pruned {
			out.Pruned += x.count
			all = append(all, refusal{b, x})
		}
	}
	slices.SortFunc(all, func(a, b refusal) int {
		return cmp.Or(cmp.Compare(b.count, a.count), cmp.Compare(a.name, b.name),
			cmp.Compare(y.p.tasks[a.sample.task].ID, y.p.tasks[b.sample.task].ID))
	})
	for _, x := range all[:min(12, len(all))] {
		message := "Blocked by rule `" + x.name + "`"
		y.show(&x.sample)
		if e, err := y.machine.Explain(x.rule, y.inputs); err == nil {
			message = e.Message
		}
		out.Trace = append(out.Trace, PrunedSlots{x.name, y.p.tasks[x.sample.task].ID, x.count, x.sample.start, message})
	}
	return out
}
