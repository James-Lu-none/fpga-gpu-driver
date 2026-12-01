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
- `test_dma`: serial payload/range checks and multi-process DMA regressions.
- `test_dma_concurrent`: standalone H2C/H2C, C2H/C2H and mixed-direction tests
  using independent processes, with payload and guard-byte verification.
- `test_dma_unbind`: unbind with an open file, `ENODEV` after removal, rebind and
  successful DMA readback. Run after the other functional tests.
- `test_opencl_*`: UMD/OpenCL workloads checked against expected results.

## DMA benchmark

After firmware and the module are loaded, on an otherwise idle board:

```sh
make -C tests benchmark_dma
sudo tests/benchmark_dma --iterations 32 --warmup 4 --csv /tmp/dma-benchmark.csv
```

The benchmark runs 20 cases: 4 KiB, 64 KiB, 1 MiB and 8 MiB transfers, each with
H2C, C2H, two H2C callers, two C2H callers, and simultaneous H2C/C2H callers.
Each worker uses an independent `open()` context and host buffers. The two VRAM
ranges start at `0x28000000` and `0x2a000000`, each using up to 8 MiB. These
ranges are overwritten. Workers start through a shared gate; this creates
concurrent callers but does not guarantee hardware overlap or demonstrate fairness.

RAM is pre-touched and each worker warms up before measurement. C2H data is
preloaded. Payload verification and H2C readback run after measurement. Any DMA,
payload, IRQ-counter, timeout/error, drain or live-request check failure gives a
nonzero exit status. Existing timeout counters from fault-injection tests are
allowed; they must not increase during a benchmark case.

CSV columns:

| Columns | Meaning |
| --- | --- |
| `case`, `bytes`, `workers`, `iterations`, `operations` | Workload and sample count; iterations are per worker |
| `wall_ms` | Earliest worker start through latest worker end |
| `process_cpu_ms` | Process CPU time around gate release and joins, including both worker threads |
| `mib_per_s` | Aggregate transferred bytes / wall time, in MiB/s |
| `latency_p50_us`, `latency_p95_us` | Nearest-rank percentiles, pooling all workers' ioctl samples |
| `h2c_irqs`, `c2h_irqs` | IRQ counter changes during measurement |
| `h2c_done`, `c2h_done` | Successfully completed transfers during measurement |
| `live_requests` | Must be zero after workers finish |

Latency measures the complete synchronous ioctl: page pinning, SG/DMA mapping,
descriptor allocation, channel contention, IRQ waiting, stop/drain and cleanup.
It is not raw PCIe latency. CPU time is process accounting, not whole-machine CPU
usage or a complete measure of interrupt overhead. Duplex bandwidth sums H2C and
C2H bytes; it is not directly comparable to one-direction bandwidth. Tail latency
with only 32 samples per worker is indicative; use more iterations for analysis.

CI records performance without a fixed speed threshold. Functional correctness
is a gate; performance comparisons need repeated runs on the same board, PCIe
link configuration, kernel and workload. Reports in `dut-results.tar.gz` include
`benchmark_dma.log`, `dma-benchmark.csv`, `dma-benchmark-environment.json` and DMA
stats. The parent CI artifact also records the deployed driver/firmware/compiler
commit IDs.
