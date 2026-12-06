#include "../include/kmd/fpgagpu_core.h"
#include "../include/kmd/fpgagpu_profile.h"
#include <linux/refcount.h>
#include <linux/sched.h>
#include "fpgagpu_dispatch_trace.h"

/* Diagnostic ablation: break a worker's continuous per-engine queue drain. */
static bool dma_worker_yield_each;
module_param(dma_worker_yield_each, bool, 0644);
MODULE_PARM_DESC(dma_worker_yield_each, "Force async DMA worker to schedule after every job");

/* Context/result ownership and pending/worker ownership are separate references. */
struct fpgagpu_dma_job {
	struct list_head pending_node;
	struct list_head context_node;
	struct list_head cleanup_node; /* completed DMA resources awaiting WAIT/close */
	struct fpgagpu_context *ctx;
	struct fpgagpu_dev *dev;
	struct fpgagpu_dma_request *request;
	struct completion done;
	refcount_t refs;
	u64 id;
	u64 charged_bytes;
	int status;
	bool cancelled;
	bool reaping;
	bool memory_profiled;
	bool result_counted;
};

static void job_put(struct fpgagpu_dma_job *job)
{
	if (refcount_dec_and_test(&job->refs)) {
		if (job->memory_profiled)
			fpgagpu_memory_change(job->dev, MEM_JOB, -(s64)sizeof(*job));
		kfree(job);
	}
}

/* Caller holds dma_queue_lock; completion metadata remains charged until reaped. */
static void job_uncharge(struct fpgagpu_dma_job *job)
{
	struct fpgagpu_context *ctx = job->ctx;

	ctx->dma_request_count--;
	ctx->dma_reserved_bytes -= job->charged_bytes;
	ctx->dev->async_jobs--;
	ctx->dev->async_reserved_bytes -= job->charged_bytes;
	if (job->memory_profiled)
		fpgagpu_memory_change(ctx->dev, MEM_RESERVED, -(s64)job->charged_bytes);
}

/* io_sem protects DMA API teardown. dma_queue_lock serializes only detachment;
 * expensive cleanup runs outside the shared metadata lock. */
static struct fpgagpu_dma_request *job_detach_request(struct fpgagpu_dma_job *job)
{
	struct fpgagpu_dma_request *req = job->request;

	lockdep_assert_held(&job->dev->dma_queue_lock);
	if (req) {
		list_del_init(&job->cleanup_node);
		job->request = NULL;
	}
	return req;
}

static void job_cleanup(struct fpgagpu_dma_job *job)
{
	struct fpgagpu_dev *dev = job->dev;
	struct fpgagpu_dma_request *req;

	/* Never hold this read lock while waiting for worker completion. */
	down_read(&dev->io_sem);
	mutex_lock(&dev->dma_queue_lock);
	req = job_detach_request(job);
	mutex_unlock(&dev->dma_queue_lock);
	if (req)
		fpgagpu_dma_release(req);
	up_read(&dev->io_sem);
}

/* Workers have drained; removal owns io_sem for writing. Release mappings
 * before PCI/DMA teardown, but preserve old-fd result records. */
void fpgagpu_dma_cleanup_completed(struct fpgagpu_dev *dev)
{
	struct fpgagpu_dma_job *job;
	struct fpgagpu_dma_request *req;

	lockdep_assert_held_write(&dev->io_sem);
	for (;;) {
		mutex_lock(&dev->dma_queue_lock);
		if (list_empty(&dev->dma_cleanup_list)) {
			mutex_unlock(&dev->dma_queue_lock);
			break;
		}
		job = list_first_entry(&dev->dma_cleanup_list,
				       struct fpgagpu_dma_job, cleanup_node);
		req = job_detach_request(job);
		mutex_unlock(&dev->dma_queue_lock);
		fpgagpu_dma_release(req);
	}
}

static void job_retire(struct fpgagpu_dma_job *job)
{
	WARN_ON_ONCE(job->request || !list_empty(&job->cleanup_node));
	if (job->result_counted)
		fpgagpu_memory_change(job->ctx->dev, MEM_RESULTS, -1);
	list_del_init(&job->context_node);
	job_uncharge(job);
}

static struct fpgagpu_dma_job *find_job(struct fpgagpu_context *ctx, u64 id)
{
	struct fpgagpu_dma_job *job;

	list_for_each_entry(job, &ctx->dma_requests, context_node)
		if (job->id == id)
			return job;
	return NULL;
}

