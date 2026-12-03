#include "../include/kmd/fpgagpu_core.h"
#include "../include/kmd/fpgagpu_profile.h"
#include "../include/kmd/fpgagpu_frequency.h"
#include <linux/idr.h>

/*
 * These are kernel callbacks/APIs, not extra system calls. Linux routes a
 * userspace open()/ioctl()/close() to the callbacks in fpgagpu_fops below.
 * Callbacks return negative errno on failure; libc reports -1 and sets errno.
 */
int queue_mode;
/* module_param exposes an insmod option/sysfs file; 0444 makes it read-only. */
module_param(queue_mode, int, 0444);
MODULE_PARM_DESC(queue_mode, "0: shared firmware queue; other modes unsupported");

struct class *g_fpgagpu_class;
static dev_t fpgagpu_dev_num;
/* IDA allocates unique small integers, used here for /dev/fpgagpuN minors. */
static DEFINE_IDA(fpgagpu_minors);

static ssize_t dma_stats_show(struct device *device,
			      struct device_attribute *attr, char *buf)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);
	s64 counters[2][5] = {};
	unsigned int faulted[2] = {}, i, d;

	for (i = 0; i < ARRAY_SIZE(dev->dma); ++i) {
		struct fpgagpu_dma_engine *engine = &dev->dma[i];

		if (!engine->present)
			continue;
		d = i % 2;
		counters[d][0] += atomic64_read(&engine->irqs);
		counters[d][1] += atomic64_read(&engine->done);
		counters[d][2] += atomic64_read(&engine->timeouts);
		counters[d][3] += atomic64_read(&engine->errors);
		counters[d][4] += atomic64_read(&engine->drain_failures);
		faulted[d] |= READ_ONCE(engine->faulted);
	}
	/* Aggregate live counters are observational, not one atomic snapshot. */
	return sysfs_emit(buf,
		"h2c_irqs=%lld c2h_irqs=%lld h2c_done=%lld c2h_done=%lld "
		"h2c_timeouts=%lld c2h_timeouts=%lld h2c_errors=%lld c2h_errors=%lld "
		"h2c_drain_failures=%lld c2h_drain_failures=%lld "
		"h2c_faulted=%u c2h_faulted=%u live_requests=%lld "
		"async_jobs=%u async_bytes=%llu\n",
		counters[0][0], counters[1][0], counters[0][1], counters[1][1],
		counters[0][2], counters[1][2], counters[0][3], counters[1][3],
		counters[0][4], counters[1][4], faulted[0], faulted[1],
		atomic64_read(&dev->live_dma_requests), READ_ONCE(dev->async_jobs),
		READ_ONCE(dev->async_reserved_bytes));
}
/* Creates dev_attr_dma_stats: reading the file calls dma_stats_show(). */
static DEVICE_ATTR_RO(dma_stats);

static ssize_t dma_profile_show(struct device *device,
			       struct device_attribute *attr, char *buf)
{
	return fpgagpu_profile_show(container_of(device, struct fpgagpu_dev, chardev), buf);
}
static DEVICE_ATTR_RO(dma_profile);

static ssize_t dma_profile_control_show(struct device *device,
			struct device_attribute *attr, char *buf)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);

	return sysfs_emit(buf, "%u\n", READ_ONCE(dev->profile_enabled));
}

static ssize_t dma_profile_control_store(struct device *device,
		struct device_attribute *attr, const char *buf, size_t count)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);
	bool start;
	int ret = kstrtobool(buf, &start);

	if (!ret)
		ret = fpgagpu_profile_control(dev, start);
	return ret ? ret : count;
}
static DEVICE_ATTR_RW(dma_profile_control);

/* Bit mask: stages=1, locks=2, PMON=4, memory=8; change only while idle. */
static ssize_t dma_profile_features_show(struct device *device,
		struct device_attribute *attr, char *buf)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);

	return sysfs_emit(buf, "%u\n", READ_ONCE(dev->profile_features));
}

