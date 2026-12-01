#include "../include/kmd/fpgagpu_core.h"
#include <linux/iopoll.h>
#include <linux/sched/signal.h>
#include <linux/vmalloc.h>

#define DMA_MAX_BYTES       (32U * 1024 * 1024)
#define DMA_MAX_PAGES       8192
#define DMA_TIMEOUT_MS      5000
#define DMA_STOP_TIMEOUT_US 100000

#define CH_CTRL       0x04
#define CH_STATUS     0x40
#define CH_STATUS_RC  0x44
#define CH_COMPLETED  0x48
#define CH_IRQ_ENABLE 0x90
#define CH_SG_LO      0x4080
#define CH_SG_HI      0x4084
#define CH_SG_ADJ     0x4088
#define CH_BUSY       BIT(0)
#define CH_ERRORS     (BIT(3) | BIT(4) | GENMASK(23, 9))
#define CH_EVENTS     (CH_ERRORS | BIT(1) | BIT(2))
#define IRQ_USER_EN_SET 0x2008
#define IRQ_USER_EN_CLR 0x200c
#define IRQ_CH_EN_SET   0x2014
#define IRQ_CH_EN_CLR   0x2018

/* Test-only, one-shot suppression of the next H2C/C2H completion wakeup. */
static unsigned int irq_drop_mask;
module_param(irq_drop_mask, uint, 0600);
MODULE_PARM_DESC(irq_drop_mask, "Test only: bit 0/1 drops the next H2C/C2H completion wakeup");

struct fpgagpu_dma_config {
	unsigned int index;
	u32 base;
	enum dma_data_direction direction;
	unsigned int gup_flags;
};

static const struct fpgagpu_dma_config dma_configs[] = {
	{ .index = 0, .base = 0, .direction = DMA_TO_DEVICE, .gup_flags = 0 },
	{ .index = 1, .base = 0x1000, .direction = DMA_FROM_DEVICE,
	  .gup_flags = FOLL_WRITE },
};

/* Every ioctl owns one request, including concurrent calls on the same fd. */
struct fpgagpu_dma_request {
	struct fpgagpu_dev *owner;
	struct pci_dev *pdev;
	enum dma_data_direction direction;
	struct page **pages;
	unsigned int nr_pages;
	struct sg_table sgt;
	bool sg_allocated;
	bool mapped;
	struct xdma_desc *descs;
	dma_addr_t desc_dma;
	size_t desc_bytes;
	bool started;
	bool active; /* Cleared only by a fresh, valid busy=0 status after stop. */
	struct completion finished;
	bool armed;
	bool notified;
	u32 irq_status;
	u32 completed;
};

static const struct fpgagpu_dma_config *select_channel(u32 direction)
{
	switch (direction) {
	case FPGAGPU_DMA_TO_DEVICE:
		return &dma_configs[0];
	case FPGAGPU_DMA_FROM_DEVICE:
		return &dma_configs[1];
	default:
		return NULL;
	}
}

/* The engine must no longer be able to access this request. */
static void request_release(struct fpgagpu_dma_request *req)
{
	if (WARN_ON_ONCE(req->active))
		return;

	if (req->descs)
		dma_free_coherent(&req->pdev->dev, req->desc_bytes,
				  req->descs, req->desc_dma);
	if (req->mapped)
		dma_unmap_sgtable(&req->pdev->dev, &req->sgt, req->direction, 0);
	if (req->sg_allocated)
		sg_free_table(&req->sgt);
	if (req->nr_pages)
		unpin_user_pages_dirty_lock(req->pages, req->nr_pages,
			req->started && req->direction == DMA_FROM_DEVICE);
	kvfree(req->pages);
	pci_dev_put(req->pdev);
	atomic64_dec(&req->owner->live_dma_requests);
	kfree(req);
}

/* No channel lock is needed: every resource below belongs to this request. */
static int request_prepare(struct fpgagpu_dev *dev,
			   const struct fpgagpu_dma_config *cfg,
			   const struct fpgagpu_dma_param *param,
			   struct fpgagpu_dma_request **result)
{
	struct fpgagpu_dma_request *req;
	unsigned int offset, nr_pages;
	long pinned;
	int ret;

	offset = offset_in_page((unsigned long)param->host_vaddr);
	nr_pages = DIV_ROUND_UP(offset + param->size, PAGE_SIZE);
	if (nr_pages > DMA_MAX_PAGES)
		return -EINVAL;

