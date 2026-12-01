#include "../include/kmd/fpgagpu_core.h"

/*
 * One MSI carries DMA channel and firmware user events. Status/acknowledgement
 * for DMA lives in fpgagpu_dma_irq(); no sleeping mutex is taken in this ISR.
 */
irqreturn_t fpgagpu_irq_handler(int irq, void *dev_id)
{
	struct fpgagpu_dev *dev = dev_id;
	u32 channels = ioread32(dev->dma_base + 0x2044);
	u32 users = ioread32(dev->dma_base + 0x2040);

	if (channels == U32_MAX || users == U32_MAX)
		return IRQ_NONE;
	fpgagpu_dma_irq(dev, channels & GENMASK(1, 0));

	/*
	 * Firmware's pulse may have been acknowledged by XDMA before this read.
	 * Always recheck the firmware ring on a device MSI, including coalesced
	 * channel/user events. The waiting process validates the committed head.
	 */
	wake_up_interruptible(&dev->wait_q);
	return IRQ_HANDLED;
}