static ssize_t dma_profile_features_store(struct device *device,
		struct device_attribute *attr, const char *buf, size_t count)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);
	unsigned int features;
	int ret = kstrtouint(buf, 0, &features);

	if (!ret)
		ret = fpgagpu_profile_features(dev, features);
	return ret ? ret : count;
}
static DEVICE_ATTR_RW(dma_profile_features);

static ssize_t dma_memory_show(struct device *device,
		struct device_attribute *attr, char *buf)
{
	return fpgagpu_memory_show(container_of(device, struct fpgagpu_dev, chardev), buf);
}
static DEVICE_ATTR_RO(dma_memory);

static ssize_t dma_profile_stages_show(struct device *device,
		struct device_attribute *attr, char *buf)
{
	return fpgagpu_stages_show(container_of(device, struct fpgagpu_dev, chardev), buf);
}
static DEVICE_ATTR_RO(dma_profile_stages);

static ssize_t dma_channels_show(struct device *device,
		struct device_attribute *attr, char *buf)
{
	return fpgagpu_channels_show(container_of(device, struct fpgagpu_dev, chardev), buf);
}
static DEVICE_ATTR_RO(dma_channels);

static struct attribute *fpgagpu_attrs[] = {
    &dev_attr_gpc_frequency_hz.attr,
    &dev_attr_gpc_frequency_status.attr,
	&dev_attr_dma_stats.attr,
	&dev_attr_dma_channels.attr,
	&dev_attr_dma_profile.attr,
	&dev_attr_dma_profile_control.attr,
	&dev_attr_dma_profile_features.attr,
	&dev_attr_dma_memory.attr,
	&dev_attr_dma_profile_stages.attr,
	NULL,
};
/* Builds fpgagpu_groups from fpgagpu_attrs for chardev.groups in probe. */
ATTRIBUTE_GROUPS(fpgagpu);

/*
 * Called when the final chardev reference is dropped, possibly after unbind.
 * This frees the software object; fpgagpu_release() below closes one session.
 */
static void fpgagpu_device_release(struct device *device)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);

	if (dev->minor >= 0)
		ida_free(&fpgagpu_minors, dev->minor);
	fpgagpu_profile_free(dev);
	kfree(dev);
}

static int fpgagpu_open(struct inode *inode, struct file *file)
{
	/*
	 * container_of recovers the enclosing object from a pointer to its member:
	 * addr = (char *)inode->i_cdev - offsetof(struct fpgagpu_dev, cdev).
	 */
	struct fpgagpu_dev *dev = container_of(inode->i_cdev, struct fpgagpu_dev, cdev);
	struct fpgagpu_context *ctx;
	int ret = 0;

	/*
	 * Take one software-object reference; this does not keep hardware connected.
	 * On success, the open file owns this reference until fpgagpu_release().
	 */
	get_device(&dev->chardev);

	/*
	 * Take a read lock against removal's write lock; other readers may coexist.
	 * "interruptible" means a signal can abort the wait before lock acquisition.
	 */
	if (down_read_interruptible(&dev->io_sem)) {
		/* Linux decides whether to restart open or return EINTR to userspace. */
		ret = -ERESTARTSYS;
		goto out_put;
	}

	/* Under the lock, check whether driver removal has already disconnected it. */
	if (dev->disconnected) {
		ret = -ENODEV;
		goto out_unlock;
	}

	/*
	 * kzalloc zero-fills the session. GFP_KERNEL allows sleeping to allocate;
	 * this process-context path may sleep while holding the rw_semaphore.
	 */
	ctx = kzalloc(sizeof(*ctx), GFP_KERNEL);
	if (!ctx) {
		ret = -ENOMEM;
		goto out_unlock;
	}
	ctx->dev = dev;
	fpgagpu_dma_context_init(ctx);
	init_waitqueue_head(&ctx->wait_q);

	/*
	 * Protect the short list update against other opens/releases; do not sleep.
	 * list_node embeds the list links in ctx; list_add_tail does not allocate.
	 * ctx_lock is currently used only in process context, not by the IRQ handler.
	 */
	spin_lock(&dev->ctx_lock);
	list_add_tail(&ctx->list_node, &dev->ctx_list);
	spin_unlock(&dev->ctx_lock);

	/* Save the session on struct file for later ioctl/release callbacks. */
	file->private_data = ctx;

	/* Release our read lock; other readers/references may still exist. */
	up_read(&dev->io_sem);
	return 0;

out_unlock:
	/* Error labels unwind only resources this path actually acquired. */
	up_read(&dev->io_sem);
out_put:
	/* Drop the reference acquired above because open did not succeed. */
	put_device(&dev->chardev);
	return ret;
}

