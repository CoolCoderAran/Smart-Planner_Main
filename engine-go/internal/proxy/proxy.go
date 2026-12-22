// Package proxy streams chat completions from OpenAI on behalf of the Flask app. Reading and parsing
// hundreds of tiny events is work that Flask no longer has to do: it gets the text in a few pieces, ready
// to be passed on, and the complete reply at the end. When Flask hangs up, OpenAI is told to stop.
//
// The API key comes from this process's environment. It is never logged or sent anywhere but to OpenAI,
// and neither are messages or replies; errors carry OpenAI's status and code, not its message.
package proxy

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math/rand/v2"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

const (
	maxRequest   = 4 << 20
	maxReply     = 2 << 20 // of one event, and of a reply's text
	maxStreams   = 64
	maxSilence   = 600             // seconds
	maxWait      = 5 * time.Second // before a second attempt; the student is waiting
	firstWait    = 500 * time.Millisecond
	writeTimeout = 10 * time.Second
)

// Variables so that tests don't have to wait.
var (
	flushEvery = 40 * time.Millisecond // pieces of text are collected for this long
	heartbeat  = 5 * time.Second       // a sign of life when OpenAI is silent, so that Flask can notice a client who left
)

// Request is a chat completion request and what the gateway should do with the reply.
type Request struct {
	Request        map[string]json.RawMessage `json:"request"`         // passed on as it is, including the output schema
	TextField      string                     `json:"text_field"`      // the property of the JSON reply to stream; "" for a plain text reply
	TimeoutSeconds float64                    `json:"timeout_seconds"` // how long OpenAI may be silent, at most maxSilence
}

// The events of the reply are "delta" and "refusal" with a piece of text, "waiting", and finally "done"
// with a completion or "error" with a failure.
type piece struct {
	Text string `json:"text"`
}

type completion struct {
	Content      string          `json:"content"`
	Refusal      string          `json:"refusal"`
	FinishReason string          `json:"finish_reason"`
	Model        string          `json:"model"`
	Usage        json.RawMessage `json:"usage"`
}

type failure struct {
	Kind    string `json:"kind"`   // "timeout", "connection", "status" (OpenAI refused the request), "api" (it failed half-way), "invalid"
	Status  int    `json:"status"` // of a refused request
	Message string `json:"message"`
}

func (f *failure) Error() string { return f.Message }

var errSilence = &failure{Kind: "timeout", Message: "OpenAI did not answer in time"}

type Gateway struct {
	client *http.Client
	url    string
	header http.Header
	slots  chan struct{}
}

// New makes a gateway to the API at baseURL. header has the credentials, which others could read on the
// way unless that is an https URL or on this machine.
func New(baseURL string, header http.Header) (*Gateway, error) {
	u, err := url.Parse(baseURL)
	if err != nil || u.Host == "" || u.Scheme != "https" && (u.Scheme != "http" || !local(u.Hostname())) {
		return nil, errors.New("the OpenAI base URL must start with https://")
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.MaxIdleConnsPerHost = maxStreams
	return &Gateway{
		url: u.JoinPath("chat/completions").String(), header: header, slots: make(chan struct{}, maxStreams),
		client: &http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
	}, nil
}

func local(host string) bool {
	ip := net.ParseIP(host)
	return host == "localhost" || ip != nil && ip.IsLoopback()
}

func (g *Gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	var req Request
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxRequest)).Decode(&req); err != nil || req.Request == nil {
		refuse(w, http.StatusBadRequest, "BAD_REQUEST", "expected a JSON object with a chat completion request")
		return
	}
	if !(req.TimeoutSeconds > 0 && req.TimeoutSeconds <= maxSilence) {
		refuse(w, http.StatusBadRequest, "BAD_REQUEST", "timeout_seconds is out of range")
		return
	}
	select {
	case g.slots <- struct{}{}:
		defer func() { <-g.slots }()
	default:
		refuse(w, http.StatusServiceUnavailable, "BUSY", "too many streams at once")
		return
	}
	req.Request["stream"] = json.RawMessage("true")
	body, err := json.Marshal(req.Request)
	if err != nil {
		refuse(w, http.StatusBadRequest, "BAD_REQUEST", "the chat completion request is not valid JSON")
		return
	}

	out := events{w, http.NewResponseController(w)}
	_ = out.SetReadDeadline(time.Time{}) // or the server's read timeout would end the request
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.WriteHeader(http.StatusOK)
	if out.Flush() != nil {
		return
	}

	started := time.Now()
	result, err := g.relay(r.Context(), out, body, req)
	switch {
	case r.Context().Err() != nil:
		log.Printf("ai stream: the client left after %.1f s", time.Since(started).Seconds())
	case err != nil:
		f := new(failure)
		if !errors.As(err, &f) {
			f = &failure{Kind: "connection", Message: "the connection to OpenAI failed"}
		}
		log.Printf("ai stream: %s after %.1f s: %s", f.Kind, time.Since(started).Seconds(), f.Message)
		_ = out.send("error", f)
	default:
		_ = out.send("done", result)
	}
}

