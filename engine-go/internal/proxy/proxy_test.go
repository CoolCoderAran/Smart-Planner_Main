package proxy

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
	"unicode/utf8"
)

const key = "sk-very-secret"

func credentials() http.Header {
	return http.Header{"Authorization": {"Bearer " + key}, "Openai-Project": {"p1"}}
}

func TestTheTextIsReadWhileTheJSONArrives(t *testing.T) {
	for _, c := range []struct{ reply, want string }{
		{`{"message":"Hello","tasks":[]}`, "Hello"},
		{"{ \"message\" :\n \"a \\\"quoted\\\" word \\\\ \\n\\t\\u00e9 \\ud83e\\uddea é 🧪\"}", "a \"quoted\" word \\ \n\té 🧪 é 🧪"},
		{`{"first":{"message":"not me","x":["\"message\":\"nor me\""]},"n":-1.5e3,"message":"me"}`, "me"},
		{`{"message":"half \ud83e pair \ud83e\n \ud83e\u0041 \udd00"}`, "half \ufffd pair \ufffd\n \ufffdA \ufffd"},
		{`{"message":""}`, ""}, {`{"message":null}`, ""}, {`{"message":["x"]}`, ""}, {`{"other":"x"}`, ""}, {`"message"`, ""}, {`not JSON "message":"x"`, ""},
	} {
		whole := textField{name: "message"}
		if got := whole.next(c.reply); got != c.want {
			t.Errorf("%s = %q, want %q", c.reply, got, c.want)
		}
		f, got := textField{name: "message"}, ""
		for i := range len(c.reply) + 1 { // one byte at a time
			if !utf8.ValidString(c.reply[:i]) {
				continue // JSON strings can't be cut there
			}
			piece := f.next(c.reply[:i])
			if got += piece; !strings.HasPrefix(c.want, got) {
				t.Fatalf("%s: %q after %q", c.reply, got, c.reply[:i])
			}
		}
		if got != c.want {
			t.Errorf("%s in pieces = %q, want %q", c.reply, got, c.want)
		}
	}
}

func TestTextThatIsNotJSONIsNotPassedOn(t *testing.T) {
	f := textField{name: "message"}
	got := f.next(`{"message":"Start`)
	for _, more := range []string{"\x01", "\x01 more", "\x01 more\"}"} { // JSON has an escape sequence for this
		got += "|" + f.next(`{"message":"Start`+more)
	}
	if got != "Start|||" {
		t.Errorf("%q", got)
	}
}

func FuzzTextField(f *testing.F) {
	f.Add("plain", "another \"text\" \\ \u2028 \x00 🧪", uint64(1))
	f.Fuzz(func(t *testing.T, before, text string, seed uint64) {
		reply, err := json.Marshal(struct {
			Before  []string `json:"before"`
			Message string   `json:"message"`
			After   string   `json:"after"`
		}{[]string{before}, text, before})
		if err != nil {
			t.Skip()
		}
		var want struct{ Message string }
		if err := json.Unmarshal(reply, &want); err != nil {
			t.Fatal(err)
		}
		rng, field, got := rand.New(rand.NewPCG(seed, 0)), textField{name: "message"}, ""
		for i := 0; i < len(reply); {
			i = min(len(reply), i+1+rng.IntN(9))
			if utf8.Valid(reply[:i]) {
				got += field.next(string(reply[:i]))
			}
		}
		if got += field.next(string(reply)); got != want.Message {
			t.Fatalf("%q, want %q", got, want.Message)
		}
	})
}

type event struct{ name, data string }

// start runs a gateway to a stand-in for OpenAI and returns its URL.
func start(t *testing.T, answer http.HandlerFunc) string {
	t.Helper()
	upstream := httptest.NewServer(answer)
	t.Cleanup(upstream.Close)
	gateway, err := New(upstream.URL+"/v1", credentials())
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(gateway)
	t.Cleanup(server.Close)
	return server.URL
}

