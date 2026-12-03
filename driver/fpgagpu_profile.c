#include "../include/kmd/fpgagpu_profile.h"
#include <linux/log2.h>
#include <linux/vmalloc.h>

static unsigned long profile_clock_hz = 125000000;
module_param(profile_clock_hz, ulong, 0444);
MODULE_PARM_DESC(profile_clock_hz, "XDMA AXI clock Hz; AX7A200B XCI axisten_freq=125 MHz");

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
	for (i = 0; i < FPGAGPU_DMA_MAX_ENGINES; ++i) {
		p->addresses[2 + i] = &dev->dma[i].lock;
		p->addresses[2 + FPGAGPU_DMA_MAX_ENGINES + i] = &dev->dma[i].irq_lock;
		p->addresses[2 + 2 * FPGAGPU_DMA_MAX_ENGINES + i] = &dev->dma[i].pending_lock;
	}
	dev->profile = p;
	dev->profile_features = FPGAGPU_PROFILE_ALL;
	return 0;
}

void fpgagpu_profile_free(struct fpgagpu_dev *dev)
{
	kvfree(dev->profile);
}

/* PG195: AUTO stops at the final STOP descriptor, independently of CPU wakeup. */
void fpgagpu_profile_pmon_start(void __iomem *base)
{
	iowrite32(BIT(2) | BIT(1) | BIT(0), base + 0xc0); /* RUN, CLEAR, AUTO */
}

void fpgagpu_profile_pmon_end(struct fpgagpu_dev *dev, unsigned int channel,
			     void __iomem *base, bool success)
{
	struct fpgagpu_profile *p = dev->profile;
	struct fpgagpu_channel_profile *physical = &p->channel[channel];
	u32 cycles_hi, cycles_lo, data_hi, data_lo;
	u64 cycles, beats;

	iowrite32(0, base + 0xc0);
	cycles_hi = ioread32(base + 0xc8);
	cycles_lo = ioread32(base + 0xc4);
	data_hi = ioread32(base + 0xd0);
	data_lo = ioread32(base + 0xcc);
	cycles = ((u64)(cycles_hi & GENMASK(9, 0)) << 32) | cycles_lo;
	beats = ((u64)(data_hi & GENMASK(9, 0)) << 32) | data_lo;
	atomic64_inc(&physical->count);
	channel %= 2;
	atomic64_inc(&p->transfers[channel]);
	if (!success || cycles_hi == U32_MAX || data_hi == U32_MAX ||
	    (cycles_hi & BIT(16)) || (data_hi & BIT(16)) || !cycles || !beats) {
		atomic64_inc(&physical->invalid);
		atomic64_inc(&p->invalid[channel]);
		return;
	}
	atomic64_add(cycles, &physical->cycles);
	atomic64_add(beats, &physical->beats);
	atomic64_add(cycles, &p->cycles[channel]);
	atomic64_add(beats, &p->data_beats[channel]);
}

void fpgagpu_profile_shutdown(struct fpgagpu_dev *dev)
{
	unsigned int i;

	if (!dev->profile)
		return;
	if (dev->profile_enabled)
		dev->profile->end_ns = ktime_get_ns();
	WRITE_ONCE(dev->profile_enabled, false);
	fpgagpu_profile_locks_stop(dev);
	for (i = 0; i < FPGAGPU_PROFILE_PENDING; ++i) {
		if ((unsigned long)dev->profile->pending[i].task > 1) {
			atomic64_inc(&dev->profile->lost);
			dev->profile->pending[i].task = NULL;
		}
	}
}

int fpgagpu_profile_features(struct fpgagpu_dev *dev, unsigned int features)
{
	int ret = 0;

	if (!features || (features & ~FPGAGPU_PROFILE_ALL))
		return -EINVAL;
	down_write(&dev->io_sem);
	if (dev->disconnected)
		ret = -ENODEV;
	else if (dev->profile_enabled || atomic64_read(&dev->live_dma_requests) || dev->async_jobs)
		ret = -EBUSY;
	else
		WRITE_ONCE(dev->profile_features, features);
	up_write(&dev->io_sem);
	return ret;
}

