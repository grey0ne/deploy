// Command proxy is the reverse proxy in front of the projects: TLS termination with Let's
// Encrypt or certificate files, routing by domain and path prefix to upstream containers.
// Sites are configured by the YAML files of a directory (one per project); config and
// certificate changes are applied without a restart.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

const version = "0.10.0"

func main() {
	var options Options
	httpAddr := flag.String("http", ":80", "address of the http listener (redirects, ACME challenges)")
	httpsAddr := flag.String("https", ":443", "address of the https listener")
	metricsAddr := flag.String("metrics", "", "address of the metrics listener (GET /metrics, the Prometheus text format); empty disables it. Never publish it: it is for the metrics service on the proxy's network")
	busAddr := flag.String("bus", "", "address of the internal message bus listener (WebSocket on "+BusPath+"); empty disables it. Never publish it: it is for the containers of the proxy's networks")
	flag.StringVar(&options.ConfigDir, "config", "/config", "directory with the *.yaml site files")
	flag.DurationVar(&options.PollInterval, "poll", 2*time.Second, "how often the config and certificate files are checked")
	flag.StringVar(&options.ACMECache, "acme-cache", "", "directory for Let's Encrypt accounts and certificates; empty disables ACME")
	flag.StringVar(&options.ACMEEmail, "acme-email", "", "contact email of the Let's Encrypt account")
	flag.StringVar(&options.ACMEDirectory, "acme-directory", "", "ACME directory URL (default: Let's Encrypt production)")
	check := flag.Bool("check", false, "validate the config directory and exit")
	showVersion := flag.Bool("version", false, "print the version and exit")
	flag.Parse()

	if *showVersion {
		fmt.Println(version)
		return
	}
	if *check {
		os.Exit(runCheck(options.ConfigDir))
	}
	slog.SetDefault(slog.New(slog.NewTextHandler(os.Stdout, nil)))
	if err := run(options, *httpAddr, *httpsAddr, *busAddr, *metricsAddr); err != nil {
		slog.Error("proxy stopped", "error", err)
		os.Exit(1)
	}
}

// runCheck validates every file strictly: any rejected file is an error.
func runCheck(dir string) int {
	accepted, errs, err := loadDir(dir, nil, NewCertFiles())
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	for _, err := range errs {
		fmt.Fprintln(os.Stderr, err)
	}
	if len(errs) > 0 {
		return 1
	}
	sites := 0
	for _, file := range accepted {
		sites += len(file.Sites)
	}
	fmt.Printf("config is valid: %d files, %d sites\n", len(accepted), sites)
	return 0
}

func run(options Options, httpAddr, httpsAddr, busAddr, metricsAddr string) error {
	proxy := NewProxy(options)
	proxy.Reload()

	httpListener, err := net.Listen("tcp", httpAddr)
	if err != nil {
		return err
	}
	httpsListener, err := net.Listen("tcp", httpsAddr)
	if err != nil {
		return err
	}
	// net/http's own messages (TLS handshake errors of scanners and old clients): debug level,
	// counted by reason (metrics.go).
	errorLog := log.New(serverErrorLog{}, "", 0)
	httpServer := &http.Server{
		Handler:           proxy.HTTPHandler(),
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       60 * time.Second,
		ErrorLog:          errorLog,
	}
	newConnTracker(listenerHTTP).Track(httpServer)
	// No read/write timeouts: uploads, downloads, streams and WebSockets may last long.
	httpsServer := &http.Server{
		Handler:           proxy.HTTPSHandler(),
		TLSConfig:         proxy.TLSConfig(),
		ReadHeaderTimeout: 30 * time.Second,
		IdleTimeout:       120 * time.Second,
		ErrorLog:          errorLog,
	}
	newConnTracker(listenerHTTPS).Track(httpsServer)

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	reload := make(chan os.Signal, 1)
	signal.Notify(reload, syscall.SIGHUP)
	go proxy.Watch(ctx, reload)

	errs := make(chan error, 4)
	go func() { errs <- httpServer.Serve(httpListener) }()
	go func() { errs <- httpsServer.ServeTLS(httpsListener, "", "") }()
	// The bus: plain WebSocket on an internal listener (connections are long-lived, hijacked
	// by the WebSocket library: Shutdown does not wait for them, Bus.Close ends them).
	busServer := &http.Server{Handler: proxy.Bus, ReadHeaderTimeout: 10 * time.Second, ErrorLog: errorLog}
	if busAddr != "" {
		busListener, err := net.Listen("tcp", busAddr)
		if err != nil {
			return err
		}
		go func() { errs <- busServer.Serve(busListener) }()
	}
	metricsServer := &http.Server{Handler: proxy.MetricsHandler(), ReadHeaderTimeout: 10 * time.Second, ErrorLog: errorLog}
	if metricsAddr != "" {
		metricsListener, err := net.Listen("tcp", metricsAddr)
		if err != nil {
			return err
		}
		go func() { errs <- metricsServer.Serve(metricsListener) }()
	}
	proxy.Ports.Enable()
	proxy.StartServing()
	slog.Info("proxy started", "version", version, "http", httpAddr, "https", httpsAddr, "bus", busAddr, "metrics", metricsAddr, "acme", options.ACMECache != "")

	select {
	case err = <-errs:
	case <-ctx.Done():
		slog.Info("shutting down")
	}
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	proxy.Ports.Close()
	proxy.Bus.Close()
	shutdownErr := errors.Join(httpServer.Shutdown(shutdownCtx), httpsServer.Shutdown(shutdownCtx), busServer.Shutdown(shutdownCtx), metricsServer.Shutdown(shutdownCtx))
	if err != nil && !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return shutdownErr
}
