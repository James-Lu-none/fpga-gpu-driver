#define _POSIX_C_SOURCE 200809L
#include "dma_process_bench.h"
#include "../include/uapi/fpgagpu_ioctl.h"
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <unistd.h>

/* Read proportional/resident memory only outside the measured DMA window. */
static bool resident_snapshot(uint64_t *rss, uint64_t *pss)
{
    FILE *stream = fopen("/proc/self/smaps_rollup", "r");
    char line[256];
    unsigned long long value;
    bool have_rss = false, have_pss = false;
    if (!stream) return false;
    while (fgets(line, sizeof(line), stream)) {
        if (sscanf(line, "Rss: %llu kB", &value) == 1) {
            *rss = value * 1024; have_rss = true;
        } else if (sscanf(line, "Pss: %llu kB", &value) == 1) {
            *pss = value * 1024; have_pss = true;
        }
    }
    fclose(stream);
    return have_rss && have_pss;
}

static uint8_t pattern(unsigned worker, size_t offset)
{
    return (uint8_t)((offset * 31) ^ (offset >> 8) ^ (offset >> 16) ^ (worker * 73 + 7));
}

static uint64_t timeval_us(struct timeval value)
{
    return (uint64_t)value.tv_sec * 1000000 + value.tv_usec;
}

/* First /proc/self/schedstat field: scheduler execution runtime, in ns. */
static bool sched_runtime(uint64_t *value)
{
    FILE *f = fopen("/proc/self/schedstat", "r");
    unsigned long long ns;
    if (!f) return false;
    bool ok = fscanf(f, "%llu", &ns) == 1;
    fclose(f);
    if (ok) *value = ns;
    return ok;
}

static int prepare(struct process_state *s, unsigned worker)
{
    const struct process_options *o = s->options;
    long page = sysconf(_SC_PAGESIZE);
    if (page <= 0) return -EINVAL;
    s->stride = (o->bytes + (size_t)page - 1) / page * page;
    s->operations = o->total_bytes / o->processes / o->bytes;
    s->result.slots = o->asynchronous ? o->depth : 1;
    if (s->result.slots > s->operations) s->result.slots = s->operations;
    if (s->result.slots > PROCESS_CONTEXT_BYTES / s->stride)
        s->result.slots = PROCESS_CONTEXT_BYTES / s->stride;
    if (posix_memalign((void **)&s->buffer, page, s->stride * s->result.slots) ||
        posix_memalign((void **)&s->scratch, page, o->bytes)) return -ENOMEM;
    s->latency = calloc(s->operations, sizeof(*s->latency));
    if (!s->latency) return -ENOMEM;
    s->result.buffer_bytes = s->stride * s->result.slots;
    s->result.scratch_bytes = o->bytes;
    s->result.latency_bytes = s->operations * sizeof(*s->latency);
    s->fd = open("/dev/fpgagpu0", O_RDWR); /* No device FD is inherited from parent. */
    if (s->fd < 0) return -errno;
    for (size_t j = 0; j < o->bytes; ++j) s->scratch[j] = pattern(worker, j);
    /* H2C writes and C2H reads use distinct VRAM regions, including duplex mode. */
    if (o->mode != 0) {
        int ret = process_dma(s->fd, 0, s->address + o->bytes, s->scratch, o->bytes);
        if (ret) return ret;
    }
    for (unsigned i = 0; i < o->warmup; ++i) {
        unsigned direction = process_direction(o, i);
        int ret;
        if (o->asynchronous) {
            ret = process_submit(s->fd, 1, direction, s->address + direction * o->bytes,
                                 s->scratch, o->bytes);
            if (!ret) ret = process_reap(s->fd, 1);
        } else {
            ret = process_dma(s->fd, direction, s->address + direction * o->bytes,
                              s->scratch, o->bytes);
        }
        if (ret) return ret;
    }
    /* Every slot is page-aligned; guard padding is checked outside measurement. */
    memset(s->buffer, 0xcc, s->stride * s->result.slots);
    for (unsigned slot = 0; slot < s->result.slots; ++slot)
        for (size_t j = 0; j < o->bytes; ++j)
            s->buffer[slot * s->stride + j] =
                process_direction(o, slot) ? 0 : pattern(worker, j);
    return 0;
}

