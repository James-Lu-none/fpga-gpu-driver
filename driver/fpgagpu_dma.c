#include "../include/kmd/fpgagpu_core.h"
#include "../include/kmd/fpgagpu_profile.h"
#include <linux/iopoll.h>
#include <linux/sched/signal.h>
#include <linux/vmalloc.h>

/*
 * Common execution: prepare private resources -> own the channel -> start ->
 * sleep for IRQ -> confirm stop -> release resources. Async queues live in
 * fpgagpu_dma_queue.c; this file owns hardware programming and retirement.
 * Lock nesting: io_sem (read) -> engine->lock -> engine->irq_lock.
 * The hard IRQ takes only irq_lock; it never waits for either sleeping lock.
 */
#define DMA_MAX_BYTES       (32U * 1024 * 1024)
#define DMA_MAX_PAGES       8192
#define DMA_TIMEOUT_MS      5000
#define DMA_STOP_TIMEOUT_US 100000

/* Byte offsets relative to the selected channel; bits below are register fields. */
#define CH_CTRL       0x04
#define CH_STATUS     0x40
#define CH_STATUS_RC  0x44
#define CH_COMPLETED  0x48
#define CH_IRQ_ENABLE 0x90
#define CH_SG_LO      0x4080
#define CH_SG_HI      0x4084
#define CH_SG_ADJ     0x4088
/* BIT(n) = 1 shifted left n bits; GENMASK(h, l) includes bits l through h. */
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

/* A read-only limit enables a one-versus-two-channel comparison on one image. */
static unsigned int dma_channel_limit = FPGAGPU_DMA_MAX_PER_DIR;
module_param(dma_channel_limit, uint, 0444);
MODULE_PARM_DESC(dma_channel_limit, "Usable channels per direction (1 or 2); hardware IRQ packing is still discovered");

/* Experimental sync-only ablation; private request ownership stays identical. */
static bool dma_coarse_locking;
module_param(dma_coarse_locking, bool, 0444);
MODULE_PARM_DESC(dma_coarse_locking, "Hold per-engine mutex across sync prepare/execute/release");

/* Diagnostic completion-mode ablation; firmware user IRQs remain enabled. */
static bool dma_polling;
module_param(dma_polling, bool, 0444);
MODULE_PARM_DESC(dma_polling, "Busy-poll DMA completion instead of sleeping for channel IRQ");

struct fpgagpu_dma_config {
	unsigned int index;
	u32 base;
	enum dma_data_direction direction;
	unsigned int gup_flags;
};

static const struct fpgagpu_dma_config dma_configs[] = {
	{ .index = 0, .base = 0, .direction = DMA_TO_DEVICE, .gup_flags = 0 },
	/* FROM_DEVICE means the FPGA writes host RAM, so user pages must be writable. */
	{ .index = 1, .base = 0x1000, .direction = DMA_FROM_DEVICE,
	  .gup_flags = FOLL_WRITE },
	{ .index = 2, .base = 0x100, .direction = DMA_TO_DEVICE, .gup_flags = 0 },
	{ .index = 3, .base = 0x1100, .direction = DMA_FROM_DEVICE, .gup_flags = FOLL_WRITE },
};

/* IRQ packing depends on the number of H2C channels, not the software index. */
static u32 channel_irq_mask(struct fpgagpu_dev *dev, const struct fpgagpu_dma_config *cfg)
{
	return BIT(fpgagpu_dma_irq_bit(cfg->index % 2, cfg->index / 2, dev->dma_hw_channels[0]));
}

/*
 * Every ioctl owns one request, including concurrent calls on the same fd.
 * pages -> sgt -> mapped DMA segments -> hardware descriptors describe the
 * same transfer at different layers. None of them is a queue of user requests.
 */
struct fpgagpu_dma_request {
	u64 entered_ns;
	unsigned int engine_index;
	u64 start_ns, notified_ns, wait_end_ns;
	bool memory_profiled;
	size_t page_vector_bytes;
	size_t sg_entry_bytes;
	size_t mapped_bytes;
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
	bool started; /* device may have written C2H pages, even after an error */
	bool active; /* Cleared only by a fresh, valid busy=0 status after stop. */
	struct completion finished;
	bool armed; /* IRQ handler may still attach an event to this request */
	bool notified; /* terminal event already handled; avoid duplicate completion */
	u32 irq_status;
	u32 completed;
};

