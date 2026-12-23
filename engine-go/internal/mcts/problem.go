package mcts

import (
	"cmp"
	"context"
	"math"
	"slices"

	"syllabix/engine/internal/py"
)

type span struct{ from, to int32 }

// task is a task of the problem; tasks refer to each other by index.
type task struct {
	*Task
	chunks     []int
	minutes    int // sum of the chunks
	deadline   int // forever when there is none (Deadline is nil)
	release    int // 0 when there is none
	deps       []int
	dependents []int   // each once
	rank       int     // position in order of urgency
	weight     float64 // hardness squared
	slack      float64 // how much time before the deadline makes up for uncertain estimates
	near       []span  // blocks on the calendar now that churn counts
}

const forever = math.MaxInt

// problem is the optimizer's model of the next days: free time, chunks of work, prerequisites, rules.
type problem struct {
	cfg        *Config
	tasks      []task
	byRank     []int
	byID       map[int64]int
	free       [][]span // by day
	horizonEnd int
	minutes    int // all work
	peakStart  int // of the "peak" strategy
	peakEnd    int
	strategies []strategy
	existing   []existing
	near       int // how many of them churn counts
	policy     *policy

	first   []int32  // scratch space
	ordered []uint64 //
}

// existing is a study block that is on the calendar now.
type existing struct{ task, start, end int }

func newProblem(ctx context.Context, r *Request) (*problem, error) {
	if err := r.validate(); err != nil {
		return nil, err
	}
	c := &r.Config
	dates, weekday, err := c.calendar()
	if err != nil {
		return nil, err
	}
	p := &problem{cfg: c, byID: map[int64]int{}, horizonEnd: c.HorizonDays * day, strategies: []strategy{earliest, peak, balanced}}
	p.free = freeIntervals(c, r.Busy, weekday)
	p.peakStart, p.peakEnd = peakWindow(c)
	if err := p.addTasks(r.Tasks); err != nil {
		return nil, err
	}
	p.addExisting(r.Existing)
	p.first = make([]int32, len(p.tasks))
	if len(r.Rules) > 0 {
		p.policy, err = newPolicy(ctx, p, r, dates, weekday)
		if err != nil {
			return nil, err
		}
		if len(p.policy.soft) > 0 {
			p.strategies = append(p.strategies, byRules)
		}
	}
	return p, nil
}

func (p *problem) addTasks(tasks []Task) error {
	c := p.cfg
	for i := range tasks {
		t := &tasks[i]
		if t.Minutes <= 0 {
			continue
		}
		if _, twice := p.byID[t.ID]; twice {
			return invalid("task %d is listed twice", t.ID)
		}
		p.byID[t.ID] = len(p.tasks)
		hardness := float64(4-max(1, min(3, t.Priority))+max(1, min(3, t.Difficulty))) / 6
		x := task{Task: t, deadline: forever, weight: hardness * hardness, chunks: splitChunks(t.Minutes, c.BlockMinutes, c.MaxDailyMinutes)}
		for _, m := range x.chunks {
			x.minutes += m
		}
		if t.Deadline != nil {
			x.deadline = *t.Deadline
		}
		if t.Release != nil {
			x.release = *t.Release
		}
		x.slack = float64(c.VelocityCV*float64(x.minutes)) + 60
		p.minutes += x.minutes
		p.tasks = append(p.tasks, x)
	}
	for _, t := range tasks {
		i, ok := p.byID[t.ID]
		if !ok {
			continue
		}
		for _, id := range t.DependsOn {
			if d, ok := p.byID[id]; ok { // prerequisites that need no more work are satisfied
				if !slices.Contains(p.tasks[i].deps, d) {
					p.tasks[d].dependents = append(p.tasks[d].dependents, i)
				}
				p.tasks[i].deps = append(p.tasks[i].deps, d)
			}
		}
	}
	for i := range p.tasks {
		p.byRank = append(p.byRank, i)
	}
	const undated = 1_000_000_000 // sorts after every deadline of this millennium
	slices.SortFunc(p.byRank, func(i, j int) int {
		a, b := &p.tasks[i], &p.tasks[j]
		due := func(t *task) int {
			if t.deadline == forever {
				return undated
			}
			return t.deadline
		}
		byDeadline, byPriority := cmp.Compare(due(a), due(b)), cmp.Compare(a.Priority, b.Priority)
		if c.PriorityFirst {
			byDeadline, byPriority = byPriority, byDeadline
		}
		return cmp.Or(byDeadline, byPriority, cmp.Compare(b.weight, a.weight), cmp.Compare(a.ID, b.ID))
	})
	for rank, i := range p.byRank {
		p.tasks[i].rank = rank
	}
	return nil
}

