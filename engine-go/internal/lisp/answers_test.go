package lisp

import (
	_ "embed"
	"encoding/json"
	"reflect"
	"slices"
	"testing"
	"time"
)

// What the Python engine says, which is the reference. tests/support/rule_answers.py writes the file, and a test on that
// side (tests/unit/test_go_answers.py) notices when Python has changed its mind. After a change here, only the code is to
// blame: the file is not to be edited.
//
//go:embed testdata/python_answers.json
var pythonAnswers []byte

type refusal struct{ Code, Class, Message string }

func refusalOf(err error) *refusal {
	if err == nil {
		return nil
	}
	e := err.(*Error)
	return &refusal{e.Code, e.Class(), e.Msg}
}

type answers struct {
	Programs []struct {
		Source, Value string
		Steps, Cells  int
		Error         *refusal
	}
	Worlds []struct {
		Tasks []Task
		Slots []struct {
			Slot
			PrevTask *int `json:"prev_task"`
		}
		Events      []Event
		Prefs       Prefs
		Now         int
		Profile     *Profile
		HorizonDays int `json:"horizon_days"`
	}
	Rules []struct {
		Source   string
		Rule     map[string]any // what Python tells the student about it, if it may be saved ...
		Error    *refusal       // ... and why not
		World    int
		Findings []finding // for every task; none if it can't even be compiled
	}
}

type finding struct {
	Allowed []bool
	Scores  []float64
	Error   *refusal // the rule broke in the next slot
	Slot    *int     // the first slot refused, or the one with the strongest score
	Message string
}

func TestGoSaysWhatPythonSays(t *testing.T) {
	var file answers
	if err := json.Unmarshal(pythonAnswers, &file); err != nil {
		t.Fatal(err)
	}
	m := Machine{Time: time.Minute}
	for _, want := range file.Programs {
		value, err := m.Evaluate(want.Source)
		text := ""
		if err == nil {
			text = Print(value, 4000)
		}
		if got := refusalOf(err); text != want.Value || !reflect.DeepEqual(got, want.Error) || m.Steps != want.Steps || m.Cells != want.Cells {
			t.Errorf("%s\n got %s %+v (%d steps, %d cells)\nwant %s %+v (%d steps, %d cells)",
				want.Source, text, got, m.Steps, m.Cells, want.Value, want.Error, want.Steps, want.Cells)
		}
	}
	for _, want := range file.Rules {
		rule, err := m.Validate(want.Source)
		if got := refusalOf(err); !reflect.DeepEqual(got, want.Error) {
			t.Errorf("%s\n got %+v\nwant %+v", want.Source, got, want.Error)
			continue
		}
		if err == nil {
			if got := described(t, rule); !reflect.DeepEqual(got, want.Rule) {
				t.Errorf("%s\n got %v\nwant %v", want.Source, got, want.Rule)
			}
		} else if rule, err = Compile(want.Source); (err != nil) != (want.Findings == nil) {
			t.Errorf("%s: compiled with %v", want.Source, err)
		}
		if err != nil {
			continue
		}
		world := &file.Worlds[want.World]
		profile := world.Profile
		if profile == nil {
			profile = DefaultProfile()
		}
		state, now := NewState(world.Events, world.HorizonDays), &Now{world.Now}
		for i := range world.Tasks {
			var inputs []*Inputs
			for k := range world.Slots {
				var prev *Task
				if p := world.Slots[k].PrevTask; p != nil {
					prev = world.Tasks[*p].Prepare()
				}
				inputs = append(inputs, NewInputs(world.Tasks[i].Prepare(), &world.Slots[k].Slot, state, prev, &world.Prefs, now, profile))
			}
			if got := judged(&m, rule, inputs, want.Findings[i].Slot); !reflect.DeepEqual(got, want.Findings[i]) {
				t.Errorf("%s\ntask %d of world %d\n got %+v\nwant %+v", want.Source, i, want.World, got, want.Findings[i])
			}
		}
	}
	if len(file.Programs) < 350 || len(file.Rules) < 100 {
		t.Errorf("only %d programs and %d rules", len(file.Programs), len(file.Rules))
	}
}

// described is a rule as Python describes it.
func described(t *testing.T, rule *Rule) (out map[string]any) {
	t.Helper()
	data, err := json.Marshal(struct {
		*Rule
		Canonical string `json:"canonical"`
	}{rule, rule.Canonical()})
	if err == nil {
		err = json.Unmarshal(data, &out)
	}
	if err != nil {
		t.Fatal(err)
	}
	return out
}

func judged(m *Machine, rule *Rule, inputs []*Inputs, slot *int) (out finding) {
	for _, in := range inputs {
		var err error
		if rule.Kind == "hard" {
			var ok bool
			if ok, err = m.Allows(rule, in); err == nil {
				out.Allowed = append(out.Allowed, ok)
			}
		} else {
			var score float64
			if score, err = m.Score(rule, in); err == nil {
				out.Scores = append(out.Scores, score)
			}
		}
		if err != nil {
			out.Error = refusalOf(err)
			break
		}
	}
	if out.Slot = slot; slot != nil && out.Error == nil {
		why, err := m.Explain(rule, inputs[*slot])
		out.Message = why.Message
		if err != nil || why.Allowed != (rule.Kind == "hard" && out.Allowed[*slot]) || rule.Kind == "soft" && !slices.Contains(out.Scores, why.Delta) {
			out.Message = "the explanation contradicts the verdict"
		}
	}
	return out
}