	req = kzalloc(sizeof(*req), GFP_KERNEL);
	if (!req)
		return -ENOMEM;
	req->owner = dev;
	atomic64_inc(&dev->live_dma_requests);
	req->pdev = pci_dev_get(dev->pci_dev);
	req->direction = cfg->direction;
	init_completion(&req->finished);
	req->pages = kvmalloc_array(nr_pages, sizeof(*req->pages), GFP_KERNEL);
	if (!req->pages) {
		ret = -ENOMEM;
		goto out_release;
	}

	pinned = pin_user_pages_fast((unsigned long)param->host_vaddr & PAGE_MASK,
				    nr_pages, cfg->gup_flags, req->pages);
	if (pinned < 0) {
		ret = pinned;
		goto out_release;
	}
	req->nr_pages = pinned;
	if (pinned != nr_pages) {
		ret = -EFAULT;
		goto out_release;
	}

	ret = sg_alloc_table_from_pages(&req->sgt, req->pages, nr_pages,
					offset, param->size, GFP_KERNEL);
	if (ret)
		goto out_release;
	req->sg_allocated = true;

	ret = dma_map_sgtable(&req->pdev->dev, &req->sgt, req->direction, 0);
	if (ret)
		goto out_release;
	req->mapped = true;

	req->desc_bytes = req->sgt.nents * sizeof(*req->descs);
	req->descs = dma_alloc_coherent(&req->pdev->dev, req->desc_bytes,
					&req->desc_dma, GFP_KERNEL);
	if (!req->descs) {
		ret = -ENOMEM;
		goto out_release;
	}
	*result = req;
	return 0;

out_release:
	request_release(req);
	return ret;
}

static void build_descriptors(struct fpgagpu_dma_request *req, u64 vram)
{
	struct scatterlist *sg;
	unsigned int i;

	for_each_sgtable_dma_sg(&req->sgt, sg, i) {
		dma_addr_t host = sg_dma_address(sg);
		u32 control = XDMA_DESC_MAGIC;
		u64 next = 0;
		u32 bytes = sg_dma_len(sg);

		if (i + 1 < req->sgt.nents)
			next = req->desc_dma + (i + 1) * sizeof(*req->descs);
		else
			control |= XDMA_DESC_STOP | BIT(1); /* COMPLETE on final descriptor */

		req->descs[i].control = cpu_to_le32(control);
		req->descs[i].bytes = cpu_to_le32(bytes);
		req->descs[i].src_addr = cpu_to_le64(
			req->direction == DMA_TO_DEVICE ? host : vram);
		req->descs[i].dst_addr = cpu_to_le64(
			req->direction == DMA_TO_DEVICE ? vram : host);
		req->descs[i].next_desc = cpu_to_le64(next);
		vram += bytes;
	}
}

/* Stop is a request; busy=0 is the retirement condition (PG195). */
static int stop_channel(struct fpgagpu_dev *dev,
			const struct fpgagpu_dma_config *cfg)
{
	void __iomem *base = dev->dma_base + cfg->base;
	u32 status;
	int ret;

	iowrite32(0, base + CH_CTRL);
	ret = read_poll_timeout(ioread32, status,
			       status == U32_MAX || !(status & CH_BUSY),
			       50, DMA_STOP_TIMEOUT_US, false, base + CH_STATUS);
	if (ret)
		return ret;
	return status == U32_MAX ? -ENODEV : 0;
}

/* A dropped wakeup tests recovery without corrupting hardware descriptors. */
static bool drop_completion(unsigned int index)
{
	unsigned int old = READ_ONCE(irq_drop_mask);

	while (old & BIT(index)) {
		unsigned int seen = cmpxchg(&irq_drop_mask, old, old & ~BIT(index));

		if (seen == old)
			return true;
		old = seen;
	}
	return false;
}

void fpgagpu_irq_disable(struct fpgagpu_dev *dev)
{
	iowrite32(~0U, dev->dma_base + IRQ_CH_EN_CLR);
	iowrite32(~0U, dev->dma_base + IRQ_USER_EN_CLR);
	ioread32(dev->dma_base + 0x2040); /* Flush posted masks. */
}

void fpgagpu_irq_enable(struct fpgagpu_dev *dev)
{
	/* All user/channel sources route to the one allocated MSI vector. */
	iowrite32(0, dev->dma_base + 0x2080);
	iowrite32(0, dev->dma_base + 0x20a0);
	iowrite32(BIT(0), dev->dma_base + IRQ_USER_EN_SET);
	ioread32(dev->dma_base + 0x2040);
}

