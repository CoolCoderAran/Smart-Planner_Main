package main

import (
	"context"
	"errors"
	"flag"
	"io"
	"io/fs"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestOnlyThisMachineCanConnect(t *testing.T) {
	for raw, want := range map[string]string{
		"http://127.0.0.1:8088": "tcp 127.0.0.1:8088", "http://localhost:9": "tcp 127.0.0.1:9", "http://[::1]:8088": "tcp [::1]:8088",
		"http://127.0.0.1": "tcp 127.0.0.1:80", "unix:///run/engine.sock": "unix /run/engine.sock",
	} {
		if network, address, err := endpoint(raw); err != nil || network+" "+address != want {
			t.Errorf("%s: %s %s %v, want %s", raw, network, address, err, want)
		}
	}
	for _, raw := range []string{
		"http://0.0.0.0:8088", "http://:8088", "http://[::]:8088", "http://192.168.1.5:8088", "http://10.0.0.1:80", "http://engine.example.com:8088",
		"http://127.0.0.1.example.com:8088", "https://127.0.0.1:8088", "tcp://127.0.0.1:8088", "127.0.0.1:8088", ":8088", "unix://", "", "http://%zz",
	} {
		if network, address, err := endpoint(raw); err == nil {
			t.Errorf("%q is accepted as %s %s", raw, network, address)
		}
	}
}

// start runs a server on a socket; stop asks it to shut down and waits for the result.
func start(t *testing.T, path string, handler http.Handler) (stop func() error) {
	t.Helper()
	ctx, cancel := context.WithCancel(t.Context())
	done := make(chan error, 1)
	go func() { done <- serve(ctx, "unix", path, handler) }()
	for checkHealth("unix", path) != nil {
		select {
		case err := <-done:
			t.Fatal(err)
		case <-time.After(time.Millisecond):
		}
	}
	return func() error { cancel(); return <-done }
}

func client(path string) *http.Client {
	return &http.Client{Transport: &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return new(net.Dialer).DialContext(ctx, "unix", path)
	}}}
}

func TestShutdownFinishesTheRequestAtHand(t *testing.T) {
	path := filepath.Join(t.TempDir(), "engine.sock")
	arrived, finish := make(chan struct{}), make(chan struct{})
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("GET /slow", func(w http.ResponseWriter, _ *http.Request) {
		close(arrived)
		<-finish
		io.WriteString(w, "complete")
	})
	stop := start(t, path, mux)
	if info, err := os.Stat(path); err != nil || info.Mode().Perm() != 0o600 {
		t.Errorf("the socket is open to others: %v %v", info.Mode(), err)
	}
	if _, err := bind("unix", path); err == nil {
		t.Error("a second engine took over the socket of a running one")
	}
	type answer struct {
		text string
		err  error
	}
	got := make(chan answer, 1)
	go func() {
		resp, err := client(path).Get("http://engine/slow")
		if err != nil {
			got <- answer{"", err}
			return
		}
		defer resp.Body.Close()
		text, err := io.ReadAll(resp.Body)
		got <- answer{string(text), err}
	}()
	<-arrived
	stopped := make(chan error, 1)
	go func() { stopped <- stop() }()
	for checkHealth("unix", path) == nil { // no new connections
		time.Sleep(time.Millisecond)
	}
	close(finish)
	if x := <-got; x.text != "complete" || x.err != nil {
		t.Errorf("the request at hand got %q, %v", x.text, x.err)
	}
	if err := <-stopped; err != nil {
		t.Errorf("shutdown: %v", err)
	}
}

