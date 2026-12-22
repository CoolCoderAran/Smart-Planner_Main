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
	"syscall"
	"time"

	"syllabix/engine/internal/api"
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
	if err := serve(ctx, network, address, api.New(options())); err != nil {
		log.Fatal(err)
	}
}

func options() api.Options {
	return api.Options{Token: os.Getenv("GO_ENGINE_TOKEN")}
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
