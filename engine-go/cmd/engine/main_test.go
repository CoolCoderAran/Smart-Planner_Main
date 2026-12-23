package main

import (
	"context"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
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
