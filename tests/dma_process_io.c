#define _POSIX_C_SOURCE 200809L
#include "dma_process_bench.h"
#include "../include/uapi/fpgagpu_ioctl.h"
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

uint64_t process_now_ns(void)
{
    struct timespec time;
    if (clock_gettime(CLOCK_MONOTONIC, &time)) {
        perror("clock_gettime");
        exit(EXIT_FAILURE);
    }
    return (uint64_t)time.tv_sec * 1000000000ULL + time.tv_nsec;
}

int process_io(int fd, void *buffer, size_t bytes, bool writing)
{
    unsigned char *data = buffer;
    while (bytes) {
        ssize_t count = writing ? write(fd, data, bytes) : read(fd, data, bytes);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) return count ? -errno : -EPIPE;
        data += count;
        bytes -= (size_t)count;
    }
    return 0;
}

unsigned process_direction(const struct process_options *options, uint64_t operation)
{
    return options->mode == 2 ? operation % 2 : options->mode;
}

int process_dma(int fd, unsigned direction, uint64_t address, void *buffer, unsigned bytes)
{
    struct fpgagpu_dma_param input = {
        .direction = direction, .size = bytes, .ddr3_addr = address,
        .host_vaddr = (uintptr_t)buffer,
    };
    return ioctl(fd, FPGAGPU_IOC_DMA_TRANSFER, &input) < 0 ? -errno : 0;
}

int process_submit(int fd, uint64_t id, unsigned direction, uint64_t address,
                   void *buffer, unsigned bytes)
{
#ifdef FPGAGPU_IOC_DMA_SUBMIT
    struct fpgagpu_dma_submit input = {
        .transfer = {.direction = direction, .size = bytes, .ddr3_addr = address,
                     .host_vaddr = (uintptr_t)buffer}, .request_id = id,
    };
    return ioctl(fd, FPGAGPU_IOC_DMA_SUBMIT, &input) < 0 ? -errno : 0;
#else
    (void)fd; (void)id; (void)direction; (void)address; (void)buffer; (void)bytes;
    return -EOPNOTSUPP;
#endif
}

int process_reap(int fd, uint64_t id)
{
#ifdef FPGAGPU_IOC_DMA_WAIT
    struct fpgagpu_dma_wait output = {.request_id = id, .timeout_ms = 30000};
    return ioctl(fd, FPGAGPU_IOC_DMA_WAIT, &output) < 0 ? -errno : output.status;
#else
    (void)fd; (void)id;
    return -EOPNOTSUPP;
#endif
}
