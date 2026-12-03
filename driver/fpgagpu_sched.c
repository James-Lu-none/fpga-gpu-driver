#include "../include/kmd/fpgagpu_core.h"
#include "../include/kmd/fpgagpu_frequency.h"

/*
 * One MSI carries DMA channel and firmware user events. Status/acknowledgement
 * for DMA lives in fpgagpu_dma_irq(); no sleeping mutex is taken in this ISR.
 */
irqreturn_t fpgagpu_irq_handler(int irq, void *dev_id)
{
	/* dev_id is the pointer passed to request_irq() in probe, not a context/fd. */
	struct fpgagpu_dev *dev = dev_id;
	/* XDMA request registers: DMA channel bits and firmware/user event bits. */
	u32 channels = ioread32(dev->dma_base + 0x2044);
	u32 users = ioread32(dev->dma_base + 0x2040);

	/* All-ones MMIO is treated as inaccessible; IRQ_NONE means no event handled. */
	if (channels == U32_MAX || users == U32_MAX)
		return IRQ_NONE;
	fpgagpu_dma_irq(dev, channels & dev->dma_irq_mask);
	fpgagpu_frequency_irq(dev);

	/*
	 * Firmware's pulse may have been acknowledged by XDMA before this read.
	 * Always recheck the firmware ring on a device MSI, including coalesced
	 * channel/user events. The waiting process validates the committed head.
	 */
	/* Wake means "recheck ring head", not "your command definitely succeeded". */
	wake_up_interruptible(&dev->wait_q);
	/* Report handled to Linux; this return value does not clear hardware events. */
	return IRQ_HANDLED;
}