static int fpgagpu_release(struct inode *inode, struct file *file)
{
	struct fpgagpu_context *ctx = file->private_data;
	struct fpgagpu_dev *dev = ctx->dev;

	/* release runs on the final file reference, not every close of a dup() fd. */
	fpgagpu_dma_context_close(ctx);
	spin_lock(&dev->ctx_lock);
	list_del(&ctx->list_node);
	spin_unlock(&dev->ctx_lock);
	kfree(ctx);
	/* May invoke fpgagpu_device_release(); no BAR access is needed here. */
	put_device(&dev->chardev);
	return 0;
}

static const struct file_operations fpgagpu_fops = {
	/* Keep module code loaded while files use it. "unlocked" ioctl needs our locks. */
	.owner = THIS_MODULE,
	.open = fpgagpu_open,
	.release = fpgagpu_release,
	.unlocked_ioctl = fpgagpu_ioctl,
	.mmap = fpgagpu_mmap,
};

static int fpgagpu_probe(struct pci_dev *pdev, const struct pci_device_id *id)
{
	struct fpgagpu_dev *dev;
	u32 head, tail;
	int ret;

	if (queue_mode)
		return -EOPNOTSUPP;
	/* Enable PCI memory access, then reserve BAR resources against other drivers. */
	ret = pci_enable_device_mem(pdev);
	if (ret)
		return ret;
	ret = pci_request_regions(pdev, "fpgagpu");
	if (ret)
		goto out_disable;

	/* Do not revive an engine left running by an earlier failed binding. */
	pci_clear_master(pdev);
	/* Device DMA addresses must fit 32 bits; DMA API supplies suitable mappings. */
	ret = dma_set_mask_and_coherent(&pdev->dev, DMA_BIT_MASK(32));
	if (ret)
		goto out_regions;
	/* Allocate one MSI vector, shared by both DMA channels and firmware events. */
	ret = pci_alloc_irq_vectors(pdev, 1, 1, PCI_IRQ_MSI);
	if (ret < 0)
		goto out_regions;

	dev = kzalloc(sizeof(*dev), GFP_KERNEL);
	if (!dev) {
		ret = -ENOMEM;
		goto out_vectors;
	}
	dev->minor = -1;
	dev->pci_dev = pdev;
	dev->disconnected = true;
	init_rwsem(&dev->io_sem);
	spin_lock_init(&dev->global_lock);
	spin_lock_init(&dev->ctx_lock);
	INIT_LIST_HEAD(&dev->ctx_list);
	init_waitqueue_head(&dev->wait_q);
	/* Starts the device reference count; unwind with put_device(), not kfree(). */
	device_initialize(&dev->chardev);
	dev->chardev.release = fpgagpu_device_release;
	dev->chardev.class = g_fpgagpu_class;
	dev->chardev.parent = &pdev->dev;
	dev->chardev.groups = fpgagpu_groups;

	if (pci_resource_len(pdev, 0) < FPGAGPU_CP_IRQ_OFFSET + 0x10 ||
	    pci_resource_len(pdev, 1) < 0x10000) {
		ret = -ENODEV;
		goto out_device;
	}
	/*
	 * __iomem marks hardware mappings for static checking, not normal RAM.
	 * Use ioread32/iowrite32 or memcpy_toio rather than plain pointer accesses.
	 */
	dev->csr_base = pci_ioremap_bar(pdev, 0);
	if (!dev->csr_base) {
		ret = -ENOMEM;
		goto out_device;
	}
	dev->dma_base = pci_ioremap_bar(pdev, 1);
	if (!dev->dma_base) {
		ret = -ENOMEM;
		goto out_csr;
	}
	/* Vector index 0 maps to a Linux IRQ number; these are different namespaces. */
	dev->irq = pci_irq_vector(pdev, 0);
	if (dev->irq < 0) {
		ret = dev->irq;
		goto out_dma;
	}
	ret = fpgagpu_dma_init(dev);
	if (ret)
		goto out_dma;
	fpgagpu_frequency_init(dev);
	ret = fpgagpu_dma_queue_init(dev);
	if (ret)
		goto out_dma;
	ret = fpgagpu_profile_init(dev);
	if (ret)
		goto out_queue;

	dev->ring = (struct fpgagpu_ring_buffer *)(dev->csr_base + FPGAGPU_RING_OFFSET);
	if (ioread32(&dev->ring->reserved[0]) != QUEUE_SIZE) {
		dev_err(&pdev->dev, "firmware ring capacity mismatch; reload matching firmware\n");
		ret = -EPROTO;
		goto out_profile;
	}
	head = ioread32(&dev->ring->head);
	tail = ioread32(&dev->ring->tail);
	if (head >= QUEUE_SIZE || tail >= QUEUE_SIZE || head != tail) {
		ret = -EBUSY;
		goto out_profile;
	}
	/* Firmware owns head; keep its indices. Bus mastering allows DMA to host RAM. */
	pci_set_master(pdev);
	/* Linux passes dev as the handler's dev_id, also used to identify free_irq(). */
	ret = request_irq(dev->irq, fpgagpu_irq_handler, 0, "fpgagpu", dev);
	if (ret)
		goto out_master;
	fpgagpu_irq_enable(dev);

	dev->minor = ida_alloc_max(&fpgagpu_minors, MAX_FPGAGPU_DEVICES - 1, GFP_KERNEL);
	if (dev->minor < 0) {
		ret = dev->minor;
		goto out_irq;
	}
	/* dev_t combines a major (driver number) and minor (this device's number). */
	dev->chardev.devt = MKDEV(MAJOR(fpgagpu_dev_num), dev->minor);
	ret = dev_set_name(&dev->chardev, "fpgagpu%d", dev->minor);
	if (ret)
		goto out_irq;
	cdev_init(&dev->cdev, &fpgagpu_fops);
	dev->cdev.owner = THIS_MODULE;
	/* Publishes the character device and ties cdev lifetime to chardev. */
	ret = cdev_device_add(&dev->cdev, &dev->chardev);
	if (ret)
		goto out_irq;

	/* Store our software object for remove(); publish ready only after setup. */
	pci_set_drvdata(pdev, dev);
	down_write(&dev->io_sem);
	dev->disconnected = false;
	up_write(&dev->io_sem);
	dev_info(&pdev->dev, "/dev/fpgagpu%d bound, MSI IRQ %d\n", dev->minor, dev->irq);
	return 0;

out_irq:
	/* Unwind in reverse acquisition order; each failure jumps to its owned stage. */
	fpgagpu_irq_disable(dev);
	free_irq(dev->irq, dev);
out_master:
	pci_clear_master(pdev);
out_profile:
	fpgagpu_profile_shutdown(dev);
out_queue:
	fpgagpu_dma_queue_shutdown(dev);
out_dma:
	pci_iounmap(pdev, dev->dma_base);
out_csr:
	pci_iounmap(pdev, dev->csr_base);
out_device:
	put_device(&dev->chardev);
out_vectors:
	pci_free_irq_vectors(pdev);
out_regions:
	pci_release_regions(pdev);
out_disable:
	pci_disable_device(pdev);
	return ret;
}