static const struct fpgagpu_dma_config *select_channel(struct fpgagpu_context *ctx, u32 direction)
{
	if (direction > FPGAGPU_DMA_FROM_DEVICE)
		return NULL;
	return &dma_configs[ctx->dma_engine[direction]];
}

/* The engine must no longer be able to access this request. */
static void request_release(struct fpgagpu_dma_request *req)
{
	u64 release_ns = req->entered_ns ? ktime_get_ns() : 0;
	/* WARN_ON_ONCE logs a kernel warning once; refuse unsafe cleanup if active. */
	if (WARN_ON_ONCE(req->active))
		return;

	if (req->descs) {
		dma_free_coherent(&req->pdev->dev, req->desc_bytes,
				  req->descs, req->desc_dma);
		if (req->memory_profiled)
			fpgagpu_memory_change(req->owner, MEM_DESCRIPTORS, -(s64)req->desc_bytes);
	}
	/* Undo DMA mapping before freeing the SG metadata or unpinning its pages. */
	if (req->mapped) {
		dma_unmap_sgtable(&req->pdev->dev, &req->sgt, req->direction, 0);
		if (req->memory_profiled)
			fpgagpu_memory_change(req->owner, MEM_MAPPED, -(s64)req->mapped_bytes);
	}
	if (req->sg_allocated) {
		sg_free_table(&req->sgt);
		if (req->memory_profiled)
			fpgagpu_memory_change(req->owner, MEM_SG_ENTRIES, -(s64)req->sg_entry_bytes);
	}
	/* Pair each successful pin with an unpin; mark possible device writes dirty. */
	if (req->nr_pages) {
		unpin_user_pages_dirty_lock(req->pages, req->nr_pages,
			req->started && req->direction == DMA_FROM_DEVICE);
		if (req->memory_profiled)
			fpgagpu_memory_change(req->owner, MEM_PINNED, -(s64)req->nr_pages * PAGE_SIZE);
	}
	/* kvmalloc_array may use kmalloc or vmalloc; kvfree handles either result. */
	kvfree(req->pages);
	if (req->memory_profiled && req->pages)
		fpgagpu_memory_change(req->owner, MEM_PAGE_VECTOR, -(s64)req->page_vector_bytes);
	pci_dev_put(req->pdev);
	atomic64_dec(&req->owner->live_dma_requests);
	if (req->memory_profiled)
		fpgagpu_memory_change(req->owner, MEM_REQUEST, -(s64)sizeof(*req));
	if (release_ns)
		fpgagpu_profile_record(req->owner, PROFILE_RELEASE +
			(req->direction == DMA_FROM_DEVICE), ktime_get_ns() - release_ns);
	kfree(req);
}

/* No channel lock is needed: every resource below belongs to this request. */
static int request_prepare(struct fpgagpu_dev *dev,
			   const struct fpgagpu_dma_config *cfg,
			   const struct fpgagpu_dma_param *param,
			   bool longterm, u64 entered_ns,
			   struct fpgagpu_dma_request **result)
{
	struct fpgagpu_dma_request *req;
	unsigned int offset, nr_pages;
	long pinned;
	u64 stage_ns;
	int ret;

	/* Include the partial first page; DIV_ROUND_UP rounds the page count upward. */
	offset = offset_in_page((unsigned long)param->host_vaddr);
	nr_pages = DIV_ROUND_UP(offset + param->size, PAGE_SIZE);
	if (nr_pages > DMA_MAX_PAGES)
		return -EINVAL;

	req = kzalloc(sizeof(*req), GFP_KERNEL);
	if (!req)
		return -ENOMEM;
	req->owner = dev;
	req->engine_index = cfg->index;
	req->entered_ns = entered_ns;
	req->memory_profiled = fpgagpu_profile_has(dev, FPGAGPU_PROFILE_MEMORY);
	if (req->memory_profiled)
		fpgagpu_memory_change(dev, MEM_REQUEST, sizeof(*req));
	atomic64_inc(&dev->live_dma_requests);
	/* Hold the PCI software object until all DMA allocations/mappings are undone. */
	req->pdev = pci_dev_get(dev->pci_dev);
	req->direction = cfg->direction;
	init_completion(&req->finished);
	req->pages = kvmalloc_array(nr_pages, sizeof(*req->pages), GFP_KERNEL);
	if (!req->pages) {
		ret = -ENOMEM;
		goto out_release;
	}

