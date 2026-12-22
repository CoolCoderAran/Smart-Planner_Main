// Package api is the HTTP face of the engine: small JSON requests from the Flask app on the same machine.
package api

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"runtime"

	"syllabix/engine/internal/lisp"
	"syllabix/engine/internal/mcts"
)

// Version identifies the build; set with -ldflags "-X syllabix/engine/internal/api.Version=...".
var Version = "dev"

const (
	maxBody    = 8 << 20
	maxWaiting = 32 // requests queued for the processor; more than that are refused
)

type Options struct {
	Token  string       // when set, every request but /healthz must carry it as a bearer token
	Stream http.Handler // POST /v1/ai/stream; nil when the gateway is switched off
}

// New returns the engine's routes.
func New(opts Options) http.Handler {
	mux := http.NewServeMux()
	queue := newQueue()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		reply(w, http.StatusOK, map[string]any{
			"status": "ok", "version": Version, "lisp_engine": lisp.EngineVersion, "ai_stream": opts.Stream != nil,
		})
	})
	mux.Handle("POST /v1/lisp/validate", handler(queue, validate))
	mux.Handle("POST /v1/lisp/evaluate", handler(queue, evaluate))
	mux.Handle("POST /v1/schedule/mcts", handler(queue, mcts.Solve))
	mux.Handle("POST /v1/schedule/rescue", handler(queue, mcts.Rescue))
	if opts.Stream != nil {
		mux.Handle("POST /v1/ai/stream", opts.Stream)
	}
	return authenticate(opts.Token, mux)
}

func authenticate(token string, next http.Handler) http.Handler {
	if token == "" {
		return next
	}
	want := sha256.Sum256([]byte("Bearer " + token))
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got := sha256.Sum256([]byte(r.Header.Get("Authorization")))
		if r.URL.Path != "/healthz" && subtle.ConstantTimeCompare(got[:], want[:]) != 1 {
			reply(w, http.StatusUnauthorized, failure("UNAUTHORIZED", "missing or wrong bearer token"))
			return
		}
		next.ServeHTTP(w, r)
	})
}

// queue lets as many requests compute as there are processors (two at least, so a long search can't
// keep a quick check waiting). The rest wait until their client gives up.
type queue struct{ running, waiting chan struct{} }

func newQueue() queue {
	return queue{make(chan struct{}, max(2, runtime.GOMAXPROCS(0))), make(chan struct{}, maxWaiting)}
}

func (q queue) enter(ctx context.Context) bool {
	select {
	case q.waiting <- struct{}{}:
		defer func() { <-q.waiting }()
	default:
		return false
	}
	select {
	case q.running <- struct{}{}:
		return true
	case <-ctx.Done():
		return false
	}
}

func (q queue) leave() { <-q.running }

func handler[Request, Response any](q queue, work func(context.Context, *Request) (Response, error)) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req Request
		body := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBody))
		body.DisallowUnknownFields() // a client newer than this binary must notice, and compute itself
		if err := body.Decode(&req); err != nil {
			status := http.StatusBadRequest
			if tooLarge := new(http.MaxBytesError); errors.As(err, &tooLarge) {
				status = http.StatusRequestEntityTooLarge
			}
			reply(w, status, failure("BAD_REQUEST", err.Error()))
			return
		}
		if _, err := body.Token(); err != io.EOF {
			reply(w, http.StatusBadRequest, failure("BAD_REQUEST", "more than one JSON value"))
			return
		}
		if !q.enter(r.Context()) {
			reply(w, http.StatusServiceUnavailable, failure("BUSY", "too many requests at once"))
			return
		}
		defer q.leave()
		result, err := work(r.Context(), &req)
		var invalid mcts.Invalid
		switch {
		case err == nil:
			reply(w, http.StatusOK, result)
		case errors.As(err, &invalid):
			reply(w, http.StatusUnprocessableEntity, failure("INVALID_REQUEST", err.Error()))
		case r.Context().Err() != nil: // nobody is listening any more
			reply(w, http.StatusServiceUnavailable, failure("CANCELLED", err.Error()))
		default:
			reply(w, http.StatusInternalServerError, failure("INTERNAL", err.Error()))
		}
	})
}

type problem struct {
	Code    string `json:"code"`
	Class   string `json:"class,omitempty"` // the Python exception
	Message string `json:"message"`
}

func failure(code, message string) map[string]problem {
	return map[string]problem{"error": {Code: code, Message: message}}
}

func lispProblem(err error) *problem {
	e := err.(*lisp.Error)
	return &problem{e.Code, e.Class(), e.Msg}
}

func reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	enc := json.NewEncoder(w)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(body) // the client may be gone
}
