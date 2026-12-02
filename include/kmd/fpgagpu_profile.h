#ifndef FPGAGPU_PROFILE_H
#define FPGAGPU_PROFILE_H

#include "fpgagpu_core.h"
#include <linux/ktime.h>

#define FPGAGPU_PROFILE_BUCKETS 65
#define FPGAGPU_PROFILE_LOCKS 8
#define FPGAGPU_PROFILE_METRICS 6
#define FPGAGPU_PROFILE_PENDING 1024

enum fpgagpu_profile_metric {
	PROFILE_ENTER_WAIT = 0, /* add channel index: 0 H2C, 1 C2H */
	PROFILE_IRQ_WAIT = 2,
	PROFILE_QUEUE_WAIT = 4,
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

struct fpgagpu_profile {
	struct fpgagpu_histogram metric[FPGAGPU_PROFILE_METRICS];
	struct fpgagpu_lock_profile locks[FPGAGPU_PROFILE_LOCKS];
	struct fpgagpu_lock_pending pending[FPGAGPU_PROFILE_PENDING];
	void *addresses[FPGAGPU_PROFILE_LOCKS];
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
int fpgagpu_profile_control(struct fpgagpu_dev *dev, bool start);
ssize_t fpgagpu_profile_show(struct fpgagpu_dev *dev, char *buf);
void fpgagpu_profile_pmon_start(void __iomem *base);
void fpgagpu_profile_pmon_end(struct fpgagpu_dev *dev, unsigned int channel,
			     void __iomem *base, bool success);
void fpgagpu_profile_spin_lock(struct fpgagpu_dev *dev, spinlock_t *lock,
			       unsigned int index);

static inline void fpgagpu_spin_lock(struct fpgagpu_dev *dev, spinlock_t *lock,
				     unsigned int index)
{
	if (unlikely(READ_ONCE(dev->profile_enabled)))
		fpgagpu_profile_spin_lock(dev, lock, index);
	else
		spin_lock(lock);
}

/* Preserve the caller's IRQ state exactly like spin_lock_irqsave(). */
#define fpgagpu_spin_lock_irqsave(dev, lock, flags, index) do { \
	if (unlikely(READ_ONCE((dev)->profile_enabled))) { \
		local_irq_save(flags); \
		fpgagpu_profile_spin_lock(dev, lock, index); \
	} else { \
		spin_lock_irqsave(lock, flags); \
	} \
} while (0)

static inline u64 fpgagpu_profile_now(struct fpgagpu_dev *dev)
{
	return READ_ONCE(dev->profile_enabled) ? ktime_get_ns() : 0;
}

static inline void fpgagpu_profile_record(struct fpgagpu_dev *dev,
					 unsigned int metric, u64 ns)
{
	if (READ_ONCE(dev->profile_enabled))
		fpgagpu_histogram_add(&dev->profile->metric[metric], ns);
}

#endif
