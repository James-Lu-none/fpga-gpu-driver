#ifndef DMA_PROCESS_BENCH_H
#define DMA_PROCESS_BENCH_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "../include/uapi/fpgagpu_ioctl.h"

/* Client buffer bounds also allow the same harness to build against old UAPI. */
#ifdef FPGAGPU_DMA_ASYNC_MAX_REQUESTS
#define PROCESS_MAX_DEPTH FPGAGPU_DMA_ASYNC_MAX_REQUESTS
#define PROCESS_CONTEXT_BYTES FPGAGPU_DMA_ASYNC_MAX_BYTES
#else
#define PROCESS_MAX_DEPTH 64
#define PROCESS_CONTEXT_BYTES (32ULL * 1024 * 1024)
#endif

struct process_options {
    unsigned processes, bytes, depth, warmup, mode;
    uint64_t total_bytes;
    bool asynchronous, controlled;
};

struct process_result {
    uint64_t start_ns, end_ns, completed, voluntary, involuntary;
    uint64_t last_submit_ns;
    uint64_t user_us, system_us, eagain, admission_ns;
    uint64_t sched_runtime_ns;
    bool sched_runtime_available;
    unsigned slots, peak, pid;
    uint64_t buffer_bytes, scratch_bytes, latency_bytes, maxrss_bytes;
    uint64_t rss_ready_bytes, pss_ready_bytes, rss_done_bytes, pss_done_bytes;
    bool resident_available;
    uint64_t p50_ns, p95_ns;
    int error;
};

struct process_state {
    const struct process_options *options;
    struct process_result result;
    uint64_t operations, address;
    int fd;
    size_t stride;
    uint8_t *buffer, *scratch;
    uint64_t *latency;
};

uint64_t process_now_ns(void);
int process_io(int fd, void *buffer, size_t bytes, bool writing);
unsigned process_direction(const struct process_options *options, uint64_t operation);
int process_dma(int fd, unsigned direction, uint64_t address, void *buffer, unsigned bytes);
int process_submit(int fd, uint64_t id, unsigned direction, uint64_t address,
                   void *buffer, unsigned bytes);
int process_reap(int fd, uint64_t id);
int process_worker(const struct process_options *options, unsigned index, int socket);
int process_run_loop(struct process_state *state);
void process_output(const struct process_options *options, struct process_result *results,
                     uint64_t *latency);

#endif
