#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include "../include/uapi/fpgagpu_ioctl.h"

#define DEVICE "/dev/fpgagpu0"
#define DRIVER "/sys/bus/pci/drivers/fpgagpu"
#define BYTES (8 * 1024 * 1024)
static char bdf[32];
static int unbound;

static int binding(const char *operation)
{
    char path[PATH_MAX];
    snprintf(path, sizeof(path), DRIVER "/%s", operation);
    FILE *f = fopen(path, "w");
    if (!f) { perror(path); return -1; }
    int ret = fprintf(f, "%s", bdf) < 0 ? -1 : 0;
    if (fclose(f)) { perror(operation); ret = -1; }
    return ret;
}
static void restore(void) { if (unbound) (void)binding("bind"); }

static int rebind_open(void)
{
    if (binding("bind")) return -1;
    unbound = 0;
    for (unsigned i = 0; i < 100; ++i) {
        int fd = open(DEVICE, O_RDWR);
        if (fd >= 0) return fd;
        usleep(20000);
    }
    return -1;
}

struct wait_job { int fd, ret, status; };
static void *wait_async(void *opaque)
{
    struct wait_job *job = opaque;
    struct fpgagpu_dma_wait result = {.request_id = 4, .timeout_ms = 30000};
    job->ret = ioctl(job->fd, FPGAGPU_IOC_DMA_WAIT, &result) < 0 ? -errno : 0;
    job->status = result.status;
    return NULL;
}

static int async_unbind(int fd, void *buffer)
{
    for (unsigned i = 1; i <= 4; ++i) {
        struct fpgagpu_dma_submit input = {
            .transfer = {.direction = 0, .size = BYTES,
                         .ddr3_addr = 0x14000000ULL + (i - 1) * BYTES,
                         .host_vaddr = (uintptr_t)buffer},
            .request_id = i,
        };
        if (ioctl(fd, FPGAGPU_IOC_DMA_SUBMIT, &input) < 0) return -1;
    }
    struct wait_job job = {.fd = fd};
    pthread_t waiter;
    if (pthread_create(&waiter, NULL, wait_async, &job)) return -1;
    usleep(1000);
    int ret = binding("unbind");
    if (!ret) unbound = 1;
    pthread_join(waiter, NULL);
    if (ret || job.ret || (job.status && job.status != -ENODEV)) return -1;
    for (unsigned i = 1; i <= 3; ++i) {
        struct fpgagpu_dma_wait result = {.request_id = i, .timeout_ms = 30000};
        if (ioctl(fd, FPGAGPU_IOC_DMA_WAIT, &result) < 0 ||
            (result.status && result.status != -ENODEV)) return -1;
    }
    puts("PASS: unbind drains queued DMA and concurrent WAIT; old-fd results reapable");
    return 0;
}

struct job { int fd, result; void *buffer; };
static void *transfer(void *opaque)
{
    struct job *job = opaque;
    struct fpgagpu_dma_param p = {
        .direction = FPGAGPU_DMA_TO_DEVICE, .size = BYTES,
        .ddr3_addr = 0x12000000, .host_vaddr = (uintptr_t)job->buffer,
    };
    job->result = ioctl(job->fd, FPGAGPU_IOC_DMA_TRANSFER, &p) < 0 ? -errno : 0;
    return NULL;
}

int main(void)
{
    char device[PATH_MAX];
    int fd = -1, failed = 1;
    uint32_t version[2];
    void *buffer = NULL, *readback = NULL;
    pthread_t worker;

    if (!realpath("/sys/class/fpgagpu_class/fpgagpu0/device", device)) {
        perror("PCI parent"); return 1;
    }
    const char *name = strrchr(device, '/');
    if (!name || strlen(name + 1) >= sizeof(bdf)) return 1;
    snprintf(bdf, sizeof(bdf), "%s", name + 1);
    atexit(restore);
    if (posix_memalign(&buffer, 4096, BYTES) ||
        posix_memalign(&readback, 4096, BYTES)) goto out;
    memset(buffer, 0xa7, BYTES);
    fd = open(DEVICE, O_RDWR);
    if (fd < 0) { perror(DEVICE); goto out; }
    if (ioctl(fd, FPGAGPU_IOC_GET_VERSION, version) < 0) goto out;
    struct job job = {.fd = fd, .buffer = buffer};
    if (pthread_create(&worker, NULL, transfer, &job)) goto out;
    usleep(1000);
    int bind_ret = binding("unbind");
    if (!bind_ret) unbound = 1;
    pthread_join(worker, NULL);
    if (bind_ret || (job.result && job.result != -ENODEV)) {
        fprintf(stderr, "unbind/in-flight request failed: %d\n", job.result);
        goto out;
    }
    if (ioctl(fd, FPGAGPU_IOC_GET_VERSION, version) != -1 || errno != ENODEV) {
        fprintf(stderr, "old fd did not return ENODEV after unbind\n");
        goto out;
    }
    close(fd);
    fd = -1;
    fd = rebind_open();
    if (fd < 0) { perror("open after rebind"); goto out; }
    if (ioctl(fd, FPGAGPU_IOC_GET_VERSION, version) < 0) goto out;
    struct fpgagpu_dma_param p = {
        .direction = FPGAGPU_DMA_TO_DEVICE, .size = BYTES,
        .ddr3_addr = 0x12000000, .host_vaddr = (uintptr_t)buffer,
    };
    if (ioctl(fd, FPGAGPU_IOC_DMA_TRANSFER, &p) < 0) goto out;
    p.direction = FPGAGPU_DMA_FROM_DEVICE;
    p.host_vaddr = (uintptr_t)readback;
    if (ioctl(fd, FPGAGPU_IOC_DMA_TRANSFER, &p) < 0 ||
        memcmp(buffer, readback, BYTES)) goto out;
    puts("PASS: unbind with open fd, ENODEV, rebind and IRQ DMA readback");
    if (async_unbind(fd, buffer)) goto out;
    close(fd);
    fd = rebind_open();
    if (fd < 0) goto out;
    p.direction = FPGAGPU_DMA_TO_DEVICE;
    p.host_vaddr = (uintptr_t)buffer;
    if (ioctl(fd, FPGAGPU_IOC_DMA_TRANSFER, &p) < 0) goto out;
    p.direction = FPGAGPU_DMA_FROM_DEVICE;
    p.host_vaddr = (uintptr_t)readback;
    if (ioctl(fd, FPGAGPU_IOC_DMA_TRANSFER, &p) < 0 ||
        memcmp(buffer, readback, BYTES)) goto out;
    puts("PASS: rebind after async queue teardown supports DMA readback");
    failed = 0;
out:
    if (fd >= 0) close(fd);
    free(buffer); free(readback);
    if (failed) fprintf(stderr, "FAIL: DMA unbind regression\n");
    return failed;
}