static int verify(struct process_state *s, unsigned worker)
{
    const struct process_options *o = s->options;
    for (unsigned slot = 0; slot < s->result.slots; ++slot)
        for (size_t j = 0; j < s->stride; ++j) {
            uint8_t expected = j < o->bytes ? pattern(worker, j) : 0xcc;
            if (s->buffer[slot * s->stride + j] != expected) return -EILSEQ;
        }
    if (o->mode != 1) {
        memset(s->scratch, 0, o->bytes);
        int ret = process_dma(s->fd, 1, s->address, s->scratch, o->bytes);
        if (ret) return ret;
        for (size_t j = 0; j < o->bytes; ++j)
            if (s->scratch[j] != pattern(worker, j)) return -EILSEQ;
    }
    return 0;
}

int process_worker(const struct process_options *options, unsigned index, int socket)
{
    struct process_state s = {.options = options, .fd = -1,
                              .address = (uint64_t)index * 2 * options->bytes};
    struct rusage before, after;
    uint64_t runtime_before = 0, runtime_after = 0;
    char command = 'R';
    s.result.pid = (unsigned)getpid();
    int ret = prepare(&s, index);
    if (ret) {
        fprintf(stderr, "worker %u prepare: %s\n", index, strerror(-ret));
        command = 'E';
        (void)process_io(socket, &command, 1, true);
        goto out;
    }
    s.result.resident_available = resident_snapshot(&s.result.rss_ready_bytes, &s.result.pss_ready_bytes);
    if (process_io(socket, &command, 1, true) ||
        process_io(socket, &command, 1, false) || command != 'G') {
        ret = -EPIPE;
        goto out;
    }
    s.result.sched_runtime_available = sched_runtime(&runtime_before);
    getrusage(RUSAGE_SELF, &before);
    s.result.start_ns = process_now_ns();
    s.result.error = process_run_loop(&s);
    s.result.end_ns = process_now_ns();
    getrusage(RUSAGE_SELF, &after);
    s.result.sched_runtime_available &= sched_runtime(&runtime_after);
    s.result.sched_runtime_available &= runtime_after >= runtime_before;
    if (s.result.sched_runtime_available)
        s.result.sched_runtime_ns = runtime_after - runtime_before;
    s.result.maxrss_bytes = (uint64_t)after.ru_maxrss * 1024;
    s.result.user_us = timeval_us(after.ru_utime) - timeval_us(before.ru_utime);
    s.result.system_us = timeval_us(after.ru_stime) - timeval_us(before.ru_stime);
    s.result.voluntary = after.ru_nvcsw - before.ru_nvcsw;
    s.result.involuntary = after.ru_nivcsw - before.ru_nivcsw;
    if (s.result.error) { close(s.fd); s.fd = -1; }
    command = 'D';
    if (process_io(socket, &command, 1, true) ||
        process_io(socket, &command, 1, false) || command != 'V') {
        ret = -EPIPE;
        goto out;
    }
    s.result.resident_available &= resident_snapshot(&s.result.rss_done_bytes, &s.result.pss_done_bytes);
    /* Parent has stopped profiling/CPU accounting before any readback validation. */
    if (!s.result.error) s.result.error = verify(&s, index);
    ret = process_io(socket, &s.result, sizeof(s.result), true);
    if (!ret) ret = process_io(socket, s.latency, s.result.completed * sizeof(uint64_t), true);
    if (!ret) ret = s.result.error;
    if (ret) fprintf(stderr, "worker %u: %s\n", index, strerror(-ret));
out:
    if (s.fd >= 0) close(s.fd);
    free(s.buffer);
    free(s.scratch);
    free(s.latency);
    return ret ? 1 : 0;
}