// openai is start with a function that asks the gateway and waits for all of the reply.
func openai(t *testing.T, answer http.HandlerFunc) func(body string) []event {
	t.Helper()
	url := start(t, answer)
	return func(body string) []event {
		t.Helper()
		resp, err := http.Post(url, "application/json", strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != 200 || resp.Header.Get("Content-Type") != "text/event-stream" {
			data, _ := io.ReadAll(resp.Body)
			return []event{{resp.Status, string(data)}}
		}
		return readEvents(t, resp.Body)
	}
}

func readEvents(t *testing.T, body io.Reader) (out []event) {
	t.Helper()
	data, err := io.ReadAll(body)
	if err != nil {
		t.Fatal(err)
	}
	for _, part := range strings.Split(strings.TrimSpace(string(data)), "\n\n") {
		name, data, ok := strings.Cut(part, "\ndata: ")
		if !ok || !strings.HasPrefix(name, "event: ") {
			t.Fatalf("not an event: %q", part)
		}
		out = append(out, event{strings.TrimPrefix(name, "event: "), data})
	}
	return out
}

func text(events []event, name string) (all string) {
	for _, e := range events {
		var p piece
		if e.name == name && json.Unmarshal([]byte(e.data), &p) == nil {
			all += p.Text
		}
	}
	return all
}

func say(w http.ResponseWriter, content string) {
	data, _ := json.Marshal(content)
	fmt.Fprintf(w, "data: {\"model\":\"gpt-x\",\"choices\":[{\"index\":0,\"delta\":{\"content\":%s}}]}\n\n", data)
	w.(http.Flusher).Flush()
}

func finish(w io.Writer) {
	io.WriteString(w, "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: {\"choices\":[],\"usage\":{\"total_tokens\":9}}\n\ndata: [DONE]\n\n")
}

const plan = `{"request":{"model":"gpt-x","messages":[{"role":"user","content":"Plan my week"}],"response_format":{"type":"json_schema","json_schema":{"name":"R","strict":true,"schema":{"properties":{"message":{},"a":{},"Z":{}}}}},"stream_options":{"include_usage":true}},"text_field":"message","timeout_seconds":20}`

func TestAReplyIsPassedOnWhileItArrives(t *testing.T) {
	seen := make(chan struct{})
	url := start(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/chat/completions" || r.Header.Get("Authorization") != "Bearer "+key || r.Header.Get("OpenAI-Project") != "p1" {
			t.Errorf("%s with %q", r.URL.Path, r.Header)
		}
		got, _ := io.ReadAll(r.Body)
		// the schema arrives as it was written: OpenAI fills in the properties in that order
		want := `{"messages":[{"role":"user","content":"Plan my week"}],"model":"gpt-x","response_format":{"type":"json_schema","json_schema":{"name":"R","strict":true,"schema":{"properties":{"message":{},"a":{},"Z":{}}}}},"stream":true,"stream_options":{"include_usage":true}}`
		if string(got) != want {
			t.Errorf("OpenAI got\n%s\nwant\n%s", got, want)
		}
		io.WriteString(w, ": a comment\n\ndata: {\"model\":\"gpt-x\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"\",\"refusal\":null},\"finish_reason\":null}],\"usage\":null}\n\n")
		say(w, `{"message":"Start`)
		<-seen
		say(w, ` with the \u`)
		say(w, `00e9ssay","tasks":[1]}`)
		finish(w)
	})
	resp, err := http.Post(url, "application/json", strings.NewReader(plan))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body := bufio.NewReader(resp.Body)
	var first string
	for range 3 {
		line, err := body.ReadString('\n')
		if err != nil {
			t.Fatal(err)
		}
		first += line
	}
	if first != "event: delta\ndata: {\"text\":\"Start\"}\n\n" {
		t.Errorf("%q", first)
	}
	close(seen) // OpenAI goes on only now
	got := readEvents(t, body)
	if text(got, "delta") != " with the éssay" {
		t.Errorf("%q", got)
	}
	last := got[len(got)-1]
	if last.name != "done" || last.data != `{"content":"{\"message\":\"Start with the \\u00e9ssay\",\"tasks\":[1]}","refusal":"","finish_reason":"stop","model":"gpt-x","usage":{"total_tokens":9}}` {
		t.Errorf("%q", last)
	}
}

