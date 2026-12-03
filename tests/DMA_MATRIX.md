# DMA process scaling and contention

`benchmark_dma_process` forks independent processes. Each child opens its own
device context and owns its buffers; processes do not share a device fd. The
parent coordinates setup, the measured window, and validation through sockets.
No payload checking, H2C readback, warmup or result sorting is in the measured
window. Child buffers are allocated and touched before the start gate.

```sh
make -C tests benchmark_dma_process
sudo python3 tests/run_dma_matrix.py --extra-processes 32,64 --output /tmp/dma-matrix
```

Run after firmware/module initialization, with no other device users. This
overwrites VRAM starting at zero, in disjoint per-process H2C/C2H regions.
The largest supported grid (64 processes, 8 MiB requests) occupies 1 GiB of VRAM.
Use a new output directory for each run; previous measurements are preserved.
`--dry-run` prints the complete configuration without accessing hardware.

The default grid covers 1/2/4/8/16 processes, 256 B/4 KiB/1 MiB requests, H2C,
C2H and duplex, with synchronous calls and async depths 1/8/64. Every cell moves
exactly **32 MiB total across all processes**, equally divided. Duplex alternates
H2C and C2H operations in each process, using independent VRAM regions; its
throughput sums both directions. It has no implicit H2C-to-C2H dependency.

`--extra-processes 32,64` adds both counts for 256 B and 4 KiB only: 456 cells
including paired profiling passes. This is explicit partial coverage, not a
full 64-process large-transfer grid. To include those counts at every size:

```sh
sudo python3 tests/run_dma_matrix.py --processes 1,2,4,8,16,32,64 \
    --total-bytes 134217728 --repeats 3 --output /tmp/dma-matrix-full
```

Total bytes must divide equally into processes and request sizes; duplex needs
an even operation count per process. Repetitions preserve the byte budget.
The seeded order randomizes workload pairs and the order of bare/profiled
passes within each pair. Do repeated runs on the same environment before
attributing small differences to an implementation change.

## Depth and admission

The KMD allows 64 accepted-but-unreaped requests per context (4096 per device).
The separate page-span budgets remain 32 MiB/context and 128 MiB/device. These
protect pinned memory; increasing request count does not remove byte limits.
Completed results still occupy request slots until WAIT consumes them.

The native client caps buffer slots by requested depth, operations per process
and the per-context byte budget. `slots` and `peak` report the actual client
limit and maximum accepted-but-unreaped count. Neither is the instantaneous
length of the kernel `pending_list`. For example, 1 MiB requests cannot fill
64 slots under the 32 MiB context budget; a fixed 32 MiB workload divided among
16 processes provides only two operations per process.

On `EAGAIN`, a client reaps accepted work to release quota, or sleeps briefly if
it has none. `eagain` and `admission_ns` expose this backpressure. There is no
hardware polling. The driver uses one FIFO worker per physical direction;
synchronous callers compete with workers for the same channel mutex.

## Metrics and their boundaries

| Output | Meaning |
| --- | --- |
| `matrix.csv` | Aggregate bytes divided by earliest child start to latest child end; exact pooled user latency p50/p95/p99, caller CPU/context switches and per-engine idle |
| `workers.csv` | Per-PID operations, actual depth/peak, elapsed time, latency, User/Sys time, voluntary/involuntary context switches and admission pressure |
| `cpu.csv` | Whole-machine and per-CPU `/proc/stat` tick deltas, including User, Sys, Hardirq, Softirq, Idle, Iowait and Steal |
| `locks.csv` | Native Linux contention events for metadata mutex, lifetime rwsem, channel mutexes, IRQ and pending-list spinlocks |
| `kernel-stages.csv` | Public ioctl entry to DMA completion-wait return, time inside completion wait, and async enqueue-to-dequeue time |
| `hardware.csv` | Per-engine PMON cycles/data beats, observation window, configured AXI clock, active/idle ratios and validity counters |
| `results.jsonl` and per-cell files | All counters, PMON cycles/data beats, DMA validation snapshots, child output and errors |
| `metadata.json` | Kernel, CPU count/affinity, clock tick rate, governor, virtualization hints, seed and grid |

User latency measures a complete sync ioctl, or async first SUBMIT attempt to
successful WAIT reap. Async latency includes admission, queueing and result
collection delay; it is not raw hardware latency. Kernel `ioctl_wait_*` starts
at the submitting DMA_TRANSFER/DMA_SUBMIT ioctl entry and ends when the engine's
completion wait returns (possibly in a worker). It excludes stop/drain and final
cleanup. `completion_wait_*` measures just that wait. WAIT itself is a separate
result-collection ioctl; this driver has no DMA `write()` path. Kernel quantiles
are log2 histogram **upper bounds**, while counts/sums/max are exact samples.

