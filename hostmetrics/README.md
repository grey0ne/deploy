# hostmetrics

The metrics of a server and of its Docker containers in the Prometheus text format, on
`:9100/metrics` (and `GET /health`): the subset of [node_exporter] and [cAdvisor] the Grey projects
use, under their metric names and units, so the usual queries work. One process, standard library
only, every value read fresh at each scrape from files of the host mounted read-only.

[node_exporter]: https://github.com/prometheus/node_exporter
[cAdvisor]: https://github.com/google/cadvisor

## Metrics

Host (`/proc` of the host):

| Metric | Source |
|---|---|
| `node_cpu_seconds_total{cpu,mode}` (user, nice, system, idle, iowait, irq, softirq, steal) | `/proc/stat` |
| `node_boot_time_seconds`, `node_procs_running`, `node_procs_blocked` | `/proc/stat` |
| `node_load1`, `node_load5`, `node_load15` | `/proc/loadavg` |
| `node_memory_{MemTotal,MemFree,MemAvailable,Buffers,Cached,SwapTotal,SwapFree,Shmem}_bytes` | `/proc/meminfo` |
| `node_filesystem_{size,free,avail}_bytes{device,fstype,mountpoint}` (ext2/3/4, xfs, btrfs, vfat) | `/proc/1/mounts` + statfs under the host's `/` |
| `node_disk_{read,written}_bytes_total{device}`, `node_disk_io_time_seconds_total{device}` (whole disks: no partitions, loop, ram, nbd) | `/proc/diskstats` |
| `node_network_{receive,transmit}_{bytes,packets,errs,drop}_total{device}` (no lo, veth*, docker*, br-*, docker_gwbridge, interfaces without traffic) | `/proc/1/net/dev` (the host's network namespace) |
| `node_time_seconds` | the clock |

Running containers, labels `name` (the container name: `<stack>_<service>.<slot>.<task id>` in
Swarm), `service`, `stack`:

| Metric | Source (cgroup v2) |
|---|---|
| `container_cpu_{usage,user,system}_seconds_total` | `cpu.stat` |
| `container_memory_usage_bytes`, `container_memory_working_set_bytes` (usage − inactive_file), `container_memory_rss` (anon), `container_memory_cache` (file), `container_spec_memory_limit_bytes` (when limited) | `memory.current`, `memory.stat`, `memory.max` |
| `container_fs_{reads,writes}_bytes_total` | `io.stat` |
| `container_processes` | `pids.current` |
| `container_network_{receive,transmit}_{bytes,packets}_total{interface}` (no lo, no interfaces without traffic) | `/proc/<host pid>/net/dev` |
| `container_start_time_seconds` | `config.v2.json` |

Itself: `hostmetrics_build_info{version}`, `hostmetrics_errors_total{source}` — scrapes in which
reading a source (stat, load, memory, filesystem, disk, network, containers) failed. A failing
source never fails the scrape; alert on this counter growing (a new kernel or Docker layout).

## Mounts

```
/proc                      → /host/proc:ro            (-procfs)
/sys                       → /host/sys:ro             (-cgroupfs /host/sys/fs/cgroup)
/                          → /host/root:ro, rslave    (-rootfs; statfs of the host's filesystems)
/var/lib/docker/containers → /host/docker/containers:ro (-containers)
```

Containers are found by their cgroups — `system.slice/docker-<id>.scope` (systemd driver, the
servers) or `docker/<id>` (cgroupfs driver, Docker Desktop) — and named from
`/var/lib/docker/containers/<id>/config.v2.json`, of which only `Name`, `State` (running, host PID,
start) and `Config.Labels` are decoded: never `Config.Env`, which holds the containers' secrets.
The host PID comes from there too: `cgroup.procs` read from inside a container shows the host's
PIDs as 0.

No Docker socket: access to it is root on the host. Reading these files needs no privileges, and
`pid: host` (unsupported by Swarm services) is not needed: the host's `/proc` mount shows its
processes and network namespaces.

## Build and tests

`go test ./...` (fixtures under `testdata/`: a procfs, cgroups of both layouts, container configs
with an `Env` secret that must not reach the output); the Dockerfile runs them too and takes the
version as the build arg `VERSION`.