static void channel_work(struct work_struct *work)
{
	struct fpgagpu_dma_engine *engine =
		container_of(work, struct fpgagpu_dma_engine, work);
	struct fpgagpu_dev *dev = engine->dev;
	struct fpgagpu_dma_job *job;

	for (;;) {
		u64 trace_id;

		spin_lock(&engine->pending_lock);
		if (list_empty(&engine->pending_list)) {
			spin_unlock(&engine->pending_lock);
			return;
		}
		job = list_first_entry(&engine->pending_list,
				       struct fpgagpu_dma_job, pending_node);
		list_del_init(&job->pending_node);
		trace_id = fpgagpu_dispatch_request(DISPATCH_DEQUEUE, job->request);
		if (job->memory_profiled)
			fpgagpu_memory_change(dev, MEM_PENDING, -1);
		spin_unlock(&engine->pending_lock);

		/* No user virtual-address access here: SUBMIT already pinned/mapped it. */
		down_read(&dev->io_sem);
		if (dev->disconnected)
			job->status = -ENODEV;
		else if (READ_ONCE(job->cancelled))
			job->status = -ECANCELED;
		else
			job->status = fpgagpu_dma_execute(dev, job->request);
		/* A failed drain transfers ownership to engine quarantine, not WAIT.
		 * Otherwise retain private resources on the completed job until
		 * WAIT/close (or remove). Publish only after ownership is settled. */
		if (fpgagpu_dma_request_active(job->request))
			job->request = NULL;
		else {
			mutex_lock(&dev->dma_queue_lock);
			list_add_tail(&job->cleanup_node, &dev->dma_cleanup_list);
			mutex_unlock(&dev->dma_queue_lock);
		}
		up_read(&dev->io_sem);

		/* Hardware is retired (or quarantined); WAIT cleans up before returning. */
		if (job->memory_profiled) {
			fpgagpu_memory_change(dev, MEM_RESULTS, 1);
			job->result_counted = true;
		}
		fpgagpu_dispatch_emit(DISPATCH_PUBLISH, engine - dev->dma, trace_id);
		complete_all(&job->done);
		job_put(job);
		if (READ_ONCE(dma_worker_yield_each))
			schedule();
	}
}

int fpgagpu_dma_queue_init(struct fpgagpu_dev *dev)
{
	unsigned int i;

	mutex_init(&dev->dma_queue_lock);
	INIT_LIST_HEAD(&dev->dma_cleanup_list);
	dev->dma_wq = alloc_workqueue("fpgagpu-%s", WQ_UNBOUND | WQ_MEM_RECLAIM | WQ_SYSFS,
				    dev->dma_usable_channels[0] + dev->dma_usable_channels[1], pci_name(dev->pci_dev));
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
	unsigned int direction, slot = (unsigned int)atomic_inc_return(&ctx->dev->next_dma_context) - 1;

	/* One direction stays FIFO on one engine for the lifetime of this open(). */
	for (direction = 0; direction < 2; ++direction)
		ctx->dma_engine[direction] = fpgagpu_dma_index(direction,
			slot % ctx->dev->dma_usable_channels[direction]);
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
		job_cleanup(job);
		mutex_lock(&dev->dma_queue_lock);
		job_retire(job);
		mutex_unlock(&dev->dma_queue_lock);
		job_put(job);
	}
}

