#include "dma_process_bench.h"
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>

static int compare_ns(const void *left, const void *right)
{
    uint64_t a = *(const uint64_t *)left, b = *(const uint64_t *)right;
    return (a > b) - (a < b);
}

static uint64_t percentile(uint64_t *samples, uint64_t count, unsigned pct)
{
    return count ? samples[(count * pct + 99) / 100 - 1] : 0;
}

void process_output(const struct process_options *o, struct process_result *results,
                     uint64_t *samples)
{
    uint64_t start = UINT64_MAX, end = 0, submitted = 0, count = 0, voluntary = 0, involuntary = 0;
    uint64_t user = 0, system = 0, eagain = 0, admission = 0;
    for (unsigned i = 0; i < o->processes; ++i) {
        struct process_result *r = &results[i];
        qsort(samples + count, r->completed, sizeof(*samples), compare_ns);
        r->p50_ns = percentile(samples + count, r->completed, 50);
        r->p95_ns = percentile(samples + count, r->completed, 95);
        count += r->completed;
        if (r->start_ns < start) start = r->start_ns;
        if (r->end_ns > end) end = r->end_ns;
        if (r->last_submit_ns > submitted) submitted = r->last_submit_ns;
        voluntary += r->voluntary; involuntary += r->involuntary;
        user += r->user_us; system += r->system_us;
        eagain += r->eagain; admission += r->admission_ns;
    }
    qsort(samples, count, sizeof(*samples), compare_ns);
    uint64_t wall = end > start ? end - start : 0;
    double mib_s = wall ? ((double)count * o->bytes / 1048576) / (wall / 1e9) : 0;
    printf("{\"stage\":\"result\",\"submission_ns\":%" PRIu64 ",\"drain_after_submit_ns\":%" PRIu64 ",",
           submitted >= start ? submitted - start : 0, end >= submitted ? end - submitted : 0);
    printf("\"processes\":%u,\"bytes\":%u,\"requested_depth\":%u,"
           "\"mode\":\"%s\",\"interface\":\"%s\",\"total_bytes\":%" PRIu64 ","
           "\"completed_bytes\":%" PRIu64 ",\"wall_ns\":%" PRIu64 ",\"aggregate_mib_s\":%.6f,"
           "\"latency_p50_ns\":%" PRIu64 ",\"latency_p95_ns\":%" PRIu64 ",\"latency_p99_ns\":%" PRIu64 ","
           "\"voluntary\":%" PRIu64 ",\"involuntary\":%" PRIu64 ",\"user_us\":%" PRIu64 ","
           "\"system_us\":%" PRIu64 ",\"eagain\":%" PRIu64 ",\"admission_ns\":%" PRIu64 ",\"workers\":[",
           o->processes, o->bytes, o->asynchronous ? o->depth : 1,
           o->mode == 2 ? "duplex" : (o->mode ? "c2h" : "h2c"), o->asynchronous ? "async" : "sync",
           o->total_bytes, count * o->bytes, wall, mib_s, percentile(samples, count, 50),
           percentile(samples, count, 95), percentile(samples, count, 99), voluntary,
           involuntary, user, system, eagain, admission);
    for (unsigned i = 0; i < o->processes; ++i) {
        struct process_result *r = &results[i];
        printf("%s{\"index\":%u,\"pid\":%u,\"operations\":%" PRIu64 ",\"slots\":%u,\"peak\":%u,"
               "\"submission_ns\":%" PRIu64 ",\"drain_after_submit_ns\":%" PRIu64 ","
               "\"wall_ns\":%" PRIu64 ",\"p50_ns\":%" PRIu64 ",\"p95_ns\":%" PRIu64 ","
               "\"voluntary\":%" PRIu64 ",\"involuntary\":%" PRIu64 ",\"user_us\":%" PRIu64 ","
               "\"system_us\":%" PRIu64 ",\"eagain\":%" PRIu64 ",\"admission_ns\":%" PRIu64 ",\"error\":%d",
               i ? "," : "", i, r->pid, r->completed, r->slots, r->peak,
               r->last_submit_ns >= r->start_ns ? r->last_submit_ns - r->start_ns : 0,
               r->end_ns >= r->last_submit_ns ? r->end_ns - r->last_submit_ns : 0,
               r->end_ns - r->start_ns, r->p50_ns, r->p95_ns, r->voluntary, r->involuntary,
               r->user_us, r->system_us, r->eagain, r->admission_ns, r->error);
        printf(",\"start_ns\":%" PRIu64 ",\"end_ns\":%" PRIu64
               ",\"sched_runtime_available\":%s,\"sched_runtime_ns\":%" PRIu64,
               r->start_ns, r->end_ns,
               r->sched_runtime_available ? "true" : "false", r->sched_runtime_ns);
        printf(",\"buffer_bytes\":%" PRIu64 ",\"scratch_bytes\":%" PRIu64
               ",\"latency_bytes\":%" PRIu64 ",\"maxrss_bytes\":%" PRIu64
               ",\"resident_available\":%s,\"rss_ready_bytes\":%" PRIu64
               ",\"pss_ready_bytes\":%" PRIu64 ",\"rss_done_bytes\":%" PRIu64
               ",\"pss_done_bytes\":%" PRIu64 "}",
               r->buffer_bytes, r->scratch_bytes, r->latency_bytes, r->maxrss_bytes,
               r->resident_available ? "true" : "false", r->rss_ready_bytes,
               r->pss_ready_bytes, r->rss_done_bytes, r->pss_done_bytes);
    }
    puts("]}");
}
