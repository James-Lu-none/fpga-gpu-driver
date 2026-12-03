# PCIe FPGA GPU Liux Driver

## Command ring geometry

The 32 KiB BAR0 command window (`0x18000` to `0x20000`) contains a 64-byte
header and 511 64-byte command slots. One slot stays empty, so at most 510
commands can be pending. Compile-time assertions check the packet size,
header size and complete ring size against this window.

Build and load the matching command-processor firmware before loading the
driver. During probe, the driver checks the capacity published by firmware
at ring-header offset 8 and rejects a mismatch with `EPROTO`. Firmware that
does not publish capacity is also rejected; rebuild and reload it first.

## DMA range checks

- DMA preserves the Host buffer page offset and exact transfer length. Partial page pinning fails before hardware starts.
- `test_dma` verifies short and cross-page transfers with Host and VRAM guards. Branch divergence checks input and output sentinel readback before dispatch.

## Interrupt-driven DMA

One MSI vector carries H2C channel 0, C2H channel 0 and firmware user IRQ 0.
Probe explicitly configures source enables and vector routing. The ISR snapshots
and acknowledges DMA status and notifies the matching request; firmware ring
waiters are also woken so coalesced events are not lost.

Each ioctl owns its pinned pages, SG table, DMA mapping and coherent descriptors.
The two physical channels have independent mutexes. Preparation happens outside
those mutexes; a channel stays owned from submission through IRQ retirement and
confirmed stop. IRQ handlers use a separate spinlock, never the sleeping mutex.
Normal completion uses an interruptible completion wait with a 5-second deadline.
There is no polling fallback that turns a missing IRQ into success.

Both success and cancellation request stop and validate busy=0 with a bounded
100-ms sleeping poll, then synchronize the IRQ before releasing resources.
The stop/drain check is separate from normal completion waiting. If drain cannot
be established, the request is quarantined and that channel rejects later DMA.
Unbind retries stop; resources that remain accessible to hardware are retained,
including their PCI device reference, until host recovery. An error does not
authorize reuse of the affected buffer while the engine remains active.

Open files hold device references. Unbind removes the node and waits for active
ioctls before releasing IRQs/BAR mappings; retained fds subsequently return ENODEV.
The old unallocated coherent mmap path is unsupported.

`/sys/class/fpgagpu_class/fpgagpu0/dma_stats` records IRQs, completed requests,
timeouts, errors, drain failures, faulted channels and live request allocations.
On the dedicated HIL host, `sudo ./tests/test_dma_irq` checks both directions,
one-shot dropped wakeup recovery, signal cancellation and shared-fd DMA/firmware
traffic. The root-only `irq_drop_mask` module parameter is a test hook, cleared
when its selected channel's next successful completion notification is dropped.
`sudo ./tests/test_dma_unbind` verifies retained-fd revocation and rebind/readback.
These tests are run by the parent repository's hardware workflow.

## Concurrent DMA regression (destructive HIL test)

The existing range test issues synchronous ioctls from one process.
`test_dma` now runs the concurrent regression as Phase 3 after the serial
DMA and ring-buffer checks succeed. It targets the historical device-global
DMA state race and verifies the per-request implementation under contention.

Run only on a dedicated idle HIL host with recovery
available, no other GPU users, and no valuable data in the test VRAM.
Never run on production systems. The normal HIL run must have external
recovery available. A failure or crash is a test failure, not a pass.

The normal `make` / `make -C tests` build includes both test binaries.
After loading the existing driver, the usual HIL entry point is:

    sudo ./tests/test_dma

Phase 3 runs four rounds of each of the three direction combinations
(24 worker DMA requests, plus serial setup/readback). It stops on the
first failed pair. To isolate the original serial checks:

    sudo ./tests/test_dma --serial-only

The standalone binary still supports focused tests:

    sudo ./tests/test_dma_concurrent --run --mode h2c --rounds 1

For a longer regression on the dedicated test host, the complete suite is:

    sudo ./tests/test_dma_concurrent --run --mode all --rounds 8

Two forked workers independently open /dev/fpgagpu0 and allocate guarded
unaligned host buffers. A parent-controlled readiness/start handshake
releases both workers to issue DMA_TRANSFER ioctls. Cases cover H2C+H2C,
C2H+C2H and H2C+C2H (mixed direction alternates roles across rounds).
Short and larger cross-page payloads alternate. Each worker has a
different VRAM region (starting at 0x10000000 or 0x11000000), so UMD
allocator overlap cannot explain failures. The parent initializes VRAM
serially and verifies exact payloads and guards serially after both
workers succeed. The workers also verify host payloads and guards.

