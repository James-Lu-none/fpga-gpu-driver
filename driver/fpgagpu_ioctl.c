#include "../include/kmd/fpgagpu_core.h"
#include "../include/kmd/fpgagpu_profile.h"

static long fpgagpu_dispatch_ioctl(struct file *file, unsigned int cmd, unsigned long arg,
                                  u64 entered_ns)
{
    struct fpgagpu_context *ctx = file->private_data;
    struct fpgagpu_dev *dev = ctx->dev;
    
    /* _IOC_* extracts the family/command number encoded in the ioctl value. */
    if (_IOC_TYPE(cmd) != FPGAGPU_IOC_MAGIC && _IOC_TYPE(cmd) != 'V') return -ENOTTY;
    if (_IOC_NR(cmd) > FPGAGPU_IOC_MAXNR) return -ENOTTY;

    switch (cmd) {
        case FPGAGPU_IOC_DMA_SUBMIT:
            return fpgagpu_dma_submit(ctx, (void __user *)arg, entered_ns);
        case fpgagpu_IOC_DMA_TRANSFER: {
            struct fpgagpu_dma_param dma_param;

            /*
             * arg is a userspace address: __user annotates it for static checking.
             * copy_from_user returns bytes NOT copied (0 = success), not an errno.
             * It can fault/sleep, so do this outside spinlocked sections.
             */
            if (copy_from_user(&dma_param, (struct fpgagpu_dma_param __user *)arg, sizeof(dma_param))) {
                return -EFAULT;
            }

            return fpgagpu_dma_transfer(dev, &dma_param, entered_ns);
        }
        
        case fpgagpu_IOC_SUBMIT_CMD: {
            struct fpgagpu_command user_cmd;

            if (copy_from_user(&user_cmd, (struct fpgagpu_command __user *)arg, sizeof(user_cmd))) {
                return -EFAULT;
            }

            if (queue_mode == 0) {
                u32 head, tail;

                /* Serialize producers of the shared firmware ring, not DMA engines. */
                spin_lock(&dev->global_lock);
                
                /* Read head/tail from FPGA BRAM (BAR0). */
                head = ioread32(&dev->ring->head);
                tail = ioread32(&dev->ring->tail);
                
                if ((tail + 1) % QUEUE_SIZE == head) {
                    spin_unlock(&dev->global_lock);
                    return -EBUSY; /* Queue full: one slot is left empty. */
                }
                
                /*
                 * Build Hardware Task Descriptor (64 bytes)
                 * Direct mapped to PicoRV32's fpgagpu_dispatch_packet
                 */
                struct fpgagpu_dispatch_packet task = {};
                task.magic        = FPGAGPU_MAGIC_OCL; /* "OCL1" */
                task.opcode       = user_cmd.opcode;
                task.grid_dim_x   = user_cmd.grid_dim_x ? user_cmd.grid_dim_x : 32;
                task.grid_dim_y   = user_cmd.grid_dim_y ? user_cmd.grid_dim_y : 1;
                task.block_dim_x  = user_cmd.block_dim_x ? user_cmd.block_dim_x : 32;
                task.block_dim_y  = user_cmd.block_dim_y ? user_cmd.block_dim_y : 1;
                task.src_dma_addr = user_cmd.dma_src_addr;
                task.dst_dma_addr = user_cmd.dma_dst_addr;
                task.num_elements = user_cmd.num_elements;

                /* Write the task to device BRAM, not ordinary host RAM. */
                memcpy_toio(&dev->ring->cmds[tail], &task, sizeof(task));
                
                /*
                 * Publish the descriptor before ringing PicoRV32's command
                 * interrupt. Firmware no longer polls ring->tail.
                 */
                iowrite32((tail + 1) % QUEUE_SIZE, &dev->ring->tail);
                iowrite32(1, dev->csr_base + FPGAGPU_CP_IRQ_OFFSET);
                
                spin_unlock(&dev->global_lock);
            } else {
                pr_err("fpgagpu-Core: Private queue mode currently unsupported\n");
                return -ENOTSUPP;
            }
            break;
        }

        case fpgagpu_IOC_DOORBELL:
            if (queue_mode == 0) {
                u32 tail = ioread32(&dev->ring->tail);
                long wait_ret;

                /*
                 * Check head first, then sleep until wakeup/signal/timeout.
                 * Each wake rechecks the condition; an unrelated DMA IRQ cannot
                 * make it succeed early. This is not a hardware polling loop.
                 */
                wait_ret = wait_event_interruptible_timeout(
                    dev->wait_q,
                    ioread32(&dev->ring->head) == tail,
                    msecs_to_jiffies(5000));
                if (wait_ret == 0) {
                    pr_err("fpgagpu-Core: Wait for completion timeout!\n");
                    return -ETIMEDOUT;
                }
                if (wait_ret < 0)
                    return wait_ret;
            } else {
                pr_err("fpgagpu-Core: Private queue mode currently unsupported\n");
                return -ENOTSUPP;
            }
            break;

        case fpgagpu_IOC_GET_VERSION: {
            struct fpgagpu_version_info info;
            info.major_version = ioread32(dev->csr_base + 0x20008);
            info.minor_version = ioread32(dev->csr_base + 0x2000C);
            /* Same byte-count convention as copy_from_user, in the other direction. */
            if (copy_to_user((void __user *)arg, &info, sizeof(info)))
                return -EFAULT;
            break;
        }

        case fpgagpu_IOC_LOAD_KERNEL: {
            struct fpgagpu_kernel_binary kbin;
            u32 __user *u_code;
            void __iomem *staging;
            u32 head, tail, target_tail;
            int i, timeout;

            if (copy_from_user(&kbin, (struct fpgagpu_kernel_binary __user *)arg, sizeof(kbin)))
                return -EFAULT;

            if (kbin.instr_size == 0 || kbin.instr_size > 1024)
                return -EINVAL;

            u_code = (u32 __user *)kbin.user_instr_ptr;
            staging = dev->csr_base + fpgagpu_KERNEL_STAGING_OFFSET;

            /*
             * get_user reads one userspace value; unlike copy_from_user it
             * returns 0 or a negative errno. Staging is device-wide: the ring
             * lock below does not serialize concurrent staging writes.
             */
            for (i = 0; i < kbin.instr_size; i++) {
                u32 word;
                if (get_user(word, &u_code[i]))
                    return -EFAULT;
                iowrite32(word, staging + (i * 4));
            }

            spin_lock(&dev->global_lock);
            head = ioread32(&dev->ring->head);
            tail = ioread32(&dev->ring->tail);

            if ((tail + 1) % QUEUE_SIZE == head) {
                spin_unlock(&dev->global_lock);
                return -EBUSY;
            }

            struct fpgagpu_dispatch_packet task = {};
            task.magic        = FPGAGPU_MAGIC_OCL; /* "OCL1" */
            task.opcode       = fpgagpu_OPCODE_LOAD_KERNEL;
            task.num_elements = kbin.instr_size;
            task.task_id      = kbin.kernel_id;

            memcpy_toio(&dev->ring->cmds[tail], &task, sizeof(task));
            target_tail = (tail + 1) % QUEUE_SIZE;
            iowrite32(target_tail, &dev->ring->tail);
            iowrite32(1, dev->csr_base + FPGAGPU_CP_IRQ_OFFSET);
            spin_unlock(&dev->global_lock);

            /* Completion IRQ is sent after firmware commits ring->head. */
            timeout = wait_event_interruptible_timeout(
                dev->wait_q,
                ioread32(&dev->ring->head) == target_tail,
                msecs_to_jiffies(5000));
            if (timeout == 0) {
                pr_err("fpgagpu-Core: Dynamic kernel load timed out!\n");
                return -ETIMEDOUT;
            }
            if (timeout < 0)
                return timeout;
            break;
        }

        default:
            return -ENOTTY;
    }
    return 0;
}

