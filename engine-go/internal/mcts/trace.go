package mcts

import (
	"fmt"
	"strings"
)

// Step is the proof for one block of a plan: what kept it from starting earlier, the limits it
// respects, and why it is in this slot and no other.
type Step struct {
	TaskID    int64    `json:"task_id"`
	Chunk     int      `json:"chunk"` // of Chunks, from 1
	Chunks    int      `json:"chunks"`
	Start     int      `json:"start"`
	End       int      `json:"end"`
	Strategy  string   `json:"strategy"`
	ReadyAt   int      `json:"ready_at"`                // the task could not start before this minute...
	WaitsFor  string   `json:"waits_for"`               // ...because of "now", "release", "previous block" or "prerequisite"
	After     *int64   `json:"after,omitempty"`         // the prerequisite that ends last
	Slack     *int     `json:"slack_minutes,omitempty"` // between the block and the deadline; negative when it is late
	InPeak    bool     `json:"in_peak"`
	DayLoad   int      `json:"day_load"`   // minutes planned for that day in all
	AllowedBy []string `json:"allowed_by"` // the hard rules, which all accept it
	Soft      []Note   `json:"soft"`       // the soft rules that reward or penalise it
	Why       string   `json:"why"`
}

var reasons = map[strategy]string{
	earliest: "the first free slot", peak: "the first free slot in peak hours", balanced: "a free slot on the least loaded day",
	byRules: "the free slot your rules like best", kept: "already on your calendar",
}

func (p *problem) trace(plan *Plan) []Step {
	hard := []string{}
	if p.policy != nil {
		for _, b := range p.policy.hard {
			if b.failure == nil {
				hard = append(hard, b.name)
			}
		}
	}
	soft := map[int][]Note{}
	for _, n := range plan.Notes {
		soft[n.Block] = append(soft[n.Block], n)
	}
	ends := make([]int, len(p.tasks)) // of what is placed so far
	out := make([]Step, 0, len(plan.state.blocks))
	for i, b := range plan.state.blocks {
		t := &p.tasks[b.task]
		x := Step{
			TaskID: t.ID, Chunk: int(b.chunk) + 1, Chunks: len(t.chunks), Start: int(b.start), End: int(b.end), Strategy: strategyNames[b.how],
			ReadyAt: p.cfg.Now, WaitsFor: "now", InPeak: p.peakMinutes(int(b.start), int(b.end)) > 0,
			DayLoad: int(plan.state.load[b.start/day]), AllowedBy: hard, Soft: append([]Note{}, soft[i]...),
		}
		why := []string{reasons[b.how]}
		if t.release > x.ReadyAt {
			x.ReadyAt, x.WaitsFor = t.release, "release"
		}
		for _, d := range t.deps {
			if ends[d] > x.ReadyAt {
				x.ReadyAt, x.WaitsFor, x.After = ends[d], "prerequisite", &p.tasks[d].ID
			}
		}
		if b.chunk > 0 {
			if ends[b.task] > x.ReadyAt {
				x.ReadyAt, x.WaitsFor, x.After = ends[b.task], "previous block", nil
			}
		}
		switch x.WaitsFor {
		case "release":
			why = append(why, "not before its release")
		case "prerequisite":
			why = append(why, fmt.Sprintf("after %q is done", p.tasks[p.byID[*x.After]].Title))
		case "previous block":
			why = append(why, "after the task's previous block")
		}
		if t.deadline != forever {
			slack := t.deadline - x.End
			x.Slack = &slack
			if slack >= 0 {
				why = append(why, duration(slack)+" before the deadline")
			} else {
				why = append(why, duration(-slack)+" after the deadline, because nothing earlier fits")
			}
		}
		why = append(why, fmt.Sprintf("%d of %d min that day", x.DayLoad, p.cfg.MaxDailyMinutes))
		if len(hard) > 0 {
			why = append(why, "allowed by "+strings.Join(hard, ", "))
		}
		for _, n := range x.Soft {
			why = append(why, n.Message)
		}
		x.Why = strings.ToUpper(why[0][:1]) + strings.Join(why, "; ")[1:] + "."
		ends[b.task] = x.End
		out = append(out, x)
	}
	return out
}

// duration is a length of time for people: "45 min", "3.5 h" or "12 days".
func duration(minutes int) string {
	switch {
	case minutes < 60:
		return fmt.Sprintf("%d min", minutes)
	case minutes < 2*day:
		return fmt.Sprintf("%.3g h", float64(minutes)/60)
	}
	return fmt.Sprintf("%d days", minutes/day)
}