func TestRefusalsAndPlainText(t *testing.T) {
	ask := openai(t, func(w http.ResponseWriter, _ *http.Request) {
		io.WriteString(w, "data: {\"choices\":[{\"index\":0,\"delta\":{\"refusal\":\"I can't \"}}]}\n\ndata: {\"choices\":[{\"index\":0,\"delta\":{\"refusal\":\"do that.\"}}]}\n\n")
		finish(w)
	})
	if got := ask(plan); text(got, "refusal") != "I can't do that." || text(got, "delta") != "" || !strings.Contains(got[len(got)-1].data, `"refusal":"I can't do that."`) {
		t.Errorf("%q", got)
	}
	ask = openai(t, func(w http.ResponseWriter, _ *http.Request) {
		for range 300 {
			say(w, "word ")
		}
		finish(w)
	})
	const plain = `{"request":{"model":"gpt-x"},"timeout_seconds":20}`
	got := ask(plain)
	if text(got, "delta") != strings.Repeat("word ", 300) {
		t.Errorf("%q", got)
	}
	if len(got) > 100 {
		t.Errorf("300 pieces were passed on in %d events", len(got))
	}
	// an end without a reason is for the caller to judge
	ask = openai(t, func(w http.ResponseWriter, _ *http.Request) { say(w, "word") })
	if got := ask(plain); got[len(got)-1].data != `{"content":"word","refusal":"","finish_reason":"","model":"gpt-x","usage":null}` {
		t.Errorf("%q", got)
	}
}

func TestFailuresAreReported(t *testing.T) {
	status := func(code int, header, body string) http.HandlerFunc {
		return func(w http.ResponseWriter, _ *http.Request) {
			if name, value, ok := strings.Cut(header, ": "); ok {
				w.Header().Set(name, value)
			}
			w.WriteHeader(code)
			io.WriteString(w, body)
		}
	}
	for name, c := range map[string]struct {
		answer   http.HandlerFunc
		requests int
		want     string
	}{
		"bad key":                  {status(401, "", `{"error":{"message":"Incorrect API key provided: `+key+`","code":"invalid_api_key"}}`), 1, `{"kind":"status","status":401,"message":"OpenAI answered 401 (invalid_api_key)"}`},
		"busy, come back tomorrow": {status(429, "Retry-After: 86400", `{"error":{"code":"insufficient_quota"}}`), 1, `{"kind":"status","status":429,"message":"OpenAI answered 429 (insufficient_quota)"}`},
		"busy, come back soon":     {status(429, "Retry-After: 0.01", ""), 2, `{"kind":"status","status":429,"message":"OpenAI answered 429"}`},
		"down":                     {status(503, "Retry-After: 0.01", "<html>"), 2, `{"kind":"status","status":503,"message":"OpenAI answered 503"}`},
		"down, don't try again":    {status(500, "X-Should-Retry: false", ""), 1, `{"kind":"status","status":500,"message":"OpenAI answered 500"}`},
		"moved":                    {status(302, "Location: https://elsewhere.example/", ""), 1, `{"kind":"status","status":302,"message":"OpenAI answered 302"}`},
		"hangs up": {func(w http.ResponseWriter, _ *http.Request) {
			say(w, `{"message":"Start`)
			panic(http.ErrAbortHandler)
		}, 1, `{"kind":"connection","status":0,"message":"the connection to OpenAI failed"}`},
		"error half-way": {func(w http.ResponseWriter, _ *http.Request) {
			io.WriteString(w, "data: {\"error\":{\"message\":\"secret detail\"}}\n\n")
		}, 1, `{"kind":"api","status":0,"message":"OpenAI reported an error in the middle of the reply"}`},
		"nonsense": {func(w http.ResponseWriter, _ *http.Request) { io.WriteString(w, "data: {oops\n\n") }, 1, `{"kind":"invalid","status":0,"message":"OpenAI sent an event that is not valid JSON"}`},
		"endless": {func(w http.ResponseWriter, _ *http.Request) {
			for range 5 {
				say(w, strings.Repeat("x", maxReply/4))
			}
		}, 1, `{"kind":"invalid","status":0,"message":"the reply is too long"}`},
	} {
		t.Run(name, func(t *testing.T) {
			var mu sync.Mutex
			requests := 0
			ask := openai(t, func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				requests++
				mu.Unlock()
				c.answer(w, r)
			})
			got := ask(plan)
			if last := got[len(got)-1]; last.name != "error" || last.data != c.want {
				t.Errorf("%q, want %s", last, c.want)
			}
			if mu.Lock(); requests != c.requests {
				t.Errorf("%d requests, want %d", requests, c.requests)
			}
			mu.Unlock()
		})
	}
}

func TestASecondAttemptCanSucceed(t *testing.T) {
	attempts := 0
	ask := openai(t, func(w http.ResponseWriter, _ *http.Request) {
		if attempts++; attempts == 1 {
			w.Header().Set("Retry-After", "0.01")
			w.WriteHeader(502)
			return
		}
		say(w, `{"message":"Hello"}`)
		finish(w)
	})
	if got := ask(plan); text(got, "delta") != "Hello" || got[len(got)-1].name != "done" {
		t.Errorf("%q", got)
	}
}

