#ifndef _FPGAGPU_CORE_H
#define _FPGAGPU_CORE_H

#include <linux/module.h>
#include <linux/cdev.h>
#include <linux/fs.h>
#include <linux/platform_device.h>
#include <linux/dma-mapping.h>
#include <linux/workqueue.h>
#include <linux/wait.h>
#include <linux/list.h>
#include <linux/spinlock.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <linux/mm.h>
#include <linux/delay.h>
#include <linux/pci.h>
#include <linux/scatterlist.h>
#include <linux/build_bug.h>
#include <linux/stddef.h>
#include <linux/rwsem.h>
#include <linux/completion.h>
#include "../uapi/fpgagpu_ioctl.h"
#include "fpgagpu_dma_topology.h"

#define FPGAGPU_VRAM_TOTAL_SIZE       (1024ULL * 1024ULL * 1024ULL) /* 1 GiB DDR3 */
#define FPGAGPU_KERNEL_STAGING_OFFSET 0x00010000 /* BAR0 BRAM kernel staging (16 KiB) */
#define FPGAGPU_RING_OFFSET           0x00018000 /* BAR0 BRAM ring (32 KiB) */
#define FPGAGPU_CP_IRQ_OFFSET         0x00020000 /* Host-to-PicoRV32 command IRQ */
/* The 32 KiB window includes a 64-byte header and 511 64-byte commands.
 * One command slot stays empty to distinguish a full ring from an empty one.
 */
#define QUEUE_SIZE                    511

/*
 * XDMA Hardware Engine Control Registers (Mapped to BAR1)
 */
#define XDMA_H2C_CHAN0_CTRL   0x0004 /* H2C channel 0 control (bit 0: run) */
#define XDMA_H2C_CHAN0_STATUS 0x0040 /* H2C channel 0 status (bit 0: busy) */
#define XDMA_H2C_CHAN0_SG_LO  0x4080 /* First descriptor address, low 32 bits */
#define XDMA_H2C_CHAN0_SG_HI  0x4084 /* First descriptor address, high 32 bits */
#define XDMA_H2C_CHAN0_SG_ADJ 0x4088 /* Adjacent descriptors */

#define XDMA_C2H_CHAN0_CTRL   0x1004 /* C2H channel 0 control (bit 0: run) */
#define XDMA_C2H_CHAN0_STATUS 0x1040 /* C2H channel 0 status (bit 0: busy) */
#define XDMA_C2H_CHAN0_SG_LO  0x5080 /* First descriptor address, low 32 bits */
#define XDMA_C2H_CHAN0_SG_HI  0x5084 /* First descriptor address, high 32 bits */
#define XDMA_C2H_CHAN0_SG_ADJ 0x5088 /* Adjacent descriptors */

/*
 * Hardware Dispatch Packet Structure (64-byte aligned)
 * Host CPU / Driver -> PCIe BAR0 Write -> PicoRV32 Command Processor
 */
struct fpgagpu_dispatch_packet {
    u32 magic;         /* 0x4F434C31 ("OCL1") */
    u32 opcode;        /* 0x01: Launch, 0x10: Load Kernel */
    u32 grid_dim_x;    /* Grid Dimension X */
    u32 grid_dim_y;    /* Grid Dimension Y */
    u32 block_dim_x;   /* Block Dimension X (Workgroup size X) */
    u32 block_dim_y;   /* Block Dimension Y (Workgroup size Y) */
    u64 src_dma_addr;  /* Kernarg Base Address / Source DMA Address */
    u64 dst_dma_addr;  /* Destination Address */
    u32 num_elements;  /* Vector Element Count or Instruction Count */
    u32 task_id;       /* Monotonic task id */
    u32 kernel_entry;  /* Entry PC in I-RAM (default 0) */
    u32 reserved[3];   /* Padding to 64 bytes */
} __packed __aligned(64);

#define cuda_task_descriptor fpgagpu_dispatch_packet

/*
 * Firmware command ring in FPGA BRAM, not a queue of host DMA requests.
 * Host producers serialize with dev->global_lock; firmware advances head.
 */
