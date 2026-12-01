#include "../include/kmd/fpgagpu_core.h"

/* Direction-specific settings; the transfer lifecycle is shared. */
struct fpgagpu_dma_channel {
    u32 ctrl;
    u32 status;
    u32 sg_lo;
    u32 sg_hi;
    u32 sg_adj;
    enum dma_data_direction dma_dir;
    unsigned int gup_flags;
};

static const struct fpgagpu_dma_channel h2c_channel = {
    .ctrl = XDMA_H2C_CHAN0_CTRL,
    .status = XDMA_H2C_CHAN0_STATUS,
    .sg_lo = XDMA_H2C_CHAN0_SG_LO,
    .sg_hi = XDMA_H2C_CHAN0_SG_HI,
    .sg_adj = XDMA_H2C_CHAN0_SG_ADJ,
    .dma_dir = DMA_TO_DEVICE,
    .gup_flags = 0,
};

static const struct fpgagpu_dma_channel c2h_channel = {
    .ctrl = XDMA_C2H_CHAN0_CTRL,
    .status = XDMA_C2H_CHAN0_STATUS,
    .sg_lo = XDMA_C2H_CHAN0_SG_LO,
    .sg_hi = XDMA_C2H_CHAN0_SG_HI,
    .sg_adj = XDMA_C2H_CHAN0_SG_ADJ,
    .dma_dir = DMA_FROM_DEVICE,
    .gup_flags = FOLL_WRITE,
};

static const struct fpgagpu_dma_channel *
fpgagpu_dma_select_channel(u32 direction)
{
    switch (direction) {
    case FPGAGPU_DMA_TO_DEVICE:
        return &h2c_channel;
    case FPGAGPU_DMA_FROM_DEVICE:
        return &c2h_channel;
    default:
        return NULL;
    }
}

/*
 * Caller holds dma_mutex. Handles partial preparation, or a transfer whose
 * hardware accesses have finished. dirty is false for preparation failures.
 * This function releases resources; it does not stop the DMA engine.
 */
static void fpgagpu_dma_release(
    struct fpgagpu_dev *dev,
    const struct fpgagpu_dma_channel *channel,
    bool dirty
)
{
    int i;

    if (dev->sgl_nents > 0) {
        /* Unmap takes the original entry count, not the mapped segment count. */
        dma_unmap_sg(&dev->pci_dev->dev, dev->sgl,
                     dev->num_pinned_pages, channel->dma_dir);
        dev->sgl_nents = 0;
    }

    kfree(dev->sgl);
    dev->sgl = NULL;

    for (i = 0; i < dev->num_pinned_pages; i++) {
        if (dirty)
            set_page_dirty_lock(dev->pinned_pages[i]);
        put_page(dev->pinned_pages[i]);
    }
    dev->num_pinned_pages = 0;
}

/*
 * Caller holds dma_mutex and starts with no per-transfer resources.
 * On success the caller owns the prepared resources; on failure none remain.
 * No hardware transfer is started here.
 */
static int fpgagpu_dma_prepare(
    struct fpgagpu_dev *dev,
    const struct fpgagpu_dma_channel *channel,
    const struct fpgagpu_dma_param *dma_param
)
{
    unsigned int page_offset, remaining;
    int num_pages, pinned, i;
    int ret;

    page_offset = offset_in_page((unsigned long)dma_param->host_vaddr);
    num_pages = DIV_ROUND_UP(page_offset + dma_param->size, PAGE_SIZE);
    if (num_pages > 8192)
        return -EINVAL;

    /* Keep a negative error out of the owned-page count. */
    pinned = get_user_pages_fast((unsigned long)dma_param->host_vaddr & PAGE_MASK,
                                 num_pages, channel->gup_flags,
                                 dev->pinned_pages);
    if (pinned < 0) {
        pr_err("fpgagpu-Core: get_user_pages_fast failed: %d\n", pinned);
        return pinned;
    }

    dev->num_pinned_pages = pinned;
    if (pinned != num_pages) {
        ret = -EFAULT;
        goto out_release;
    }

    dev->sgl = kmalloc_array(pinned, sizeof(*dev->sgl), GFP_KERNEL);
    if (!dev->sgl) {
        ret = -ENOMEM;
        goto out_release;
    }

    sg_init_table(dev->sgl, pinned);
    remaining = dma_param->size;
    for (i = 0; i < pinned; i++) {
        unsigned int length = min_t(unsigned int, remaining, PAGE_SIZE - page_offset);

        sg_set_page(&dev->sgl[i], dev->pinned_pages[i], length, page_offset);
        remaining -= length;
        page_offset = 0;
    }

    dev->sgl_nents = dma_map_sg(&dev->pci_dev->dev, dev->sgl, pinned,
                               channel->dma_dir);
    if (!dev->sgl_nents) {
        pr_err("fpgagpu-Core: dma_map_sg failed\n");
        ret = -ENOMEM;
        goto out_release;
    }

    return 0;

out_release:
    fpgagpu_dma_release(dev, channel, false);
    return ret;
}