func refuse(w http.ResponseWriter, status int, code, message string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]string{"code": code, "message": message}})
}

type events struct {
	http.ResponseWriter
	*http.ResponseController
}

func (e events) send(name string, data any) error {
	text, err := json.Marshal(data)
	if err != nil {
		return err
	}
	_ = e.SetWriteDeadline(time.Now().Add(writeTimeout))
	if _, err := fmt.Fprintf(e, "event: %s\ndata: %s\n\n", name, text); err != nil {
		return err
	}
	return e.Flush()
}

// relay sends the request and passes the reply on while it arrives.
func (g *Gateway) relay(ctx context.Context, out events, body []byte, req Request) (*completion, error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	chunks, end := make(chan *chunk), make(chan error, 1)
	go func() { end <- g.fetch(ctx, body, time.Duration(req.TimeoutSeconds*float64(time.Second)), chunks) }()

	result, text := &completion{}, textField{name: req.TextField}
	var content, refusal strings.Builder
	shown := 0 // of the refusal
	quiet := time.NewTicker(heartbeat)
	defer quiet.Stop()
	var due <-chan time.Time // when to pass on what has arrived
	var last time.Time       // when that was done
	flush := func() error {
		due = nil
		var added string
		if all := content.String(); req.TextField != "" {
			added = text.next(all)
		} else {
			added, text.at = all[text.at:], len(all)
		}
		refused := refusal.String()[shown:]
		shown = refusal.Len()
		for _, news := range [][2]string{{"delta", added}, {"refusal", refused}} {
			if news[1] == "" {
				continue
			}
			if err := out.send(news[0], piece{news[1]}); err != nil {
				return err
			}
			last = time.Now()
			quiet.Reset(heartbeat)
		}
		return nil
	}
	for {
		select {
		case c := <-chunks:
			c.addTo(result, &content, &refusal)
			if content.Len()+refusal.Len() > maxReply {
				return nil, &failure{Kind: "invalid", Message: "the reply is too long"}
			}
			if due == nil {
				due = time.After(flushEvery - time.Since(last))
			}
		case <-due:
			if err := flush(); err != nil {
				return nil, err
			}
		case <-quiet.C:
			if err := out.send("waiting", struct{}{}); err != nil {
				return nil, err
			}
		case err := <-end:
			if gone := flush(); gone != nil {
				return nil, gone
			}
			result.Content, result.Refusal = content.String(), refusal.String()
			return result, err
		}
	}
}

