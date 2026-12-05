#include "../include/kmd/fpgagpu_profile.h"
#include <linux/vmalloc.h>

static unsigned long profile_clock_hz = 125000000;
module_param(profile_clock_hz, ulong, 0444);
MODULE_PARM_DESC(profile_clock_hz, "XDMA AXI clock Hz; AX7A200B XCI axisten_freq=125 MHz");

int fpgagpu_profile_init(struct fpgagpu_dev *dev)
{
	struct fpgagpu_profile *p = kvzalloc(sizeof(*p), GFP_KERNEL);

	if (!p)
		return -ENOMEM;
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

static void profile_min_nonzero(atomic64_t *counter, u64 value)
{
	s64 old = atomic64_read(counter);

	while ((!old || value < old) && atomic64_cmpxchg(counter, old, value) != old)
		old = atomic64_read(counter);
}

static void profile_max(atomic64_t *counter, u64 value)
{
	s64 old = atomic64_read(counter);

	while (value > old && atomic64_cmpxchg(counter, old, value) != old)
		old = atomic64_read(counter);
}

static void profile_sg(struct fpgagpu_sg_profile *sg, unsigned int pages,
		       unsigned int orig_nents, unsigned int mapped_nents)
{
	atomic64_add(pages, &sg->pages);
	atomic64_add(orig_nents, &sg->orig_nents);
	atomic64_add(mapped_nents, &sg->mapped_nents);
	profile_min_nonzero(&sg->mapped_nents_min, mapped_nents);
	profile_max(&sg->mapped_nents_max, mapped_nents);
}

void fpgagpu_profile_pmon_end(struct fpgagpu_dev *dev, unsigned int channel,
			     void __iomem *base, bool success, unsigned int pages,
			     unsigned int orig_nents, unsigned int mapped_nents)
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
	profile_sg(&p->sg[channel], pages, orig_nents, mapped_nents);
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
	if (!dev->profile)
		return;
	if (dev->profile_enabled)
		dev->profile->end_ns = ktime_get_ns();
	WRITE_ONCE(dev->profile_enabled, false);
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
	if (!start) {
		fpgagpu_profile_shutdown(dev);
		goto out;
	}
	if (dev->profile_enabled || !profile_clock_hz) {
		ret = -EINVAL;
		goto out;
	}
	/* No DMA requests or workers remain; reset the hardware/resource epoch. */
	memset(p, 0, sizeof(*p));
	p->start_ns = ktime_get_ns();
	WRITE_ONCE(dev->profile_enabled, true);
out:
	up_write(&dev->io_sem);
	return ret;
}

ssize_t fpgagpu_profile_show(struct fpgagpu_dev *dev, char *buf)
{
	struct fpgagpu_profile *p = dev->profile;
	unsigned int i;
	u64 window;
	int n;

	down_read(&dev->io_sem);
	window = p->start_ns ? (p->end_ns ?: ktime_get_ns()) - p->start_ns : 0;
	n = sysfs_emit(buf, "schema=3 enabled=%u features=%u clock_hz=%lu window_ns=%llu\n",
		dev->profile_enabled, dev->profile_features, profile_clock_hz, window);
	for (i = 0; i < 2; ++i) {
		struct fpgagpu_sg_profile *sg = &p->sg[i];

		n += sysfs_emit_at(buf, n,
			"engine=%s channels=%u cycles=%lld beats=%lld n=%lld invalid=%lld pages=%lld orig_nents=%lld mapped_nents=%lld mapped_nents_min=%lld mapped_nents_max=%lld\n",
			i ? "c2h" : "h2c", dev->dma_hw_channels[i], atomic64_read(&p->cycles[i]),
			atomic64_read(&p->data_beats[i]), atomic64_read(&p->transfers[i]),
			atomic64_read(&p->invalid[i]), atomic64_read(&sg->pages),
			atomic64_read(&sg->orig_nents), atomic64_read(&sg->mapped_nents),
			atomic64_read(&sg->mapped_nents_min), atomic64_read(&sg->mapped_nents_max));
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
