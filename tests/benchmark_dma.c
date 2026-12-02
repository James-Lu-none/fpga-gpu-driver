#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>
#include "../include/uapi/fpgagpu_ioctl.h"

#define DEVICE "/dev/fpgagpu0"
#define STATS "/sys/class/fpgagpu_class/fpgagpu0/dma_stats"
#define MAX_WORKERS 2

enum counter { IRQS, DONE, TIMEOUTS, ERRORS, DRAINS, FAULTED, COUNTERS };
struct stats {
    uint64_t channel[2][COUNTERS];
    uint64_t live, async_jobs, async_bytes;
};

struct gate {
    pthread_mutex_t lock;
    pthread_cond_t cond;
    bool ready, abort;
};

struct job {
    struct gate *gate;
    int fd, error;
    unsigned direction, iterations, depth;
    bool asynchronous;
    uint64_t address, start, end;
    size_t bytes;
    uint8_t *buffer, *verify;
    uint64_t *latency;
};

struct scenario {
    const char *name;
    unsigned workers, direction[MAX_WORKERS];
};

static uint64_t now_ns(clockid_t clock)
{
    struct timespec ts;
    if (clock_gettime(clock, &ts)) {
        perror("clock_gettime");
        exit(EXIT_FAILURE);
    }
    return (uint64_t)ts.tv_sec * 1000000000ULL + ts.tv_nsec;
}

static int read_stats(struct stats *s)
{
    const char *directions[] = {"h2c", "c2h"};
    const char *fields[] = {"irqs", "done", "timeouts", "errors", "drain_failures", "faulted"};
    FILE *file = fopen(STATS, "r");
    char text[2048];
    if (!file) { perror(STATS); return -1; }
    bool read = fgets(text, sizeof(text), file) != NULL;
    fclose(file);
    if (!read) return -1;
    for (unsigned i = 0; i < 2; ++i) {
        for (unsigned j = 0; j < COUNTERS; ++j) {
            char key[64], *end;
            snprintf(key, sizeof(key), "%s_%s=", directions[i], fields[j]);
            const char *value = strstr(text, key);
            if (!value) goto malformed;
            value += strlen(key);
            errno = 0;
            s->channel[i][j] = strtoull(value, &end, 10);
            if (errno || end == value || (*end && *end != ' ' && *end != '\n'))
                goto malformed;
        }
    }
    const char *keys[] = {"live_requests=", "async_jobs=", "async_bytes="};
    uint64_t *values[] = {&s->live, &s->async_jobs, &s->async_bytes};
    for (unsigned i = 0; i < 3; ++i) {
        char *end;
        const char *value = strstr(text, keys[i]);
        if (!value) goto malformed;
        value += strlen(keys[i]);
        errno = 0;
        *values[i] = strtoull(value, &end, 10);
        if (errno || end == value || (*end && *end != ' ' && *end != '\n'))
            goto malformed;
    }
    return 0;
malformed:
    fprintf(stderr, "FAIL: missing or invalid DMA stats: %s", text);
    return -1;
}

static int dma(struct job *job, unsigned direction, void *buffer)
{
    struct fpgagpu_dma_param p = {
        .direction = direction, .size = (uint32_t)job->bytes,
        .ddr3_addr = job->address, .host_vaddr = (uintptr_t)buffer,
    };
    return ioctl(job->fd, FPGAGPU_IOC_DMA_TRANSFER, &p) < 0 ? -errno : 0;
}

static int submit_dma(struct job *job, uint64_t id, void *buffer)
{
    struct fpgagpu_dma_submit input = {
        .transfer = {.direction = job->direction, .size = (uint32_t)job->bytes,
                     .ddr3_addr = job->address, .host_vaddr = (uintptr_t)buffer},
        .request_id = id,
    };
    return ioctl(job->fd, FPGAGPU_IOC_DMA_SUBMIT, &input) < 0 ? -errno : 0;
}

static int reap_dma(struct job *job, uint64_t id)
{
    struct fpgagpu_dma_wait result = {.request_id = id, .timeout_ms = 30000};
    return ioctl(job->fd, FPGAGPU_IOC_DMA_WAIT, &result) < 0 ? -errno : result.status;
}

