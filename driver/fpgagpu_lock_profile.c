#include "../include/kmd/fpgagpu_profile.h"
#include <linux/hash.h>
#include <trace/events/lock.h>

#define TOMBSTONE ((struct task_struct *)1)

static u64 sleep_ns(void)
{
#ifdef CONFIG_SCHEDSTATS
	return READ_ONCE(current->stats.sum_sleep_runtime);
#else
	return 0;
#endif
}

static u64 runqueue_ns(void)
{
#ifdef CONFIG_SCHEDSTATS
	return READ_ONCE(current->stats.wait_sum);
#else
	return 0;
#endif
}

static int lock_index(struct fpgagpu_profile *p, void *lock)
{
	unsigned int i;

	for (i = 0; i < ARRAY_SIZE(p->addresses); ++i)
		if (p->addresses[i] == lock)
			return i < 2 ? i : 2 + ((i - 2) / FPGAGPU_DMA_MAX_ENGINES) * 2 + (i - 2) % 2;
	return -1;
}

/* Fixed open-addressed table: callbacks never allocate in IRQ/spinlock context. */
static struct fpgagpu_lock_pending *find_pending(struct fpgagpu_profile *p,
						int index, bool create)
{
	unsigned int hash = hash_long((unsigned long)current ^ index, 10), i;
	struct fpgagpu_lock_pending *empty = NULL, *slot;

	for (i = 0; i < FPGAGPU_PROFILE_PENDING; ++i) {
		slot = &p->pending[(hash + i) % FPGAGPU_PROFILE_PENDING];
		if (slot->task == current && slot->index == index)
			return slot;
		if ((!slot->task || slot->task == TOMBSTONE) && !empty)
			empty = slot;
		if (!slot->task)
			break;
	}
	return create ? empty : NULL;
}

static void contention_begin(void *data, void *lock, unsigned int flags)
{
	struct fpgagpu_dev *dev = data;
	struct fpgagpu_profile *p = dev->profile;
	struct fpgagpu_lock_pending *slot;
	unsigned long irqflags;
	u64 now;
	int index;

	if (!READ_ONCE(dev->profile_enabled) || (index = lock_index(p, lock)) < 0 || index >= 4)
		return;
	now = ktime_get_ns();
	raw_spin_lock_irqsave(&p->pending_lock, irqflags);
	slot = find_pending(p, index, true);
	if (!slot) {
		atomic64_inc(&p->lost);
		goto out;
	}
	if (slot->task == current) {
		/* Mutex traces can change from optimistic spinning to sleeping and back. */
		if (slot->flags & LCB_F_SPIN)
			slot->spin_ns += now - slot->phase_ns;
	} else {
		*slot = (struct fpgagpu_lock_pending){
			.task = current, .index = index, .start_ns = now,
			.sleep_ns = sleep_ns(), .runqueue_ns = runqueue_ns(),
			.voluntary = current->nvcsw, .involuntary = current->nivcsw,
		};
	}
	slot->phase_ns = now;
	slot->flags = flags;
out:
	raw_spin_unlock_irqrestore(&p->pending_lock, irqflags);
}

static void contention_end(void *data, void *lock, int ret)
{
	struct fpgagpu_dev *dev = data;
	struct fpgagpu_profile *p = dev->profile;
	struct fpgagpu_lock_pending *slot, sample;
	struct fpgagpu_lock_profile *result;
	unsigned long flags;
	u64 now;
	int index;

	if (!READ_ONCE(dev->profile_enabled) || (index = lock_index(p, lock)) < 0 || index >= 4)
		return;
	now = ktime_get_ns();
	raw_spin_lock_irqsave(&p->pending_lock, flags);
	slot = find_pending(p, index, false);
	if (!slot) {
		atomic64_inc(&p->lost);
		raw_spin_unlock_irqrestore(&p->pending_lock, flags);
		return;
	}
	sample = *slot;
	slot->task = TOMBSTONE;
	raw_spin_unlock_irqrestore(&p->pending_lock, flags);
	result = &p->locks[index];
	fpgagpu_histogram_add(&result->wait, now - sample.start_ns);
	atomic64_add(sample.spin_ns + ((sample.flags & LCB_F_SPIN) ?
		     now - sample.phase_ns : 0), &result->spin_ns);
	atomic64_add(sleep_ns() - sample.sleep_ns, &result->sleep_ns);
	atomic64_add(runqueue_ns() - sample.runqueue_ns, &result->runqueue_ns);
	atomic64_add(current->nvcsw - sample.voluntary, &result->voluntary);
	atomic64_add(current->nivcsw - sample.involuntary, &result->involuntary);
	if (ret)
		atomic64_inc(&result->failures);
}

/*
 * Native qspinlock traces omit its short pending-bit path on Linux 6.8.
 * Time every failed trylock instead, with preemption disabled through acquire.
 * The extra preempt nesting is balanced here; normal unlock releases the lock's
 * own nesting. IRQs retain the calling site's original enabled/disabled state.
 */
void fpgagpu_profile_spin_lock(struct fpgagpu_dev *dev, spinlock_t *lock,
			       unsigned int index)
{
	struct fpgagpu_lock_profile *result = &dev->profile->locks[index];
	u64 start, elapsed;

	preempt_disable();
	if (spin_trylock(lock)) {
		preempt_enable();
		return;
	}
	start = ktime_get_ns();
	spin_lock(lock);
	elapsed = ktime_get_ns() - start;
	fpgagpu_histogram_add(&result->wait, elapsed);
	atomic64_add(elapsed, &result->spin_ns);
	preempt_enable();
}

int fpgagpu_profile_locks_start(struct fpgagpu_dev *dev)
{
	int ret = register_trace_contention_begin(contention_begin, dev);

	if (ret)
		return ret;
	ret = register_trace_contention_end(contention_end, dev);
	if (ret) {
		unregister_trace_contention_begin(contention_begin, dev);
		tracepoint_synchronize_unregister();
	}
	dev->profile->registered = !ret;
	return ret;
}

void fpgagpu_profile_locks_stop(struct fpgagpu_dev *dev)
{
	if (dev->profile->registered) {
		unregister_trace_contention_begin(contention_begin, dev);
		unregister_trace_contention_end(contention_end, dev);
		tracepoint_synchronize_unregister();
		dev->profile->registered = false;
	}
}
