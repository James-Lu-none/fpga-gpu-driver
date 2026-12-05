/* Diagnostic-only stable kprobe target. No pointer/address is exported. */
#include <linux/module.h>
#include <linux/atomic.h>
#include "fpgagpu_dispatch_trace.h"

static bool dma_dispatch_trace;
module_param(dma_dispatch_trace, bool, 0644);
MODULE_PARM_DESC(dma_dispatch_trace, "Enable diagnostic DMA dispatch correlation IDs");

static atomic64_t dispatch_sequence = ATOMIC64_INIT(0);

u64 fpgagpu_dispatch_new_id(void)
{
    return READ_ONCE(dma_dispatch_trace) ? atomic64_inc_return(&dispatch_sequence) : 0;
}

/* Separate translation unit, noinline, and an asm input barrier retain ABI args. */
noinline void fpgagpu_dispatch_mark(unsigned int stage, unsigned int engine, u64 id)
{
    asm volatile("" : : "r"(stage), "r"(engine), "r"(id) : "memory");
}