func TestNobodyIsKeptWaitingForever(t *testing.T) {
	defer func(d time.Duration) { heartbeat = d }(heartbeat)
	heartbeat = 50 * time.Millisecond
	// as with the SDK, a request that gets no reply is sent twice, but a reply that breaks off is not asked for again
	for name, c := range map[string]struct {
		started  bool
		requests int32
	}{"before the reply": {false, 2}, "in the middle of it": {true, 1}} {
		t.Run(name, func(t *testing.T) {
			var requests atomic.Int32
			ask := openai(t, func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				if c.started {
					say(w, `{"message":"Start`)
				}
				io.Copy(io.Discard, r.Body)
				<-r.Context().Done()
			})
			got := ask(strings.Replace(plan, `"timeout_seconds":20`, `"timeout_seconds":0.3`, 1))
			if last := got[len(got)-1]; last.data != `{"kind":"timeout","status":0,"message":"OpenAI did not answer in time"}` {
				t.Errorf("%q", last)
			}
			waiting := 0
			for _, e := range got {
				if e.name == "waiting" {
					waiting++
				}
			}
			if waiting < 3 || (text(got, "delta") == "Start") != c.started || requests.Load() != c.requests {
				t.Errorf("%d requests, %q", requests.Load(), got)
			}
		})
	}
}

func TestOpenAIIsToldWhenTheClientLeaves(t *testing.T) {
	for _, started := range []bool{false, true} {
		reached, gone := make(chan struct{}), make(chan struct{})
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			io.Copy(io.Discard, r.Body)
			if started {
				say(w, `{"message":"Start`)
			}
			close(reached)
			<-r.Context().Done()
			close(gone)
		}))
		defer upstream.Close()
		gateway, err := New(upstream.URL, credentials())
		if err != nil {
			t.Fatal(err)
		}
		left := make(chan struct{})
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			gateway.ServeHTTP(w, r)
			close(left)
		}))
		defer server.Close()
		ctx, leave := context.WithCancel(t.Context())
		req, _ := http.NewRequestWithContext(ctx, "POST", server.URL, strings.NewReader(plan))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		<-reached
		if started {
			if line, err := bufio.NewReader(resp.Body).ReadString('\n'); err != nil || line != "event: delta\n" {
				t.Errorf("%q %v", line, err)
			}
		}
		leave()
		resp.Body.Close()
		<-gone
		<-left
		if n := len(gateway.slots); n != 0 {
			t.Errorf("%d streams are still counted", n)
		}
	}
}

// pipe is a client whose connection can break without anybody noticing before the next write.
type pipe struct {
	*httptest.ResponseRecorder
	broken  atomic.Bool
	flushed chan struct{}
}

func (p *pipe) Write(data []byte) (int, error) {
	if p.broken.Load() {
		return 0, syscall.EPIPE
	}
	return p.ResponseRecorder.Write(data)
}

func (p *pipe) FlushError() error {
	if p.broken.Load() {
		return syscall.EPIPE
	}
	select {
	case p.flushed <- struct{}{}:
	default:
	}
	return nil
}

