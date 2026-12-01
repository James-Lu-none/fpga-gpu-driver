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

#define FPGAGPU_VRAM_TOTAL_SIZE       (1024ULL * 1024ULL * 1024ULL) // 1GB DDR3
#define FPGAGPU_KERNEL_STAGING_OFFSET 0x00010000 // BAR0 BRAM Staging Buffer for Dynamic Kernels (16KB)
#define FPGAGPU_RING_OFFSET           0x00018000 // Direct BAR0 BRAM Ring Buffer Offset (32KB)
#define FPGAGPU_CP_IRQ_OFFSET         0x00020000 // Host-to-PicoRV32 command IRQ register
/* The 32 KiB window includes a 64-byte header and 511 64-byte commands.
 * One command slot stays empty to distinguish a full ring from an empty one.
 */
#define QUEUE_SIZE                    511

/*
 * XDMA Hardware Engine Control Registers (Mapped to BAR1)
 */
#define XDMA_H2C_CHAN0_CTRL   0x0004 // H2C Channel 0 Control Register (Write 1 to Run)
#define XDMA_H2C_CHAN0_STATUS 0x0040 // H2C Channel 0 Status Register (Bit 0: Busy)
#define XDMA_H2C_CHAN0_SG_LO  0x4080 // H2C Channel 0 SGDMA First Descriptor Address Low
#define XDMA_H2C_CHAN0_SG_HI  0x4084 // H2C Channel 0 SGDMA First Descriptor Address High
#define XDMA_H2C_CHAN0_SG_ADJ 0x4088 // H2C Channel 0 SGDMA Adjacent Descriptors

#define XDMA_C2H_CHAN0_CTRL   0x1004 // C2H Channel 0 Control Register (Write 1 to Run)
#define XDMA_C2H_CHAN0_STATUS 0x1040 // C2H Channel 0 Status Register (Bit 0: Busy)
#define XDMA_C2H_CHAN0_SG_LO  0x5080 // C2H Channel 0 SGDMA First Descriptor Address Low
#define XDMA_C2H_CHAN0_SG_HI  0x5084 // C2H Channel 0 SGDMA First Descriptor Address High
#define XDMA_C2H_CHAN0_SG_ADJ 0x5088 // C2H Channel 0 SGDMA Adjacent Descriptors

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
 * Lock-Free Ring Buffer (Mapped directly into FPGA BRAM via BAR0)
 */
struct fpgagpu_ring_buffer {
    u32 head; /* Updated by PicoRV32 (Consumer) */
    u32 tail; /* Updated by CPU Host (Producer) */
    u32 reserved[14];  /* 56 bytes padding to align cmds to 64 bytes */
    struct fpgagpu_dispatch_packet cmds[QUEUE_SIZE];
};

/* These layouts are shared with the command-processor firmware. */
static_assert(sizeof(struct fpgagpu_dispatch_packet) == 64);
static_assert(offsetof(struct fpgagpu_ring_buffer, cmds) == 64);
static_assert(sizeof(struct fpgagpu_ring_buffer) == FPGAGPU_CP_IRQ_OFFSET - FPGAGPU_RING_OFFSET);

#define fpgagpu_ring_buffer fpgagpu_ring_buffer

extern int queue_mode;

struct fpgagpu_context {
    struct fpgagpu_dev *dev;
    struct fpgagpu_ring_buffer *ring;
    wait_queue_head_t wait_q;
    int irq_fired;
    struct list_head list_node;
};

#define fpgagpu_context fpgagpu_context

/*
 * XDMA Hardware Descriptor Format (32-byte aligned)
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

struct fpgagpu_dma_request;

/* One owner per physical engine, from programming through confirmed stop. */
struct fpgagpu_dma_engine {
    struct mutex lock;
    spinlock_t irq_lock;
    struct fpgagpu_dma_request *active;
    bool faulted;
    struct fpgagpu_dma_request *quarantined;
    atomic64_t irqs;
    atomic64_t done;
    atomic64_t timeouts;
    atomic64_t errors;
    atomic64_t drain_failures;
};

struct fpgagpu_dev {
    int minor;
    struct cdev cdev;
    struct device chardev; /* owns this object's lifetime, including open fds */
    struct pci_dev *pci_dev;
    void __iomem *csr_base;  // Mapped PCIe BAR0 (AXI-Lite to BRAM & GPU Control Registers)
    void __iomem *dma_base;  // Mapped PCIe BAR1 (XDMA Config & Status Registers)
    int irq;                 // Allocated PCI IRQ

    struct fpgagpu_ring_buffer *ring; // Points to ring buffer in BRAM
    spinlock_t global_lock;           // Lock among multiple CPU producer threads
    struct rw_semaphore io_sem;      /* readers: file operations; writer: remove */
    bool disconnected;
    struct fpgagpu_dma_engine dma[2]; /* H2C and C2H channel 0 */
    atomic64_t live_dma_requests;

    struct list_head ctx_list;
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
int fpgagpu_dma_transfer(struct fpgagpu_dev *dev, const struct fpgagpu_dma_param *dma_param);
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