func (p *problem) addExisting(blocks [][3]int64) {
	end := p.cfg.Now + p.cfg.ChurnHorizonHours*60
	for _, b := range blocks {
		t, ok := p.byID[b[0]]
		if !ok {
			continue
		}
		x := existing{t, int(b[1]), int(b[2])}
		p.existing = append(p.existing, x)
		if x.start >= p.cfg.Now && x.start < end {
			p.near++
			if x.end > x.start && x.end <= p.horizonEnd { // others can't match a planned block
				p.tasks[t].near = append(p.tasks[t].near, span{int32(x.start), int32(x.end)})
			}
		}
	}
}

// cycles are the groups of tasks that wait for each other. They can't be planned (nor can what
// depends on them); the app refuses to save such prerequisites.
func (p *problem) cycles() [][]int64 {
	out := [][]int64{}
	const unseen = 0
	index, low, onStack := make([]int, len(p.tasks)), make([]int, len(p.tasks)), make([]bool, len(p.tasks))
	next, stack := 1, []int{}
	var visit func(i int)
	visit = func(i int) { // Tarjan's strongly connected components
		index[i], low[i] = next, next
		next++
		stack, onStack[i] = append(stack, i), true
		for _, d := range p.tasks[i].deps {
			if index[d] == unseen {
				visit(d)
				low[i] = min(low[i], low[d])
			} else if onStack[d] {
				low[i] = min(low[i], index[d])
			}
		}
		if low[i] != index[i] {
			return
		}
		at := slices.Index(stack, i)
		group := slices.Clone(stack[at:])
		stack = stack[:at]
		for _, g := range group {
			onStack[g] = false
		}
		if len(group) > 1 || slices.Contains(p.tasks[i].deps, i) {
			slices.Sort(group)
			ids := make([]int64, len(group))
			for k, g := range group {
				ids[k] = p.tasks[g].ID
			}
			out = append(out, ids)
		}
	}
	for i := range p.tasks {
		if index[i] == unseen {
			visit(i)
		}
	}
	return out
}

// splitChunks divides work into blocks; a remainder too short for a block of its own joins the last one.
func splitChunks(minutes, block, maxDaily int) []int {
	block = max(minChunk, min(block, maxDaily))
	minutes = max(minChunk, py.CeilTo(minutes, 5))
	var chunks []int
	for ; minutes > 0; minutes -= block {
		chunks = append(chunks, min(block, minutes))
	}
	if n := len(chunks); n > 1 && chunks[n-1] < minChunk {
		chunks[n-2] += chunks[n-1]
		chunks = chunks[:n-1]
	}
	return chunks
}

// freeIntervals is, for each day, the working window minus busy time with a buffer around it.
func freeIntervals(c *Config, busy [][2]int, weekday int) [][]span {
	wide := make([][2]int, len(busy))
	for i, b := range busy {
		wide[i] = [2]int{b[0] - c.BufferMinutes, b[1] + c.BufferMinutes}
	}
	slices.SortFunc(wide, func(a, b [2]int) int { return cmp.Or(cmp.Compare(a[0], b[0]), cmp.Compare(a[1], b[1])) })
	soonest := py.CeilTo(c.Now+c.LeadMinutes, c.SlotMinutes)
	days := make([][]span, c.HorizonDays)
	for d := range days {
		from, to := max(d*day+c.WorkStart, soonest), d*day+c.WorkEnd
		if !slices.Contains(c.WorkDays, (weekday+d)%7) || c.WorkEnd <= c.WorkStart {
			continue
		}
		for _, b := range wide { // in order of start, so what is left of the window only shrinks
			if b[1] <= from || b[0] >= to {
				continue
			}
			if b[0]-from >= minChunk {
				days[d] = append(days[d], span{int32(from), int32(b[0])})
			}
			from = b[1]
		}
		if to-from >= minChunk {
			days[d] = append(days[d], span{int32(from), int32(to)})
		}
	}
	return days
}

// peakWindow is when the "peak" strategy places blocks: the configured peak hours or, once telemetry
// has learned an energy curve, the longest run of working hours with high energy.
func peakWindow(c *Config) (from, to int) {
	from, to = c.PeakStart, c.PeakEnd
	if len(c.EnergyCurve) == 0 {
		return from, to
	}
	hours, best := 0, 0.
	start := -1
	for h := c.WorkStart / 60; h <= py.FloorDiv(c.WorkEnd-1, 60); h++ {
		if c.EnergyCurve[h%24] < 0.7 {
			start = -1
			continue
		}
		if start < 0 {
			start = h
		}
		n := h - start + 1
		var sum py.Sum
		for x := start; x <= h; x++ {
			sum.Add(c.EnergyCurve[x%24])
		}
		if mean := sum.Value() / float64(n); n > hours || n == hours && mean > best {
			hours, best = n, mean
			from, to = max(c.WorkStart, start*60), min(c.WorkEnd, (h+1)*60)
		}
	}
	return from, to
}
