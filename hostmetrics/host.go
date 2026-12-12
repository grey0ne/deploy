package main

import (
	"bufio"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

// userHZ: the unit of the CPU times of /proc/stat (USER_HZ, 100 on Linux).
const userHZ = 100

// cpuModes: the columns of a cpu line of /proc/stat, in order (guest time is part of user).
var cpuModes = []string{"user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal"}

// collectStat: CPU times, boot time and process counts of /proc/stat.
func (c *Collector) collectStat(r *registry) error {
	lines, err := readLines(filepath.Join(c.Procfs, "stat"))
	if err != nil {
		return err
	}
	cpus := 0
	for _, line := range lines {
		fields := strings.Fields(line)
		if len(fields) < 2 {
			continue
		}
		switch {
		case strings.HasPrefix(fields[0], "cpu") && fields[0] != "cpu":
			cpu := strings.TrimPrefix(fields[0], "cpu")
			for i, mode := range cpuModes {
				if i+1 >= len(fields) {
					break
				}
				v, err := strconv.ParseFloat(fields[i+1], 64)
				if err != nil {
					return fmt.Errorf("stat %s: %w", fields[0], err)
				}
				r.add("node_cpu_seconds_total", counter, "Seconds the CPUs spent in each mode.", v/userHZ,
					"cpu", cpu, "mode", mode)
			}
			cpus++
		case fields[0] == "btime":
			if v, err := strconv.ParseFloat(fields[1], 64); err == nil {
				r.add("node_boot_time_seconds", gauge, "Node boot time, in unixtime.", v)
			}
		case fields[0] == "procs_running":
			if v, err := strconv.ParseFloat(fields[1], 64); err == nil {
				r.add("node_procs_running", gauge, "Number of processes in runnable state.", v)
			}
		case fields[0] == "procs_blocked":
			if v, err := strconv.ParseFloat(fields[1], 64); err == nil {
				r.add("node_procs_blocked", gauge, "Number of processes blocked waiting for I/O to complete.", v)
			}
		}
	}
	if cpus == 0 {
		return fmt.Errorf("stat: no cpu lines")
	}
	return nil
}

// collectLoad: /proc/loadavg.
func (c *Collector) collectLoad(r *registry) error {
	data, err := os.ReadFile(filepath.Join(c.Procfs, "loadavg"))
	if err != nil {
		return err
	}
	fields := strings.Fields(string(data))
	if len(fields) < 3 {
		return fmt.Errorf("loadavg: %q", data)
	}
	for i, name := range []string{"node_load1", "node_load5", "node_load15"} {
		v, err := strconv.ParseFloat(fields[i], 64)
		if err != nil {
			return fmt.Errorf("loadavg: %w", err)
		}
		r.add(name, gauge, fmt.Sprintf("%s load average.", []string{"1m", "5m", "15m"}[i]), v)
	}
	return nil
}

// memoryFields of /proc/meminfo exported as node_memory_<field>_bytes.
var memoryFields = []string{"MemTotal", "MemFree", "MemAvailable", "Buffers", "Cached", "SwapTotal", "SwapFree", "Shmem"}

// collectMemory: /proc/meminfo (values in kB).
func (c *Collector) collectMemory(r *registry) error {
	lines, err := readLines(filepath.Join(c.Procfs, "meminfo"))
	if err != nil {
		return err
	}
	values := map[string]float64{}
	for _, line := range lines {
		key, rest, ok := strings.Cut(line, ":")
		if !ok {
			continue
		}
		fields := strings.Fields(rest)
		if len(fields) == 0 {
			continue
		}
		v, err := strconv.ParseFloat(fields[0], 64)
		if err != nil {
			continue
		}
		if len(fields) > 1 && fields[1] == "kB" {
			v *= 1024
		}
		values[key] = v
	}
	found := 0
	for _, key := range memoryFields {
		if v, ok := values[key]; ok {
			r.add("node_memory_"+key+"_bytes", gauge, "Memory information field "+key+"_bytes.", v)
			found++
		}
	}
	if found == 0 {
		return fmt.Errorf("meminfo: none of the fields")
	}
	return nil
}

// realFilesystems: the types of node_filesystem_* (others are virtual or overlays of containers).
var realFilesystems = map[string]bool{"ext2": true, "ext3": true, "ext4": true, "xfs": true, "btrfs": true, "vfat": true}

// collectFilesystems: size and free space of the host's real filesystems (/proc/1/mounts: the
// host's mount namespace), measured with statfs under Rootfs.
func (c *Collector) collectFilesystems(r *registry) error {
	lines, err := readLines(filepath.Join(c.Procfs, "1", "mounts"))
	if err != nil {
		return err
	}
	seen := map[string]bool{}
	var firstErr error
	for _, line := range lines {
		fields := strings.Fields(line)
		if len(fields) < 3 || !realFilesystems[fields[2]] {
			continue
		}
		device, mountpoint, fstype := fields[0], unescapeMount(fields[1]), fields[2]
		if seen[mountpoint] {
			continue
		}
		seen[mountpoint] = true
		size, free, avail, err := c.statfs(filepath.Join(c.Rootfs, mountpoint))
		if err != nil {
			if firstErr == nil {
				firstErr = fmt.Errorf("statfs %s: %w", mountpoint, err)
			}
			continue
		}
		labels := []string{"device", device, "fstype", fstype, "mountpoint", mountpoint}
		r.add("node_filesystem_size_bytes", gauge, "Filesystem size in bytes.", float64(size), labels...)
		r.add("node_filesystem_free_bytes", gauge, "Filesystem free space in bytes.", float64(free), labels...)
		r.add("node_filesystem_avail_bytes", gauge, "Filesystem space available to non-root users in bytes.", float64(avail), labels...)
	}
	return firstErr
}

// unescapeMount decodes the octal escapes of /proc/mounts (\040 for a space).
func unescapeMount(s string) string {
	if !strings.Contains(s, `\`) {
		return s
	}
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		if s[i] == '\\' && i+3 < len(s) {
			if v, err := strconv.ParseUint(s[i+1:i+4], 8, 8); err == nil {
				b.WriteByte(byte(v))
				i += 3
				continue
			}
		}
		b.WriteByte(s[i])
	}
	return b.String()
}

var (
	// partitions: sda1, vda2, xvdb1, nvme0n1p1, mmcblk0p1
	partitionRE = regexp.MustCompile(`^((s|v|xv|h)d[a-z]+\d+|nvme\d+n\d+p\d+|mmcblk\d+p\d+)$`)
	// devices that are not disks
	pseudoDiskRE = regexp.MustCompile(`^(loop|ram|zram|nbd|sr|fd)\d*$`)
)

const sectorBytes = 512

// collectDisks: /proc/diskstats of whole disks.
func (c *Collector) collectDisks(r *registry) error {
	lines, err := readLines(filepath.Join(c.Procfs, "diskstats"))
	if err != nil {
		return err
	}
	for _, line := range lines {
		f := strings.Fields(line)
		if len(f) < 14 {
			continue
		}
		device := f[2]
		if partitionRE.MatchString(device) || pseudoDiskRE.MatchString(device) {
			continue
		}
		read, err1 := strconv.ParseFloat(f[5], 64)
		written, err2 := strconv.ParseFloat(f[9], 64)
		ioMs, err3 := strconv.ParseFloat(f[12], 64)
		if err1 != nil || err2 != nil || err3 != nil {
			return fmt.Errorf("diskstats %s: unparsable", device)
		}
		r.add("node_disk_read_bytes_total", counter, "The total number of bytes read successfully.", read*sectorBytes, "device", device)
		r.add("node_disk_written_bytes_total", counter, "The total number of bytes written successfully.", written*sectorBytes, "device", device)
		r.add("node_disk_io_time_seconds_total", counter, "Total seconds spent doing I/Os.", ioMs/1000, "device", device)
	}
	return nil
}

// skipHostInterface: interfaces of Docker's own networks and the loopback.
func skipHostInterface(name string) bool {
	return name == "lo" || name == "docker_gwbridge" || strings.HasPrefix(name, "veth") ||
		strings.HasPrefix(name, "docker") || strings.HasPrefix(name, "br-")
}

// netDev is one interface of a net/dev file.
type netDev struct {
	name                               string
	rxBytes, rxPackets, rxErrs, rxDrop float64
	txBytes, txPackets, txErrs, txDrop float64
}

func readNetDev(path string) ([]netDev, error) {
	lines, err := readLines(path)
	if err != nil {
		return nil, err
	}
	var out []netDev
	for _, line := range lines {
		name, rest, ok := strings.Cut(line, ":")
		if !ok {
			continue
		}
		f := strings.Fields(rest)
		if len(f) < 12 {
			continue
		}
		v := make([]float64, 12)
		for i := range v {
			if v[i], err = strconv.ParseFloat(f[i], 64); err != nil {
				return nil, fmt.Errorf("net/dev %s: %w", strings.TrimSpace(name), err)
			}
		}
		out = append(out, netDev{
			name:    strings.TrimSpace(name),
			rxBytes: v[0], rxPackets: v[1], rxErrs: v[2], rxDrop: v[3],
			txBytes: v[8], txPackets: v[9], txErrs: v[10], txDrop: v[11],
		})
	}
	return out, nil
}

// collectNetwork: the host's interfaces (/proc/1/net/dev: the network namespace of PID 1).
func (c *Collector) collectNetwork(r *registry) error {
	devs, err := readNetDev(filepath.Join(c.Procfs, "1", "net", "dev"))
	if err != nil {
		return err
	}
	for _, d := range devs {
		// unused virtual interfaces of the kernel (tunl0, bond0, …) only add series
		if skipHostInterface(d.name) || d.rxBytes+d.txBytes == 0 {
			continue
		}
		for _, m := range []struct {
			name, help string
			value      float64
		}{
			{"node_network_receive_bytes_total", "Network device statistic receive_bytes.", d.rxBytes},
			{"node_network_receive_packets_total", "Network device statistic receive_packets.", d.rxPackets},
			{"node_network_receive_errs_total", "Network device statistic receive_errs.", d.rxErrs},
			{"node_network_receive_drop_total", "Network device statistic receive_drop.", d.rxDrop},
			{"node_network_transmit_bytes_total", "Network device statistic transmit_bytes.", d.txBytes},
			{"node_network_transmit_packets_total", "Network device statistic transmit_packets.", d.txPackets},
			{"node_network_transmit_errs_total", "Network device statistic transmit_errs.", d.txErrs},
			{"node_network_transmit_drop_total", "Network device statistic transmit_drop.", d.txDrop},
		} {
			r.add(m.name, counter, m.help, m.value, "device", d.name)
		}
	}
	return nil
}

func readLines(path string) ([]string, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var lines []string
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 64*1024), 1024*1024)
	for sc.Scan() {
		lines = append(lines, sc.Text())
	}
	return lines, sc.Err()
}
