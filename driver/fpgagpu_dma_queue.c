#include "../include/kmd/fpgagpu_core.h"
#include <linux/refcount.h>

/* Context/result ownership and pending/worker ownership are separate references. */
struct fpgagpu_dma_job {
	struct list_head pending_node;
	struct list_head context_node;
	struct fpgagpu_context *ctx;
	struct fpgagpu_dma_request *request;
	struct completion done;
	refcount_t refs;
	u64 id;
	u64 charged_bytes;
	int status;
	bool cancelled;
	bool reaping;
};

static void job_put(struct fpgagpu_dma_job *job)
{
	if (refcount_dec_and_test(&job->refs))
		kfree(job);
}

/* Caller holds dma_queue_lock; completion metadata remains charged until reaped. */
static void job_retire(struct fpgagpu_dma_job *job)
{
	struct fpgagpu_context *ctx = job->ctx;

	list_del_init(&job->context_node);
	ctx->dma_request_count--;
	ctx->dma_reserved_bytes -= job->charged_bytes;
	ctx->dev->async_jobs--;
	ctx->dev->async_reserved_bytes -= job->charged_bytes;
}

static void channel_work(struct work_struct *work)
{
	struct fpgagpu_dma_engine *engine =
		container_of(work, struct fpgagpu_dma_engine, work);
	struct fpgagpu_dev *dev = engine->dev;
	struct fpgagpu_dma_job *job;

	for (;;) {
		spin_lock(&engine->pending_lock);
		if (list_empty(&engine->pending_list)) {
			spin_unlock(&engine->pending_lock);
			return;
		}
		job = list_first_entry(&engine->pending_list,
				       struct fpgagpu_dma_job, pending_node);
		list_del_init(&job->pending_node);
		spin_unlock(&engine->pending_lock);

		/* No user virtual-address access here: SUBMIT already pinned/mapped it. */
		down_read(&dev->io_sem);
		if (dev->disconnected)
			job->status = -ENODEV;
		else if (READ_ONCE(job->cancelled))
			job->status = -ECANCELED;
		else
			job->status = fpgagpu_dma_execute(dev, job->request);
		fpgagpu_dma_release(job->request);
		job->request = NULL;
		up_read(&dev->io_sem);

		/* Publish only after stop/drain and resource cleanup; wakes all WAITers. */
		complete_all(&job->done);
		job_put(job);
	}
}

int fpgagpu_dma_queue_init(struct fpgagpu_dev *dev)
{
	unsigned int i;

	mutex_init(&dev->dma_queue_lock);
	dev->dma_wq = alloc_workqueue("fpgagpu-%s", WQ_UNBOUND | WQ_MEM_RECLAIM,
				    2, pci_name(dev->pci_dev));
	if (!dev->dma_wq)
		return -ENOMEM;
	for (i = 0; i < ARRAY_SIZE(dev->dma); ++i) {
		dev->dma[i].dev = dev;
		spin_lock_init(&dev->dma[i].pending_lock);
		INIT_LIST_HEAD(&dev->dma[i].pending_list);
		INIT_WORK(&dev->dma[i].work, channel_work);
	}
	return 0;
}

/* Device is disconnected and io_sem WRITE is NOT held while workers finish. */
void fpgagpu_dma_queue_shutdown(struct fpgagpu_dev *dev)
{
	if (dev->dma_wq) {
		destroy_workqueue(dev->dma_wq);
		dev->dma_wq = NULL;
	}
}

void fpgagpu_dma_context_init(struct fpgagpu_context *ctx)
{
	INIT_LIST_HEAD(&ctx->dma_requests);
}

void fpgagpu_dma_context_close(struct fpgagpu_context *ctx)
{
	struct fpgagpu_dev *dev = ctx->dev;
	struct fpgagpu_dma_job *job;

	mutex_lock(&dev->dma_queue_lock);
	ctx->dma_closing = true;
	list_for_each_entry(job, &ctx->dma_requests, context_node)
		WRITE_ONCE(job->cancelled, true);
	mutex_unlock(&dev->dma_queue_lock);
	/* Final file release has no concurrent ioctl on this context. */
	while (!list_empty(&ctx->dma_requests)) {
		job = list_first_entry(&ctx->dma_requests,
				       struct fpgagpu_dma_job, context_node);
		wait_for_completion(&job->done);
		mutex_lock(&dev->dma_queue_lock);
		job_retire(job);
		mutex_unlock(&dev->dma_queue_lock);
		job_put(job);
	}
}
