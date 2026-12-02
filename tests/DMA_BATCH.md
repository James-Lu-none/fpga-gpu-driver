# Submission versus completion

For N independent processes each performing M independent DMA operations, record
both endpoints from the earliest process start:

- `submission_ns`: latest successful final submission return among all processes.
- `wall_ns`: latest process end, after all M operations have completed/reaped.
- `drain_after_submit_ns`: the difference between those endpoints.

The native executable records each child's final successful ioctl return. The
parent aggregates timestamps using maxima, not the mean or sum of child times.
Per-process intervals are also exported. Every valid run satisfies
`submission_ns + drain_after_submit_ns == wall_ns`.

An old synchronous DMA_TRANSFER return guarantees completion of that operation.
An async DMA_SUBMIT return guarantees acceptance; DMA may still be pending or
running. Comparing submission intervals answers when the caller can move on.
Comparing full-batch completion answers how fast all data is processed. Neither
metric replaces the other. Existing throughput is aggregate bytes divided by
full-batch wall time; it was never calculated from mean request latency.

```sh
sudo python3 tests/run_dma_matrix.py --operations-per-process 64 --bare-only \
    --processes 1,2,4,8,16,32,64 --repeats 3 --output /tmp/dma-batch-new
```

This keeps M=64 for every process. Total bytes vary with N and transfer size,
but are identical for matching old/new/interface cells. Omitting the operations
option retains fixed aggregate bytes (strong scaling). `--bare-only` keeps
instrumentation off on both drivers for the historical comparison.

Async depth is bounded by accepted-but-unreaped slots, charged page spans and
the device-wide quotas. If M exceeds available capacity, earlier WAIT calls must
release quota before all submissions fit. The submission interval includes those
waits/retries; it cannot be assumed independent of DMA duration. A 1 MiB request
cannot occupy 64 slots under the current 32 MiB context limit. Reports retain
actual slots/peak, EAGAIN and admission time. Requests that depend on previous
DMA data must still wait for their dependencies; this workload uses independent
buffers/VRAM regions and does not test application dependency scheduling.

`matrix.csv` contains each run's batch times, throughput and latency statistics;
`workers.csv` contains each child's intervals and rusage. `summary.md` reports
medians across repeats, not mean per-request latency. Per-column medians need not
add exactly even though every raw run's timing identity holds.

The historical branch builds the same benchmark sources against its original
UAPI, with unsupported async calls rejected. `--legacy-sync` selects bare sync
cells and validates the older DMA stats without inventing missing async counters.
PMON/lock/stage files are empty when unavailable. The old KMD is not instrumented
or otherwise modified. Record kernel-reference and benchmark-source hashes with
each comparison, alongside kernel/PCIe/CPU/governor metadata.
