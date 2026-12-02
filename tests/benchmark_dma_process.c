#define _GNU_SOURCE
#include "dma_process_bench.h"
#include "../include/uapi/fpgagpu_ioctl.h"
#include <errno.h>
#include <getopt.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

static uint64_t number(const char *text, uint64_t maximum)
{
    char *end;
    errno = 0;
    unsigned long long value = strtoull(text, &end, 0);
    if (errno || end == text || *end || value > maximum) {
        fprintf(stderr, "Invalid count: %s\n", text);
        exit(2);
    }
    return value;
}

static int options(int argc, char **argv, struct process_options *o)
{
    const struct option names[] = {
        {"processes", 1, NULL, 'p'}, {"bytes", 1, NULL, 'b'},
        {"total-bytes", 1, NULL, 't'}, {"depth", 1, NULL, 'd'},
        {"warmup", 1, NULL, 'w'}, {"mode", 1, NULL, 'm'},
        {"async", 0, NULL, 'a'}, {"controlled", 0, NULL, 'c'},
        {"help", 0, NULL, 'h'}, {NULL, 0, NULL, 0},
    };
    int option;
    while ((option = getopt_long(argc, argv, "p:b:t:d:w:m:ach", names, NULL)) != -1) {
        switch (option) {
        case 'p': o->processes = number(optarg, 64); break;
        case 'b': o->bytes = number(optarg, 8 * 1024 * 1024); break;
        case 't': o->total_bytes = number(optarg, 16ULL * 1024 * 1024 * 1024); break;
        case 'd': o->depth = number(optarg, PROCESS_MAX_DEPTH); break;
        case 'w': o->warmup = number(optarg, 1000); break;
        case 'a': o->asynchronous = true; break;
        case 'c': o->controlled = true; break;
        case 'm':
            if (!strcmp(optarg, "h2c")) o->mode = 0;
            else if (!strcmp(optarg, "c2h")) o->mode = 1;
            else if (!strcmp(optarg, "duplex")) o->mode = 2;
            else return 2;
            break;
        case 'h':
            puts("Usage: benchmark_dma_process [--processes 1..64] [--bytes N] [--total-bytes N]\n"
                 "       [--mode h2c|c2h|duplex] [--async --depth 1..64] [--warmup N] [--controlled]");
            exit(0);
        default: return 2;
        }
    }
#ifndef FPGAGPU_IOC_DMA_SUBMIT
    if (o->asynchronous) {
        fputs("This historical UAPI supports synchronous DMA only\n", stderr);
        return 2;
    }
#endif
    if (optind != argc || !o->processes || o->bytes < 64 || o->bytes % 64 ||
        !o->depth || (!o->asynchronous && o->depth != 1) ||
        o->total_bytes % ((uint64_t)o->bytes * o->processes) ||
        o->total_bytes < (uint64_t)o->bytes * o->processes ||
        o->total_bytes / o->bytes > 16 * 1024 * 1024 ||
        (o->mode == 2 && (o->total_bytes / o->bytes / o->processes) % 2)) {
        fputs("Invalid matrix cell: require equal nonzero work per process and bounded samples\n", stderr);
        return 2;
    }
    return 0;
}

static int phase(int *sockets, unsigned count, char expected, bool writing)
{
    for (unsigned i = 0; i < count; ++i) {
        char command = expected;
        if (process_io(sockets[i], &command, 1, writing) || command != expected) return -1;
    }
    return 0;
}

int main(int argc, char **argv)
{
    struct process_options o = {.processes = 1, .bytes = 4096, .depth = 1, .warmup = 4,
                                .total_bytes = 64 * 1024 * 1024};
    int parsed = options(argc, argv, &o);
    if (parsed) return parsed;
    struct process_result results[64] = {0};
    pid_t pids[64] = {0}, parent = getpid();
    int sockets[64], failed = 1;
    unsigned created = 0;
    uint64_t *samples = calloc(o.total_bytes / o.bytes, sizeof(*samples)), offset = 0;
    if (!samples) return 1;
    signal(SIGPIPE, SIG_IGN);
    for (unsigned i = 0; i < o.processes; ++i) {
        int pair[2];
        if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair)) goto out;
        pid_t pid = fork();
        if (!pid) {
            close(pair[0]);
            for (unsigned j = 0; j < i; ++j) close(sockets[j]);
            if (prctl(PR_SET_PDEATHSIG, SIGTERM) || getppid() != parent) _exit(1);
            int ret = process_worker(&o, i, pair[1]);
            close(pair[1]);
            _exit(ret);
        }
        close(pair[1]);
        if (pid < 0) { close(pair[0]); goto out; }
        pids[i] = pid;
        sockets[i] = pair[0];
        ++created;
    }
    if (phase(sockets, created, 'R', false)) goto out;
    puts("{\"stage\":\"ready\"}"); fflush(stdout);
    if (o.controlled && getchar() != 'G') goto out;
    if (phase(sockets, created, 'G', true) || phase(sockets, created, 'D', false)) goto out;
    puts("{\"stage\":\"done\"}"); fflush(stdout);
    if (o.controlled && getchar() != 'V') goto out;
    if (phase(sockets, created, 'V', true)) goto out;
    failed = 0;
    for (unsigned i = 0; i < created; ++i) {
        if (process_io(sockets[i], &results[i], sizeof(results[i]), false) ||
            results[i].completed > o.total_bytes / o.bytes / o.processes ||
            process_io(sockets[i], samples + offset, results[i].completed * sizeof(*samples), false)) {
            failed = 1;
            goto out;
        }
        offset += results[i].completed;
        if (results[i].error) failed = 1;
    }
    process_output(&o, results, samples);
out:
    for (unsigned i = 0; i < created; ++i) {
        if (failed) kill(pids[i], SIGTERM);
        close(sockets[i]);
    }
    for (unsigned i = 0; i < created; ++i) {
        int status;
        if (waitpid(pids[i], &status, 0) < 0 || !WIFEXITED(status) || WEXITSTATUS(status)) failed = 1;
    }
    free(samples);
    return failed;
}
