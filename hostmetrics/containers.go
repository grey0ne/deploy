package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// The cgroup of a Docker container: under the systemd driver (servers)
// system.slice/docker-<id>.scope, under the cgroupfs driver (Docker Desktop) docker/<id>.
var cgroupLayouts = []struct {
	dir string
	re  *regexp.Regexp
}{
	{"system.slice", regexp.MustCompile(`^docker-([0-9a-f]{64})\.scope$`)},
	{"docker", regexp.MustCompile(`^([0-9a-f]{64})$`)},
}

// containerConfig: the only fields read from config.v2.json. Config.Env (secrets) is never
// decoded into memory.
type containerConfig struct {
	Name  string `json:"Name"`
	State struct {
		Running   bool      `json:"Running"`
		Pid       int       `json:"Pid"` // in the host's PID namespace
		StartedAt time.Time `json:"StartedAt"`
	} `json:"State"`
	Config struct {
		Labels map[string]string `json:"Labels"`
	} `json:"Config"`
}

// collectContainers: the running Docker containers, from their cgroups and config.v2.json. A
// container whose files cannot be read counts as an error and is skipped; the others are kept.
func (c *Collector) collectContainers(r *registry) error {
	var errs []error
	layouts := 0
	for _, layout := range cgroupLayouts {
		parent := filepath.Join(c.Cgroupfs, layout.dir)
		entries, err := os.ReadDir(parent)
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			errs = append(errs, err)
			continue
		}
		layouts++
		for _, e := range entries {
			m := layout.re.FindStringSubmatch(e.Name())
			if m == nil || !e.IsDir() {
				continue
			}
			cfg, err := c.readConfig(m[1])
			if errors.Is(err, os.ErrNotExist) {
				continue // a cgroup without a container directory: not Docker's to report
			}
			if err != nil {
				errs = append(errs, err)
				continue
			}
			if !cfg.State.Running {
				continue
			}
			if err := c.collectContainer(r, filepath.Join(parent, e.Name()), cfg); err != nil {
				errs = append(errs, fmt.Errorf("%s: %w", cfg.Name, err))
			}
		}
	}
	if layouts == 0 {
		errs = append(errs, fmt.Errorf("no container cgroups under %s (system.slice or docker)", c.Cgroupfs))
	}
	return errors.Join(errs...)
}

func (c *Collector) readConfig(id string) (*containerConfig, error) {
	f, err := os.Open(filepath.Join(c.Containers, id, "config.v2.json"))
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var cfg containerConfig
	if err := json.NewDecoder(f).Decode(&cfg); err != nil {
		return nil, fmt.Errorf("config of %.12s: %w", id, err)
	}
	return &cfg, nil
}

func (c *Collector) collectContainer(r *registry, dir string, cfg *containerConfig) error {
	labels := []string{
		"name", strings.TrimPrefix(cfg.Name, "/"),
		"service", cfg.Config.Labels["com.docker.swarm.service.name"],
		"stack", cfg.Config.Labels["com.docker.stack.namespace"],
	}
	add := func(name, typ, help string, v float64) { r.add(name, typ, help, v, labels...) }

	cpu, err := readKeyValues(filepath.Join(dir, "cpu.stat"))
	if err != nil {
		return err
	}
	add("container_cpu_usage_seconds_total", counter, "Cumulative cpu time consumed in seconds.", cpu["usage_usec"]/1e6)
	add("container_cpu_user_seconds_total", counter, "Cumulative user cpu time consumed in seconds.", cpu["user_usec"]/1e6)
	add("container_cpu_system_seconds_total", counter, "Cumulative system cpu time consumed in seconds.", cpu["system_usec"]/1e6)

	current, err := readNumber(filepath.Join(dir, "memory.current"))
	if err != nil {
		return err
	}
	mem, err := readKeyValues(filepath.Join(dir, "memory.stat"))
	if err != nil {
		return err
	}
	add("container_memory_usage_bytes", gauge, "Current memory usage in bytes, including all memory regardless of when it was accessed.", current)
	add("container_memory_working_set_bytes", gauge, "Current working set in bytes.", max(current-mem["inactive_file"], 0))
	add("container_memory_rss", gauge, "Size of RSS in bytes.", mem["anon"])
	add("container_memory_cache", gauge, "Number of bytes of page cache memory.", mem["file"])
	if limit, err := os.ReadFile(filepath.Join(dir, "memory.max")); err == nil {
		if v, err := strconv.ParseFloat(strings.TrimSpace(string(limit)), 64); err == nil {
			add("container_spec_memory_limit_bytes", gauge, "Memory limit for the container.", v)
		}
	}

	if lines, err := readLines(filepath.Join(dir, "io.stat")); err == nil {
		var read, written float64
		for _, line := range lines {
			fields := strings.Fields(line)
			if len(fields) < 2 {
				continue
			}
			for _, f := range fields[1:] {
				k, v, _ := strings.Cut(f, "=")
				n, err := strconv.ParseFloat(v, 64)
				if err != nil {
					continue
				}
				switch k {
				case "rbytes":
					read += n
				case "wbytes":
					written += n
				}
			}
		}
		add("container_fs_reads_bytes_total", counter, "Cumulative count of bytes read.", read)
		add("container_fs_writes_bytes_total", counter, "Cumulative count of bytes written.", written)
	}

	if pids, err := readNumber(filepath.Join(dir, "pids.current")); err == nil {
		add("container_processes", gauge, "Number of processes running inside the container.", pids)
	}
	if !cfg.State.StartedAt.IsZero() {
		add("container_start_time_seconds", gauge, "Start time of the container since unix epoch in seconds.",
			float64(cfg.State.StartedAt.UnixNano())/1e9)
	}

	// The network of the container: net/dev of its main process (its network namespace), by the
	// host PID dockerd records. cgroup.procs cannot be used: read from inside a container, the
	// host's PIDs show as 0.
	if cfg.State.Pid <= 0 {
		return nil
	}
	devs, err := readNetDev(filepath.Join(c.Procfs, strconv.Itoa(cfg.State.Pid), "net", "dev"))
	if err != nil {
		return err
	}
	for _, d := range devs {
		if d.name == "lo" || d.rxBytes+d.txBytes == 0 {
			continue
		}
		nl := append(append([]string{}, labels...), "interface", d.name)
		r.add("container_network_receive_bytes_total", counter, "Cumulative count of bytes received.", d.rxBytes, nl...)
		r.add("container_network_transmit_bytes_total", counter, "Cumulative count of bytes transmitted.", d.txBytes, nl...)
		r.add("container_network_receive_packets_total", counter, "Cumulative count of packets received.", d.rxPackets, nl...)
		r.add("container_network_transmit_packets_total", counter, "Cumulative count of packets transmitted.", d.txPackets, nl...)
	}
	return nil
}

// readKeyValues reads "key value" lines (cpu.stat, memory.stat).
func readKeyValues(path string) (map[string]float64, error) {
	lines, err := readLines(path)
	if err != nil {
		return nil, err
	}
	out := map[string]float64{}
	for _, line := range lines {
		k, v, ok := strings.Cut(line, " ")
		if !ok {
			continue
		}
		if n, err := strconv.ParseFloat(strings.TrimSpace(v), 64); err == nil {
			out[k] = n
		}
	}
	return out, nil
}

func readNumber(path string) (float64, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return 0, err
	}
	return strconv.ParseFloat(strings.TrimSpace(string(data)), 64)
}