int fpgagpu_profile_control(struct fpgagpu_dev *dev, bool start)
{
	struct fpgagpu_profile *p = dev->profile;
	unsigned int i;
	int ret = 0;

	down_write(&dev->io_sem);
	if (dev->disconnected) {
		ret = -ENODEV;
		goto out;
	}
	if (atomic64_read(&dev->live_dma_requests) || dev->async_jobs) {
		ret = -EBUSY;
		goto out;
	}
	/* With no jobs left, only the workers' final empty-list check can remain. */
	flush_workqueue(dev->dma_wq);
	/* A reaper or a finishing worker may still hold the last job reference. */
	if (fpgagpu_memory_busy(dev)) {
		ret = -EBUSY;
		goto out;
	}
	if (start && (dev->profile_features & FPGAGPU_PROFILE_LOCKS_ON) &&
	    IS_ENABLED(CONFIG_PREEMPT_RT)) {
		ret = -EOPNOTSUPP; /* spinlock_t is sleepable on RT kernels. */
		goto out;
	}
	if (!start) {
		fpgagpu_profile_shutdown(dev);
		goto out;
	}
	if (dev->profile_enabled || !profile_clock_hz) {
		ret = -EINVAL;
		goto out;
	}
	/* No requests/probes are active; reset counters but retain lock addresses. */
	memset(p, 0, offsetof(struct fpgagpu_profile, addresses));
	for (i = 0; i < 2; ++i) {
		atomic64_set(&p->cycles[i], 0);
		atomic64_set(&p->data_beats[i], 0);
		atomic64_set(&p->transfers[i], 0);
		atomic64_set(&p->invalid[i], 0);
	}
	atomic64_set(&p->lost, 0);
	if (dev->profile_features & FPGAGPU_PROFILE_LOCKS_ON)
		ret = fpgagpu_profile_locks_start(dev);
	if (!ret) {
		p->start_ns = ktime_get_ns();
		p->end_ns = 0;
		WRITE_ONCE(dev->profile_enabled, true);
	}
out:
	up_write(&dev->io_sem);
	return ret;
}

ssize_t fpgagpu_profile_show(struct fpgagpu_dev *dev, char *buf)
{
	static const char * const locks[] = {"metadata", "io_sem", "engine_h2c",
		"engine_c2h", "irq_h2c", "irq_c2h", "pending_h2c", "pending_c2h"};
	static const char * const metrics[] = {"ioctl_wait_h2c", "ioctl_wait_c2h",
		"completion_wait_h2c", "completion_wait_c2h", "queue_h2c", "queue_c2h"};
	struct fpgagpu_profile *p = dev->profile;
	unsigned int i;
	u64 window;
	int n;

	down_read(&dev->io_sem);
	window = p->start_ns ? (p->end_ns ?: ktime_get_ns()) - p->start_ns : 0;
	n = sysfs_emit(buf, "enabled=%u features=%u clock_hz=%lu window_ns=%llu lost=%lld schedstats_config=%u spin_all_slowpaths=1\n",
		dev->profile_enabled, dev->profile_features, profile_clock_hz, window,
		atomic64_read(&p->lost), IS_ENABLED(CONFIG_SCHEDSTATS));
	for (i = 0; i < FPGAGPU_PROFILE_LOCKS; ++i) {
		struct fpgagpu_lock_profile *l = &p->locks[i];
		n += sysfs_emit_at(buf, n, "lock=%s n=%lld ns=%lld max=%lld spin=%lld sleep=%lld rq=%lld vcsw=%lld ivcsw=%lld fail=%lld\n",
			locks[i], atomic64_read(&l->wait.count), atomic64_read(&l->wait.total_ns),
			atomic64_read(&l->wait.max_ns), atomic64_read(&l->spin_ns),
			atomic64_read(&l->sleep_ns), atomic64_read(&l->runqueue_ns),
			atomic64_read(&l->voluntary), atomic64_read(&l->involuntary),
			atomic64_read(&l->failures));
	}
	for (i = 0; i < 6; ++i) {
		struct fpgagpu_histogram *h = &p->metric[i];
		n += sysfs_emit_at(buf, n, "metric=%s n=%lld ns=%lld max=%lld p50_hi=%llu p95_hi=%llu\n",
			metrics[i], atomic64_read(&h->count), atomic64_read(&h->total_ns),
			atomic64_read(&h->max_ns), fpgagpu_histogram_percentile(h, 50),
			fpgagpu_histogram_percentile(h, 95));
	}
	for (i = 0; i < 2; ++i)
		n += sysfs_emit_at(buf, n, "engine=%s channels=%u cycles=%lld beats=%lld n=%lld invalid=%lld\n",
			i ? "c2h" : "h2c", dev->dma_hw_channels[i], atomic64_read(&p->cycles[i]),
			atomic64_read(&p->data_beats[i]), atomic64_read(&p->transfers[i]),
			atomic64_read(&p->invalid[i]));
	up_read(&dev->io_sem);
	return n;
}