long fpgagpu_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
    struct fpgagpu_context *ctx = file->private_data;
    struct fpgagpu_dev *dev = ctx->dev;
    long ret;
    u64 entered_ns = fpgagpu_profile_now(dev);

    /* Completed async results remain reapable after unbind; WAIT uses no MMIO. */
    if (cmd == FPGAGPU_IOC_DMA_WAIT)
        return fpgagpu_dma_wait(ctx, (void __user *)arg);

    /*
     * Keep the device's BARs valid for the ENTIRE ioctl, including DMA prepare,
     * wait and cleanup. Multiple readers may run together; remove needs the
     * write side. A device reference alone would keep memory, not BARs, alive.
     */
    if (down_read_interruptible(&dev->io_sem))
        return -ERESTARTSYS;
    /* An ioctl crossing an epoch boundary is excluded rather than mis-timed. */
    if (!fpgagpu_profile_has(dev, FPGAGPU_PROFILE_STAGES))
        entered_ns = 0;
    else if (!entered_ns || entered_ns < dev->profile->start_ns) {
        if (cmd == FPGAGPU_IOC_DMA_TRANSFER || cmd == FPGAGPU_IOC_DMA_SUBMIT)
            atomic64_inc(&dev->profile->lost);
        entered_ns = 0;
    }
    if (dev->disconnected)
        ret = -ENODEV;
    else
        ret = fpgagpu_dispatch_ioctl(file, cmd, arg, entered_ns);
    up_read(&dev->io_sem);
    return ret;
}
