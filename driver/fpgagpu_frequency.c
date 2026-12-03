#include "../include/kmd/fpgagpu_frequency.h"
#include <linux/capability.h>

#define FREQ_CAP 0x28
#define FREQ_REQUEST 0x2c
#define FREQ_STATUS 0x30
#define FREQ_HZ 0x34
#define FREQ_TRANSITIONS 0x38
#define FREQ_SEQ 0x3c
#define FREQ_CYCLES 0x40
#define FREQ_FAILURES 0x44
#define FREQ_EDGES 0x48
#define FREQ_TARGET 0x4c
#define FREQ_BUSY BIT(0)
#define FREQ_DONE BIT(1)
#define FREQ_FAULT BIT(3)

static bool frequency_drop_wakeup;
module_param(frequency_drop_wakeup, bool, 0600);
MODULE_PARM_DESC(frequency_drop_wakeup, "Test only: drop the next matching frequency completion wakeup");

static u32 frequency_read(struct fpgagpu_dev *dev, u32 offset)
{
	return ioread32(dev->csr_base + FPGAGPU_CP_IRQ_OFFSET + offset);
}

void fpgagpu_frequency_init(struct fpgagpu_dev *dev)
{
	mutex_init(&dev->frequency_lock);
	spin_lock_init(&dev->frequency_irq_lock);
	init_completion(&dev->frequency_finished);
	atomic64_set(&dev->frequency_wakeups, 0);
	if (pci_resource_len(dev->pci_dev, 0) >= FPGAGPU_CP_IRQ_OFFSET + 0x50)
		dev->frequency_supported = frequency_read(dev, FREQ_CAP) == 0x46530001;
}

/* XDMA may ACK a user source before its request register is read. Check the
 * persistent sequence on any device MSI while a transition is outstanding.
 */
void fpgagpu_frequency_irq(struct fpgagpu_dev *dev)
{
	unsigned long flags;
	u32 seq;

	if (!dev->frequency_supported || !READ_ONCE(dev->frequency_waiting))
		return;
	seq = frequency_read(dev, FREQ_SEQ);
	spin_lock_irqsave(&dev->frequency_irq_lock, flags);
	if (dev->frequency_waiting && seq == dev->frequency_expected) {
		if (xchg(&frequency_drop_wakeup, false)) {
			/* Ignore this entire sequence, including unrelated shared MSIs. */
			dev->frequency_waiting = false;
			spin_unlock_irqrestore(&dev->frequency_irq_lock, flags);
			return;
		}
		dev->frequency_waiting = false;
		atomic64_inc(&dev->frequency_wakeups);
		/* Complete under this lock: a timed-out caller cannot re-arm the
		 * completion between our sequence check and the wakeup.
		 */
		complete(&dev->frequency_finished);
	}
	spin_unlock_irqrestore(&dev->frequency_irq_lock, flags);
}

/* Lock order: io_sem read -> frequency_lock -> frequency_irq_lock. IRQ takes
 * only the last lock. DMA engines never take frequency_lock.
 */
static int frequency_lock(struct fpgagpu_dev *dev)
{
	if (down_read_interruptible(&dev->io_sem))
		return -ERESTARTSYS;
	if (dev->disconnected) {
		up_read(&dev->io_sem);
		return -ENODEV;
	}
	if (mutex_lock_interruptible(&dev->frequency_lock)) {
		up_read(&dev->io_sem);
		return -ERESTARTSYS;
	}
	return 0;
}

static void frequency_unlock(struct fpgagpu_dev *dev)
{
	mutex_unlock(&dev->frequency_lock);
	up_read(&dev->io_sem);
}

static ssize_t gpc_frequency_hz_show(struct device *device,
		struct device_attribute *attr, char *buf)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);
	int ret = frequency_lock(dev);

	if (ret)
		return ret;
	if (dev->frequency_supported)
		ret = sysfs_emit(buf, "%u\n", frequency_read(dev, FREQ_HZ));
	else
		ret = -EOPNOTSUPP;
	frequency_unlock(dev);
	return ret;
}