static void fpgagpu_remove(struct pci_dev *pdev)
{
	struct fpgagpu_dev *dev = pci_get_drvdata(pdev);

	/* Stop new opens; existing files can still hold the software object alive. */
	cdev_device_del(&dev->cdev, &dev->chardev);
	/* Wait for all ioctl readers, then block BAR access for the whole teardown. */
	down_write(&dev->io_sem);
	dev->disconnected = true;
	wake_up_interruptible(&dev->wait_q);
	/*
	 * Workers need the read side to observe disconnected and release queued
	 * resources. Never flush them while holding the write side they need.
	 */
	up_write(&dev->io_sem);
	fpgagpu_dma_queue_shutdown(dev);
	down_write(&dev->io_sem);
	fpgagpu_profile_shutdown(dev);
	fpgagpu_irq_disable(dev);
	/* Masking prevents new device events; synchronize_irq waits for running ISRs. */
	synchronize_irq(dev->irq);
	fpgagpu_dma_shutdown(dev);
	pci_clear_master(pdev);
	free_irq(dev->irq, dev);
	pci_iounmap(pdev, dev->dma_base);
	pci_iounmap(pdev, dev->csr_base);
	up_write(&dev->io_sem);
	pci_free_irq_vectors(pdev);
	pci_release_regions(pdev);
	pci_disable_device(pdev);
	pci_set_drvdata(pdev, NULL);
	/* Open files retain their references; their later ioctls see disconnected. */
	put_device(&dev->chardev);
}

