#include "../include/kmd/fpgagpu_core.h"
#include <linux/idr.h>

int queue_mode;
module_param(queue_mode, int, 0444);
MODULE_PARM_DESC(queue_mode, "0: shared firmware queue; other modes unsupported");

struct class *g_fpgagpu_class;
static dev_t fpgagpu_dev_num;
static DEFINE_IDA(fpgagpu_minors);

static ssize_t dma_stats_show(struct device *device,
			      struct device_attribute *attr, char *buf)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);
	struct fpgagpu_dma_engine *h = &dev->dma[0], *c = &dev->dma[1];

	return sysfs_emit(buf,
		"h2c_irqs=%lld c2h_irqs=%lld h2c_done=%lld c2h_done=%lld "
		"h2c_timeouts=%lld c2h_timeouts=%lld h2c_errors=%lld c2h_errors=%lld "
		"h2c_drain_failures=%lld c2h_drain_failures=%lld "
		"h2c_faulted=%u c2h_faulted=%u live_requests=%lld\n",
		atomic64_read(&h->irqs), atomic64_read(&c->irqs),
		atomic64_read(&h->done), atomic64_read(&c->done),
		atomic64_read(&h->timeouts), atomic64_read(&c->timeouts),
		atomic64_read(&h->errors), atomic64_read(&c->errors),
		atomic64_read(&h->drain_failures), atomic64_read(&c->drain_failures),
		READ_ONCE(h->faulted), READ_ONCE(c->faulted),
		atomic64_read(&dev->live_dma_requests));
}
static DEVICE_ATTR_RO(dma_stats);
static struct attribute *fpgagpu_attrs[] = {
	&dev_attr_dma_stats.attr,
	NULL,
};
ATTRIBUTE_GROUPS(fpgagpu);

/* The cdev parent and open files keep this object alive after PCI unbind. */
static void fpgagpu_device_release(struct device *device)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);

	if (dev->minor >= 0)
		ida_free(&fpgagpu_minors, dev->minor);
	kfree(dev);
}

static int fpgagpu_open(struct inode *inode, struct file *file)
{
	struct fpgagpu_dev *dev = container_of(inode->i_cdev, struct fpgagpu_dev, cdev);
	struct fpgagpu_context *ctx;
	int ret = 0;

	get_device(&dev->chardev);
	if (down_read_interruptible(&dev->io_sem)) {
		ret = -ERESTARTSYS;
		goto out_put;
	}
	if (dev->disconnected) {
		ret = -ENODEV;
		goto out_unlock;
	}
	ctx = kzalloc(sizeof(*ctx), GFP_KERNEL);
	if (!ctx) {
		ret = -ENOMEM;
		goto out_unlock;
	}
	ctx->dev = dev;
	init_waitqueue_head(&ctx->wait_q);
	spin_lock(&dev->ctx_lock);
	list_add_tail(&ctx->list_node, &dev->ctx_list);
	spin_unlock(&dev->ctx_lock);
	file->private_data = ctx;
	up_read(&dev->io_sem);
	return 0;

out_unlock:
	up_read(&dev->io_sem);
out_put:
	put_device(&dev->chardev);
	return ret;
}

static int fpgagpu_release(struct inode *inode, struct file *file)
{
	struct fpgagpu_context *ctx = file->private_data;
	struct fpgagpu_dev *dev = ctx->dev;

	spin_lock(&dev->ctx_lock);
	list_del(&ctx->list_node);
	spin_unlock(&dev->ctx_lock);
	kfree(ctx);
	put_device(&dev->chardev);
	return 0;
}

