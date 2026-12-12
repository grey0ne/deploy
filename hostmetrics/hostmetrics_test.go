package main

import (
	"bytes"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const (
	idA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	gib = 1 << 30
)

func fixture(t *testing.T) *Collector {
	t.Helper()
	c := newCollector()
	c.Procfs, c.Cgroupfs, c.Rootfs, c.Containers = "testdata/proc", "testdata/cgroup", "/hostroot", "testdata/containers"
	c.Version = "1.2.3"
	c.now = func() time.Time { return time.Unix(1797084000, 0) }
	c.statfs = func(path string) (uint64, uint64, uint64, error) {
		switch path {
		case "/hostroot":
			return 80 * gib, 40 * gib, 36 * gib, nil
		case "/hostroot/boot/efi":
			return 100 << 20, 90 << 20, 90 << 20, nil
		case "/hostroot/mnt/my data":
			return 10 * gib, 5 * gib, 5 * gib, nil
		}
		return 0, 0, 0, errors.New("unexpected statfs " + path)
	}
	return c
}

func scrape(t *testing.T, c *Collector) string {
	t.Helper()
	var buf bytes.Buffer
	if err := c.Collect().write(&buf); err != nil {
		t.Fatal(err)
	}
	return buf.String()
}

func TestScrape(t *testing.T) {
	out := scrape(t, fixture(t))
	for _, line := range []string{
		// host
		`node_cpu_seconds_total{cpu="0",mode="user"} 100`,
		`node_cpu_seconds_total{cpu="1",mode="steal"} 0.07`,
		`node_cpu_seconds_total{cpu="1",mode="idle"} 1500`,
		`node_boot_time_seconds 1765000000`,
		`node_procs_running 3`,
		`node_procs_blocked 1`,
		`node_load1 0.52`,
		`node_load15 0.4`,
		`node_memory_MemTotal_bytes 8325693440`,
		`node_memory_MemAvailable_bytes 3323985920`,
		`node_memory_SwapTotal_bytes 0`,
		`node_memory_Shmem_bytes 5242880`,
		`node_time_seconds 1797084000`,
		`node_filesystem_size_bytes{device="/dev/vda1",fstype="ext4",mountpoint="/"} 85899345920`,
		`node_filesystem_avail_bytes{device="/dev/vda1",fstype="ext4",mountpoint="/"} 38654705664`,
		`node_filesystem_free_bytes{device="/dev/vda15",fstype="vfat",mountpoint="/boot/efi"} 94371840`,
		`node_filesystem_size_bytes{device="/dev/vdb",fstype="xfs",mountpoint="/mnt/my data"} 10737418240`,
		`node_disk_read_bytes_total{device="vda"} 10240000`,
		`node_disk_written_bytes_total{device="vda"} 20480000`,
		`node_disk_io_time_seconds_total{device="vda"} 1.5`,
		`node_disk_read_bytes_total{device="vdb"} 1024000`,
		`node_network_receive_bytes_total{device="eth0"} 9000000`,
		`node_network_transmit_drop_total{device="eth0"} 4`,
		`node_network_receive_errs_total{device="eth0"} 1`,
		`node_network_transmit_packets_total{device="eth1"} 2`,
		// containers
		`container_cpu_usage_seconds_total{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 2.5`,
		`container_cpu_user_seconds_total{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 2`,
		`container_cpu_system_seconds_total{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 0.5`,
		`container_memory_usage_bytes{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 104857600`,
		`container_memory_working_set_bytes{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 83886080`,
		`container_memory_rss{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 52428800`,
		`container_memory_cache{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 41943040`,
		`container_spec_memory_limit_bytes{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 536870912`,
		`container_fs_reads_bytes_total{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 1024`,
		`container_fs_writes_bytes_total{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 2048`,
		`container_processes{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 7`,
		`container_start_time_seconds{name="money_money-go.1.abc123",service="money_money-go",stack="money"} 1797069600.5`,
		`container_network_receive_bytes_total{name="money_money-go.1.abc123",service="money_money-go",stack="money",interface="eth0"} 5000`,
		`container_network_transmit_packets_total{name="money_money-go.1.abc123",service="money_money-go",stack="money",interface="eth1"} 2`,
		// a container without labels, a quote and a backslash in its name, no limit, working set floored
		`container_memory_working_set_bytes{name="odd\"name\\x",service="",stack=""} 0`,
		`container_cpu_usage_seconds_total{name="odd\"name\\x",service="",stack=""} 1`,
		// the cgroupfs layout of Docker Desktop
		`container_cpu_usage_seconds_total{name="desktop-container",service="",stack=""} 3`,
		// self
		`hostmetrics_build_info{version="1.2.3"} 1`,
		`hostmetrics_errors_total{source="containers"} 0`,
		`hostmetrics_errors_total{source="filesystem"} 0`,
		`# TYPE node_cpu_seconds_total counter`,
		`# TYPE node_load1 gauge`,
		`# HELP container_memory_rss Size of RSS in bytes.`,
	} {
		if !strings.Contains(out, line+"\n") {
			t.Errorf("missing %s", line)
		}
	}
	for _, absent := range []string{
		"fake-secret-never-shown", "GREYID_CLIENT_SECRET", // Config.Env
		`device="lo"`, `device="veth`, `device="docker0"`, `device="docker_gwbridge"`, `device="br-`, // host interfaces
		`interface="lo"`, `interface="tunl0"`,
		`device="vda1"`, `device="vda15"`, `device="loop0"`, `device="nbd0"`, // partitions, loop and nbd devices
		`device="tunl0"`,                                      // an interface without traffic
		"money_money-go.1.old",                                // a stopped container
		`fstype="overlay"`, `fstype="tmpfs"`, `fstype="proc"`, // virtual filesystems
		`container_spec_memory_limit_bytes{name="odd`, // memory.max "max"
		`cpu="cpu"`, `cpu=""`, // the total line of /proc/stat
		"dddddddd", // a scope without a container directory
	} {
		if strings.Contains(out, absent) {
			t.Errorf("unexpected %q in the output", absent)
		}
	}
	// "/" is mounted twice in the fixture: one set of samples
	if n := strings.Count(out, `node_filesystem_size_bytes{device="/dev/vda1"`); n != 1 {
		t.Errorf("/ reported %d times", n)
	}
}

func TestFamiliesSortedWithHeaders(t *testing.T) {
	out := scrape(t, fixture(t))
	var names []string
	for _, line := range strings.Split(out, "\n") {
		if name, ok := strings.CutPrefix(line, "# TYPE "); ok {
			names = append(names, strings.Fields(name)[0])
		}
	}
	for i := 1; i < len(names); i++ {
		if names[i-1] >= names[i] {
			t.Fatalf("families not sorted or repeated: %s before %s", names[i-1], names[i])
		}
	}
	if len(names) < 40 {
		t.Fatalf("only %d families", len(names))
	}
}

func TestFailingSourceIsCountedNotFatal(t *testing.T) {
	c := fixture(t)
	dir := t.TempDir()
	// A proc without loadavg and with a broken stat: the other sources still report.
	for _, f := range []string{"meminfo", "diskstats"} {
		data, err := os.ReadFile(filepath.Join("testdata/proc", f))
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, f), data, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(dir, "stat"), []byte("intr 1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	c.Procfs = dir
	scrape(t, c)
	out := scrape(t, c)
	for _, line := range []string{
		`hostmetrics_errors_total{source="load"} 2`,
		`hostmetrics_errors_total{source="stat"} 2`,
		`hostmetrics_errors_total{source="network"} 2`,
		`hostmetrics_errors_total{source="memory"} 0`,
		`node_memory_MemTotal_bytes 8325693440`,
		`node_disk_read_bytes_total{device="vda"} 10240000`,
	} {
		if !strings.Contains(out, line+"\n") {
			t.Errorf("missing %s", line)
		}
	}
}

func TestContainerReadErrorKeepsOthers(t *testing.T) {
	c := fixture(t)
	root := t.TempDir()
	if err := os.CopyFS(root, os.DirFS("testdata")); err != nil {
		t.Fatal(err)
	}
	// container A loses its cpu.stat; C stays
	if err := os.Remove(filepath.Join(root, "cgroup/system.slice/docker-"+idA+".scope/cpu.stat")); err != nil {
		t.Fatal(err)
	}
	c.Procfs, c.Cgroupfs, c.Containers = root+"/proc", root+"/cgroup", root+"/containers"
	out := scrape(t, c)
	if !strings.Contains(out, `hostmetrics_errors_total{source="containers"} 1`) {
		t.Error("the failed container is not counted")
	}
	if !strings.Contains(out, `container_cpu_usage_seconds_total{name="odd\"name\\x"`) {
		t.Error("the other container is missing")
	}
}

func TestEscaping(t *testing.T) {
	r := newRegistry()
	r.add("x", gauge, "line\\one\nline two", 1.5, "v", "a\"b\\c\nd")
	var buf bytes.Buffer
	if err := r.write(&buf); err != nil {
		t.Fatal(err)
	}
	want := "# HELP x line\\\\one\\nline two\n# TYPE x gauge\nx{v=\"a\\\"b\\\\c\\nd\"} 1.5\n"
	if buf.String() != want {
		t.Fatalf("got\n%s\nwant\n%s", buf.String(), want)
	}
	for v, s := range map[float64]string{0: "0", 1797084000: "1797084000", 0.07: "0.07", 1e20: "1e+20", 1797069600.5: "1797069600.5", 1e-9: "1e-09"} {
		if got := formatValue(v); got != s {
			t.Errorf("formatValue(%v) = %s, want %s", v, got, s)
		}
	}
}

func TestUnescapeMount(t *testing.T) {
	if got := unescapeMount(`/mnt/my\040data\011x`); got != "/mnt/my data\tx" {
		t.Fatalf("%q", got)
	}
	if got := unescapeMount(`/plain`); got != "/plain" {
		t.Fatal(got)
	}
}

func TestHTTP(t *testing.T) {
	c := fixture(t)
	mux := http.NewServeMux()
	mux.Handle("GET /metrics", c)
	srv := httptest.NewServer(mux)
	defer srv.Close()
	resp, err := http.Get(srv.URL + "/metrics")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != 200 || !strings.HasPrefix(resp.Header.Get("Content-Type"), "text/plain; version=0.0.4") {
		t.Fatalf("%d %s", resp.StatusCode, resp.Header.Get("Content-Type"))
	}
	if !strings.Contains(string(body), "hostmetrics_build_info") {
		t.Fatal(string(body))
	}
}

func TestRealStatfs(t *testing.T) {
	size, free, avail, err := statfs(".")
	if err != nil || size == 0 || free > size || avail > size {
		t.Fatalf("%d %d %d %v", size, free, avail, err)
	}
}