func TestASocketLeftBehindIsReplaced(t *testing.T) {
	path := filepath.Join(t.TempDir(), "engine.sock")
	old, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	old.(*net.UnixListener).SetUnlinkOnClose(false) // as after a crash
	old.Close()
	if err := checkHealth("unix", path); err == nil {
		t.Error("a dead engine is healthy")
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(http.ResponseWriter, *http.Request) {})
	if err := start(t, path, mux)(); err != nil {
		t.Error(err)
	}

	file := filepath.Join(t.TempDir(), "notes.txt")
	if err := os.WriteFile(file, []byte("keep me"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := bind("unix", file); err == nil {
		t.Error("an ordinary file was replaced by a socket")
	}
	if text, _ := os.ReadFile(file); string(text) != "keep me" {
		t.Error("an ordinary file was deleted")
	}
}

func TestTheProgramServesUntilItIsToldToStop(t *testing.T) {
	path := filepath.Join(t.TempDir(), "engine.sock")
	defer func(flags *flag.FlagSet, args []string) { flag.CommandLine, os.Args = flags, args }(flag.CommandLine, os.Args)
	run := func(args ...string) { // ends the test with a message if it fails
		flag.CommandLine, os.Args = flag.NewFlagSet("engine", flag.ExitOnError), append([]string{"engine"}, args...)
		main()
	}
	t.Setenv("GO_ENGINE_URL", "unix://"+path)
	stopped := make(chan struct{})
	go func() { run(); close(stopped) }()
	for checkHealth("unix", path) != nil {
		time.Sleep(time.Millisecond)
	}
	run("-healthcheck")
	run("-healthcheck", "-listen", "unix://"+path)
	if err := syscall.Kill(os.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	<-stopped
	if _, err := os.Stat(path); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("the socket is still there: %v", err)
	}
}

func TestAnAddressInUseIsReported(t *testing.T) {
	taken, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer taken.Close()
	if err := serve(t.Context(), "tcp", taken.Addr().String(), http.NotFoundHandler()); !errors.Is(err, syscall.EADDRINUSE) {
		t.Error(err)
	}
}

func TestTheGatewayNeedsPermissionAndAKey(t *testing.T) {
	for name, c := range map[string]struct {
		env         map[string]string
		on, refused bool
	}{
		"nothing is set":             {},
		"a key alone":                {env: map[string]string{"OPENAI_API_KEY": "sk-1"}},
		"switched off":               {env: map[string]string{"OPENAI_API_KEY": "sk-1", "USE_GO_AI_STREAM": "0"}},
		"no key":                     {env: map[string]string{"OPENAI_API_KEY": " ", "USE_GO_AI_STREAM": "1"}},
		"both":                       {env: map[string]string{"OPENAI_API_KEY": "sk-1", "USE_GO_AI_STREAM": " True "}, on: true},
		"the key would be read":      {env: map[string]string{"OPENAI_API_KEY": "sk-1", "USE_GO_AI_STREAM": "1", "OPENAI_BASE_URL": "http://proxy.example/v1"}, refused: true},
		"not used, so nobody minds":  {env: map[string]string{"OPENAI_API_KEY": "sk-1", "OPENAI_BASE_URL": "http://proxy.example/v1"}},
		"another provider, by https": {env: map[string]string{"OPENAI_API_KEY": "sk-1", "USE_GO_AI_STREAM": "on", "OPENAI_BASE_URL": "https://proxy.example/v1"}, on: true},
	} {
		t.Run(name, func(t *testing.T) {
			for _, variable := range []string{"OPENAI_API_KEY", "USE_GO_AI_STREAM", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID"} {
				t.Setenv(variable, c.env[variable])
			}
			t.Setenv("GO_ENGINE_TOKEN", " s3cret\n")
			opts, err := options()
			if (err != nil) != c.refused || (opts.Stream != nil) != c.on || opts.Token != "s3cret" {
				t.Errorf("%+v, %v", opts, err)
			}
		})
	}
}

func TestTheGatewaySendsWhatOpenAIAsksFor(t *testing.T) {
	var got http.Header
	openai := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got = r.Header.Clone()
		io.WriteString(w, "data: [DONE]\n\n")
	}))
	defer openai.Close()
	for variable, value := range map[string]string{"OPENAI_API_KEY": "sk-1", "USE_GO_AI_STREAM": "yes", "OPENAI_BASE_URL": openai.URL, "OPENAI_ORG_ID": "org-1", "OPENAI_PROJECT_ID": "proj-1"} {
		t.Setenv(variable, value)
	}
	opts, err := options()
	if err != nil {
		t.Fatal(err)
	}
	w := httptest.NewRecorder()
	opts.Stream.ServeHTTP(w, httptest.NewRequest("POST", "/v1/ai/stream", strings.NewReader(`{"request":{"model":"x"},"timeout_seconds":5}`)))
	if !strings.Contains(w.Body.String(), "event: done") {
		t.Error(w.Body)
	}
	if got.Get("Authorization") != "Bearer sk-1" || got.Get("OpenAI-Organization") != "org-1" || got.Get("OpenAI-Project") != "proj-1" {
		t.Errorf("%v", got)
	}
}

func TestAnUnhealthyEngineIsReported(t *testing.T) {
	path := filepath.Join(t.TempDir(), "engine.sock")
	healthy := true
	stop := start(t, path, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if !healthy {
			w.WriteHeader(http.StatusInternalServerError)
		}
	}))
	healthy = false
	if err := checkHealth("unix", path); err == nil || !strings.Contains(err.Error(), "500") {
		t.Error(err)
	}
	if err := stop(); err != nil {
		t.Error(err)
	}
}