/* Hard IRQ context: never take the sleeping channel mutex. */
void fpgagpu_dma_irq(struct fpgagpu_dev *dev, u32 sources)
{
	unsigned int i;

	for (i = 0; i < ARRAY_SIZE(dma_configs); i++) {
		const struct fpgagpu_dma_config *cfg = &dma_configs[i];
		struct fpgagpu_dma_engine *engine = &dev->dma[i];
		struct fpgagpu_dma_request *req;
		void __iomem *base = dev->dma_base + cfg->base;
		unsigned long flags;
		u32 status, count;
		bool terminal;

		if (!(sources & BIT(i)))
			continue;
		iowrite32(BIT(i), dev->dma_base + IRQ_CH_EN_CLR);
		spin_lock_irqsave(&engine->irq_lock, flags);
		req = engine->active;
		if (!req || !req->armed)
			goto out_unlock;

		/* One owner reads/clears status and preserves it for the waiter. */
		status = ioread32(base + CH_STATUS_RC);
		count = ioread32(base + CH_COMPLETED) & GENMASK(23, 0);
		req->irq_status |= status;
		req->completed = count;
		atomic64_inc(&engine->irqs);
		terminal = status == U32_MAX || (status & CH_ERRORS) ||
			((status & (BIT(1) | BIT(2))) && count >= req->sgt.nents);
		if (terminal && !req->notified) {
			req->notified = true;
			if (status == U32_MAX || (status & CH_ERRORS) ||
			    !drop_completion(i))
				complete(&req->finished);
		}
		/* Terminal events stay masked until the process retires the request. */
		if (!req->notified)
			iowrite32(BIT(i), dev->dma_base + IRQ_CH_EN_SET);
out_unlock:
		spin_unlock_irqrestore(&engine->irq_lock, flags);
	}
}

/* Caller owns the physical engine until IRQ completion and stop confirmation. */
static int request_run(struct fpgagpu_dev *dev,
			const struct fpgagpu_dma_config *cfg,
			struct fpgagpu_dma_request *req)
{
	struct fpgagpu_dma_engine *engine = &dev->dma[cfg->index];
	void __iomem *base = dev->dma_base + cfg->base;
	unsigned long flags;
	u32 status, count, irq_status;
	long waited;
	int ret, stop_ret;

	if (engine->faulted)
		return -EIO;
	status = ioread32(base + CH_STATUS);
	if (status == U32_MAX)
		return -ENODEV;
	if (status & CH_BUSY)
		return -EBUSY;

	spin_lock_irqsave(&engine->irq_lock, flags);
	iowrite32(BIT(cfg->index), dev->dma_base + IRQ_CH_EN_CLR);
	iowrite32(0, base + CH_IRQ_ENABLE);
	ioread32(base + CH_STATUS_RC);
	engine->active = req;
	req->armed = true;
	iowrite32(lower_32_bits(req->desc_dma), base + CH_SG_LO);
	iowrite32(upper_32_bits(req->desc_dma), base + CH_SG_HI);
	iowrite32(0, base + CH_SG_ADJ);
	iowrite32(CH_EVENTS, base + CH_IRQ_ENABLE);
	iowrite32(BIT(cfg->index), dev->dma_base + IRQ_CH_EN_SET);
	dma_wmb();
	req->active = true;
	req->started = true;
	iowrite32(CH_BUSY | CH_EVENTS, base + CH_CTRL);
	spin_unlock_irqrestore(&engine->irq_lock, flags);

	waited = wait_for_completion_interruptible_timeout(&req->finished,
							msecs_to_jiffies(DMA_TIMEOUT_MS));
	/* Retire the IRQ cookie before any resource can be released/reused. */
	spin_lock_irqsave(&engine->irq_lock, flags);
	req->armed = false;
	iowrite32(BIT(cfg->index), dev->dma_base + IRQ_CH_EN_CLR);
	iowrite32(0, base + CH_IRQ_ENABLE);
	irq_status = req->irq_status;
	count = req->completed;
	spin_unlock_irqrestore(&engine->irq_lock, flags);