/* io_sem read side is held by the caller, through preparation and publication. */
int fpgagpu_dma_submit(struct fpgagpu_context *ctx, void __user *arg)
{
	struct fpgagpu_dev *dev = ctx->dev;
	struct fpgagpu_dma_submit input;
	struct fpgagpu_dma_engine *engine;
	struct fpgagpu_dma_job *job;
	int ret;

	if (copy_from_user(&input, arg, sizeof(input)))
		return -EFAULT;
	if (!input.request_id || input.flags || input.reserved ||
	    input.transfer.direction > FPGAGPU_DMA_FROM_DEVICE ||
	    !input.transfer.size || input.transfer.size > FPGAGPU_DMA_ASYNC_MAX_BYTES)
		return -EINVAL;
	engine = &dev->dma[ctx->dma_engine[input.transfer.direction]];
	if (READ_ONCE(engine->faulted))
		return -EIO;
	job = kzalloc(sizeof(*job), GFP_KERNEL);
	if (!job)
		return -ENOMEM;
	job->ctx = ctx;
	job->dev = dev;
	job->memory_profiled = fpgagpu_profile_has(dev, FPGAGPU_PROFILE_MEMORY);
	if (job->memory_profiled)
		fpgagpu_memory_change(dev, MEM_JOB, sizeof(*job));
	job->id = input.request_id;
	/* Charge whole pinned pages, including partial-page overhead. */
	job->charged_bytes = PAGE_ALIGN((u64)offset_in_page(input.transfer.host_vaddr) +
				       input.transfer.size);
	refcount_set(&job->refs, 1);
	init_completion(&job->done);
	INIT_LIST_HEAD(&job->pending_node);
	INIT_LIST_HEAD(&job->context_node);
	INIT_LIST_HEAD(&job->cleanup_node);
	if (mutex_lock_interruptible(&dev->dma_queue_lock)) {
		ret = -ERESTARTSYS;
		goto out_free;
	}
	ret = -EEXIST;
	if (find_job(ctx, job->id))
		goto out_unlock;
	ret = -EAGAIN;
	if (ctx->dma_request_count >= FPGAGPU_DMA_ASYNC_MAX_REQUESTS ||
	    dev->async_jobs >= FPGAGPU_DMA_DEVICE_MAX_REQUESTS ||
	    job->charged_bytes > FPGAGPU_DMA_ASYNC_MAX_BYTES - ctx->dma_reserved_bytes ||
	    job->charged_bytes > FPGAGPU_DMA_DEVICE_MAX_BYTES - dev->async_reserved_bytes)
		goto out_unlock;
	ctx->dma_request_count++;
	ctx->dma_reserved_bytes += job->charged_bytes;
	dev->async_jobs++;
	dev->async_reserved_bytes += job->charged_bytes;
	if (job->memory_profiled)
		fpgagpu_memory_change(dev, MEM_RESERVED, job->charged_bytes);
	mutex_unlock(&dev->dma_queue_lock);

	/* Long-term pin rules exclude memory unsuitable for potentially queued DMA. */
	ret = fpgagpu_dma_prepare(ctx, &input.transfer, true, &job->request);
	if (ret)
		goto out_uncharge;
	mutex_lock(&dev->dma_queue_lock);
	/* A same-ID caller may have published while we prepared without the lock. */
	if (find_job(ctx, job->id)) {
		mutex_unlock(&dev->dma_queue_lock);
		ret = -EEXIST;
		fpgagpu_dma_release(job->request);
		goto out_uncharge;
	}
	list_add_tail(&job->context_node, &ctx->dma_requests);
	refcount_inc(&job->refs); /* pending list/worker owns its own reference */
	spin_lock(&engine->pending_lock);
	if (job->memory_profiled)
		fpgagpu_memory_change(dev, MEM_PENDING, 1);
	list_add_tail(&job->pending_node, &engine->pending_list);
	fpgagpu_dispatch_request(DISPATCH_ENQUEUE, job->request);
	queue_work(dev->dma_wq, &engine->work);
	spin_unlock(&engine->pending_lock);
	mutex_unlock(&dev->dma_queue_lock);
	return 0;

out_uncharge:
	mutex_lock(&dev->dma_queue_lock);
	job_uncharge(job);
out_unlock:
	mutex_unlock(&dev->dma_queue_lock);
out_free:
	job_put(job);
	return ret;
}

/* No BAR access: WAIT must not hold io_sem while a removal drains workers. */
int fpgagpu_dma_wait(struct fpgagpu_context *ctx, void __user *arg)
{
	struct fpgagpu_dev *dev = ctx->dev;
	struct fpgagpu_dma_wait result;
	struct fpgagpu_dma_job *job;
	long waited;
	int ret = 0;

	if (copy_from_user(&result, arg, sizeof(result)))
		return -EFAULT;
	if (!result.request_id || result.timeout_ms > 30000)
		return -EINVAL;
	if (mutex_lock_interruptible(&dev->dma_queue_lock))
		return -ERESTARTSYS;
	job = find_job(ctx, result.request_id);
	if (job)
		refcount_inc(&job->refs);
	mutex_unlock(&dev->dma_queue_lock);
	if (!job)
		return -ENOENT;

	waited = wait_for_completion_interruptible_timeout(&job->done,
					msecs_to_jiffies(result.timeout_ms));
	if (waited <= 0) {
		ret = waited < 0 ? waited : (result.timeout_ms ? -ETIMEDOUT : -EAGAIN);
		goto out_put;
	}
	mutex_lock(&dev->dma_queue_lock);
	if (list_empty(&job->context_node))
		ret = -ENOENT;
	else if (job->reaping)
		ret = -EBUSY;
	else
		job->reaping = true;
	mutex_unlock(&dev->dma_queue_lock);
	if (ret)
		goto out_put;

	/* Unique reaper releases DMA resources before exposing the result.
	 * Copyout failure preserves status for retry, not already freed resources.
	 * Removal may have cleaned first; detachment makes cleanup idempotent. */
	job_cleanup(job);
	result.status = job->status;
	if (copy_to_user(arg, &result, sizeof(result)))
		ret = -EFAULT;
	mutex_lock(&dev->dma_queue_lock);
	if (ret)
		job->reaping = false; /* Keep the result available for a valid retry. */
	else
		job_retire(job);
	mutex_unlock(&dev->dma_queue_lock);
	if (!ret)
		job_put(job); /* context/result ownership */
out_put:
	job_put(job); /* this WAIT's temporary ownership */
	return ret;
}