Each profiled pass enables the existing native `lock:contention_begin/end`
tracepoints for this device's mutexes/rwsem. Linux 6.8 qspinlock events omit the
short pending-bit path, so the four DMA spinlocks instead time a failed trylock
through acquisition, with preemption disabled and the original IRQ state retained.
Native spin events are excluded to avoid double counting. Uncontended spinlocks
add no timing sample. This instrumentation is supported on non-RT kernels.
`ns` is aggregate elapsed contention; `spin` is the elapsed optimistic/raw
spinning phase, not pure CPU spin time. It can include interrupts, scheduling or
guest preemption (raw DMA spin timing has preemption disabled).
`sleep` and `rq` use scheduler sleep and runqueue counters during that same
contention interval; they require CONFIG_SCHEDSTATS and the runtime sysctl.
The runner enables/restores that sysctl. Missing accounting is blank, not zero.
`vcsw`/`ivcsw` count switches during contended acquisitions; per-worker switches
instead cover the entire workload. Zero contention events do not imply zero
lock cost. Uncontended acquisitions and lock hold time are not measured.

Caller rusage excludes asynchronous kernel workers. Whole-system CPU ticks
include workers, interrupt execution and unrelated activity. Tick accounting
has limited resolution, especially for short large-packet cells. Zero-tick
windows are blank; zero IRQ ticks do not prove that no IRQ CPU time was spent.
Metadata and CPU CSV preserve CONFIG_IRQ_TIME_ACCOUNTING; when disabled the
summary explicitly labels IRQ/Softirq CPU percentages as coarse tick sampling.
Guest results also reflect virtualization and steal time. Keep the environment
metadata with the numbers; pin CPUs or change the governor explicitly for
separate controlled experiments, not silently in the benchmark.

## Hardware idle and measurement overhead

Profiling is off by default. A profiled epoch resets bounded counters through
`dma_profile_control`; changing epochs requires no live requests or async jobs.
Each request arms XDMA PMON with RUN/CLEAR/AUTO before channel start. AUTO stops
the counter at the final descriptor STOP, independently of IRQ wakeup latency.
After stop/drain, the driver reads hardware cycle/data counts. Per-engine idle
is `1 - sum(PMON cycles) / (AXI clock Hz * profiled wall seconds)`.

This is **channel RUN duty**, including descriptor fetch/stalls, not PCIe bus
utilization or power consumption. An unused direction correctly has 100% idle.
The default `profile_clock_hz=125000000` matches this design's XDMA XCI AXI clock;
update the read-only module parameter when using a different design. Lost lock
events, invalid/overflowed PMON, inconsistent counts or implausible duty fail
validation instead of becoming convincing-looking zero load.

PMON MMIO and timestamp/tracepoint accounting perturb timing. Every workload
therefore runs once with profiling off and once on. `summary.md` reports bare
throughput/latency, profiled idle, and the change in elapsed time. Profiling
results explain the profiled pass; they are not simultaneous measurements of
the bare pass. No performance threshold gates CI.

Each cell checks payload and guard bytes, exact transferred bytes and completion
counts, IRQ delivery, no new timeout/error/drain failure, and zero remaining
requests/reservations. A failure preserves its raw files and stops the matrix.
Host-only parser/grid validation runs with:

```sh
python3 -m unittest discover -s tests -p test_dma_matrix.py -v
```

