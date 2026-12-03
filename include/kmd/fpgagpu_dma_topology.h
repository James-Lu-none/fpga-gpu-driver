#ifndef FPGAGPU_DMA_TOPOLOGY_H
#define FPGAGPU_DMA_TOPOLOGY_H

#ifdef __KERNEL__
#include <linux/types.h>
#else
#include <stdbool.h>
#endif

/* PG195: MM channels, 0x100 register stride; at most two per 7-series direction. */
#define FPGAGPU_DMA_MAX_PER_DIR 2
#define FPGAGPU_DMA_MAX_ENGINES (2 * FPGAGPU_DMA_MAX_PER_DIR)

static inline unsigned int fpgagpu_dma_index(unsigned int direction, unsigned int channel)
{
	return channel * 2 + direction;
}

static inline unsigned int fpgagpu_dma_irq_bit(unsigned int direction,
		unsigned int channel, unsigned int h2c_channels)
{
	return channel + (direction ? h2c_channels : 0);
}

static inline bool fpgagpu_dma_identifier(unsigned int identifier,
		unsigned int direction, unsigned int channel)
{
	return (identifier >> 16) == 0x1fc0U + direction &&
		!(identifier & (1U << 15)) && ((identifier >> 8) & 15) == channel;
}
#endif
