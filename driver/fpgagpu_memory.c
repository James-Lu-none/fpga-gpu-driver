#include "../include/kmd/fpgagpu_profile.h"

static void memory_adjust(struct fpgagpu_profile *p, unsigned int metric, s64 delta)
{
	struct fpgagpu_memory_counter *m = &p->memory[metric];
	s64 live = atomic64_add_return(delta, &m->live);
	s64 peak = atomic64_read(&m->peak);

	if (live < 0)
		atomic64_inc(&p->memory_invalid);
	while (live > peak && !atomic64_try_cmpxchg(&m->peak, &peak, live))
		;
}

/* Callers retain an epoch-local flag so teardown remains accounted after remove. */
void fpgagpu_memory_change(struct fpgagpu_dev *dev, unsigned int metric, s64 delta)
{
	memory_adjust(dev->profile, metric, delta);
	if (metric <= MEM_DESCRIPTORS)
		memory_adjust(dev->profile, MEM_KERNEL_TOTAL, delta);
}

bool fpgagpu_memory_busy(struct fpgagpu_dev *dev)
{
	unsigned int i;

	for (i = 0; i < FPGAGPU_MEMORY_METRICS; ++i)
		if (atomic64_read(&dev->profile->memory[i].live))
			return true;
	return false;
}

ssize_t fpgagpu_memory_show(struct fpgagpu_dev *dev, char *buf)
{
	static const char * const names[] = {
		"request_bytes", "job_bytes", "page_vector_bytes", "sg_entry_bytes",
		"descriptor_bytes", "kernel_accounted_bytes", "pinned_page_ref_bytes",
		"dma_mapped_bytes", "async_reserved_bytes", "pending_requests", "completed_results",
	};
	struct fpgagpu_profile *p = dev->profile;
	struct fpgagpu_context *ctx;
	unsigned int contexts = 0, i;
	int n;

	down_read(&dev->io_sem);
	spin_lock(&dev->ctx_lock);
	list_for_each_entry(ctx, &dev->ctx_list, list_node)
		contexts++;
	spin_unlock(&dev->ctx_lock);
	n = sysfs_emit(buf, "features=%u invalid=%lld device_bytes=%zu context_bytes=%zu contexts=%u profiler_bytes=%zu page_size=%lu\n",
		dev->profile_features, atomic64_read(&p->memory_invalid), sizeof(*dev),
		sizeof(*ctx), contexts, sizeof(*p), PAGE_SIZE);
	for (i = 0; i < ARRAY_SIZE(names); ++i)
		n += sysfs_emit_at(buf, n, "memory=%s current=%lld peak=%lld\n", names[i],
			atomic64_read(&p->memory[i].live), atomic64_read(&p->memory[i].peak));
	up_read(&dev->io_sem);
	return n;
}