/* A separate sysfs file keeps the bounded snapshot below PAGE_SIZE. */
ssize_t fpgagpu_stages_show(struct fpgagpu_dev *dev, char *buf)
{
	static const char * const stages[] = {"prepare", "pin", "map", "descriptor",
		"engine_acquire", "engine_hold", "start_irq", "irq_resume", "retire", "release"};
	unsigned int i;
	int n = 0;

	down_read(&dev->io_sem);
	for (i = 6; i < FPGAGPU_PROFILE_METRICS; ++i) {
		struct fpgagpu_histogram *h = &dev->profile->metric[i];

		n += sysfs_emit_at(buf, n, "metric=%s_%s n=%lld ns=%lld max=%lld p50_hi=%llu p95_hi=%llu\n",
			stages[(i - 6) / 2], i % 2 ? "c2h" : "h2c", atomic64_read(&h->count),
			atomic64_read(&h->total_ns), atomic64_read(&h->max_ns),
			fpgagpu_histogram_percentile(h, 50), fpgagpu_histogram_percentile(h, 95));
	}
	up_read(&dev->io_sem);
	return n;
}

/* Per-channel evidence complements the stable direction-aggregate ABI. */
ssize_t fpgagpu_channels_show(struct fpgagpu_dev *dev, char *buf)
{
	struct fpgagpu_profile *p = dev->profile;
	u64 window;
	unsigned int i;
	int n;

	down_read(&dev->io_sem);
	window = p->start_ns ? (p->end_ns ?: ktime_get_ns()) - p->start_ns : 0;
	n = sysfs_emit(buf, "h2c_channels=%u c2h_channels=%u h2c_usable=%u c2h_usable=%u clock_hz=%lu window_ns=%llu\n",
		dev->dma_hw_channels[0], dev->dma_hw_channels[1], dev->dma_usable_channels[0],
		dev->dma_usable_channels[1], profile_clock_hz, window);
	for (i = 0; i < ARRAY_SIZE(dev->dma); ++i) {
		struct fpgagpu_dma_engine *engine = &dev->dma[i];
		struct fpgagpu_channel_profile *c = &p->channel[i];

		if (!engine->present)
			continue;
		n += sysfs_emit_at(buf, n,
			"channel=%s%u direction=%u index=%u irq_bit=%u irqs=%lld done=%lld timeouts=%lld errors=%lld drains=%lld faulted=%u active=%u cycles=%lld beats=%lld n=%lld invalid=%lld\n",
			i % 2 ? "c2h" : "h2c", i / 2, i % 2, i,
			fpgagpu_dma_irq_bit(i % 2, i / 2, dev->dma_hw_channels[0]),
			atomic64_read(&engine->irqs), atomic64_read(&engine->done),
			atomic64_read(&engine->timeouts), atomic64_read(&engine->errors),
			atomic64_read(&engine->drain_failures), READ_ONCE(engine->faulted),
			READ_ONCE(engine->active) != NULL, atomic64_read(&c->cycles),
			atomic64_read(&c->beats), atomic64_read(&c->count), atomic64_read(&c->invalid));
	}
	up_read(&dev->io_sem);
	return n;
}
