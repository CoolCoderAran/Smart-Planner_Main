package api

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

const (
	rule      = `(defrule no-late-math :hard "No math after 7 PM." (task slot) (not (and (string-equal (task-course task) "Math") (>= (slot-hour slot) 19.0))))`
	config    = `"config":{"day0":"2027-01-04","now":480,"horizon_days":7,"work_start":540,"work_end":1320,"work_days":[0,1,2,3,4,5,6],"peak_start":540,"peak_end":720,"buffer_minutes":10,"block_minutes":50,"max_daily_minutes":240,"slot_minutes":15,"lead_minutes":15,"iterations":90,"time_budget_ms":1000,"seed":7,"churn_horizon_hours":48,"exploration":0.7,"max_branching_tasks":4,"profiles":["recommended"],"velocity_cv":0.25,"energy_curve":null,"priority_first":false,"user_profile":null}`
	smallWeek = `{"tasks":[{"id":1,"title":"Essay","course":"Math","minutes":100,"priority":1,"difficulty":2}],` + config + `}`
)

func post(t *testing.T, h http.Handler, path, body string, header ...string) (status int, reply map[string]any) {
	t.Helper()
	r := httptest.NewRequest("POST", path, strings.NewReader(body))
	for i := 0; i < len(header); i += 2 {
		r.Header.Set(header[i], header[i+1])
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Header().Get("Content-Type") == "application/json" {
		if err := json.Unmarshal(w.Body.Bytes(), &reply); err != nil {
			t.Fatalf("%s: %v in %q", path, err, w.Body)
		}
	}
	return w.Code, reply
}

func message(reply map[string]any) string {
	e, _ := reply["error"].(map[string]any)
	return fmt.Sprint(e["code"], ": ", e["message"])
}

func TestEndpoints(t *testing.T) {
	h := New(Options{})
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest("GET", "/healthz", nil))
	if got := strings.TrimSpace(w.Body.String()); w.Code != 200 || got != `{"ai_stream":false,"lisp_engine":"1","status":"ok","version":"dev"}` {
		t.Errorf("healthz: %d %s", w.Code, got)
	}

	quoted, _ := json.Marshal(rule)
	status, reply := post(t, h, "/v1/lisp/validate", `{"code":`+string(quoted)+`}`)
	if x, _ := reply["rule"].(map[string]any); status != 200 || reply["valid"] != true || x["name"] != "no-late-math" || x["kind"] != "hard" {
		t.Errorf("validate: %d %v", status, reply)
	}
	status, reply = post(t, h, "/v1/lisp/validate", `{"code":"(car"}`)
	if status != 200 || reply["valid"] != false || message(reply) != "SYNTAX_ERROR: unexpected end of program (missing ')')" {
		t.Errorf("validate a broken rule: %d %v", status, reply)
	}

	status, reply = post(t, h, "/v1/lisp/evaluate", `{"rules":[`+string(quoted)+`],"tasks":[{"id":1,"course":"Math"},{"id":2,"course":"Art"}],
		"slots":[{"start":600,"end":650},{"start":1170,"end":1220},{"start":1200,"end":1250}],"horizon_days":7,"verdicts":true}`)
	findings, _ := reply["findings"].([]any)
	if status != 200 || len(findings) != 2 || reply["evaluations"] != 6. {
		t.Fatalf("evaluate: %d %v", status, reply)
	}
	math, art := findings[0].(map[string]any), findings[1].(map[string]any)
	if fmt.Sprint(math["allowed"]) != "[true false false]" || math["blocked"] != 2. || math["slot"] != 1. || !strings.HasPrefix(math["message"].(string), "Blocked by rule `no-late-math`") || art["blocked"] != 0. {
		t.Errorf("evaluate: %v", findings)
	}

	status, reply = post(t, h, "/v1/schedule/mcts", smallWeek)
	if plans, _ := reply["plans"].([]any); status != 200 || len(plans) != 1 || len(plans[0].(map[string]any)["blocks"].([]any)) != 2 {
		t.Errorf("mcts: %d %v", status, reply)
	}
	status, reply = post(t, h, "/v1/schedule/rescue", strings.Replace(smallWeek, "{", `{"sustainable_minutes":120,`, 1))
	if plans, _ := reply["plans"].([]any); status != 200 || len(plans) != 3 {
		t.Errorf("rescue: %d %v", status, reply)
	}
}

