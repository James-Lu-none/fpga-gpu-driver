#ifndef FPGAGPU_DISPATCH_TRACE_H
#define FPGAGPU_DISPATCH_TRACE_H
#include <linux/types.h>

enum fpgagpu_dispatch_stage {
    DISPATCH_PREPARE_BEGIN = 1, DISPATCH_PREPARED,
    DISPATCH_ENQUEUE, DISPATCH_DEQUEUE,
    DISPATCH_LOCK_BEGIN, DISPATCH_LOCK_ACQUIRED,
    DISPATCH_IRQ_SIGNAL, DISPATCH_MMIO_START, DISPATCH_WAIT_RETURN,
    DISPATCH_UNLOCK_BEGIN, DISPATCH_RELEASE_BEGIN, DISPATCH_RELEASE_END,
    DISPATCH_PUBLISH
};

struct fpgagpu_dma_request;
u64 fpgagpu_dispatch_new_id(void);
void fpgagpu_dispatch_mark(unsigned int stage, unsigned int engine, u64 id);
u64 fpgagpu_dispatch_request(unsigned int stage, struct fpgagpu_dma_request *req);
static inline void fpgagpu_dispatch_emit(unsigned int stage, unsigned int engine, u64 id)
{
    if (id)
        fpgagpu_dispatch_mark(stage, engine, id);
}
#endif
