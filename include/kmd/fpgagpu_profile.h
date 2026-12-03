#ifndef FPGAGPU_PROFILE_H
#define FPGAGPU_PROFILE_H

#include "fpgagpu_core.h"
#include <linux/ktime.h>

/* Features are independent; the legacy control=1 enables the configured mask. */
#define FPGAGPU_PROFILE_STAGES BIT(0)
#define FPGAGPU_PROFILE_LOCKS_ON BIT(1)
#define FPGAGPU_PROFILE_PMON BIT(2)
#define FPGAGPU_PROFILE_MEMORY BIT(3)
#define FPGAGPU_PROFILE_ALL GENMASK(3, 0)

#define FPGAGPU_PROFILE_BUCKETS 65
#define FPGAGPU_PROFILE_LOCKS 8
#define FPGAGPU_PROFILE_METRICS 26
#define FPGAGPU_PROFILE_PENDING 1024

enum fpgagpu_profile_metric {
	PROFILE_ENTER_WAIT = 0, /* add channel index: 0 H2C, 1 C2H */
	PROFILE_IRQ_WAIT = 2,
	PROFILE_QUEUE_WAIT = 4,
	PROFILE_PREPARE = 6,
	PROFILE_PIN = 8,
	PROFILE_MAP = 10,
	PROFILE_DESC = 12,
	PROFILE_ENGINE_ACQUIRE = 14,
	PROFILE_ENGINE_HOLD = 16,
	PROFILE_START_IRQ = 18,
	PROFILE_IRQ_RESUME = 20,
	PROFILE_RETIRE = 22,
	PROFILE_RELEASE = 24,
};

/* Requested/logical bytes, not allocator resident pages. Aliases are separate. */
enum fpgagpu_memory_metric {
	MEM_REQUEST, MEM_JOB, MEM_PAGE_VECTOR, MEM_SG_ENTRIES, MEM_DESCRIPTORS,
	MEM_KERNEL_TOTAL, MEM_PINNED, MEM_MAPPED, MEM_RESERVED,
	MEM_PENDING, MEM_RESULTS, FPGAGPU_MEMORY_METRICS,
};

struct fpgagpu_memory_counter {
	atomic64_t live, peak;
};

struct fpgagpu_histogram {
	atomic64_t count, total_ns, max_ns;
	atomic64_t buckets[FPGAGPU_PROFILE_BUCKETS];
};

struct fpgagpu_lock_profile {
	struct fpgagpu_histogram wait;
	atomic64_t spin_ns, sleep_ns, runqueue_ns, voluntary, involuntary, failures;
};

struct fpgagpu_lock_pending {
	struct task_struct *task;
	u32 index, flags;
	u64 start_ns, phase_ns, spin_ns, sleep_ns, runqueue_ns;
	unsigned long voluntary, involuntary;
};

struct fpgagpu_channel_profile {
	atomic64_t cycles, beats, count, invalid;
};

struct fpgagpu_profile {
	struct fpgagpu_channel_profile channel[FPGAGPU_DMA_MAX_ENGINES];
	struct fpgagpu_memory_counter memory[FPGAGPU_MEMORY_METRICS];
	atomic64_t memory_invalid;
	struct fpgagpu_histogram metric[FPGAGPU_PROFILE_METRICS];
	struct fpgagpu_lock_profile locks[FPGAGPU_PROFILE_LOCKS];
	struct fpgagpu_lock_pending pending[FPGAGPU_PROFILE_PENDING];
	void *addresses[2 + 3 * FPGAGPU_DMA_MAX_ENGINES];
	raw_spinlock_t pending_lock;
	atomic64_t cycles[2], data_beats[2], transfers[2], invalid[2], lost;
	u64 start_ns, end_ns;
	bool registered;
};

void fpgagpu_histogram_add(struct fpgagpu_histogram *hist, u64 ns);
u64 fpgagpu_histogram_percentile(struct fpgagpu_histogram *hist, unsigned int pct);
int fpgagpu_profile_init(struct fpgagpu_dev *dev);
void fpgagpu_profile_free(struct fpgagpu_dev *dev);
void fpgagpu_profile_shutdown(struct fpgagpu_dev *dev);
int fpgagpu_profile_locks_start(struct fpgagpu_dev *dev);
void fpgagpu_profile_locks_stop(struct fpgagpu_dev *dev);
int fpgagpu_profile_features(struct fpgagpu_dev *dev, unsigned int features);
int fpgagpu_profile_control(struct fpgagpu_dev *dev, bool start);
ssize_t fpgagpu_channels_show(struct fpgagpu_dev *dev, char *buf);
ssize_t fpgagpu_stages_show(struct fpgagpu_dev *dev, char *buf);
ssize_t fpgagpu_profile_show(struct fpgagpu_dev *dev, char *buf);
void fpgagpu_profile_pmon_start(void __iomem *base);
void fpgagpu_profile_pmon_end(struct fpgagpu_dev *dev, unsigned int channel,
			     void __iomem *base, bool success);
void fpgagpu_profile_spin_lock(struct fpgagpu_dev *dev, spinlock_t *lock,
			       unsigned int index);

void fpgagpu_memory_change(struct fpgagpu_dev *dev, unsigned int metric, s64 delta);
bool fpgagpu_memory_busy(struct fpgagpu_dev *dev);
ssize_t fpgagpu_memory_show(struct fpgagpu_dev *dev, char *buf);

static inline bool fpgagpu_profile_has(struct fpgagpu_dev *dev, unsigned int feature)
{
	return READ_ONCE(dev->profile_enabled) && (READ_ONCE(dev->profile_features) & feature);
}

static inline void fpgagpu_spin_lock(struct fpgagpu_dev *dev, spinlock_t *lock,
				     unsigned int index)
{
	if (unlikely(fpgagpu_profile_has(dev, FPGAGPU_PROFILE_LOCKS_ON)))
		fpgagpu_profile_spin_lock(dev, lock, index);
	else
		spin_lock(lock);
}

/* Preserve the caller's IRQ state exactly like spin_lock_irqsave(). */
#define fpgagpu_spin_lock_irqsave(dev, lock, flags, index) do { \
	if (unlikely(fpgagpu_profile_has(dev, FPGAGPU_PROFILE_LOCKS_ON))) { \
		local_irq_save(flags); \
		fpgagpu_profile_spin_lock(dev, lock, index); \
	} else { \
		spin_lock_irqsave(lock, flags); \
	} \
} while (0)

static inline u64 fpgagpu_profile_now(struct fpgagpu_dev *dev)
{
	return fpgagpu_profile_has(dev, FPGAGPU_PROFILE_STAGES) ? ktime_get_ns() : 0;
}

static inline void fpgagpu_profile_record(struct fpgagpu_dev *dev,
					 unsigned int metric, u64 ns)
{
	if (fpgagpu_profile_has(dev, FPGAGPU_PROFILE_STAGES))
		fpgagpu_histogram_add(&dev->profile->metric[metric], ns);
}

#endif