func TestRequestsThatMakeNoSense(t *testing.T) {
	h := New(Options{})
	for _, c := range []struct {
		path, body, message string
		status              int
	}{
		{"/v1/lisp/validate", ``, "BAD_REQUEST: EOF", 400},
		{"/v1/lisp/validate", `{"code":5}`, "cannot unmarshal number", 400},
		{"/v1/lisp/validate", `{"code":"1"} trailing`, "BAD_REQUEST: ", 400},
		{"/v1/lisp/validate", `{"code":"1"}{"code":"2"}`, "more than one JSON value", 400},
		{"/v1/lisp/validate", `{"kode":"1"}`, `unknown field "kode"`, 400},
		{"/v1/lisp/validate", `{"code":"` + strings.Repeat("x", maxBody) + `"}`, "request body too large", 413},
		{"/v1/lisp/evaluate", `{"rules":["(car"]}`, "INVALID_REQUEST: rule 0: unexpected end of program", 422},
		{"/v1/lisp/evaluate", `{"slots":[{"weekday":7}]}`, "slot 0: weekday must be 0 to 6", 422},
		{"/v1/lisp/evaluate", `{"tasks":[{"id":1}],"slots":[{"prev_task":1}]}`, "slot 0: no such prev_task", 422},
		{"/v1/lisp/evaluate", `{"horizon_days":367}`, "horizon_days must be 0 to 366", 422},
		{"/v1/lisp/evaluate", `{"profile":{"energy":[1]}}`, "profile.energy needs 24 values", 422},
		{"/v1/schedule/mcts", `{}`, "INVALID_REQUEST: horizon_days must be between 1 and 366, not 0", 422},
		{"/v1/schedule/rescue", `{}`, "INVALID_REQUEST: horizon_days must be between 1 and 366, not 0", 422},
	} {
		if status, reply := post(t, h, c.path, c.body); status != c.status || !strings.Contains(message(reply), c.message) {
			t.Errorf("%s %.60s: %d %s, want %d %s", c.path, c.body, status, message(reply), c.status, c.message)
		}
	}
	for path, want := range map[string]int{"/": 404, "/v1/ai/stream": 404, "/healthz": 405} { // the gateway is off
		if status, _ := post(t, h, path, "{}"); status != want {
			t.Errorf("POST %s: %d, want %d", path, status, want)
		}
	}
}

func TestATokenIsRequiredWhenOneIsSet(t *testing.T) {
	h := New(Options{Token: "s3cret", Stream: http.HandlerFunc(func(http.ResponseWriter, *http.Request) { t.Error("the gateway was reached without a token") })})
	for _, header := range []string{"", "Bearer", "Bearer s3cre", "Bearer s3crets", "s3cret", "Basic s3cret"} {
		for _, path := range []string{"/v1/lisp/validate", "/v1/ai/stream", "/unknown"} {
			if status, reply := post(t, h, path, `{"code":"1"}`, "Authorization", header); status != 401 || strings.Contains(fmt.Sprint(reply), "s3cret") {
				t.Errorf("%s with %q: %d %v", path, header, status, reply)
			}
		}
	}
	if status, _ := post(t, h, "/v1/lisp/validate", `{"code":"1"}`, "Authorization", "Bearer s3cret"); status != 200 {
		t.Errorf("with the token: %d", status)
	}
	w := httptest.NewRecorder()
	if h.ServeHTTP(w, httptest.NewRequest("GET", "/healthz", nil)); w.Code != 200 {
		t.Errorf("healthz needs a token: %d", w.Code)
	}
}

type nothing struct{}

func TestAnOverloadedEngineSaysSo(t *testing.T) {
	q := queue{make(chan struct{}, 1), make(chan struct{}, 2)}
	started, finish := make(chan struct{}), make(chan struct{})
	h := handler(q, func(context.Context, *nothing) (string, error) {
		started <- struct{}{}
		<-finish
		return "done", nil
	})
	ask := func(ctx context.Context) int {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest("POST", "/", strings.NewReader("{}")).WithContext(ctx))
		return w.Code
	}
	replies := make(chan int, 3)
	go func() { replies <- ask(t.Context()) }()
	<-started
	impatient, leave := context.WithCancel(t.Context())
	go func() { replies <- ask(t.Context()) }()
	go func() { replies <- ask(impatient) }()
	for len(q.waiting) < 2 {
		time.Sleep(time.Millisecond)
	}
	if status := ask(t.Context()); status != http.StatusServiceUnavailable { // one runs, two wait
		t.Errorf("the fourth request got %d", status)
	}
	leave()
	if status := <-replies; status != http.StatusServiceUnavailable {
		t.Errorf("the client who left got %d", status)
	}
	finish <- struct{}{}
	<-started
	finish <- struct{}{}
	if a, b := <-replies, <-replies; a != 200 || b != 200 {
		t.Errorf("the others got %d and %d", a, b)
	}
	if len(q.running)+len(q.waiting) != 0 {
		t.Errorf("%d are still running, %d waiting", len(q.running), len(q.waiting))
	}
}

func TestManyClientsAtOnce(t *testing.T) {
	server := httptest.NewServer(New(Options{}))
	defer server.Close()
	var wg sync.WaitGroup
	for i := range 24 {
		wg.Go(func() {
			path, body, want := "/v1/lisp/evaluate", fmt.Sprintf(`{"programs":["(* %d 1000)"]}`, i), fmt.Sprintf(`"value":"%d"`, i*1000)
			if i%4 == 0 {
				path, body, want = "/v1/schedule/mcts", smallWeek, `"blocks":[[1,540,590],[1,600,650]]`
			}
			for range 5 {
				resp, err := http.Post(server.URL+path, "application/json", strings.NewReader(body))
				if err != nil {
					t.Error(err)
					return
				}
				data, err := io.ReadAll(resp.Body)
				resp.Body.Close()
				if err != nil || resp.StatusCode != 200 || !strings.Contains(string(data), want) {
					t.Errorf("%s: %d %s %v", path, resp.StatusCode, data, err)
				}
			}
		})
	}
	wg.Wait()
}