func TestABrokenConnectionEndsTheRequestToOpenAI(t *testing.T) {
	defer func(a, b time.Duration) { heartbeat, flushEvery = a, b }(heartbeat, flushEvery)
	for name, c := range map[string]struct {
		heartbeat, flushEvery time.Duration
		answer                func(client *pipe, w http.ResponseWriter, r *http.Request) // nil: the connection breaks before OpenAI is asked
	}{
		"before the reply": {time.Hour, 0, nil},
		"while there is no text": {time.Millisecond, 0, func(client *pipe, _ http.ResponseWriter, r *http.Request) {
			client.broken.Store(true)
			<-r.Context().Done()
		}},
		"with the first text": {time.Hour, 0, func(client *pipe, w http.ResponseWriter, r *http.Request) {
			client.broken.Store(true)
			say(w, "word ")
			<-r.Context().Done()
		}},
		"while there is a lot": {time.Hour, 0, func(client *pipe, w http.ResponseWriter, r *http.Request) {
			client.broken.Store(true)
			for r.Context().Err() == nil {
				say(w, "word ")
			}
		}},
		"with the last text": {time.Hour, time.Hour, func(client *pipe, w http.ResponseWriter, _ *http.Request) {
			<-client.flushed // the head of the reply
			say(w, "word ")
			<-client.flushed // the next one is kept for an hour or until the end
			client.broken.Store(true)
			say(w, "word ")
			finish(w)
		}},
	} {
		t.Run(name, func(t *testing.T) {
			heartbeat, flushEvery = c.heartbeat, c.flushEvery
			client := &pipe{ResponseRecorder: httptest.NewRecorder(), flushed: make(chan struct{}, 1)}
			var requests, open atomic.Int32
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				open.Add(1)
				defer open.Add(-1)
				io.Copy(io.Discard, r.Body)
				c.answer(client, w, r)
			}))
			gateway, err := New(upstream.URL, credentials())
			if err != nil {
				t.Fatal(err)
			}
			want := int32(1)
			if c.answer == nil {
				client.broken.Store(true)
				want = 0
			}
			gateway.ServeHTTP(client, httptest.NewRequest("POST", "/", strings.NewReader(`{"request":{"model":"gpt-x"},"timeout_seconds":20}`)))
			upstream.Close() // waits for the requests at hand, and so forever for one that nobody has ended
			if requests.Load() != want || open.Load() != 0 || len(gateway.slots) != 0 {
				t.Errorf("%d requests, %d streams are still counted", requests.Load(), len(gateway.slots))
			}
			if got := client.Body.String(); strings.Contains(got, "event: error") || strings.Contains(got, "event: done") {
				t.Errorf("%q", got)
			}
		})
	}
}

func TestAStreamOutlivesTheServersTimeouts(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		for _, part := range []string{`{"message":"`, "one ", "two ", "three", `"}`} {
			say(w, part)
			time.Sleep(60 * time.Millisecond)
		}
		finish(w)
	}))
	defer upstream.Close()
	gateway, err := New(upstream.URL, credentials())
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewUnstartedServer(gateway)
	server.Config.ReadTimeout, server.Config.WriteTimeout = 100*time.Millisecond, 100*time.Millisecond
	server.Start()
	defer server.Close()
	resp, err := http.Post(server.URL, "application/json", strings.NewReader(plan))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if got := readEvents(t, resp.Body); text(got, "delta") != "one two three" || got[len(got)-1].name != "done" {
		t.Errorf("%q", got)
	}
}

func TestBadRequestsAndTooManyStreams(t *testing.T) {
	ask := openai(t, func(http.ResponseWriter, *http.Request) { t.Error("OpenAI was asked") })
	for _, body := range []string{"", "{}", "[]", `{"request":5}`, `{"request":null}`, `{"request":{}}`, `{"request":{},"timeout_seconds":-1}`,
		`{"request":{},"timeout_seconds":1e9}`, `{"timeout_seconds":1,"request":{"model":"` + strings.Repeat("x", maxRequest) + `"}}`} {
		if got := ask(body); got[0].name != "400 Bad Request" || !strings.Contains(got[0].data, "BAD_REQUEST") {
			t.Errorf("%.40s: %q", body, got)
		}
	}
	full := &Gateway{slots: make(chan struct{})}
	w := httptest.NewRecorder()
	if full.ServeHTTP(w, httptest.NewRequest("POST", "/", strings.NewReader(plan))); w.Code != 503 || !strings.Contains(w.Body.String(), "BUSY") {
		t.Errorf("%d %s", w.Code, w.Body)
	}
}

func TestTheKeyOnlyTravelsSafely(t *testing.T) {
	for url, ok := range map[string]bool{
		"https://api.openai.com/v1": true, "http://127.0.0.1:9/v1": true, "http://localhost:9": true, "http://[::1]:9": true,
		"http://api.openai.com/v1": false, "http://10.0.0.1/v1": false, "http://localhost.example.com": false, "ftp://127.0.0.1": false, "api.openai.com": false, "": false, "https://": false,
	} {
		if _, err := New(url, credentials()); (err == nil) != ok {
			t.Errorf("%q: %v", url, err)
		}
	}
}

func TestSecretsStayOutOfTheLog(t *testing.T) {
	var written strings.Builder
	log.SetOutput(&written)
	defer log.SetOutput(log.Default().Writer())
	ask := openai(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(401)
		io.WriteString(w, `{"error":{"message":"Incorrect API key provided: `+key+`","code":"invalid_api_key"}}`)
	})
	got := fmt.Sprint(ask(plan)) + written.String()
	if !strings.Contains(written.String(), "OpenAI answered 401") || strings.Contains(got, key) || strings.Contains(written.String(), "Plan my week") {
		t.Errorf("%s", got)
	}
}
