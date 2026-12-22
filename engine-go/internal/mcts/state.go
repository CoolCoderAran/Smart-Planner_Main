package mcts

import (
	"iter"
	"math/bits"
	"slices"

	"syllabix/engine/internal/py"
)

// strategy is a way to choose the slot of the next block of a task.
type strategy uint8

const (
	earliest strategy = iota // the first slot that fits
	peak                     // the first one in peak hours, before the deadline
	balanced                 // on the least loaded day before the deadline
	byRules                  // the one soft rules like best
	kept                     // where the calendar has it now
)

var strategyNames = [...]string{"earliest", "peak", "balanced", "rules", "kept"}

// block is a placed chunk.
type block struct {
	task, chunk int32
	start, end  int32
	how         strategy
}

// state is a partial schedule.
type state struct {
	free     [][]span // by day; the inner slices are shared between states: replace, never modify
	load     []int32  // minutes placed, by day
	progress []int32  // chunks placed, by task
	lastEnd  []int32  // of the last chunk, by task; -1 before the first
	blocks   []block  // in the order they were placed
	open     bitset   // tasks with a chunk that can go next, by index
	urgent   bitset   // the same tasks, by rank
	left     int      // how many these are

	reused bool   // rollouts all run in one state; the free lists they make live in its arena
	arena  []span //
}

type bitset []uint64

func (b bitset) add(i int)    { b[i>>6] |= 1 << (i & 63) }
func (b bitset) remove(i int) { b[i>>6] &^= 1 << (i & 63) }

func (b bitset) first() int {
	for w, x := range b {
		if x != 0 {
			return w<<6 + bits.TrailingZeros64(x)
		}
	}
	return -1
}

// all are the elements in ascending order.
func (b bitset) all() iter.Seq[int] {
	return func(yield func(int) bool) {
		for w, x := range b {
			for ; x != 0; x &= x - 1 {
				if !yield(w<<6 + bits.TrailingZeros64(x)) {
					return
				}
			}
		}
	}
}

// nth is the element with n smaller ones.
func (b bitset) nth(n int) int {
	for w, x := range b {
		if c := bits.OnesCount64(x); n >= c {
			n -= c
			continue
		}
		for ; n > 0; n-- {
			x &= x - 1
		}
		return w<<6 + bits.TrailingZeros64(x)
	}
	return -1
}

func (p *problem) emptyState() *state {
	days, n, words := len(p.free), len(p.tasks), (len(p.tasks)+63)/64
	numbers, sets := make([]int32, days+2*n), make([]uint64, 2*words)
	return &state{
		free: make([][]span, days), load: numbers[:days:days], progress: numbers[days : days+n : days+n], lastEnd: numbers[days+n:],
		open: sets[:words:words], urgent: sets[words:],
	}
}

func (p *problem) initialState() *state {
	s := p.emptyState()
	copy(s.free, p.free)
	for i := range p.tasks {
		s.lastEnd[i] = -1
	}
	for i := range p.tasks {
		if p.unlocked(s, i) {
			s.unlock(p, i)
		}
	}
	return s
}

// set makes s equal to other, reusing its memory.
func (s *state) set(other *state) {
	s.arena = s.arena[:0]
	copy(s.free, other.free)
	copy(s.load, other.load)
	copy(s.progress, other.progress)
	copy(s.lastEnd, other.lastEnd)
	copy(s.open, other.open)
	copy(s.urgent, other.urgent)
	s.blocks, s.left = append(s.blocks[:0], other.blocks...), other.left
}

func (p *problem) clone(s *state) *state {
	out := p.emptyState()
	out.blocks = make([]block, 0, len(s.blocks)+1)
	out.set(s)
	return out
}

// finished is a copy of a complete schedule, which no longer needs its free time.
func (p *problem) finished(s *state) *state {
	out := p.clone(s)
	out.free = nil
	return out
}

// room is space for n free intervals.
func (s *state) room(n int) []span {
	if !s.reused {
		return make([]span, 0, n)
	}
	if len(s.arena)+n > cap(s.arena) {
		s.arena = make([]span, 0, 2*cap(s.arena)+1024) // days that use the old one keep it alive
	}
	at := len(s.arena)
	s.arena = s.arena[:at+n]
	return s.arena[at : at : at+n]
}

func (p *problem) done(s *state, t int) bool { return int(s.progress[t]) == len(p.tasks[t].chunks) }

// unlocked tells whether a task has work left and all its prerequisites are fully placed.
func (p *problem) unlocked(s *state, t int) bool {
	return !p.done(s, t) && !slices.ContainsFunc(p.tasks[t].deps, func(d int) bool { return !p.done(s, d) })
}