static void async_loop(struct job *job)
{
    uint64_t submitted[FPGAGPU_DMA_ASYNC_MAX_REQUESTS];
    unsigned next = 0, finished = 0;

    while (finished < job->iterations) {
        while (next < job->iterations && next - finished < job->depth) {
            unsigned slot = next % job->depth;
            submitted[slot] = now_ns(CLOCK_MONOTONIC);
            job->error = submit_dma(job, next + 1, job->buffer + slot * job->bytes);
            if (job->error) return;
            ++next;
        }
        unsigned slot = finished % job->depth;
        job->error = reap_dma(job, finished + 1);
        if (job->error) return;
        /* Observed submit-to-reap latency includes queueing and result collection. */
        job->latency[finished] = now_ns(CLOCK_MONOTONIC) - submitted[slot];
        ++finished;
    }
}

static uint8_t pattern(unsigned worker, size_t offset)
{
    return (uint8_t)((offset * 31u) ^ (offset >> 8) ^ (offset >> 16) ^
                     (worker * 73u + 7u));
}

static int verify(const uint8_t *buffer, size_t bytes, unsigned worker)
{
    for (size_t i = 0; i < bytes; ++i) {
        if (buffer[i] != pattern(worker, i)) {
            fprintf(stderr, "FAIL: worker=%u byte=%zu expected=%02x actual=%02x\n",
                    worker, i, (unsigned)pattern(worker, i), (unsigned)buffer[i]);
            return -1;
        }
    }
    return 0;
}

static void release_gate(struct gate *gate, bool abort)
{
    pthread_mutex_lock(&gate->lock);
    gate->abort = abort;
    gate->ready = true;
    pthread_cond_broadcast(&gate->cond);
    pthread_mutex_unlock(&gate->lock);
}

static void *worker(void *opaque)
{
    struct job *job = opaque;
    pthread_mutex_lock(&job->gate->lock);
    while (!job->gate->ready)
        pthread_cond_wait(&job->gate->cond, &job->gate->lock);
    bool abort = job->gate->abort;
    pthread_mutex_unlock(&job->gate->lock);
    if (abort) return NULL;

    /* Time the complete synchronous ioctl, including pin/map, locks and drain. */
    job->start = now_ns(CLOCK_MONOTONIC);
    if (job->asynchronous) {
        async_loop(job);
    } else {
        for (unsigned i = 0; i < job->iterations; ++i) {
            uint64_t start = now_ns(CLOCK_MONOTONIC);
            job->error = dma(job, job->direction, job->buffer);
            job->latency[i] = now_ns(CLOCK_MONOTONIC) - start;
            if (job->error) break;
        }
    }
    job->end = now_ns(CLOCK_MONOTONIC);
    return NULL;
}

static int compare_ns(const void *a, const void *b)
{
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}

static int check_stats(const struct stats *before, const struct stats *after,
                       const uint64_t expected[2])
{
    if (before->live || after->live || before->async_jobs || after->async_jobs ||
        before->async_bytes || after->async_bytes) {
        fprintf(stderr, "FAIL: DMA requests remain allocated before/after case\n");
        return -1;
    }
    for (unsigned i = 0; i < 2; ++i) {
        if (after->channel[i][IRQS] < before->channel[i][IRQS] ||
            after->channel[i][IRQS] - before->channel[i][IRQS] < expected[i] ||
            after->channel[i][DONE] - before->channel[i][DONE] != expected[i] ||
            before->channel[i][FAULTED] || after->channel[i][FAULTED]) {
            fprintf(stderr, "FAIL: channel %u IRQ/completion/fault counters\n", i);
            return -1;
        }
        for (unsigned j = TIMEOUTS; j <= DRAINS; ++j) {
            if (after->channel[i][j] != before->channel[i][j]) {
                fprintf(stderr, "FAIL: channel %u gained timeout/error/drain failure\n", i);
                return -1;
            }
        }
    }
    return 0;
}