	if (!waited) {
		atomic64_inc(&engine->timeouts);
		ret = -ETIMEDOUT;
		dev_warn(&dev->pci_dev->dev, "DMA channel %u IRQ timeout\n", cfg->index);
	} else if (waited < 0) {
		ret = -EINTR; /* Hardware started: never automatically replay the ioctl. */
	} else if (irq_status == U32_MAX || (irq_status & CH_ERRORS) ||
		   count < req->sgt.nents) {
		ret = -EIO;
	} else {
		ret = 0;
	}

	/* Only this bounded stop/drain check polls; normal completion is IRQ-only. */
	stop_ret = stop_channel(dev, cfg);
	synchronize_irq(dev->irq);
	spin_lock_irqsave(&engine->irq_lock, flags);
	engine->active = NULL;
	spin_unlock_irqrestore(&engine->irq_lock, flags);
	if (stop_ret) {
		engine->faulted = true;
		engine->quarantined = req;
		atomic64_inc(&engine->drain_failures);
		dev_err(&dev->pci_dev->dev,
			"DMA channel %u did not drain; retaining request until recovery\n",
			cfg->index);
		return -EIO;
	}
	req->active = false;
	status = ioread32(base + CH_STATUS);
	if (status == U32_MAX || (status & CH_ERRORS))
		ret = -EIO;
	if (!ret)
		atomic64_inc(&engine->done);
	else if (ret != -ETIMEDOUT && ret != -EINTR)
		atomic64_inc(&engine->errors);
	return ret;
}

/* io_sem is held by the ioctl dispatcher throughout this operation. */
int fpgagpu_dma_transfer(struct fpgagpu_dev *dev,
			 const struct fpgagpu_dma_param *param)
{
	const struct fpgagpu_dma_config *cfg;
	struct fpgagpu_dma_engine *engine;
	struct fpgagpu_dma_request *req;
	int ret;

	if (!param->size || param->size > DMA_MAX_BYTES || !param->host_vaddr ||
	    param->host_vaddr > (u64)ULONG_MAX - (param->size - 1) ||
	    param->ddr3_addr >= FPGAGPU_VRAM_TOTAL_SIZE ||
	    param->size > FPGAGPU_VRAM_TOTAL_SIZE - param->ddr3_addr)
		return -EINVAL;
	cfg = select_channel(param->direction);
	if (!cfg)
		return -EINVAL;
	engine = &dev->dma[cfg->index];

	ret = request_prepare(dev, cfg, param, &req);
	if (ret)
		return ret;
	build_descriptors(req, param->ddr3_addr);

	/* Same engine serializes; independent engines may execute concurrently. */
	if (mutex_lock_interruptible(&engine->lock)) {
		ret = -ERESTARTSYS;
		goto out_release;
	}
	ret = request_run(dev, cfg, req);
	mutex_unlock(&engine->lock);

	/* A faulted engine owns its still-active request; never free it here. */
	if (req->active)
		return ret;
out_release:
	request_release(req);
	return ret;
}

/* Probe must not revive an old, still-active engine by enabling bus mastering. */
int fpgagpu_dma_init(struct fpgagpu_dev *dev)
{
	unsigned int i;
	int ret;

	fpgagpu_irq_disable(dev);
	for (i = 0; i < ARRAY_SIZE(dma_configs); i++) {
		mutex_init(&dev->dma[i].lock);
		spin_lock_init(&dev->dma[i].irq_lock);
	}
	for (i = 0; i < ARRAY_SIZE(dma_configs); i++) {
		iowrite32(0, dev->dma_base + dma_configs[i].base + CH_IRQ_ENABLE);
		ret = stop_channel(dev, &dma_configs[i]);
		if (ret)
			return ret;
	}
	return 0;
}

/* remove owns io_sem for writing: no request can still be preparing or running. */
void fpgagpu_dma_shutdown(struct fpgagpu_dev *dev)
{
	unsigned int i;

	fpgagpu_irq_disable(dev);
	for (i = 0; i < ARRAY_SIZE(dma_configs); i++) {
		struct fpgagpu_dma_request *req = dev->dma[i].quarantined;
		int ret = stop_channel(dev, &dma_configs[i]);

		if (!req)
			continue;
		if (ret) {
			/*
			 * Deliberate fail-stop leak, including the PCI device reference.
			 * Clearing bus master does not prove outstanding requests drained.
			 */
			dev_err(&dev->pci_dev->dev,
				"DMA channel %u remains active; resources require host recovery\n", i);
		} else {
			req->active = false;
			request_release(req);
		}
		dev->dma[i].quarantined = NULL;
	}
}