No simultaneous hardware execution is required by the test; a correct
driver may serialize requests. The handshake encourages overlapping
ioctl calls but does not prove actual kernel/hardware overlap. Passing
does not prove race freedom. A worker watchdog detects some hangs but
cannot recover a stuck kernel or safely stop in-flight DMA; parent-side
serial ioctls are not covered by that watchdog. On any reported failure
the harness stops submitting further requests. Preserve logs and recover
the test machine before retrying. No UMD, compute scheduling, device
isolation, or runtime PM validation is implied.

## 運作模式

- **[Data Path]** User space 透過 `mmap()` 向驅動程式請求記憶體映射，驅動分配一塊 DMA Buffer 並直接映射給 User space
- **[Data Path]** User space 將要運算的資料直接寫入該映射位址
- **[Control Path]** 驅動程式在記憶體中維護 Ring Buffer，並將其實體位址告知 GPU 硬體
- **[Control Path]** User space 透過 `ioctl` 將運算指令寫入 Ring Buffer
- **[Control Path]** 驅動程式更新 Ring Buffer 的 Tail Pointer，並寫入 GPU 的 Doorbell 暫存器通知硬體
- **[Hardware]** GPU 的 Command Processor 讀取 Ring Buffer 裡的指令
- **[Hardware]** GPU 根據指令，透過 PCIe DMA 直接讀取 Data Buffer 進行運算，並將結果直接寫回 Data Buffer
- **[Hardware]** GPU 運算完畢，發出硬體中斷 (IRQ / MSI-X)
- **[Synchronization]** Kernel Driver 攔截中斷，喚醒在 Wait Queue 中等待的 User space 執行緒
- **[Result]** User space 被喚醒後從 mmap 的位址讀取運算結果

## Unified Virtual Memory with Zero-Copy Direct DMA via XDMA Scatter-Gather Descriptors

Originally, a fixed DMA buffer was allocated at probe time and mapped to user space via `mmap`. 
Now, the driver dynamically binds and pins user-space virtual memory on demand (`ioctl`) without pre-allocating contiguous physical RAM during probe:

- On probe: Allocates a 64KB coherent DMA buffer (`dev->desc_ring`) to hold up to 8192 XDMA Descriptors, and a 64KB array (`pinned_pages`) to hold `struct page *` pointers (supporting up to 32MB payload limit).
- On ioctl: Dynamically pins user-space pages based on `payload_size` using `get_user_pages_fast()`. Then establishes DMA mappings using `dma_map_sg()` (transparently supporting both IOMMU and Non-IOMMU hosts).
- XDMA Descriptor Chain: Converts the mapped scatterlist (`dev->sgl`) into an XDMA Hardware Descriptor Chain in `dev->desc_ring`, linking non-contiguous physical pages via `next_desc` pointers. The driver submits the first Descriptor's DMA address to the FPGA XDMA IP via MMIO, allowing XDMA to automatically traverse and stream all payload pages.

## 核心架構與功能 (Core Features & Architecture)

- **Basic Scaffolding & Char Device**: 完成 LKM 註冊、`open`/`release` 機制與基礎 Context 隔離。
- **IOCTL Command Submission & Doorbell**: 實作基礎指令協定，透過 `ioctl` (`copy_from_user`) 傳遞任務，完成單一 Ring Buffer 邏輯與 Doorbell 觸發。
- **Multi-Context Isolation & Scheduling**: 實作私有 Ring Buffer 與 Lock-free SPSC，並導入 Virtual Hardware Scheduler 處理多 Context 排程。
- **Zero-Copy MMAP & Virtual Bus**: 將記憶體存取升級為 `mmap`。實作純軟體 Memory Mapping，並嘗試註冊虛擬 Platform Device 以支援正規 DMA API 。
- **Hardware Simulation & Benchmarking**: 整合 Workqueue 模擬非同步運算，利用 Wait Queue 模擬中斷喚醒，並撰寫 User Space Benchmark 收集效能數據。

## build, install and check

```bash
make clean
make

# global queue + spin_lock vs private queue per context
sudo rmmod fpgagpu_core
sudo insmod driver/fpgagpu_core.ko queue_mode=0
sudo ./tests/test_ioctl

sudo rmmod fpgagpu_core
sudo insmod driver/fpgagpu_core.ko queue_mode=1
sudo ./tests/test_ioctl

# test working queue & interrupt
sudo rmmod fpgagpu_core
sudo insmod driver/fpgagpu_core.ko queue_mode=1
sudo ./tests/test_interrupt
```

## 

