#define _POSIX_C_SOURCE 200809L
#include "dma_process_bench.h"
#include "../include/uapi/fpgagpu_ioctl.h"
#include <errno.h>
#include <time.h>

int process_run_loop(struct process_state *state)
{
    const struct process_options *o = state->options;
    struct process_result *r = &state->result;
    uint64_t starts[PROCESS_MAX_DEPTH], next = 0, candidate = 0;

    while (r->completed < state->operations) {
        if (!o->asynchronous) {
            unsigned direction = process_direction(o, r->completed);
            uint64_t start = process_now_ns();
            int ret = process_dma(state->fd, direction,
                                  state->address + direction * o->bytes,
                                  state->buffer, o->bytes);
            if (ret) return ret;
            uint64_t returned = process_now_ns();
            state->latency[r->completed++] = returned - start;
            if (r->completed == state->operations) r->last_submit_ns = returned;
            r->peak = 1;
            continue;
        }
        while (next < state->operations && next - r->completed < r->slots) {
            unsigned slot = next % r->slots, direction = process_direction(o, next);
            uint64_t attempt = process_now_ns();
            if (!candidate) candidate = attempt;
            int ret = process_submit(state->fd, next + 1, direction,
                                     state->address + direction * o->bytes,
                                     state->buffer + (size_t)slot * state->stride, o->bytes);
            if (ret == -EAGAIN) {
                ++r->eagain;
                if (next > r->completed) break; /* Reap existing work to release quota. */
                struct timespec delay = {.tv_nsec = 1000000};
                nanosleep(&delay, NULL); /* Admission retry, never hardware polling. */
                continue;
            }
            if (ret) return ret;
            if (next + 1 == state->operations) r->last_submit_ns = process_now_ns();
            starts[slot] = candidate;
            r->admission_ns += attempt - candidate;
            candidate = 0;
            ++next;
            if (next - r->completed > r->peak) r->peak = next - r->completed;
        }
        if (next > r->completed) {
            int ret = process_reap(state->fd, r->completed + 1);
            if (ret) return ret;
            state->latency[r->completed] = process_now_ns() - starts[r->completed % r->slots];
            ++r->completed;
        }
    }
    return 0;
}