struct fpgagpu_ring_buffer {
    u32 head; /* Updated by PicoRV32 (Consumer) */
    u32 tail; /* Updated by CPU Host (Producer) */
    u32 reserved[14];  /* 56 bytes padding to align cmds to 64 bytes */
    struct fpgagpu_dispatch_packet cmds[QUEUE_SIZE];
};

/*
 * static_assert() checks at build time, before the driver can run.
 * offsetof(type, member) is the member's byte offset within a structure.
 * These checks keep the host and firmware views of BRAM identical.
 */
static_assert(sizeof(struct fpgagpu_dispatch_packet) == 64);
static_assert(offsetof(struct fpgagpu_ring_buffer, cmds) == 64);
static_assert(sizeof(struct fpgagpu_ring_buffer) == FPGAGPU_CP_IRQ_OFFSET - FPGAGPU_RING_OFFSET);

#define fpgagpu_ring_buffer fpgagpu_ring_buffer

extern int queue_mode;

/*
 * One context per independent open(), shared by dup()/inherited file handles.
 * It is a software session, not a private copy of registers or VRAM.
 * The per-context ring/wait/irq fields are not used by shared queue mode.
 */
struct fpgagpu_context {
    struct fpgagpu_dev *dev;
    unsigned int dma_engine[2]; /* fixed direction affinity preserves per-context FIFO */
    /* Async result ownership; device dma_queue_lock protects these fields. */
    struct list_head dma_requests;
    unsigned int dma_request_count;
    u64 dma_reserved_bytes;
    bool dma_closing;
    struct fpgagpu_ring_buffer *ring;
    wait_queue_head_t wait_q;
    int irq_fired;
    struct list_head list_node;
};

#define fpgagpu_context fpgagpu_context

/*
 * One hardware descriptor describes one mapped DMA segment.
 * __le32/__le64 mean little-endian fields; use cpu_to_le*() when filling them.
 * __packed prevents compiler-added padding; allocation supplies alignment.
 */
struct xdma_desc {
    __le32 control;      /* Magic and descriptor control bits */
    __le32 bytes;
    __le64 src_addr;
    __le64 dst_addr;
    __le64 next_desc;
} __packed;

#define XDMA_DESC_MAGIC 0xAD4B0000
#define XDMA_DESC_STOP  (1u << 0)
static_assert(sizeof(struct xdma_desc) == 32);

/* Forward declaration: this header needs a pointer, not the private layout. */
struct fpgagpu_dma_request;
struct fpgagpu_profile;

/*
 * One object per physical channel, shared by all contexts.
 * lock: one caller owns the engine from programming through confirmed stop.
 * irq_lock: short sections sharing active/request status with the IRQ handler.
 * active is the hardware request. pending_list holds prepared async jobs only.
 */
struct fpgagpu_dma_engine {
    bool present;
    struct mutex lock;
    spinlock_t irq_lock;
    struct fpgagpu_dma_request *active;
    bool faulted;
    struct fpgagpu_dma_request *quarantined; /* retained if stop cannot be proven */
    struct fpgagpu_dev *dev;
    spinlock_t pending_lock;
    struct list_head pending_list;
    struct work_struct work;
    atomic64_t irqs;
    atomic64_t done;
    atomic64_t timeouts;
    atomic64_t errors;
    atomic64_t drain_failures;
};

/* One object per PCIe device, allocated in probe and shared by all sessions. */
struct fpgagpu_dev {
    int minor;
    struct cdev cdev;
    struct device chardev; /* owns this object's lifetime, including open fds */
    struct pci_dev *pci_dev;
    void __iomem *csr_base;  /* BAR0: BRAM and GPU control registers */
    void __iomem *dma_base;  /* BAR1: XDMA configuration and status */
    int irq;                /* Linux IRQ number */
    bool frequency_supported, frequency_failed, frequency_waiting;
    struct mutex frequency_lock;
    spinlock_t frequency_irq_lock;
    struct completion frequency_finished;
    u32 frequency_expected;
    atomic64_t frequency_wakeups;

