# Driver hardware tests

These programs exercise the real Linux KMD through `/dev/fpgagpu0`. Keep them
in this driver repository, alongside the UAPI they test. RTL simulation belongs
in `fpga-gpu-hardware/sim/`; board deployment and CI orchestration belong in the
parent repository's `ci/` directory.

`make -C tests` builds the tests and benchmark; it does not run board operations.
The parent `ci/hardware-test.sh` loads firmware and the module, runs the hardware
checks, then runs the benchmark and unloads the module.

## Functional regressions

- `test_dma_irq`: hardware IRQ completion, intentionally suppressed completion
  wakeups, timeout/signal recovery, shared-fd DMA and firmware events, and request
  release counters. Suppression tests notification loss, not a wedged DMA engine.
- `test_dma_async`: batches, result IDs, per-context limits, synchronous/async
  coexistence, WAIT timeout/signal retry, hardware timeout recovery and close.
- `test_dma`: serial payload/range checks and multi-process DMA regressions.
- `test_dma_concurrent`: standalone H2C/H2C, C2H/C2H and mixed-direction tests
  using independent processes, with payload and guard-byte verification.
- `test_dma_unbind`: unbind with an open file, `ENODEV` after removal, rebind and
  successful DMA readback. Run after the other functional tests.
- `test_opencl_*`: UMD/OpenCL workloads checked against expected results.

## Async DMA interface

The existing `DMA_TRANSFER` ioctl remains synchronous. `DMA_SUBMIT` prepares and
pins a request in the submitting process, adds it to its channel's `pending_list`,
and returns without waiting for DMA completion. Each channel has one work item
that drains this list and calls the same IRQ/stop/drain core as synchronous DMA.

```c
struct fpgagpu_dma_submit submit = {
    .transfer = { .direction = FPGAGPU_DMA_TO_DEVICE, .size = bytes,
                  .ddr3_addr = address, .host_vaddr = (uintptr_t)buffer },
    .request_id = 123,
};
/* Check ioctl return values in real callers. */
ioctl(fd, FPGAGPU_IOC_DMA_SUBMIT, &submit);
struct fpgagpu_dma_wait wait = { .request_id = 123, .timeout_ms = 30000 };
ioctl(fd, FPGAGPU_IOC_DMA_WAIT, &wait);
/* Successful WAIT returns the transfer's 0/-errno in wait.status. */
```

- IDs are nonzero, caller-chosen and unique within one open file until reaped.
  Different opens may use the same ID; dup/fork handles share one context.
  The driver does not isolate VRAM address ownership between contexts.
- Each context allows 64 accepted requests and 32 MiB of charged page spans;
  the device allows 4096 requests and 128 MiB. Admission is reserved before pinning.
  A full budget returns `EAGAIN`; duplicate IDs return `EEXIST`.
- Completed results keep their quota reservation until WAIT consumes them,
  although DMA mappings and page pins are already released before completion.
  This bounds unreaped metadata as well as queued resources.
- `WAIT` timeout 0 checks once (`EAGAIN` if unfinished); 1..30000 ms sleeps.
  A timeout or signal does not cancel or consume the request. Retry the same ID.
  Copy-out failure preserves the result; concurrent reapers can see `EBUSY` or
  `ENOENT`. Only one successful WAIT consumes a result.
- Keep each submitted host buffer alive and untouched until successful WAIT.
  H2C and C2H may run concurrently. Async jobs are FIFO within each channel;
  synchronous callers may interleave through the shared engine mutex. There is
  no automatic cross-channel dependency handling.
- Final close cancels jobs still queued and waits for running work to retire.
  Unbind stops admission, drains workers, then removes IRQ/BAR resources.
  Accepted results remain reapable through an old fd after unbind; unfinished
  queued work reports `-ENODEV`. Other old-fd device ioctls return `ENODEV`.
- A transfer's hardware timeout starts when it runs, not when it enters the
  queue. `WAIT` timeout is a separate caller deadline. Drain failure retains
  unsafe-to-free mappings in quarantine and faults the physical channel.

## DMA benchmark

For independent-process scaling, kernel lock contention and PMON hardware idle,
see [the fixed-byte process matrix](DMA_MATRIX.md). The benchmark below retains
the shorter existing thread-based regression comparison.
For N processes each performing M operations and historical driver comparison,
see [submission and full-batch completion](DMA_BATCH.md).

After firmware and the module are loaded, on an otherwise idle board:

```sh
make -C tests benchmark_dma
sudo tests/benchmark_dma --iterations 32 --warmup 4 --csv /tmp/dma-benchmark-sync.csv
sudo tests/benchmark_dma --async --depth 1 --csv /tmp/dma-benchmark-async-depth1.csv
sudo tests/benchmark_dma --async --depth 4 --csv /tmp/dma-benchmark-async-depth4.csv
python3 tests/compare_dma_benchmark.py /tmp
```

The benchmark runs 20 cases: 4 KiB, 64 KiB, 1 MiB and 8 MiB transfers, each with
H2C, C2H, two H2C callers, two C2H callers, and simultaneous H2C/C2H callers.
Each worker uses an independent `open()` context and host buffers. The two VRAM
ranges start at `0x28000000` and `0x2a000000`, each using up to 8 MiB. These
ranges are overwritten. Workers start through a shared gate; this creates
concurrent callers but does not guarantee hardware overlap or demonstrate fairness.
CI runs all three modes, giving 60 cases under the same driver/kernel/bitstream.
Depth 1 measures the async interface's overhead; depth 4 permits preparation and
execution to overlap. Each in-flight slot has its own host buffer. Actual depth
is capped by the iteration count and the context's 32 MiB reservation limit.