static const struct pci_device_id fpgagpu_pci_id_table[] = {
	{ PCI_DEVICE(0x10ee, 0x7021) },
	{ PCI_DEVICE(0x10ee, 0x7022) },
	{ }
};
/* Export supported PCI IDs so module loading tools can match this driver. */
MODULE_DEVICE_TABLE(pci, fpgagpu_pci_id_table);

static struct pci_driver fpgagpu_pci_driver = {
	.name = "fpgagpu",
	.id_table = fpgagpu_pci_id_table,
	.probe = fpgagpu_probe,
	.remove = fpgagpu_remove,
};

/* __init code may be discarded after module initialization succeeds. */
static int __init fpgagpu_core_init(void)
{
	int ret;

	ret = alloc_chrdev_region(&fpgagpu_dev_num, 0, MAX_FPGAGPU_DEVICES, "fpgagpu");
	if (ret)
		return ret;
	g_fpgagpu_class = class_create("fpgagpu_class");
	/* Some APIs encode an errno in a pointer: IS_ERR tests it, PTR_ERR extracts it. */
	if (IS_ERR(g_fpgagpu_class)) {
		ret = PTR_ERR(g_fpgagpu_class);
		goto out_region;
	}
	ret = pci_register_driver(&fpgagpu_pci_driver);
	if (ret)
		goto out_class;
	return 0;
out_class:
	class_destroy(g_fpgagpu_class);
out_region:
	unregister_chrdev_region(fpgagpu_dev_num, MAX_FPGAGPU_DEVICES);
	return ret;
}

/* Unregister PCI first so remove() finishes before shared class/IDs disappear. */
static void __exit fpgagpu_core_exit(void)
{
	pci_unregister_driver(&fpgagpu_pci_driver);
	class_destroy(g_fpgagpu_class);
	unregister_chrdev_region(fpgagpu_dev_num, MAX_FPGAGPU_DEVICES);
	ida_destroy(&fpgagpu_minors);
}
/* Register module load/unload entry points; probe/remove run per matched device. */
module_init(fpgagpu_core_init);
module_exit(fpgagpu_core_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("FPGA GPU PCIe driver");