func (s *state) unlock(p *problem, t int) {
	s.open.add(t)
	s.urgent.add(p.tasks[t].rank)
	s.left++
}

// giveUp takes a task off the list: it is done, or there is no room for it.
func (s *state) giveUp(p *problem, t int) {
	s.open.remove(t)
	s.urgent.remove(p.tasks[t].rank)
	s.left--
}

// commit puts the next chunk of a task into a free interval.
func (p *problem) commit(s *state, t, d, interval, start, length int, how strategy) {
	old, end, buffer := s.free[d], start+length, p.cfg.BufferMinutes
	x := old[interval]
	free := append(s.room(len(old)+1), old[:interval]...)
	if start-buffer-int(x.from) >= minChunk {
		free = append(free, span{x.from, int32(start - buffer)})
	}
	if int(x.to)-(end+buffer) >= minChunk {
		free = append(free, span{int32(end + buffer), x.to})
	}
	s.free[d] = append(free, old[interval+1:]...)

	s.load[d] += int32(length)
	s.blocks = append(s.blocks, block{int32(t), s.progress[t], int32(start), int32(end), how})
	s.progress[t]++
	s.lastEnd[t] = int32(end)
	if p.done(s, t) {
		s.giveUp(p, t)
		for _, d := range p.tasks[t].dependents {
			if p.unlocked(s, d) {
				s.unlock(p, d)
			}
		}
	}
}

// readyTime is the first minute the next chunk of a task may start.
func (p *problem) readyTime(s *state, t int) int {
	x := &p.tasks[t]
	ready := max(p.cfg.Now, x.release, int(s.lastEnd[t]))
	for _, d := range x.deps {
		ready = max(ready, int(s.lastEnd[d]))
	}
	return ready
}

// spot is a place for a block.
type spot struct{ day, interval, start int }

// fit finds the first start on a day that hard rules allow.
func (p *problem) fit(s *state, d, t, length, ready int, inPeak bool) (spot, bool) {
	if int(s.load[d])+length > p.cfg.MaxDailyMinutes {
		return spot{}, false
	}
	step, midnight := p.cfg.SlotMinutes, d*day
	for i, x := range s.free[d] {
		start, last := py.CeilTo(max(int(x.from), ready), step), int(x.to)-length
		if inPeak {
			start = max(start, py.CeilTo(midnight+p.peakStart, step))
			last = min(last, midnight+p.peakEnd-1)
		}
		if p.policy == nil || len(p.policy.hard) == 0 {
			if start <= last {
				return spot{d, i, start}, true
			}
			continue
		}
		if start > last {
			continue
		}
		c := p.policy.candidate(s, t, d, length, int(x.from))
		for ; start <= last; start += step {
			if p.policy.allows(&c, start) {
				return spot{d, i, start}, true
			}
		}
	}
	return spot{}, false
}

// place puts the next chunk of a task where the strategy wants it, or gives the task up.
func (p *problem) place(s *state, t int, how strategy) {
	x := &p.tasks[t]
	length, ready := x.chunks[s.progress[t]], p.readyTime(s, t)
	firstDay, days := ready/day, p.cfg.HorizonDays
	if firstDay >= days {
		s.giveUp(p, t)
		return
	}
	dueDay := days - 1
	if x.deadline != forever {
		dueDay = min(dueDay, py.FloorDiv(x.deadline-1, day))
	}
	var at spot
	var ok bool
	switch how {
	case byRules:
		lastDay := dueDay
		if dueDay < firstDay {
			lastDay = days - 1
		}
		at, ok = p.policy.bestSpot(s, t, length, ready, firstDay, lastDay)
	case peak:
		for d := firstDay; d <= dueDay && !ok; d++ {
			at, ok = p.fit(s, d, t, length, ready, true)
			ok = ok && at.start+length <= x.deadline
		}
	case balanced:
		for d := firstDay; d <= dueDay; d++ {
			if ok && s.load[d] >= s.load[at.day] && !p.hasHardRules() {
				continue // can't win; with hard rules look anyway, because the evaluations count
			}
			if c, fits := p.fit(s, d, t, length, ready, false); fits && c.start+length <= x.deadline && (!ok || s.load[d] < s.load[at.day]) {
				at, ok = c, true
			}
		}
	}
	if !ok { // the earliest slot, maybe after the deadline
		how = earliest
		for d := firstDay; d < days && !ok; d++ {
			at, ok = p.fit(s, d, t, length, ready, false)
		}
	}
	if !ok {
		s.giveUp(p, t)
		return
	}
	p.commit(s, t, at.day, at.interval, at.start, length, how)
}

func (p *problem) hasHardRules() bool { return p.policy != nil && len(p.policy.hard) > 0 }