	req->page_vector_bytes = nr_pages * sizeof(*req->pages);
	if (req->memory_profiled)
		fpgagpu_memory_change(dev, MEM_PAGE_VECTOR, req->page_vector_bytes);

	/*
	 * PAGE_MASK rounds down to a page boundary. Pin the backing pages so their
	 * memory remains available to DMA; the user virtual address is not a DMA address.
	 * The API returns a page count (possibly partial), or a negative errno.
	 */
	stage_ns = entered_ns ? ktime_get_ns() : 0;
	pinned = pin_user_pages_fast((unsigned long)param->host_vaddr & PAGE_MASK,
				    nr_pages, cfg->gup_flags |
				    (longterm ? FOLL_LONGTERM : 0), req->pages);
	if (stage_ns)
		fpgagpu_profile_record(dev, PROFILE_PIN + cfg->index % 2, ktime_get_ns() - stage_ns);
	if (pinned < 0) {
		ret = pinned;
		goto out_release;
	}
	/* Record partial success too, so request_release unpins exactly those pages. */
	req->nr_pages = pinned;
	if (req->memory_profiled)
		fpgagpu_memory_change(dev, MEM_PINNED, (u64)pinned * PAGE_SIZE);
	if (pinned != nr_pages) {
		ret = -EFAULT;
		goto out_release;
	}

	/* SG groups adjacent physical pages; one descriptor need not equal one page. */
	ret = sg_alloc_table_from_pages(&req->sgt, req->pages, nr_pages,
					offset, param->size, GFP_KERNEL);
	if (ret)
		goto out_release;
	req->sg_allocated = true;
	/* Logical SG entries exclude allocator padding and chaining slots. */
	req->sg_entry_bytes = req->sgt.orig_nents * sizeof(struct scatterlist);
	if (req->memory_profiled)
		fpgagpu_memory_change(dev, MEM_SG_ENTRIES, req->sg_entry_bytes);

	/*
	 * DMA API supplies device-visible addresses and cache/IOMMU handling.
	 * Mapping can merge entries: nents is mapped segments, orig_nents is input SG.
	 */
	stage_ns = entered_ns ? ktime_get_ns() : 0;
	ret = dma_map_sgtable(&req->pdev->dev, &req->sgt, req->direction, 0);
	if (ret)
		goto out_release;
	if (stage_ns)
		fpgagpu_profile_record(dev, PROFILE_MAP + cfg->index % 2, ktime_get_ns() - stage_ns);
	req->mapped = true;
	req->mapped_bytes = param->size;
	if (req->memory_profiled)
		fpgagpu_memory_change(dev, MEM_MAPPED, req->mapped_bytes);

	req->desc_bytes = req->sgt.nents * sizeof(*req->descs);
	/* Returns a CPU pointer and a separate DMA address for the same descriptor RAM. */
	stage_ns = entered_ns ? ktime_get_ns() : 0;
	req->descs = dma_alloc_coherent(&req->pdev->dev, req->desc_bytes,
					&req->desc_dma, GFP_KERNEL);
	if (stage_ns)
		fpgagpu_profile_record(dev, PROFILE_DESC + cfg->index % 2, ktime_get_ns() - stage_ns);
	if (!req->descs) {
		ret = -ENOMEM;
		goto out_release;
	}
	if (req->memory_profiled)
		fpgagpu_memory_change(dev, MEM_DESCRIPTORS, req->desc_bytes);
	/* Output parameter: publish ownership to the caller only after full success. */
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

