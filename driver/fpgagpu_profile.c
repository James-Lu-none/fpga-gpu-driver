#include "../include/kmd/fpgagpu_profile.h"
#include <linux/log2.h>
#include <linux/vmalloc.h>

/* Log2 histograms bound memory; exported percentiles are upper bounds, not exact. */
void fpgagpu_histogram_add(struct fpgagpu_histogram *hist, u64 ns)
{
	s64 old = atomic64_read(&hist->max_ns);

	atomic64_inc(&hist->count);
	atomic64_add(ns, &hist->total_ns);
	atomic64_inc(&hist->buckets[fls64(ns)]);
	while (ns > old && !atomic64_try_cmpxchg(&hist->max_ns, &old, ns))
		;
}

u64 fpgagpu_histogram_percentile(struct fpgagpu_histogram *hist, unsigned int pct)
{
	u64 target = DIV_ROUND_UP_ULL((u64)atomic64_read(&hist->count) * pct, 100);
	u64 count = 0;
	unsigned int i;

	if (!target)
		return 0;
	for (i = 0; i < FPGAGPU_PROFILE_BUCKETS; ++i) {
		count += atomic64_read(&hist->buckets[i]);
		if (count >= target)
			return i == 64 ? U64_MAX : (1ULL << i) - 1;
	}
	return U64_MAX;
}

int fpgagpu_profile_init(struct fpgagpu_dev *dev)
{
	struct fpgagpu_profile *p = kvzalloc(sizeof(*p), GFP_KERNEL);
	unsigned int i;

	if (!p)
		return -ENOMEM;
	raw_spin_lock_init(&p->pending_lock);
	p->addresses[0] = &dev->dma_queue_lock;
	p->addresses[1] = &dev->io_sem;
	for (i = 0; i < 2; ++i) {
		p->addresses[2 + i] = &dev->dma[i].lock;
		p->addresses[4 + i] = &dev->dma[i].irq_lock;
		p->addresses[6 + i] = &dev->dma[i].pending_lock;
	}
	dev->profile = p;
	return 0;
}

void fpgagpu_profile_free(struct fpgagpu_dev *dev)
{
	kvfree(dev->profile);
}