```bash
user@testbench:~/workspace/fpga-gpu-driver$ sudo lspci -vvv -nn -s 00:01.0
00:01.0 PCI bridge [0604]: Intel Corporation Device [8086:4c01] (rev 01) (prog-if 00 [Normal decode])
        Subsystem: ASUSTeK Computer Inc. Device [1043:8694]
        Control: I/O+ Mem+ BusMaster+ SpecCycle- MemWINV- VGASnoop- ParErr- Stepping- SERR- FastB2B- DisINTx+
        Status: Cap+ 66MHz- UDF- FastB2B- ParErr- DEVSEL=fast >TAbort- <TAbort- <MAbort+ >SERR- <PERR- INTx-
        Latency: 0, Cache Line Size: 64 bytes
        Interrupt: pin ? routed to IRQ 121
        IOMMU group: 1
        Bus: primary=00, secondary=01, subordinate=01, sec-latency=0
        I/O behind bridge: f000-0fff [disabled] [16-bit]
        Memory behind bridge: a0a00000-a0bfffff [size=2M] [32-bit]
        Prefetchable memory behind bridge: 00000000fff00000-00000000000fffff [disabled] [64-bit]
        Secondary status: 66MHz- FastB2B- ParErr- DEVSEL=fast >TAbort- <TAbort- <MAbort- <SERR- <PERR-
        BridgeCtl: Parity- SERR+ NoISA- VGA- VGA16+ MAbort- >Reset- FastB2B-
                PriDiscTmr- SecDiscTmr- DiscTmrStat- DiscTmrSERREn-
        Capabilities: [40] Express (v2) Root Port (Slot+), MSI 00
                DevCap: MaxPayload 256 bytes, PhantFunc 0
                        ExtTag- RBE+
                DevCtl: CorrErr+ NonFatalErr+ FatalErr+ UnsupReq+
                        RlxdOrd- ExtTag- PhantFunc- AuxPwr- NoSnoop-
                        MaxPayload 256 bytes, MaxReadReq 128 bytes
                DevSta: CorrErr- NonFatalErr- FatalErr- UnsupReq- AuxPwr+ TransPend-
                LnkCap: Port #2, Speed 16GT/s, Width x16, ASPM not supported
                        ClockPM- Surprise- LLActRep+ BwNot+ ASPMOptComp+
                LnkCtl: ASPM Disabled; RCB 64 bytes, Disabled- CommClk+
                        ExtSynch- ClockPM- AutWidDis- BWInt- AutBWInt-
                LnkSta: Speed 5GT/s, Width x1
                        TrErr- Train- SlotClk+ DLActive+ BWMgmt+ ABWMgmt-
                SltCap: AttnBtn- PwrCtrl- MRL- AttnInd- PwrInd- HotPlug- Surprise-
                        Slot #1, PowerLimit 75W; Interlock- NoCompl+
                SltCtl: Enable: AttnBtn- PwrFlt- MRL- PresDet- CmdCplt- HPIrq- LinkChg-
                        Control: AttnInd Unknown, PwrInd Unknown, Power- Interlock-
                SltSta: Status: AttnBtn- PowerFlt- MRL- CmdCplt- PresDet+ Interlock-
                        Changed: MRL- PresDet- LinkState-
                RootCap: CRSVisible-
                RootCtl: ErrCorrectable- ErrNon-Fatal- ErrFatal- PMEIntEna- CRSVisible-
                RootSta: PME ReqID 0000, PMEStatus- PMEPending-
                DevCap2: Completion Timeout: Range ABC, TimeoutDis+ NROPrPrP- LTR+
                         10BitTagComp- 10BitTagReq- OBFF Via WAKE#, ExtFmt- EETLPPrefix-
                         EmergencyPowerReduction Not Supported, EmergencyPowerReductionInit-
                         FRS- LN System CLS Not Supported, TPHComp- ExtTPHComp- ARIFwd+
                         AtomicOpsCap: Routing- 32bit- 64bit- 128bitCAS-
                DevCtl2: Completion Timeout: 50us to 50ms, TimeoutDis- LTR+ 10BitTagReq- OBFF Disabled, ARIFwd-
                         AtomicOpsCtl: ReqEn+ EgressBlck+
                LnkCap2: Supported Link Speeds: 2.5-16GT/s, Crosslink- Retimer+ 2Retimers+ DRS-
                LnkCtl2: Target Link Speed: 5GT/s, EnterCompliance- SpeedDis-
                         Transmit Margin: Normal Operating Range, EnterModifiedCompliance- ComplianceSOS-
                         Compliance Preset/De-emphasis: -6dB de-emphasis, 0dB preshoot
                LnkSta2: Current De-emphasis Level: -6dB, EqualizationComplete- EqualizationPhase1-
                         EqualizationPhase2- EqualizationPhase3- LinkEqualizationRequest-
                         Retimer- 2Retimers- CrosslinkRes: unsupported
        Capabilities: [80] MSI: Enable+ Count=1/1 Maskable- 64bit-
                Address: fee001f8  Data: 0000
        Capabilities: [90] Subsystem: ASUSTeK Computer Inc. Device [1043:8694]
        Capabilities: [a0] Power Management version 3
                Flags: PMEClk- DSI- D1- D2- AuxCurrent=0mA PME(D0+,D1-,D2-,D3hot+,D3cold+)
                Status: D0 NoSoftRst- PME-Enable- DSel=0 DScale=0 PME-
        Capabilities: [100 v1] Advanced Error Reporting
                UESta:  DLP- SDES- TLP- FCP- CmpltTO- CmpltAbrt- UnxCmplt- RxOF- MalfTLP- ECRC- UnsupReq- ACSViol-
                UEMsk:  DLP- SDES- TLP- FCP- CmpltTO- CmpltAbrt- UnxCmplt+ RxOF- MalfTLP- ECRC- UnsupReq- ACSViol-
                UESvrt: DLP+ SDES- TLP- FCP- CmpltTO- CmpltAbrt- UnxCmplt- RxOF+ MalfTLP+ ECRC- UnsupReq- ACSViol-
                CESta:  RxErr- BadTLP- BadDLLP- Rollover- Timeout- AdvNonFatalErr-
                CEMsk:  RxErr- BadTLP- BadDLLP- Rollover- Timeout- AdvNonFatalErr+
                AERCap: First Error Pointer: 00, ECRCGenCap- ECRCGenEn- ECRCChkCap- ECRCChkEn-
                        MultHdrRecCap- MultHdrRecEn- TLPPfxPres- HdrLogCap-
                HeaderLog: 00000000 00000000 00000000 00000000
                RootCmd: CERptEn+ NFERptEn+ FERptEn+
                RootSta: CERcvd- MultCERcvd- UERcvd- MultUERcvd-
                         FirstFatal- NonFatalMsg- FatalMsg- IntMsg 0
                ErrorSrc: ERR_COR: 0000 ERR_FATAL/NONFATAL: 0000
        Capabilities: [220 v1] Access Control Services
                ACSCap: SrcValid+ TransBlk+ ReqRedir+ CmpltRedir+ UpstreamFwd+ EgressCtrl- DirectTrans-
                ACSCtl: SrcValid+ TransBlk- ReqRedir+ CmpltRedir+ UpstreamFwd+ EgressCtrl- DirectTrans-
        Capabilities: [150 v1] Precision Time Measurement
                PTMCap: Requester:- Responder:+ Root:+
                PTMClockGranularity: 4ns
                PTMControl: Enabled:+ RootSelected:+
                PTMEffectiveGranularity: Unknown
        Capabilities: [280 v1] Virtual Channel
                Caps:   LPEVC=0 RefClk=100ns PATEntryBits=1
                Arb:    Fixed- WRR32- WRR64- WRR128-
                Ctrl:   ArbSelect=Fixed
                Status: InProgress-
                VC0:    Caps:   PATOffset=00 MaxTimeSlots=1 RejSnoopTrans-
                        Arb:    Fixed- WRR32- WRR64- WRR128- TWRR128- WRR256-
                        Ctrl:   Enable+ ID=0 ArbSelect=Fixed TC/VC=ff
                        Status: NegoPending- InProgress-
        Capabilities: [a00 v1] Downstream Port Containment
                DpcCap: INT Msg #0, RPExt+ PoisonedTLP+ SwTrigger+ RP PIO Log 4, DL_ActiveErr+
                DpcCtl: Trigger:1 Cmpl- INT+ ErrCor- PoisonedTLP- SwTrigger- DL_ActiveErr-
                DpcSta: Trigger- Reason:00 INT- RPBusy- TriggerExt:00 RP PIO ErrPtr:1f
                Source: 0000
        Capabilities: [a30 v1] Secondary PCI Express
                LnkCtl3: LnkEquIntrruptEn- PerformEqu-
                LaneErrStat: 0
        Capabilities: [a90 v1] Data Link Feature <?>
        Capabilities: [a9c v1] Physical Layer 16.0 GT/s <?>
        Capabilities: [edc v1] Lane Margining at the Receiver <?>
        Kernel driver in use: pcieport

```

XDMA can expose one or two channels per direction. The driver detects register
identifiers, preserves per-context FIFO affinity and reports individual engine
activity through `dma_channels`. See [DMA matrix and memory metrics](tests/DMA_MATRIX.md)
for the `dma_channel_limit=1/2` control and utilization definitions.