// fetch sends the request, a second time if the first attempt fails in a way that may pass, and decodes
// the reply.
func (g *Gateway) fetch(ctx context.Context, body []byte, timeout time.Duration, chunks chan<- *chunk) error {
	for attempt := 1; ; attempt++ {
		in, wait, err := g.open(ctx, body, timeout)
		if err == nil {
			defer in.Close()
			return read(ctx, in, chunks)
		}
		if attempt == 2 || wait < 0 {
			return err
		}
		select {
		case <-time.After(wait):
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}

// open sends the request. If it fails, wait says when to try again, or is negative.
func (g *Gateway) open(ctx context.Context, body []byte, timeout time.Duration) (_ *incoming, wait time.Duration, err error) {
	in := &incoming{timeout: timeout}
	in.ctx, in.cancel = context.WithCancelCause(ctx)
	in.silence = time.AfterFunc(timeout, func() { in.cancel(errSilence) })
	defer func() {
		if err != nil {
			in.Close()
		}
	}()
	req, err := http.NewRequestWithContext(in.ctx, http.MethodPost, g.url, bytes.NewReader(body))
	if err != nil {
		return nil, -1, err
	}
	req.Header = g.header.Clone()
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "text/event-stream")
	wait = time.Duration((1 - 0.25*rand.Float64()) * float64(firstWait))
	resp, err := g.client.Do(req)
	if err != nil {
		return nil, wait, in.reason(err)
	}
	in.body = resp.Body
	in.silence.Reset(timeout)
	if resp.StatusCode != http.StatusOK {
		return nil, retry(resp, wait), refusedBy(resp)
	}
	return in, 0, nil
}

// incoming is the body of a reply. Reading it fails when nothing arrives for a while.
type incoming struct {
	body    io.ReadCloser
	timeout time.Duration
	silence *time.Timer
	ctx     context.Context
	cancel  context.CancelCauseFunc
}

func (in *incoming) Read(p []byte) (int, error) {
	n, err := in.body.Read(p)
	in.silence.Reset(in.timeout)
	if err != nil && err != io.EOF {
		err = in.reason(err)
	}
	return n, err
}

func (in *incoming) Close() error {
	in.silence.Stop()
	in.cancel(nil)
	if in.body == nil {
		return nil
	}
	return in.body.Close()
}

// reason replaces the error that silence, or a client who left, has caused.
func (in *incoming) reason(err error) error {
	if cause := context.Cause(in.ctx); cause != nil {
		return cause
	}
	return err
}

// retry is how long to wait before a refused request is sent again, or negative. The rules are those of the
// OpenAI SDK, except that it is ready to wait for two minutes.
func retry(resp *http.Response, wait time.Duration) time.Duration {
	if seconds, err := strconv.ParseFloat(resp.Header.Get("Retry-After"), 64); err == nil && seconds > 0 {
		wait = time.Duration(min(seconds, 3600) * float64(time.Second))
	}
	again := resp.StatusCode == 408 || resp.StatusCode == 409 || resp.StatusCode == 429 || resp.StatusCode >= 500
	if x := resp.Header.Get("X-Should-Retry"); x == "true" || x == "false" {
		again = x == "true"
	}
	if !again || wait > maxWait {
		return -1
	}
	return wait
}

func refusedBy(resp *http.Response) error {
	var reply struct {
		Error struct {
			Code any `json:"code"`
		} `json:"error"`
	}
	_ = json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&reply)
	message := fmt.Sprintf("OpenAI answered %d", resp.StatusCode)
	if code, ok := reply.Error.Code.(string); ok {
		message += " (" + code + ")"
	}
	return &failure{Kind: "status", Status: resp.StatusCode, Message: message}
}

// chunk is an event of OpenAI's stream.
type chunk struct {
	Model   string `json:"model"`
	Choices []struct {
		Index int `json:"index"`
		Delta struct {
			Content string `json:"content"`
			Refusal string `json:"refusal"`
		} `json:"delta"`
		FinishReason string `json:"finish_reason"`
	} `json:"choices"`
	Usage json.RawMessage `json:"usage"`
	Error json.RawMessage `json:"error"`
}

func (c *chunk) addTo(result *completion, content, refusal *strings.Builder) {
	if c.Model != "" {
		result.Model = c.Model
	}
	if len(c.Usage) > 0 && string(c.Usage) != "null" {
		result.Usage = c.Usage
	}
	for _, x := range c.Choices {
		if x.Index == 0 {
			content.WriteString(x.Delta.Content)
			refusal.WriteString(x.Delta.Refusal)
			if x.FinishReason != "" {
				result.FinishReason = x.FinishReason
			}
		}
	}
}

// read decodes the reply's events until it is complete.
func read(ctx context.Context, body io.Reader, chunks chan<- *chunk) error {
	lines := bufio.NewScanner(body)
	lines.Buffer(make([]byte, 0, 8<<10), maxReply)
	for lines.Scan() {
		data, ok := bytes.CutPrefix(lines.Bytes(), []byte("data:"))
		if !ok {
			continue // an empty line, a comment or another field
		}
		if data = bytes.TrimSpace(data); string(data) == "[DONE]" {
			return nil
		}
		c := new(chunk)
		if err := json.Unmarshal(data, c); err != nil {
			return &failure{Kind: "invalid", Message: "OpenAI sent an event that is not valid JSON"}
		}
		if len(c.Error) > 0 && string(c.Error) != "null" {
			return &failure{Kind: "api", Message: "OpenAI reported an error in the middle of the reply"}
		}
		select {
		case chunks <- c:
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	return lines.Err()
}