	/* Iterate mapped segments, using DMA addresses rather than CPU/physical ones. */
	for_each_sgtable_dma_sg(&req->sgt, sg, i) {
		dma_addr_t host = sg_dma_address(sg);
		u32 control = XDMA_DESC_MAGIC;
		u64 next = 0;
		u32 bytes = sg_dma_len(sg);

		/* Link this transfer's segments; the final descriptor requests stop + IRQ. */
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
	/*
	 * Bounded stop validation, not normal completion waiting. Read status until
	 * idle or inaccessible, sleeping between retries (sleep bound 50 us, total
	 * timeout 100 ms). All-ones is treated as inaccessible, never proof of idle.
	 */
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
		/* Atomic compare/exchange returns the old value; retry if another CPU won. */
		unsigned int seen = cmpxchg(&irq_drop_mask, old, old & ~BIT(index));

		if (seen == old)
			return true;
		old = seen;
	}
	return false;
}

void fpgagpu_irq_disable(struct fpgagpu_dev *dev)
{
	/* SET/CLEAR changes only bits written as 1; no read/modify/write is needed. */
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

		if (!engine->present || !(sources & channel_irq_mask(dev, cfg)))
			continue;
		/* Mask only this source; the other channel and firmware remain enabled. */
		iowrite32(channel_irq_mask(dev, cfg), dev->dma_base + IRQ_CH_EN_CLR);
		/*
		 * Save/disable local IRQs, then lock against other CPUs. Process-side code
		 * uses the same form so this IRQ cannot interrupt it while it owns the lock.
		 * spin_unlock_irqrestore() restores the previous local IRQ state in flags.
		 */
		fpgagpu_spin_lock_irqsave(dev, &engine->irq_lock, flags,
				       4 + (engine - dev->dma) % 2);
		req = engine->active;
		if (!req || !req->armed)
			goto out_unlock;

		/* STATUS_RC is read-to-clear; save its result before the waiter can run. */
		status = ioread32(base + CH_STATUS_RC);
		count = ioread32(base + CH_COMPLETED) & GENMASK(23, 0);
		req->irq_status |= status;
		req->completed = count;
		atomic64_inc(&engine->irqs);
		terminal = status == U32_MAX || (status & CH_ERRORS) ||
			((status & (BIT(1) | BIT(2))) && count >= req->sgt.nents);
		if (terminal && !req->notified) {
			req->notified = true;
			/*
			 * complete() signals a result, including errors, without sleeping.
			 * It also works if the IRQ arrives before the caller starts waiting.
			 */
			if (status == U32_MAX || (status & CH_ERRORS) ||
			    !drop_completion(i % 2)) {
				if (req->entered_ns)
					req->notified_ns = ktime_get_ns();
				complete(&req->finished);
			}
		}
		/* Terminal events stay masked until the process retires the request. */
		if (!req->notified)
			iowrite32(channel_irq_mask(dev, cfg), dev->dma_base + IRQ_CH_EN_SET);
out_unlock:
		spin_unlock_irqrestore(&engine->irq_lock, flags);
	}
}

/*
 * Busy wait in process context with interrupts enabled. CH_STATUS is not
 * read-to-clear. A terminal error is a result, not a successful transfer.
 * Do not treat a transient idle observation as success without the count.
 * The same bounded stop/drain and quarantine path follows every outcome.
 */
static long dma_poll_completion(void __iomem *base, unsigned int expected,
				u32 *status, u32 *count)
{
	u64 deadline = ktime_get_ns() + (u64)DMA_TIMEOUT_MS * NSEC_PER_MSEC;

	for (;;) {
		*status = ioread32(base + CH_STATUS);
		if (*status == U32_MAX || (*status & CH_ERRORS))
			return 1;
		if (!(*status & CH_BUSY)) {
			*count = ioread32(base + CH_COMPLETED) & GENMASK(23, 0);
			if (*count >= expected)
				return 1;
		}
		if (signal_pending(current))
			return -ERESTARTSYS;
		if (ktime_get_ns() >= deadline)
			return 0;
		cpu_relax();
	}
}

/* Caller owns the physical engine until completion and stop confirmation. */
static int request_run(struct fpgagpu_dev *dev,
			const struct fpgagpu_dma_config *cfg,
			struct fpgagpu_dma_request *req)
{
	struct fpgagpu_dma_engine *engine = &dev->dma[cfg->index];
	void __iomem *base = dev->dma_base + cfg->base;
	unsigned long flags;
	u32 status, count = 0, irq_status = 0;
	u64 wait_start, wait_end;
	long waited;
	int ret, stop_ret;