static void fpgagpu_dma_build_descriptors(
    struct fpgagpu_dev *dev,
    const struct fpgagpu_dma_channel *channel,
    const struct fpgagpu_dma_param *dma_param
)
{
    struct scatterlist *sg;
    u64 cur_ddr3 = dma_param->ddr3_addr;
    int i;

    for_each_sg(dev->sgl, sg, dev->sgl_nents, i) {
        u32 len = sg_dma_len(sg);

        if (channel->dma_dir == DMA_TO_DEVICE) {
            dev->desc_ring[i].src_addr = sg_dma_address(sg);
            dev->desc_ring[i].dst_addr = cur_ddr3;
        } else {
            dev->desc_ring[i].src_addr = cur_ddr3;
            dev->desc_ring[i].dst_addr = sg_dma_address(sg);
        }
        cur_ddr3 += len;
        dev->desc_ring[i].bytes = len;
        dev->desc_ring[i].control = XDMA_DESC_MAGIC;

        if (i < dev->sgl_nents - 1) {
            dev->desc_ring[i].next_desc = dev->desc_ring_dma_addr + (i + 1) * sizeof(struct xdma_desc);
        } else {
            dev->desc_ring[i].next_desc = 0;
            dev->desc_ring[i].control |= XDMA_DESC_EOP;
        }
    }
}

/* dma_param is a kernel copy owned by the synchronous caller. */
int fpgagpu_dma_transfer(struct fpgagpu_dev *dev, const struct fpgagpu_dma_param *dma_param)
{
    const struct fpgagpu_dma_channel *channel;
    int timeout;
    int ret;

    if (dma_param->size == 0 || dma_param->host_vaddr == 0)
        return -EINVAL;
    if (dma_param->size > 32 * 1024 * 1024)
        return -EINVAL;
    if (dma_param->host_vaddr > (u64)ULONG_MAX - (dma_param->size - 1))
        return -EINVAL;

    channel = fpgagpu_dma_select_channel(dma_param->direction);
    if (!channel)
        return -EINVAL;

    // before DMA starts, user might interrupt waiting for the lock, so use interruptible mutex
    if (mutex_lock_interruptible(&dev->dma_mutex))
        return -ERESTARTSYS;

    if (dma_param->ddr3_addr >= FPGAGPU_VRAM_TOTAL_SIZE ||
        dma_param->ddr3_addr > FPGAGPU_VRAM_TOTAL_SIZE - dma_param->size) {
        ret = -EINVAL;
        goto out_unlock;
    }

    ret = fpgagpu_dma_prepare(dev, channel, dma_param);
    if (ret)
        goto out_unlock;

    fpgagpu_dma_build_descriptors(dev, channel, dma_param);

    iowrite32(lower_32_bits(dev->desc_ring_dma_addr), dev->dma_base + channel->sg_lo);
    iowrite32(upper_32_bits(dev->desc_ring_dma_addr), dev->dma_base + channel->sg_hi);
    iowrite32(0, dev->dma_base + channel->sg_adj);
    iowrite32(1, dev->dma_base + channel->ctrl);

    /* Existing polling behavior; stop/drain validation is a separate fix. */
    timeout = 10000000;
    while ((ioread32(dev->dma_base + channel->status) & 1) != 0 && --timeout > 0)
        cpu_relax();
    iowrite32(0, dev->dma_base + channel->ctrl);

    /*
     * TODO: Prove the engine is quiescent before release, including on timeout.
     * A stop write alone is not proof that DMA has finished.
     */
    fpgagpu_dma_release(dev, channel, channel->dma_dir == DMA_FROM_DEVICE);

    if (timeout == 0) {
        pr_err("fpgagpu-Core: DMA transfer timed out!\n");
        ret = -ETIMEDOUT;
    }

out_unlock:
    mutex_unlock(&dev->dma_mutex);
    return ret;
}