static const struct file_operations fpgagpu_fops = {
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
	ret = pci_enable_device_mem(pdev);
	if (ret)
		return ret;
	ret = pci_request_regions(pdev, "fpgagpu");
	if (ret)
		goto out_disable;

	/* Do not revive an engine left running by an earlier failed binding. */
	pci_clear_master(pdev);
	ret = dma_set_mask_and_coherent(&pdev->dev, DMA_BIT_MASK(32));
	if (ret)
		goto out_regions;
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
	dev->irq = pci_irq_vector(pdev, 0);
	if (dev->irq < 0) {
		ret = dev->irq;
		goto out_dma;
	}
	ret = fpgagpu_dma_init(dev);
	if (ret)
		goto out_dma;

	dev->ring = (struct fpgagpu_ring_buffer *)(dev->csr_base + FPGAGPU_RING_OFFSET);
	if (ioread32(&dev->ring->reserved[0]) != QUEUE_SIZE) {
		dev_err(&pdev->dev, "firmware ring capacity mismatch; reload matching firmware\n");
		ret = -EPROTO;
		goto out_dma;
	}
	head = ioread32(&dev->ring->head);
	tail = ioread32(&dev->ring->tail);
	if (head >= QUEUE_SIZE || tail >= QUEUE_SIZE || head != tail) {
		ret = -EBUSY;
		goto out_dma;
	}
	/* Firmware owns head; do not reset its indices during a rebind. */
	pci_set_master(pdev);
	ret = request_irq(dev->irq, fpgagpu_irq_handler, 0, "fpgagpu", dev);
	if (ret)
		goto out_master;
	fpgagpu_irq_enable(dev);

	dev->minor = ida_alloc_max(&fpgagpu_minors, MAX_FPGAGPU_DEVICES - 1, GFP_KERNEL);
	if (dev->minor < 0) {
		ret = dev->minor;
		goto out_irq;
	}
	dev->chardev.devt = MKDEV(MAJOR(fpgagpu_dev_num), dev->minor);
	ret = dev_set_name(&dev->chardev, "fpgagpu%d", dev->minor);
	if (ret)
		goto out_irq;
	cdev_init(&dev->cdev, &fpgagpu_fops);
	dev->cdev.owner = THIS_MODULE;
	ret = cdev_device_add(&dev->cdev, &dev->chardev);
	if (ret)
		goto out_irq;

	pci_set_drvdata(pdev, dev);
	down_write(&dev->io_sem);
	dev->disconnected = false;
	up_write(&dev->io_sem);
	dev_info(&pdev->dev, "/dev/fpgagpu%d bound, MSI IRQ %d\n", dev->minor, dev->irq);
	return 0;

out_irq:
	fpgagpu_irq_disable(dev);
	free_irq(dev->irq, dev);
out_master:
	pci_clear_master(pdev);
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

	cdev_device_del(&dev->cdev, &dev->chardev);
	down_write(&dev->io_sem);
	dev->disconnected = true;
	wake_up_interruptible(&dev->wait_q);
	fpgagpu_irq_disable(dev);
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
	put_device(&dev->chardev);
}

static const struct pci_device_id fpgagpu_pci_id_table[] = {
	{ PCI_DEVICE(0x10ee, 0x7021) },
	{ }
};
MODULE_DEVICE_TABLE(pci, fpgagpu_pci_id_table);

static struct pci_driver fpgagpu_pci_driver = {
	.name = "fpgagpu",
	.id_table = fpgagpu_pci_id_table,
	.probe = fpgagpu_probe,
	.remove = fpgagpu_remove,
};

static int __init fpgagpu_core_init(void)
{
	int ret;

	ret = alloc_chrdev_region(&fpgagpu_dev_num, 0, MAX_FPGAGPU_DEVICES, "fpgagpu");
	if (ret)
		return ret;
	g_fpgagpu_class = class_create("fpgagpu_class");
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

static void __exit fpgagpu_core_exit(void)
{
	pci_unregister_driver(&fpgagpu_pci_driver);
	class_destroy(g_fpgagpu_class);
	unregister_chrdev_region(fpgagpu_dev_num, MAX_FPGAGPU_DEVICES);
	ida_destroy(&fpgagpu_minors);
}
module_init(fpgagpu_core_init);
module_exit(fpgagpu_core_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("FPGA GPU PCIe driver");
