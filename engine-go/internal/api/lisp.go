package api

import (
	"context"
	"fmt"
	"math"

	"syllabix/engine/internal/lisp"
	"syllabix/engine/internal/mcts"
)

type validateRequest struct {
	Code string `json:"code"`
}

type validateResponse struct {
	LispEngine string       `json:"lisp_engine"`
	Valid      bool         `json:"valid"`
	Rule       *ruleSummary `json:"rule,omitempty"`
	Error      *problem     `json:"error,omitempty"`
}

type ruleSummary struct {
	*lisp.Rule
	Canonical string `json:"canonical"`
}

func validate(ctx context.Context, req *validateRequest) (*validateResponse, error) {
	m := lisp.Machine{Done: ctx.Done()}
	rule, err := m.Validate(req.Code)
	if err != nil {
		return &validateResponse{LispEngine: lisp.EngineVersion, Error: lispProblem(err)}, nil
	}
	return &validateResponse{LispEngine: lisp.EngineVersion, Valid: true, Rule: &ruleSummary{rule, rule.Canonical()}}, nil
}

// An evaluate request checks every rule against every task in every slot. Programs are standalone
// expressions instead of rules; the parity tests use them.
type evaluateRequest struct {
	Rules    []string `json:"rules"` // source code
	Programs []string `json:"programs"`

	Tasks       []lisp.Task   `json:"tasks"`
	Slots       []slot        `json:"slots"`
	Events      []lisp.Event  `json:"events"`
	Prefs       lisp.Prefs    `json:"prefs"`
	Now         int           `json:"now"`
	Profile     *lisp.Profile `json:"profile"`
	HorizonDays int           `json:"horizon_days"`

	MaxEvaluations int  `json:"max_evaluations"` // 0: no limit
	Verdicts       bool `json:"verdicts"`        // return every verdict, not just the findings
}

type slot struct {
	lisp.Slot
	PrevTask *int `json:"prev_task"` // index of the task scheduled right before
}

type evaluateResponse struct {
	LispEngine  string           `json:"lisp_engine"`
	Findings    []*finding       `json:"findings"` // for every task, every rule
	Evaluations int              `json:"evaluations"`
	Programs    []*programResult `json:"programs,omitempty"`
}

type programResult struct {
	Value string   `json:"value"`
	Steps int      `json:"steps"`
	Cells int      `json:"cells"`
	Error *problem `json:"error,omitempty"`
}

// finding is what one rule makes of one task.
type finding struct {
	Task    int      `json:"task"` // index
	Rule    int      `json:"rule"` // index
	Checked int      `json:"checked"`
	Blocked int      `json:"blocked"`           // slots a hard rule refuses
	Min     float64  `json:"min"`               // scores of a soft rule
	Max     float64  `json:"max"`               //
	Slot    *int     `json:"slot,omitempty"`    // the first slot refused, or the one with the strongest score
	Message string   `json:"message,omitempty"` // why
	Error   *problem `json:"error,omitempty"`   // the rule broke; later slots were not checked

	Allowed []bool    `json:"allowed,omitempty"`
	Scores  []float64 `json:"scores,omitempty"`
}

func evaluate(ctx context.Context, req *evaluateRequest) (*evaluateResponse, error) {
	m := lisp.Machine{Done: ctx.Done()}
	out := &evaluateResponse{LispEngine: lisp.EngineVersion, Findings: []*finding{}}
	for _, source := range req.Programs {
		out.Programs = append(out.Programs, runProgram(&m, source))
	}
	rules := make([]*lisp.Rule, len(req.Rules))
	for i, source := range req.Rules {
		rule, err := lisp.CompileCached(source)
		if err != nil {
			return nil, mcts.Invalid(fmt.Sprintf("rule %d: %v", i, err))
		}
		rules[i] = rule
	}
	if err := req.prepare(); err != nil {
		return nil, err
	}
	state, now := lisp.NewState(req.Events, req.HorizonDays), &lisp.Now{Minutes: req.Now}
	for t := range req.Tasks {
		inputs := make([]*lisp.Inputs, len(req.Slots))
		for i := range req.Slots {
			s := &req.Slots[i]
			var prev *lisp.Task
			if s.PrevTask != nil {
				prev = &req.Tasks[*s.PrevTask]
			}
			inputs[i] = lisp.NewInputs(&req.Tasks[t], &s.Slot, state, prev, &req.Prefs, now, req.Profile)
		}
		for r, rule := range rules {
			f := &finding{Task: t, Rule: r}
			for i, in := range inputs {
				if req.MaxEvaluations > 0 && out.Evaluations >= req.MaxEvaluations {
					break
				}
				out.Evaluations++
				if !f.check(&m, rule, in, i, req.Verdicts) {
					break
				}
			}
			if f.Slot != nil && f.Error == nil {
				if e, err := m.Explain(rule, inputs[*f.Slot]); err == nil {
					f.Message = e.Message
				}
			}
			out.Findings = append(out.Findings, f)
			if err := ctx.Err(); err != nil {
				return nil, err
			}
		}
	}
	return out, nil
}

func (f *finding) check(m *lisp.Machine, rule *lisp.Rule, in *lisp.Inputs, slot int, keep bool) bool {
	var err error
	if rule.Kind == "hard" {
		var ok bool
		if ok, err = m.Allows(rule, in); err == nil {
			if !ok {
				if f.Blocked++; f.Blocked == 1 {
					f.Slot = &slot
				}
			}
			if keep {
				f.Allowed = append(f.Allowed, ok)
			}
		}
	} else {
		var score float64
		if score, err = m.Score(rule, in); err == nil {
			strongest := max(-f.Min, f.Max, 0)
			if f.Checked == 0 {
				f.Min, f.Max = score, score
				strongest = 0
			}
			if math.Abs(score) > strongest {
				f.Slot = &slot
			}
			f.Min, f.Max = min(f.Min, score), max(f.Max, score)
			if keep {
				f.Scores = append(f.Scores, score)
			}
		}
	}
	if err != nil {
		f.Error = lispProblem(err)
		return false
	}
	f.Checked++
	return true
}

func (req *evaluateRequest) prepare() error {
	for i := range req.Tasks {
		req.Tasks[i].Prepare()
	}
	for i, s := range req.Slots {
		if s.Weekday < 0 || s.Weekday > 6 {
			return mcts.Invalid(fmt.Sprintf("slot %d: weekday must be 0 to 6", i))
		}
		if s.PrevTask != nil && (*s.PrevTask < 0 || *s.PrevTask >= len(req.Tasks)) {
			return mcts.Invalid(fmt.Sprintf("slot %d: no such prev_task", i))
		}
	}
	if req.HorizonDays < 0 || req.HorizonDays > 366 {
		return mcts.Invalid("horizon_days must be 0 to 366")
	}
	if req.Profile == nil {
		req.Profile = lisp.DefaultProfile()
	}
	if len(req.Profile.Energy) != 24 {
		return mcts.Invalid("profile.energy needs 24 values")
	}
	return nil
}

func runProgram(m *lisp.Machine, source string) *programResult {
	value, err := m.Evaluate(source)
	out := &programResult{Steps: m.Steps, Cells: m.Cells}
	if err != nil {
		out.Error = lispProblem(err)
	} else {
		out.Value = lisp.Print(value, 4000)
	}
	return out
}