static int run_case(FILE *csv, const struct scenario *scenario, size_t bytes,
                    unsigned iterations, unsigned warmup, size_t page,
                    bool asynchronous, unsigned depth)
{
    struct gate gate = {
        .lock = PTHREAD_MUTEX_INITIALIZER, .cond = PTHREAD_COND_INITIALIZER,
    };
    struct job jobs[MAX_WORKERS] = {{.fd = -1}, {.fd = -1}};
    pthread_t threads[MAX_WORKERS];
    struct stats before, after;
    uint64_t expected[2] = {0}, samples[MAX_WORKERS * iterations];
    unsigned created = 0, count = scenario->workers * iterations;
    uint64_t start = UINT64_MAX, end = 0, cpu_start, cpu_ns;
    int ret = -1;

    for (unsigned i = 0; i < scenario->workers; ++i) {
        struct job *job = &jobs[i];
        job->gate = &gate;
        job->direction = scenario->direction[i];
        job->bytes = bytes;
        job->iterations = iterations;
        job->asynchronous = asynchronous;
        job->depth = asynchronous ? depth : 1;
        if (job->depth > iterations) job->depth = iterations;
        if (job->depth > FPGAGPU_DMA_ASYNC_MAX_BYTES / bytes)
            job->depth = FPGAGPU_DMA_ASYNC_MAX_BYTES / bytes;
        job->latency = samples + i * iterations;
        /* Distinct opens create distinct contexts; VRAM ranges never overlap. */
        job->address = 0x28000000ULL + i * 0x02000000ULL;
        job->fd = open(DEVICE, O_RDWR);
        if (job->fd < 0) { perror(DEVICE); goto out; }
        if (posix_memalign((void **)&job->buffer, page, bytes * job->depth) ||
            posix_memalign((void **)&job->verify, page, bytes)) {
            fprintf(stderr, "FAIL: host buffer allocation\n");
            goto out;
        }
        /* Pre-touch RAM; preload C2H data before the timed portion. */
        for (unsigned slot = 0; slot < job->depth; ++slot)
            for (size_t j = 0; j < bytes; ++j)
                job->buffer[slot * bytes + j] = pattern(i, j);
        memset(job->verify, 0, bytes);
        if (job->direction == FPGAGPU_DMA_FROM_DEVICE) {
            job->error = dma(job, FPGAGPU_DMA_TO_DEVICE, job->buffer);
            if (job->error) goto out;
            memset(job->buffer, 0, bytes * job->depth);
        }
        for (unsigned j = 0; j < warmup; ++j) {
            if (asynchronous) {
                job->error = submit_dma(job, 1, job->buffer);
                if (!job->error) job->error = reap_dma(job, 1);
            } else {
                job->error = dma(job, job->direction, job->buffer);
            }
            if (job->error) goto out;
        }
        expected[job->direction] += iterations;
    }
    if (read_stats(&before)) goto out;
    for (unsigned i = 0; i < scenario->workers; ++i) {
        int error = pthread_create(&threads[i], NULL, worker, &jobs[i]);
        if (error) {
            fprintf(stderr, "pthread_create: %s\n", strerror(error));
            goto out;
        }
        ++created;
    }
    cpu_start = now_ns(CLOCK_PROCESS_CPUTIME_ID);
    release_gate(&gate, false);
    for (unsigned i = 0; i < created; ++i) pthread_join(threads[i], NULL);
    created = 0;
    cpu_ns = now_ns(CLOCK_PROCESS_CPUTIME_ID) - cpu_start;
    if (read_stats(&after) || check_stats(&before, &after, expected)) goto out;
    for (unsigned i = 0; i < scenario->workers; ++i) {
        struct job *job = &jobs[i];
        if (job->error) goto out;
        if (job->start < start) start = job->start;
        if (job->end > end) end = job->end;
        for (unsigned slot = 0; slot < job->depth; ++slot)
            if (verify(job->buffer + slot * bytes, bytes, i)) goto out;
        if (job->direction == FPGAGPU_DMA_TO_DEVICE) {
            job->error = dma(job, FPGAGPU_DMA_FROM_DEVICE, job->verify);
            if (job->error || verify(job->verify, bytes, i)) goto out;
        }
    }
    if (end <= start) goto out;
    qsort(samples, count, sizeof(*samples), compare_ns);
    double wall_ms = (end - start) / 1e6;
    double bandwidth = ((double)bytes * count / (1024.0 * 1024.0)) / (wall_ms / 1000);
    double p50 = samples[(count * 50 + 99) / 100 - 1] / 1e3;
    double p95 = samples[(count * 95 + 99) / 100 - 1] / 1e3;
    if (fprintf(csv, "%s,%u,%s,%zu,%u,%u,%u,%.6f,%.6f,%.6f,%.6f,%.6f,"
                "%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 "\n",
                asynchronous ? "async" : "sync", jobs[0].depth,
                scenario->name, bytes, scenario->workers, iterations, count,
                wall_ms, cpu_ns / 1e6, bandwidth, p50, p95,
                after.channel[0][IRQS] - before.channel[0][IRQS],
                after.channel[1][IRQS] - before.channel[1][IRQS],
                expected[0], expected[1], after.live) < 0 || fflush(csv)) goto out;
    fprintf(stderr, "PASS: %s depth=%u %-14s bytes=%zu aggregate=%.2f MiB/s p50=%.2f us p95=%.2f us\n",
            asynchronous ? "async" : "sync", jobs[0].depth,
            scenario->name, bytes, bandwidth, p50, p95);
    ret = 0;
out:
    /* A create/setup failure must release workers still waiting at the gate. */
    release_gate(&gate, true);
    for (unsigned i = 0; i < created; ++i) pthread_join(threads[i], NULL);
    for (unsigned i = 0; i < scenario->workers; ++i) {
        if (jobs[i].error)
            fprintf(stderr, "FAIL: %s worker=%u DMA: %s\n", scenario->name, i,
                    strerror(-jobs[i].error));
        if (jobs[i].fd >= 0) close(jobs[i].fd);
        free(jobs[i].buffer);
        free(jobs[i].verify);
    }
    pthread_cond_destroy(&gate.cond);
    pthread_mutex_destroy(&gate.lock);
    return ret;
}