static ssize_t gpc_frequency_hz_store(struct device *device,
		struct device_attribute *attr, const char *buf, size_t count)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);
	unsigned long flags;
	u32 hz, status, expected;
	int ret;

	if (!capable(CAP_SYS_ADMIN))
		return -EPERM;
	ret = kstrtou32(buf, 10, &hz);
	if (ret || (hz != 62500000 && hz != 125000000))
		return -EINVAL;
	ret = frequency_lock(dev);
	if (ret)
		return ret;
	if (!dev->frequency_supported) {
		ret = -EOPNOTSUPP;
		goto out;
	}
	status = frequency_read(dev, FREQ_STATUS);
	if (dev->frequency_failed || (status & FREQ_FAULT)) {
		ret = -EIO;
		goto out;
	}
	if (status & FREQ_BUSY) {
		ret = -EBUSY;
		goto out;
	}
	expected = frequency_read(dev, FREQ_SEQ) + 1;
	/* Arming and IRQ completion share a short spinlock. No sleeping lock is
	 * held by the ISR, and a late IRQ cannot finish a different sequence.
	 */
	spin_lock_irqsave(&dev->frequency_irq_lock, flags);
	reinit_completion(&dev->frequency_finished);
	dev->frequency_expected = expected;
	dev->frequency_waiting = true;
	spin_unlock_irqrestore(&dev->frequency_irq_lock, flags);
	iowrite32(hz, dev->csr_base + FPGAGPU_CP_IRQ_OFFSET + FREQ_REQUEST);
	frequency_read(dev, FREQ_STATUS); /* Flush the posted command. */
	/* The hardware bounds drain/release to 100 ms each. Finish this one
	 * transaction before returning, even if the writing task receives a signal.
	 */
	ret = wait_for_completion_timeout(&dev->frequency_finished,
					  msecs_to_jiffies(500)) ? 0 : -ETIMEDOUT;
	spin_lock_irqsave(&dev->frequency_irq_lock, flags);
	dev->frequency_waiting = false;
	spin_unlock_irqrestore(&dev->frequency_irq_lock, flags);
	if (ret) {
		dev->frequency_failed = true; /* No polling fallback or automatic replay. */
		dev_warn(&dev->pci_dev->dev, "frequency IRQ timeout; frequency writes disabled until rebind\n");
		goto out;
	}
	status = frequency_read(dev, FREQ_STATUS);
	if (frequency_read(dev, FREQ_SEQ) != dev->frequency_expected ||
	    !(status & FREQ_DONE) || (status & FREQ_BUSY)) {
		dev->frequency_failed = true;
		ret = -EPROTO;
		goto out;
	}
	switch ((status >> 8) & 0xff) {
	case 0:
		ret = frequency_read(dev, FREQ_HZ) == hz ? 0 : -EPROTO;
		if (ret)
			dev->frequency_failed = true;
		break;
	case 1:
		ret = -EINVAL;
		break;
	case 2:
		ret = -EBUSY; /* Old clock verified; workload may still run. */
		break;
	default:
		ret = -EIO; /* Hardware keeps ingress frozen on a fault. */
		break;
	}
out:
	frequency_unlock(dev);
	return ret ? ret : count;
}
DEVICE_ATTR_RW(gpc_frequency_hz);

static ssize_t gpc_frequency_status_show(struct device *device,
		struct device_attribute *attr, char *buf)
{
	struct fpgagpu_dev *dev = container_of(device, struct fpgagpu_dev, chardev);
	int ret = frequency_lock(dev);

	if (ret)
		return ret;
	if (!dev->frequency_supported)
		ret = sysfs_emit(buf, "supported=0\n");
	else
		ret = sysfs_emit(buf, "supported=1 current_hz=%u target_hz=%u status=0x%x "
			"seq=%u transitions=%u failures=%u last_ref_cycles=%u measured_edges=%u "
			"irq_completions=%lld driver_failed=%u\n",
			frequency_read(dev, FREQ_HZ), frequency_read(dev, FREQ_TARGET),
			frequency_read(dev, FREQ_STATUS), frequency_read(dev, FREQ_SEQ),
			frequency_read(dev, FREQ_TRANSITIONS), frequency_read(dev, FREQ_FAILURES),
			frequency_read(dev, FREQ_CYCLES), frequency_read(dev, FREQ_EDGES),
			atomic64_read(&dev->frequency_wakeups), dev->frequency_failed);
	frequency_unlock(dev);
	return ret;
}
DEVICE_ATTR_RO(gpc_frequency_status);