PMON semantics: [AMD PG195 performance monitor control](https://docs.amd.com/r/en-US/pg195-pcie-dma/C2H-Channel-Performance-Monitor-Control-0xC0).
CPU accounting: [Linux /proc documentation](https://docs.kernel.org/filesystems/proc.html).

## Independent diagnostics and memory tradeoffs

The existing `dma_profile_control` still starts/stops an idle epoch. Select
features through `dma_profile_features` before starting: stages=1, locks=2,
PMON=4, memory=8; masks may be combined, and the default is 15 (all).
Active epochs and live requests reject feature changes. Stopped snapshots must
be read before changing the feature mask. The bounded `dma_profile_stages` and
`dma_memory` files supplement the original `dma_profile` snapshot.

```sh
sudo python3 tests/run_dma_matrix.py --processes 1,16 --sizes 4096,1048576 \
    --depths 64 --modes h2c duplex --profile-modes stages locks pmon memory all \
    --output /tmp/dma-tradeoffs
```

Each workload/repeat has one bare reference and one run per requested diagnostic
mode. The seeded shuffle keeps each workload group together and randomizes the
order inside it. `tradeoffs.csv`/`tradeoffs.md` compare elapsed time, p95 latency,
throughput and memory costs without merging measurements from different modes.
`memory.csv` contains per-category current/peak values plus fixed object sizes.
Inactive diagnostic fields are unavailable, never fabricated as zero activity.

Additional stages are prepare (aggregate), pin, DMA map, coherent descriptor
allocation, engine mutex acquisition (including successful fast paths), engine
hold, channel start to IRQ notification, notification to completion-wait return,
retire (completion-wait return through stop/drain and IRQ synchronization), and
release (teardown up to the final request free). Prepare contains pin/map/descriptor
sub-stages; hold contains execution and retire. Do not add overlapping stages or
percentiles. The IRQ saves one timestamp per terminal notification; histogram
updates occur in process context. `irq_resume` includes an already-complete wait
fast path and is not an isolated scheduler measurement. CPU timestamps cannot
separate device finish from PCIe interrupt delivery; PMON measures device RUN duty.
Failed preparation/acquisition and cancellation may have fewer stage samples;
normal benchmark cells require expected counts for every measured stage.

Memory counters follow successful allocations and their matching cleanup,
including partial pinning and failed submissions. Quarantined requests retain
their accounted resources until safe release; they do not disappear at timeout.
Async quota remains reserved until results are reaped, while pinned buffers and
DMA resources are released by the worker after execution. Pending request count
and completed-result count have their own peaks. Memory profiling must retire
all request/job references before the epoch can stop or reset.

`kernel_accounted_bytes` measures the aggregate requested object, page-vector,
and descriptor bytes plus logical SG entries. Category and aggregate peaks are
observed at their own accounting hooks; category peaks need not be simultaneous.
Allocator rounding, SG chaining slots, IOMMU page tables, SWIOTLB bounce storage,
kernel thread stacks and workqueue infrastructure are not attributed. This is
an accounted lower-level footprint, not complete physical RAM consumption.
Pinned bytes count page references and can count aliases repeatedly; DMA mappings
and quota are separate views of those buffers. Never add them to user RSS or
claim they are new copies. Device/context/profiler sizes are requested struct
sizes; profiler storage is fixed per device and exists even in bare runs.

Native workers record page-aligned DMA buffer capacity, validation scratch bytes,
and the benchmark's latency array separately. `/proc/self/smaps_rollup` provides
RSS/PSS snapshots before the start gate and after profiling stops, before payload
verification. Missing snapshots are unavailable. RSS sums count shared pages
multiple times, whereas PSS apportions them. `maxrss_bytes` is the Linux process
lifetime high-water mark through measurement end, including setup and warmup;
summing those maxima is not a simultaneous system peak. Snapshots do not claim
to capture transient RSS peaks inside the measured interval. VRAM exercised bytes
are reused benchmark address regions, not an FPGA allocator or DDR utilization.

## Multiple XDMA channels

Probe discovers each MM channel's PG195 identifier; the PCI device ID is not a
channel-count encoding. Both 10ee:7021 and 10ee:7022 are supported. The new image
has two channels per direction. Software indices stay interleaved as H2C0, C2H0,
H2C1, C2H1; hardware IRQ bits are packed H2C0, H2C1, C2H0, C2H1. Consequently,
C2H0 uses bit 2 on the new image, even when software is limited to channel 0.

Each independent open gets round-robin channel affinity per direction. All its
async requests in that direction remain on one FIFO, preserving submission order;
other contexts can use another physical engine. A single context does not stripe
requests across same-direction engines. Sync calls use the same affinity and
channel mutex as async workers. H2C/C2H dependencies still require explicit WAIT.

Every physical engine owns its mutex, IRQ cookie, FIFO, worker, fault state and
stop/drain lifecycle. All engines and firmware still share one MSI vector.
`dma_channel_limit=1` or `2` is a read-only module parameter, selected at module
load, for same-image comparisons. It limits usable channels without changing the
discovered hardware count or IRQ mapping; both configurations stop all present
channels at probe/removal. Memory quotas remain per context/device, not per engine.

`dma_stats`, `locks.csv` and stage histograms aggregate by direction for compatibility.
`dma_channels` and the additional `channels.csv` expose each physical channel's
IRQ/completion/error deltas and PMON data. Direction RUN duty is normalized by
all physical channels in that direction: cycles / (clock * window * channels).
An unused channel remains idle, including in the one-channel limit control.
Per-channel duty is available separately in `channels.csv`. The physical engine
smoke test checks DMA and IRQ activity on every usable channel and no activity on
software-disabled ones. Do not infer parallel-engine gains by comparing old Gen2
x1 and new Gen2 x2 runs; use the same image/link and vary the software limit.

## Synchronous locking-scope ablation

Load the same module and bitstream with `dma_channel_limit=2 dma_coarse_locking=0`
(reduced scope) or `dma_channel_limit=2 dma_coarse_locking=1` (coarse scope).
Both use private per-request resources, the same MSI completion and per-engine
mutex; only the synchronous lock scope differs. Coarse mode holds the mutex
from before preparation through resource release. Async workers are unchanged.
Run the matrix with `--sync-only` (not `--legacy-sync`), which retains profiling
and correctness checks. Metadata records the module parameters. Engine acquire
and hold measure the actual mutex interval in both variants; retire still means
stop/drain and IRQ synchronization, not resource release. Compare bare performance
separately from instrumented diagnostics. Neither mode is a historical binary.

## Polling versus IRQ completion ablation

Use the same current driver with `dma_coarse_locking=1 dma_channel_limit=2`
for both arms. `dma_polling=1` disables only DMA channel IRQ delivery and
busy-polls non-clearing channel status plus descriptor completion count, with a
5-second monotonic timeout and signal handling. Firmware user MSI remains
available. `dma_polling=0` uses the existing completion wait. Both retain
stop/drain, IRQ synchronization, quarantine and private resource ownership.
Use `--sync-only`; polling is a diagnostic baseline, not the old unsafe binary.
Polling must complete every transfer with zero DMA IRQs; start_irq and irq_resume
have no samples, while completion_wait measures polling elapsed time. Compare
caller CPU time per operation or byte and wall time, not CPU percentages alone.

## Final matched evaluation helpers

`--async-only` selects only the requested async depths while preserving profiling
and correctness checks. `--warmup 16` uses unmeasured warmup operations per process.
`--diagnostic-series` samples cumulative system CPU ticks, DMA completions and
scaling_cur_freq (reported policy frequency, not hardware residency) approximately
every 100 ms, and optional thermal zone values approximately every second, only
inside profiled passes. Raw monotonic timestamps and before/after cpuidle counters
are preserved in results.jsonl. Missing sysfs interfaces remain unavailable.
These observations perturb timing and must not be combined with bare performance.
No governor or frequency limits are changed by the harness; policy settings are
recorded in metadata. CPU accounting is not energy measurement.

## CPU attribution diagnostic

The native benchmark records per-caller `/proc/self/schedstat` runtime and exact
CLOCK_MONOTONIC workload bounds alongside rusage. The separate
`run_dma_sched.py` pairs untraced and scheduler-traced cells without enabling the
KMD profiler. An isolated tracefs instance records sched_switch, actual
channel_work workqueue callback boundaries, hard IRQ and softirq entry/exit.
The parser charges scheduled intervals to callers or DMA callbacks, subtracts
observed IRQ handler intervals, and adds the exclusive device IRQ handler once.
Trace buffers, loss statistics and raw compressed traces are preserved. Trace
results are estimates: entry/exit, NMI, clock precision and tracing overhead are
not fully resolved; schedstat and rusage use different accounting boundaries.
The worker callback is identified by function, not the shared kworker name.

## Native profiling workflow (schema 2)

Current KMD exports only PMON and DMA-specific resource accounting. Feature masks
are 4 (PMON), 8 (memory), 12 (both); historical lock/stage masks and the
`dma_profile_stages` sysfs file are removed. Old artifacts remain readable by the
historical parser. Use `sudo python3 run_dma_native.py --variant v2 --output /tmp/native-v2`
with the corresponding module parameters. The runner first performs controlled
bare and hardware-only passes, then independent native tool diagnostics:

- `perf stat` (inherited caller events and a separate system-wide pass).
- `perf lock contention -a -b` (requires a compatible perf/BPF build).
- `bpftrace` kprobe/kretprobe histograms for attachable DMA functions.
- `turbostat` (frequency, residency, and energy only when supported).
- Native ftrace scheduler/workqueue/IRQ events; optional `trace-cmd extract` for
  binary trace.dat / KernelShark. Retain the custom exclusive CPU attribution
  arithmetic because it is scoped to actual DMA callbacks and caller windows.

Native command wrappers include setup, warmup, and verification, unlike the
controlled measurement window. Do not merge those measurements. Function
histograms measure elapsed time, not CPU time, and nested functions overlap.
Unavailable/failed native tools are reported with logs; no packages are
installed or kernel policies changed. `--strict-tools` requires native tools
when validating a fully provisioned DUT. No legacy stage/lock zeros are emitted.