static unsigned parse_count(const char *value)
{
    char *end;
    errno = 0;
    unsigned long count = strtoul(value, &end, 10);
    if (errno || end == value || *end || count < 1 || count > 10000) {
        fprintf(stderr, "Count must be between 1 and 10000: %s\n", value);
        exit(2);
    }
    return (unsigned)count;
}

int main(int argc, char **argv)
{
    const struct scenario scenarios[] = {
        {"h2c", 1, {0}}, {"c2h", 1, {1}},
        {"h2c-contended", 2, {0, 0}}, {"c2h-contended", 2, {1, 1}},
        {"duplex", 2, {0, 1}},
    };
    const size_t sizes[] = {4096, 65536, 1048576, 8388608};
    unsigned iterations = 32, warmup = 4, depth = 4;
    bool asynchronous = false, depth_given = false;
    const char *output = NULL;
    for (int i = 1; i < argc; ++i) {
        if (!strcmp(argv[i], "--help")) {
            printf("Usage: %s [--async [--depth 1..64]] [--iterations N] [--warmup N] [--csv PATH]\n", argv[0]);
            return 0;
        }
        if (!strcmp(argv[i], "--async")) { asynchronous = true; continue; }
        if (i + 1 >= argc) return 2;
        if (!strcmp(argv[i], "--iterations")) iterations = parse_count(argv[++i]);
        else if (!strcmp(argv[i], "--warmup")) warmup = parse_count(argv[++i]);
        else if (!strcmp(argv[i], "--csv")) output = argv[++i];
        else if (!strcmp(argv[i], "--depth")) {
            depth = parse_count(argv[++i]);
            depth_given = true;
        }
        else { fprintf(stderr, "Unknown option: %s\n", argv[i]); return 2; }
    }
    if (depth > FPGAGPU_DMA_ASYNC_MAX_REQUESTS || (depth_given && !asynchronous)) {
        fprintf(stderr, "--depth requires --async and a value between 1 and 64\n");
        return 2;
    }
    long page = sysconf(_SC_PAGESIZE);
    if (page <= 0) { fprintf(stderr, "Invalid host page size\n"); return 1; }
    FILE *csv = output ? fopen(output, "w") : stdout;
    if (!csv) { perror(output); return 1; }
    fprintf(csv, "mode,queue_depth,case,bytes,workers,iterations,operations,wall_ms,process_cpu_ms,"
            "mib_per_s,latency_p50_us,latency_p95_us,h2c_irqs,c2h_irqs,"
            "h2c_done,c2h_done,live_requests\n");
    int failed = 0;
    for (unsigned i = 0; i < sizeof(sizes) / sizeof(sizes[0]) && !failed; ++i)
        for (unsigned j = 0; j < sizeof(scenarios) / sizeof(scenarios[0]); ++j)
            if (run_case(csv, &scenarios[j], sizes[i], iterations, warmup, (size_t)page,
                         asynchronous, depth)) {
                fprintf(stderr, "FAIL: case=%s bytes=%zu\n", scenarios[j].name, sizes[i]);
                failed = 1;
                break;
            }
    if (ferror(csv)) failed = 1;
    if (output && fclose(csv)) failed = 1;
    if (!failed) fprintf(stderr, "PASS: 20 DMA benchmark cases; IRQ and release checks passed\n");
    return failed;
}
