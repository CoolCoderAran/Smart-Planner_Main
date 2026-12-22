// Command engine is Syllabix's compute sidecar: rule evaluation, schedule search and (optionally) an
// OpenAI streaming gateway for the Flask app on the same machine. It listens on a loopback address or a
// Unix socket only, keeps no state, and the app works without it.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"syllabix/engine/internal/api"
	"syllabix/engine/internal/proxy"
)

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	listen := flag.String("listen", env("GO_ENGINE_URL", "http://127.0.0.1:8088"), "loopback URL or unix:///path/to.sock (default from GO_ENGINE_URL)")
	healthcheck := flag.Bool("healthcheck", false, "ask a running engine for its health, exit 0 if it is fine")
	flag.Parse()

	network, address, err := endpoint(*listen)
	if err != nil {
		log.Fatal(err)
	}
	if *healthcheck {
		if err := checkHealth(network, address); err != nil {
			log.Fatal(err)
		}
		return
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	opts, err := options()
	if err != nil {
		log.Fatal(err)
	}
	if err := serve(ctx, network, address, api.New(opts)); err != nil {
		log.Fatal(err)
	}
}

// options come from the environment, which the engine shares with the Flask app.
func options() (api.Options, error) {
	opts := api.Options{Token: strings.TrimSpace(os.Getenv("GO_ENGINE_TOKEN"))}
	switch strings.ToLower(strings.TrimSpace(os.Getenv("USE_GO_AI_STREAM"))) {
	case "1", "true", "yes", "on":
	default:
		return opts, nil
	}
	key := strings.TrimSpace(os.Getenv("OPENAI_API_KEY"))
	if key == "" {
		log.Print("the AI gateway stays off: OPENAI_API_KEY is not set")
		return opts, nil
	}
	header := http.Header{"Authorization": {"Bearer " + key}}
	for name, variable := range map[string]string{"OpenAI-Organization": "OPENAI_ORG_ID", "OpenAI-Project": "OPENAI_PROJECT_ID"} {
		if value := os.Getenv(variable); value != "" { // the OpenAI SDK, which this stands in for, sends them, too
			header.Set(name, value)
		}
	}
	gateway, err := proxy.New(env("OPENAI_BASE_URL", "https://api.openai.com/v1"), header)
	if err != nil {
		return opts, err
	}
	opts.Stream = gateway
	return opts, nil
}

func env(name, fallback string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return fallback
}

// endpoint accepts http://127.0.0.1:8088, http://[::1]:8088, http://localhost:8088 and unix:///run/engine.sock.
// Anything another machine could reach is refused: the engine trusts whoever can connect to it.
func endpoint(raw string) (network, address string, err error) {
	u, err := url.Parse(raw)
	if err != nil {
		return "", "", err
	}
	switch u.Scheme {
	case "unix":
		if u.Path == "" {
			return "", "", fmt.Errorf("%q: a socket needs a path, like unix:///run/engine.sock", raw)
		}
		return "unix", u.Path, nil
	case "http":
		host, port := u.Hostname(), u.Port()
		if host == "localhost" {
			host = "127.0.0.1"
		}
		if ip := net.ParseIP(host); ip == nil || !ip.IsLoopback() {
			return "", "", fmt.Errorf("%q: only loopback addresses and Unix sockets are allowed", raw)
		}
		if port == "" {
			port = "80"
		}
		return "tcp", net.JoinHostPort(host, port), nil
	}
	return "", "", fmt.Errorf("%q: expected http://127.0.0.1:port or unix:///path", raw)
}

func serve(ctx context.Context, network, address string, handler http.Handler) error {
	listener, err := bind(network, address)
	if err != nil {
		return err
	}
	server := &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 2 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      30 * time.Second, // the AI gateway extends it while tokens arrive
		IdleTimeout:       2 * time.Minute,
		MaxHeaderBytes:    16 << 10,
	}
	log.Printf("engine %s listening on %s", api.Version, listener.Addr())
	failed := make(chan error, 1)
	go func() { failed <- server.Serve(listener) }()
	select {
	case err := <-failed:
		return err
	case <-ctx.Done():
	}
	log.Print("shutting down")
	drain, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := server.Shutdown(drain); errors.Is(err, context.DeadlineExceeded) {
		return server.Close()
	} else {
		return err
	}
}

func bind(network, address string) (net.Listener, error) {
	listener, err := net.Listen(network, address)
	if network != "unix" {
		return listener, err
	}
	if errors.Is(err, syscall.EADDRINUSE) && abandoned(address) {
		if err := os.Remove(address); err != nil {
			return nil, err
		}
		listener, err = net.Listen(network, address)
	}
	if err != nil {
		return nil, err
	}
	return listener, os.Chmod(address, 0o600)
}

// abandoned tells whether a path is the socket of an engine that crashed.
func abandoned(path string) bool {
	if info, err := os.Lstat(path); err != nil || info.Mode().Type() != os.ModeSocket {
		return false
	}
	conn, err := net.Dial("unix", path)
	if err == nil {
		conn.Close()
	}
	return errors.Is(err, syscall.ECONNREFUSED)
}

func checkHealth(network, address string) error {
	client := http.Client{
		Timeout: 2 * time.Second,
		Transport: &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return new(net.Dialer).DialContext(ctx, network, address)
		}},
	}
	resp, err := client.Get("http://engine/healthz")
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("engine answered %s", resp.Status)
	}
	return nil
}
