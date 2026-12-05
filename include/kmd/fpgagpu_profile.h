#ifndef FPGAGPU_PROFILE_H
#define FPGAGPU_PROFILE_H

#include "fpgagpu_core.h"
#include <linux/ktime.h>

/* Features are independent; the legacy control=1 enables the configured mask. */
#define FPGAGPU_PROFILE_PMON BIT(2)
#define FPGAGPU_PROFILE_MEMORY BIT(3)
#define FPGAGPU_PROFILE_ALL (FPGAGPU_PROFILE_PMON | FPGAGPU_PROFILE_MEMORY)

/* Requested/logical bytes, not allocator resident pages. Aliases are separate. */
enum fpgagpu_memory_metric {
	MEM_REQUEST, MEM_JOB, MEM_PAGE_VECTOR, MEM_SG_ENTRIES, MEM_DESCRIPTORS,
	MEM_KERNEL_TOTAL, MEM_PINNED, MEM_MAPPED, MEM_RESERVED,
	MEM_PENDING, MEM_RESULTS, FPGAGPU_MEMORY_METRICS,
};

struct fpgagpu_memory_counter {
	atomic64_t live, peak;
};

struct fpgagpu_channel_profile {
	atomic64_t cycles, beats, count, invalid;
};

struct fpgagpu_sg_profile {
	atomic64_t pages, orig_nents, mapped_nents;
	atomic64_t mapped_nents_min, mapped_nents_max;
};

struct fpgagpu_profile {
	struct fpgagpu_channel_profile channel[FPGAGPU_DMA_MAX_ENGINES];
	struct fpgagpu_sg_profile sg[2];
	struct fpgagpu_memory_counter memory[FPGAGPU_MEMORY_METRICS];
	atomic64_t memory_invalid;
	atomic64_t cycles[2], data_beats[2], transfers[2], invalid[2];
	u64 start_ns, end_ns;
};

int fpgagpu_profile_init(struct fpgagpu_dev *dev);
void fpgagpu_profile_free(struct fpgagpu_dev *dev);
void fpgagpu_profile_shutdown(struct fpgagpu_dev *dev);
int fpgagpu_profile_features(struct fpgagpu_dev *dev, unsigned int features);
int fpgagpu_profile_control(struct fpgagpu_dev *dev, bool start);
ssize_t fpgagpu_channels_show(struct fpgagpu_dev *dev, char *buf);
ssize_t fpgagpu_profile_show(struct fpgagpu_dev *dev, char *buf);
void fpgagpu_profile_pmon_start(void __iomem *base);
void fpgagpu_profile_pmon_end(struct fpgagpu_dev *dev, unsigned int channel,
			     void __iomem *base, bool success, unsigned int pages,
			     unsigned int orig_nents, unsigned int mapped_nents);
void fpgagpu_memory_change(struct fpgagpu_dev *dev, unsigned int metric, s64 delta);
bool fpgagpu_memory_busy(struct fpgagpu_dev *dev);
ssize_t fpgagpu_memory_show(struct fpgagpu_dev *dev, char *buf);

static inline bool fpgagpu_profile_has(struct fpgagpu_dev *dev, unsigned int feature)
{
	return READ_ONCE(dev->profile_enabled) && (READ_ONCE(dev->profile_features) & feature);
}

#endif
