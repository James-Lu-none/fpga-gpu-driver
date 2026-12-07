# V4: IRQ-aware DMA worker placement

V3 queueing, engine mutex scope, and WAIT-side resource cleanup remain unchanged.
V4 exposes the existing unbound DMA workqueue through WQ_SYSFS; a privileged policy
can set its cpumask and affinity_strict together with the device MSI IRQ affinity.
Default settings retain V3 behavior. This is explicit placement, not automatic
tracking of IRQ migration. A shared MSI vector limits the approach with multiple
engines; the controlled experiment uses one H2C engine.

Run on the single-channel IRQ module as root:
    python3 tests/run_dma_affinity.py --pci <PCI BDF> --output <new directory>

The runner fixes one MSI CPU, keeps callers off the tested cores, rotates default,
same-CPU and different-core arms on persistent buffers, and adds two PM QoS arms
when /dev/cpu_dma_latency is available. It restores IRQ and workqueue settings and
irqbalance state on exit. The latency fd is held only during its phase. Baseline
and traced groups have separately allocated buffers; within each group all
placements use identical physical buffers. CPU time and package energy are
reported separately from software dispatch latency. No acceleration is presumed.

Primary latency tracing does not emit per-idle-transition or per-IPI events. Phase snapshots retain idle residency, IPI counters and RAPL. Missing IRQ-only records are explicitly reported (maximum 0.5% per phase), affected adjacent pairs are excluded without bridging, and >=99% of original adjacent pairs must resolve per arm. All other lifecycle and hardware count checks remain strict.

## QoS sweep
Run run_dma_affinity.py with --qos-sweep to fix IRQ and worker on the same CPU
for all eight arms: default, 100, 50, 25, 10, 5, 1, 0 us. One full rotation
per arm in each of untraced and traced modes (8 repetitions per arm).
The aggregate CPU latency constraint is read back before and after each phase.
The plan includes cpuidle exit latency and target residency. Package RAPL
energy and average power are per phase, with power calculated from the actual
counter snapshot interval. Report median energy, power, and energy-delay
product, plus per-tested-CPU idle residency. Not whole-system/FPGA energy.

## Matched overview
Use --overview for five rotated V1/V2/V3/V4/V4+252 us arms. The test branch makes dma_coarse_locking writable to switch only between quiescent phases, retaining persistent buffers. V1 reproduces the coarse lock scope, not the historical driver binary. Marker-only trace validates all requests and measures consecutive start minus previous IRQ; no scheduler trace or pinned-page profiling. The outer runner restores coarse lock and affinity. Keep this writable diagnostic knob on the test branch.

The overview checks enabled idle exit latencies on the selected IRQ CPU and uses 252 us (one microsecond below C2 eligibility). The no-QoS control must permit C3. All other five-arm measurement and validation procedures remain unchanged.