	if (engine->faulted)
		return -EIO;
	status = ioread32(base + CH_STATUS);
	if (status == U32_MAX)
		return -ENODEV;
	if (status & CH_BUSY)
		return -EBUSY;

	fpgagpu_spin_lock_irqsave(dev, &engine->irq_lock, flags,
				       4 + (engine - dev->dma) % 2);
	iowrite32(channel_irq_mask(dev, cfg), dev->dma_base + IRQ_CH_EN_CLR);
	iowrite32(0, base + CH_IRQ_ENABLE);
	/* Drop old latched events before publishing the new IRQ/request association. */
	ioread32(base + CH_STATUS_RC);
	engine->active = req;
	req->armed = !dma_polling;
	/* Split the descriptor DMA address into the hardware's low/high registers. */
	iowrite32(lower_32_bits(req->desc_dma), base + CH_SG_LO);
	iowrite32(upper_32_bits(req->desc_dma), base + CH_SG_HI);
	iowrite32(0, base + CH_SG_ADJ);
	if (!dma_polling) {
		iowrite32(CH_EVENTS, base + CH_IRQ_ENABLE);
		iowrite32(channel_irq_mask(dev, cfg), dev->dma_base + IRQ_CH_EN_SET);
	}
	/* Coherent memory still needs ordering: descriptors must precede engine start. */
	dma_wmb();
	req->active = true;
	req->started = true;
	if (fpgagpu_profile_has(dev, FPGAGPU_PROFILE_PMON))
		fpgagpu_profile_pmon_start(base);
	req->start_ns = req->entered_ns ? ktime_get_ns() : 0;
	iowrite32(CH_BUSY | (dma_polling ? 0 : CH_EVENTS), base + CH_CTRL);
	spin_unlock_irqrestore(&engine->irq_lock, flags);

	/*
	 * Sleep, not a register polling loop. Return >0 on completion, 0 on timeout,
	 * or <0 on signal. msecs_to_jiffies converts ms to kernel timer ticks.
	 */
	wait_start = req->entered_ns ? ktime_get_ns() : 0;
	if (dma_polling)
		waited = dma_poll_completion(base, req->sgt.nents, &irq_status, &count);
	else
		waited = wait_for_completion_interruptible_timeout(&req->finished,
							msecs_to_jiffies(DMA_TIMEOUT_MS));
	if (wait_start) {
		wait_end = ktime_get_ns();
		req->wait_end_ns = wait_end;
		if (!dma_polling && waited > 0 && req->notified_ns) {
			fpgagpu_profile_record(dev, PROFILE_START_IRQ + cfg->index % 2,
					      req->notified_ns - req->start_ns);
			fpgagpu_profile_record(dev, PROFILE_IRQ_RESUME + cfg->index % 2,
					      wait_end - req->notified_ns);
		}
		fpgagpu_profile_record(dev, PROFILE_IRQ_WAIT + cfg->index % 2, wait_end - wait_start);
		fpgagpu_profile_record(dev, PROFILE_ENTER_WAIT + cfg->index % 2, wait_end - req->entered_ns);
	}
	/* Retire the IRQ cookie before any resource can be released/reused. */
	fpgagpu_spin_lock_irqsave(dev, &engine->irq_lock, flags,
				       4 + (engine - dev->dma) % 2);
	req->armed = false;
	iowrite32(channel_irq_mask(dev, cfg), dev->dma_base + IRQ_CH_EN_CLR);
	iowrite32(0, base + CH_IRQ_ENABLE);
	if (!dma_polling) {
		irq_status = req->irq_status;
		count = req->completed;
	}
	spin_unlock_irqrestore(&engine->irq_lock, flags);

	if (!waited) {
		atomic64_inc(&engine->timeouts);
		ret = -ETIMEDOUT;
		dev_warn(&dev->pci_dev->dev, "DMA channel %u %s timeout\n", cfg->index,
			 dma_polling ? "poll" : "IRQ");
	} else if (waited < 0) {
		ret = -EINTR; /* Hardware started: never automatically replay the ioctl. */
	} else if (irq_status == U32_MAX || (irq_status & CH_ERRORS) ||
		   count < req->sgt.nents) {
		ret = -EIO;
	} else {
		ret = 0;
	}