    struct fpgagpu_ring_buffer *ring; /* firmware ring in BRAM */
    spinlock_t global_lock;          /* serialize firmware ring producers */
    struct rw_semaphore io_sem;      /* readers: file operations; writer: remove */
    bool disconnected;
    struct fpgagpu_dma_engine dma[FPGAGPU_DMA_MAX_ENGINES]; /* H2C0,C2H0,H2C1,C2H1 */
    unsigned int dma_usable_channels[2];
    atomic_t next_dma_context;
    unsigned int dma_hw_channels[2]; /* discovered, not inferred from PCI device ID */
    u32 dma_irq_mask;
    atomic64_t live_dma_requests;
    /* Short metadata lock; never held across pinning, MMIO, waiting or usercopy. */
    struct mutex dma_queue_lock;
    struct workqueue_struct *dma_wq;
    unsigned int async_jobs;
    u64 async_reserved_bytes;
    unsigned int profile_features; /* selectable while profiling is stopped */
    bool profile_enabled; /* opt-in; no timestamps or PMON reads when disabled */
    struct fpgagpu_profile *profile;

    struct list_head ctx_list; /* open sessions, not queued DMA requests */
    spinlock_t ctx_lock;

    wait_queue_head_t wait_q;
    int irq_fired;

};

#define fpgagpu_dev fpgagpu_dev
#define MAX_FPGAGPU_DEVICES 4
#define MAX_fpgagpu_DEVICES MAX_FPGAGPU_DEVICES

extern struct class *g_fpgagpu_class;
#define g_fpgagpu_class g_fpgagpu_class

long fpgagpu_ioctl(struct file *file, unsigned int cmd, unsigned long arg);
int fpgagpu_dma_transfer(struct fpgagpu_context *ctx, const struct fpgagpu_dma_param *dma_param,
                         u64 entered_ns);
int fpgagpu_dma_prepare(struct fpgagpu_context *ctx,
                       const struct fpgagpu_dma_param *param, bool longterm, u64 entered_ns,
                       struct fpgagpu_dma_request **result);
int fpgagpu_dma_execute(struct fpgagpu_dev *dev, struct fpgagpu_dma_request *req);
void fpgagpu_dma_release(struct fpgagpu_dma_request *req);
int fpgagpu_dma_queue_init(struct fpgagpu_dev *dev);
void fpgagpu_dma_queue_shutdown(struct fpgagpu_dev *dev);
void fpgagpu_dma_context_init(struct fpgagpu_context *ctx);
void fpgagpu_dma_context_close(struct fpgagpu_context *ctx);
int fpgagpu_dma_submit(struct fpgagpu_context *ctx, void __user *arg, u64 entered_ns);
int fpgagpu_dma_wait(struct fpgagpu_context *ctx, void __user *arg);
int fpgagpu_dma_init(struct fpgagpu_dev *dev);
void fpgagpu_dma_shutdown(struct fpgagpu_dev *dev);
void fpgagpu_dma_irq(struct fpgagpu_dev *dev, u32 sources);
void fpgagpu_irq_enable(struct fpgagpu_dev *dev);
void fpgagpu_irq_disable(struct fpgagpu_dev *dev);
int fpgagpu_mmap(struct file *file, struct vm_area_struct *vma);
void fpgagpu_hw_work_func(struct work_struct *work);
irqreturn_t fpgagpu_irq_handler(int irq, void *dev_id);

#define fpgagpu_ioctl fpgagpu_ioctl
#define fpgagpu_mmap fpgagpu_mmap
#define fpgagpu_hw_work_func fpgagpu_hw_work_func
#define fpgagpu_irq_handler fpgagpu_irq_handler

#define fpgagpu_KERNEL_STAGING_OFFSET FPGAGPU_KERNEL_STAGING_OFFSET
#define fpgagpu_RING_OFFSET           FPGAGPU_RING_OFFSET

#endif /* _FPGAGPU_CORE_H */