RAM is pre-touched and each worker warms up before measurement. C2H data is
preloaded. Payload verification and H2C readback run after measurement. Any DMA,
payload, IRQ-counter, timeout/error, drain or live-request check failure gives a
nonzero exit status. Existing timeout counters from fault-injection tests are
allowed; they must not increase during a benchmark case.

CSV columns:

| Columns | Meaning |
| --- | --- |
| `mode`, `queue_depth` | Sync or async interface, and actual per-worker in-flight limit |
| `case`, `bytes`, `workers`, `iterations`, `operations` | Workload and sample count; iterations are per worker |
| `wall_ms` | Earliest worker start through latest worker end |
| `process_cpu_ms` | Process CPU time around gate release and joins, including both worker threads |
| `mib_per_s` | Aggregate transferred bytes / wall time, in MiB/s |
| `latency_p50_us`, `latency_p95_us` | Nearest-rank percentiles pooling all workers; sync ioctl or async submit-to-reap samples |
| `h2c_irqs`, `c2h_irqs` | IRQ counter changes during measurement |
| `h2c_done`, `c2h_done` | Successfully completed transfers during measurement |
| `live_requests` | Must be zero after workers finish |

Sync latency measures the complete synchronous ioctl: page pinning, SG/DMA mapping,
descriptor allocation, channel contention, IRQ waiting, stop/drain and cleanup.
Async latency begins before submission and ends after WAIT reaps the result,
including queueing and the caller's result-collection delay. These measure
different interfaces, not raw PCIe latency. CPU time is process accounting,
not whole-machine CPU usage or a complete measure of interrupt overhead; async
kernel-worker CPU is excluded, so lower process CPU is not proof of lower total
CPU cost. Duplex bandwidth sums H2C and
C2H bytes; it is not directly comparable to one-direction bandwidth. Tail latency
with only 32 samples per worker is indicative; use more iterations for analysis.

CI records performance without a fixed speed threshold. Functional correctness
is a gate; performance comparisons need repeated runs on the same board, PCIe
link configuration, kernel and workload. Reports in `dut-results.tar.gz` include
`benchmark_dma-*.log`, three `dma-benchmark-*.csv` files, environment metadata and
DMA stats. `dma-benchmark-comparison.csv` and `.md` compare throughput without a
speed gate. The parent CI artifact also records deployed component commit IDs.
The pure host-side comparison parser tests can run without a board:

```sh
python3 -m unittest discover -s tests -p test_compare_dma_benchmark.py
```

## Kernel-aggregated DMA dispatch histograms

`run_dma_dispatch_hist.py` measures one driver variant per invocation. Its
bpftrace scripts keep timestamps and linear histograms in BPF maps; they do not
emit per-event `printf` records. A stage sample is committed only when every
boundary in the same IRQ-to-next-MMIO dispatch gap was observed, so every stage
histogram uses the same complete-gap population.

Stage histograms cover 0 through 128 us in 0.5 us buckets. V1 prepare uses a
separate 0 through 1024 us histogram with 2 us buckets because DUT data places
more than half of that stage above 128 us. The default range is based
on the existing representative dispatch data (individual stages up to about 57
us) and leaves more than 2x headroom. Dispatch-gap histograms cover 0 through
512 us in 1 us buckets. Both retain explicit overflow counts. The report uses
bucket interpolation for median/p95/p99 and bucket midpoints for approximate
mean and standard deviation.

Build the process benchmark and load a one-channel, IRQ-driven driver first:

```sh
make -C tests benchmark_dma_process
# V1 module: dma_channel_limit=1 dma_coarse_locking=1 dma_polling=0
# V2/V3 module: dma_channel_limit=1 dma_coarse_locking=0 dma_polling=0
```

Run each variant separately. The examples repeat the complete benchmark four
times inside one bpftrace session:

```sh
COMMON="--processes 16 --bytes 1048576 --total-bytes 4294967296 --mode h2c --depth 1 --warmup 16"

sudo python3 tests/run_dma_dispatch_hist.py --variant v1 \
  --output /tmp/dispatch-hist-v1 --repetitions 4 -- \
  tests/benchmark_dma_process $COMMON

sudo python3 tests/run_dma_dispatch_hist.py --variant v2 \
  --output /tmp/dispatch-hist-v2 --repetitions 4 -- \
  tests/benchmark_dma_process $COMMON

sudo python3 tests/run_dma_dispatch_hist.py --variant v3 \
  --output /tmp/dispatch-hist-v3 --repetitions 4 -- \
  tests/benchmark_dma_process $COMMON --async
```

Each output directory contains `histograms.txt`, metadata, and
`dispatch-stage-summary.{csv,json,md}`. V1 has 13 additive coarse-lock stages,
V2 has the 9 cross-caller stages, and the current caller-release V3 has 10
same-worker stages. The older pre-caller-release V3 diagram had 12 stages;
those historical release boundaries are no longer part of the current worker
dispatch path.