	/* Identical bounded retirement for both completion modes. */
	stop_ret = stop_channel(dev, cfg);
	if (fpgagpu_profile_has(dev, FPGAGPU_PROFILE_PMON))
		fpgagpu_profile_pmon_end(dev, cfg->index, base, !ret && !stop_ret);
	/* An IRQ may still hold req even after masking: wait before detaching/freeing it. */
	synchronize_irq(dev->irq);
	fpgagpu_spin_lock_irqsave(dev, &engine->irq_lock, flags,
				       4 + (engine - dev->dma) % 2);
	engine->active = NULL;
	spin_unlock_irqrestore(&engine->irq_lock, flags);
	if (stop_ret) {
		/* DMA may still touch RAM: quarantine retains pins, mappings and descriptors. */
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

/* Must run in the submitting process, where host_vaddr belongs to current->mm. */
int fpgagpu_dma_prepare(struct fpgagpu_context *ctx,
			const struct fpgagpu_dma_param *param, bool longterm, u64 entered_ns,
			struct fpgagpu_dma_request **result)
{
	struct fpgagpu_dev *dev = ctx->dev;
	const struct fpgagpu_dma_config *cfg;
	struct fpgagpu_dma_request *req;
	int ret;
	u64 prepare_ns = entered_ns ? ktime_get_ns() : 0;

	/* Subtraction-based bounds checks avoid wrapping address + size on overflow. */
	if (!param->size || param->size > DMA_MAX_BYTES || !param->host_vaddr ||
	    param->host_vaddr > (u64)ULONG_MAX - (param->size - 1) ||
	    param->ddr3_addr >= FPGAGPU_VRAM_TOTAL_SIZE ||
	    param->size > FPGAGPU_VRAM_TOTAL_SIZE - param->ddr3_addr)
		return -EINVAL;
	cfg = select_channel(ctx, param->direction);
	if (!cfg)
		return -EINVAL;
	ret = request_prepare(dev, cfg, param, longterm, entered_ns, &req);
	if (ret)
		return ret;
	build_descriptors(req, param->ddr3_addr);
	if (prepare_ns)
		fpgagpu_profile_record(dev, PROFILE_PREPARE + cfg->index % 2, ktime_get_ns() - prepare_ns);
	*result = req;
	return 0;
}

/* io_sem read side protects BARs; both synchronous callers and workers use this. */
static int dma_engine_lock(struct fpgagpu_dev *dev,
			   const struct fpgagpu_dma_config *cfg,
			   u64 entered_ns, u64 *acquired)
{
	struct fpgagpu_dma_engine *engine = &dev->dma[cfg->index];
	u64 start = entered_ns ? ktime_get_ns() : 0;

	*acquired = 0;
	if (mutex_lock_interruptible(&engine->lock))
		return -ERESTARTSYS;
	if (start) {
		*acquired = ktime_get_ns();
		fpgagpu_profile_record(dev, PROFILE_ENGINE_ACQUIRE + cfg->index % 2,
				      *acquired - start);
	}
	return 0;
}

static void dma_engine_unlock(struct fpgagpu_dev *dev,
			      const struct fpgagpu_dma_config *cfg, u64 acquired)
{
	u64 end = acquired ? ktime_get_ns() : 0;

	mutex_unlock(&dev->dma[cfg->index].lock);
	if (acquired)
		fpgagpu_profile_record(dev, PROFILE_ENGINE_HOLD + cfg->index % 2,
				      end - acquired);
}

static int dma_execute_locked(struct fpgagpu_dev *dev,
			      struct fpgagpu_dma_request *req)
{
	const struct fpgagpu_dma_config *cfg = &dma_configs[req->engine_index];
	int ret;

	lockdep_assert_held(&dev->dma[cfg->index].lock);
	ret = request_run(dev, cfg, req);
	if (req->wait_end_ns)
		fpgagpu_profile_record(dev, PROFILE_RETIRE + cfg->index % 2,
				      ktime_get_ns() - req->wait_end_ns);
	return ret;
}

int fpgagpu_dma_execute(struct fpgagpu_dev *dev, struct fpgagpu_dma_request *req)
{
	const struct fpgagpu_dma_config *cfg = &dma_configs[req->engine_index];
	u64 acquired;
	int ret;

	ret = dma_engine_lock(dev, cfg, req->entered_ns, &acquired);
	if (ret)
		return ret;
	ret = dma_execute_locked(dev, req);
	dma_engine_unlock(dev, cfg, acquired);
	return ret;
}

void fpgagpu_dma_release(struct fpgagpu_dma_request *req)
{
	/* A faulted engine owns its still-active request; never free it here. */
	if (!req->active)
		request_release(req);
}

/* Existing ioctl stays synchronous; sharing helpers does not change its ABI. */
int fpgagpu_dma_transfer(struct fpgagpu_context *ctx,
			 const struct fpgagpu_dma_param *param, u64 entered_ns)
{
	struct fpgagpu_dev *dev = ctx->dev;
	const struct fpgagpu_dma_config *cfg;
	struct fpgagpu_dma_request *req;
	u64 acquired;
	int ret;

	if (!dma_coarse_locking) {
		ret = fpgagpu_dma_prepare(ctx, param, false, entered_ns, &req);
		if (ret)
			return ret;
		ret = fpgagpu_dma_execute(dev, req);
		fpgagpu_dma_release(req);
		return ret;
	}

	/* Only the physical engine's lock is widened; other engines stay independent. */
	cfg = select_channel(ctx, param->direction);
	if (!cfg)
		return -EINVAL;
	ret = dma_engine_lock(dev, cfg, entered_ns, &acquired);
	if (ret)
		return ret;
	ret = fpgagpu_dma_prepare(ctx, param, false, entered_ns, &req);
	if (!ret) {
		ret = dma_execute_locked(dev, req);
		/* Active/quarantined requests must still retain their DMA resources. */
		fpgagpu_dma_release(req);
	}
	dma_engine_unlock(dev, cfg, acquired);
	return ret;
}

/* Probe must not revive an old, still-active engine by enabling bus mastering. */
int fpgagpu_dma_init(struct fpgagpu_dev *dev)
{
	unsigned int i;
	int ret;

	if (!dma_channel_limit || dma_channel_limit > FPGAGPU_DMA_MAX_PER_DIR)
		return -EINVAL;
	atomic_set(&dev->next_dma_context, 0);
	fpgagpu_irq_disable(dev);
	for (i = 0; i < 2; ++i) {
		unsigned int channel;

		for (channel = 0; channel < FPGAGPU_DMA_MAX_PER_DIR; ++channel) {
			struct fpgagpu_dma_config probe = { .base = i * 0x1000 + channel * 0x100 };
			u32 id = ioread32(dev->dma_base + probe.base);

			if (!fpgagpu_dma_identifier(id, i, channel))
				break;
			dev->dma_hw_channels[i]++;
			iowrite32(0, dev->dma_base + probe.base + CH_IRQ_ENABLE);
			ret = stop_channel(dev, &probe);
			if (ret)
				return ret;
		}
		if (!dev->dma_hw_channels[i])
			return -ENODEV;
		dev->dma_usable_channels[i] = min(dev->dma_hw_channels[i], dma_channel_limit);
	}
	dev->dma_irq_mask = 0;
	dev_info(&dev->pci_dev->dev, "XDMA detected %u H2C, %u C2H channels\n",
		dev->dma_hw_channels[0], dev->dma_hw_channels[1]);
	for (i = 0; i < ARRAY_SIZE(dma_configs); i++) {
		mutex_init(&dev->dma[i].lock);
		spin_lock_init(&dev->dma[i].irq_lock);
		dev->dma[i].present = i / 2 < dev->dma_hw_channels[i % 2];
		if (dev->dma[i].present)
			dev->dma_irq_mask |= channel_irq_mask(dev, &dma_configs[i]);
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
		int ret;

		if (!dev->dma[i].present)
			continue;
		ret = stop_channel(dev, &dma_configs[i]);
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
