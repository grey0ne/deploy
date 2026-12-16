// Command hostmetrics exports the metrics of the host and of its Docker containers in the
// Prometheus text format: the subset of node_exporter and cAdvisor the Grey projects use, under
// their metric names, from files of the host mounted read-only (no Docker socket). See README.md.
package main

import (
	"bytes"
	"flag"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"sync"
	"syscall"
	"time"
)

// sources: what a scrape reads, in order; each failing one counts in hostmetrics_errors_total.
var sources = []string{"stat", "load", "memory", "filesystem", "disk", "network", "containers"}

// Collector reads the host's files under its roots.
type Collector struct {
	Procfs     string // the host's /proc
	Cgroupfs   string // the host's /sys/fs/cgroup
	Rootfs     string // the host's /
	Containers string // the host's /var/lib/docker/containers
	Version    string
	Log        *slog.Logger

	now    func() time.Time
	statfs func(path string) (size, free, avail uint64, err error)

	mu     sync.Mutex
	errors map[string]float64
}

func newCollector() *Collector {
	return &Collector{now: time.Now, statfs: statfs, errors: map[string]float64{}, Log: slog.New(slog.DiscardHandler)}
}

// statfs: total, free and available-to-users bytes of the filesystem of path.
func statfs(path string) (size, free, avail uint64, err error) {
	var st syscall.Statfs_t
	if err := syscall.Statfs(path, &st); err != nil {
		return 0, 0, 0, err
	}
	bs := uint64(st.Bsize)
	return st.Blocks * bs, st.Bfree * bs, st.Bavail * bs, nil
}

// Collect makes one scrape: every source fresh; a failing source is logged and counted, never
// fatal.
func (c *Collector) Collect() *registry {
	r := newRegistry()
	collect := map[string]func(*registry) error{
		"stat": c.collectStat, "load": c.collectLoad, "memory": c.collectMemory,
		"filesystem": c.collectFilesystems, "disk": c.collectDisks, "network": c.collectNetwork,
		"containers": c.collectContainers,
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, source := range sources {
		if err := collect[source](r); err != nil {
			c.errors[source]++
			c.Log.Warn("hostmetrics: read failed", "source", source, "err", err)
		}
	}
	r.add("node_time_seconds", gauge, "System time in seconds since epoch (1970).", float64(c.now().UnixNano())/1e9)
	for _, source := range sources {
		r.add("hostmetrics_errors_total", counter, "Scrapes in which reading the source failed (partly or fully).",
			c.errors[source], "source", source)
	}
	r.add("hostmetrics_build_info", gauge, "The version of hostmetrics.", 1, "version", c.Version)
	return r
}

func (c *Collector) ServeHTTP(w http.ResponseWriter, _ *http.Request) {
	var buf bytes.Buffer
	if err := c.Collect().write(&buf); err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
	_, _ = w.Write(buf.Bytes())
}

// version is set at build time: -ldflags "-X main.version=…" (the image tag).
var version = "dev"

func main() {
	c := newCollector()
	listen := flag.String("listen", ":9100", "address of the HTTP server")
	flag.StringVar(&c.Procfs, "procfs", "/host/proc", "the host's /proc")
	flag.StringVar(&c.Cgroupfs, "cgroupfs", "/host/sys/fs/cgroup", "the host's /sys/fs/cgroup (cgroup v2)")
	flag.StringVar(&c.Rootfs, "rootfs", "/host/root", "the host's / (statfs of its filesystems)")
	flag.StringVar(&c.Containers, "containers", "/host/docker/containers", "the host's /var/lib/docker/containers")
	showVersion := flag.Bool("version", false, "print the version and exit")
	flag.Parse()
	if *showVersion {
		fmt.Println(version)
		return
	}
	c.Version = version
	c.Log = slog.New(slog.NewJSONHandler(os.Stdout, nil))

	mux := http.NewServeMux()
	mux.Handle("GET /metrics", c)
	mux.HandleFunc("POST /logs", c.ServeLogs)
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("ok\n")) })
	srv := &http.Server{Addr: *listen, Handler: mux, ReadHeaderTimeout: 5 * time.Second, WriteTimeout: 30 * time.Second}
	c.Log.Info("hostmetrics listening", "addr", *listen, "version", version)
	if err := srv.ListenAndServe(); err != nil {
		c.Log.Error("hostmetrics stopped", "err", err)
		os.Exit(1)
	}
}
