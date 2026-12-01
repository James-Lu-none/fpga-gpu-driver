#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include "../include/uapi/fpgagpu_ioctl.h"

#define STATS "/sys/class/fpgagpu_class/fpgagpu0/dma_stats"
#define DROP "/sys/module/fpgagpu_driver/parameters/irq_drop_mask"
#define BYTES 8192
#define TX_ADDR 0x10000000ULL
#define RX_ADDR 0x11000000ULL

struct stats {
    unsigned long long irqs[2], done[2], timeouts[2], errors[2], drains[2], faulted[2];
    unsigned long long live;
};

static int read_counter(const char *text, const char *name, unsigned long long *value)
{
    const char *p = strstr(text, name);
    char *end;
    if (!p) return -1;
    p += strlen(name);
    errno = 0;
    *value = strtoull(p, &end, 10);
    return errno || end == p ? -1 : 0;
}

static int read_stats(struct stats *s)
{
    FILE *f = fopen(STATS, "r");
    char text[2048];
    if (!f) { perror(STATS); return -1; }
    if (!fgets(text, sizeof(text), f)) { fclose(f); return -1; }
    fclose(f);
    printf("STATS: %s", text);
    const char *directions[] = {"h2c", "c2h"};
    const char *fields[] = {"irqs", "done", "timeouts", "errors", "drain_failures", "faulted"};
    unsigned long long *values[] = {s->irqs, s->done, s->timeouts, s->errors, s->drains, s->faulted};
    for (unsigned i = 0; i < 2; i++)
        for (unsigned j = 0; j < 6; j++) {
            char name[64];
            snprintf(name, sizeof(name), "%s_%s=", directions[i], fields[j]);
            if (read_counter(text, name, &values[j][i])) return -1;
        }
    return read_counter(text, "live_requests=", &s->live);
}

static int set_drop(unsigned mask)
{
    FILE *f = fopen(DROP, "w");
    if (!f) { perror(DROP); return -1; }
    int ret = fprintf(f, "%u\n", mask) < 0 ? -1 : 0;
    if (fclose(f)) ret = -1;
    return ret;
}

static void reset_drop(void) { (void)set_drop(0); }

static int dma(int fd, unsigned direction, uint64_t address, void *buffer)
{
    struct fpgagpu_dma_param p = {
        .direction = direction, .size = BYTES, .ddr3_addr = address,
        .host_vaddr = (uintptr_t)buffer,
    };
    return ioctl(fd, FPGAGPU_IOC_DMA_TRANSFER, &p) < 0 ? -errno : 0;
}

struct job {
    int fd, ret, firmware;
    unsigned direction;
    uint64_t address;
    void *buffer;
    pthread_barrier_t *barrier;
};

static void *worker(void *opaque)
{
    struct job *job = opaque;
    pthread_barrier_wait(job->barrier);
    for (unsigned i = 0; i < 8; i++) {
        if (job->firmware) {
            struct fpgagpu_launch_cmd cmd = {.opcode = FPGAGPU_OPCODE_NOP};
            if (ioctl(job->fd, FPGAGPU_IOC_SUBMIT_CMD, &cmd) < 0 ||
                ioctl(job->fd, FPGAGPU_IOC_DOORBELL, 0) < 0) {
                job->ret = -errno;
                break;
            }
        } else {
            job->ret = dma(job->fd, job->direction, job->address, job->buffer);
            if (job->ret) break;
        }
    }
    return NULL;
}

static int shared_fd_test(int fd, void *tx, void *rx, void *verify)
{
    pthread_barrier_t barrier;
    pthread_t threads[3];
    struct job jobs[3] = {
        {.fd = fd, .direction = FPGAGPU_DMA_TO_DEVICE, .address = TX_ADDR,
         .buffer = tx, .barrier = &barrier},
        {.fd = fd, .direction = FPGAGPU_DMA_FROM_DEVICE, .address = RX_ADDR,
         .buffer = rx, .barrier = &barrier},
        {.fd = fd, .firmware = 1, .barrier = &barrier},
    };
    if (pthread_barrier_init(&barrier, NULL, 4)) return -1;
    for (unsigned i = 0; i < 3; i++) {
        int ret = pthread_create(&threads[i], NULL, worker, &jobs[i]);
        if (ret) {
            /* Exiting ends workers waiting at this test-only barrier. */
            fprintf(stderr, "pthread_create: %s\n", strerror(ret));
            exit(1);
        }
    }
    pthread_barrier_wait(&barrier);
    for (unsigned i = 0; i < 3; i++) pthread_join(threads[i], NULL);
    pthread_barrier_destroy(&barrier);
    for (unsigned i = 0; i < 3; i++)
        if (jobs[i].ret) {
            fprintf(stderr, "Shared-fd worker %u: %s\n", i, strerror(-jobs[i].ret));
            return -1;
        }
    if (memcmp(tx, rx, BYTES) ||
        dma(fd, FPGAGPU_DMA_FROM_DEVICE, TX_ADDR, verify) ||
        memcmp(tx, verify, BYTES))
        return -1;
    puts("PASS: shared-fd H2C, C2H and firmware events on one MSI");
    return 0;
}

static volatile sig_atomic_t signal_seen;
static void on_signal(int sig) { (void)sig; signal_seen = 1; }
static void *send_signal(void *opaque)
{
    pthread_t *target = opaque;
    usleep(100000);
    return (void *)(intptr_t)pthread_kill(*target, SIGUSR1);
}

int main(void)
{
    struct stats before = {0}, after = {0};
    void *tx = NULL, *rx = NULL, *verify = NULL;
    int fd = -1, failed = 1;

    if (read_stats(&before) || set_drop(0)) return 1;
    atexit(reset_drop);
    if (posix_memalign(&tx, 4096, BYTES) || posix_memalign(&rx, 4096, BYTES) ||
        posix_memalign(&verify, 4096, BYTES)) goto out;
    for (unsigned i = 0; i < BYTES; i++) ((uint8_t *)tx)[i] = (uint8_t)(i * 31 + 7);
    memset(rx, 0, BYTES);
    fd = open("/dev/fpgagpu0", O_RDWR);
    if (fd < 0) { perror("open"); goto out; }
    if (dma(fd, FPGAGPU_DMA_TO_DEVICE, RX_ADDR, tx) ||
        dma(fd, FPGAGPU_DMA_FROM_DEVICE, RX_ADDR, rx) ||
        memcmp(tx, rx, BYTES)) goto out;
    puts("PASS: normal H2C/C2H interrupt completion");

    for (unsigned direction = 0; direction < 2; direction++) {
        if (set_drop(1u << direction)) goto out;
        int ret = dma(fd, direction, RX_ADDR, direction ? rx : tx);
        if (ret != -ETIMEDOUT) {
            fprintf(stderr, "Dropped IRQ direction %u: expected ETIMEDOUT, got %d\n",
                    direction, ret);
            goto out;
        }
        if (dma(fd, FPGAGPU_DMA_TO_DEVICE, RX_ADDR, tx) ||
            dma(fd, FPGAGPU_DMA_FROM_DEVICE, RX_ADDR, rx) ||
            memcmp(tx, rx, BYTES)) goto out;
        printf("PASS: direction %u IRQ timeout, drain/release and subsequent transfer\n",
               direction);
    }

    struct sigaction action = {.sa_handler = on_signal}, previous;
    pthread_t target = pthread_self(), sender;
    if (sigemptyset(&action.sa_mask) || sigaction(SIGUSR1, &action, &previous)) goto out;
    if (set_drop(1)) goto out;
    if (pthread_create(&sender, NULL, send_signal, &target)) goto out;
    int ret = dma(fd, FPGAGPU_DMA_TO_DEVICE, RX_ADDR, tx);
    void *signal_result;
    pthread_join(sender, &signal_result);
    sigaction(SIGUSR1, &previous, NULL);
    if (ret != -EINTR || !signal_seen || (intptr_t)signal_result) {
        fprintf(stderr, "Interrupted DMA: expected EINTR without replay, got %d\n", ret);
        goto out;
    }
    if (dma(fd, FPGAGPU_DMA_TO_DEVICE, RX_ADDR, tx) ||
        dma(fd, FPGAGPU_DMA_FROM_DEVICE, RX_ADDR, rx) ||
        memcmp(tx, rx, BYTES)) goto out;
    puts("PASS: signal cancellation, drain/release and subsequent transfer");

    if (shared_fd_test(fd, tx, rx, verify) || read_stats(&after)) goto out;
    for (unsigned i = 0; i < 2; i++) {
        if (after.irqs[i] <= before.irqs[i] || after.done[i] <= before.done[i] ||
            after.timeouts[i] != before.timeouts[i] + 1 ||
            after.errors[i] != before.errors[i] ||
            after.drains[i] != before.drains[i] || after.faulted[i]) {
            fprintf(stderr, "Unexpected DMA stats for direction %u\n", i);
            goto out;
        }
    }
    if (after.live || before.live) {
        fprintf(stderr, "DMA requests remain allocated after synchronous calls\n");
        goto out;
    }
    puts("PASS: IRQ counters confirm hardware notification; no drain failures or live requests");
    failed = 0;
out:
    if (fd >= 0) close(fd);
    free(tx); free(rx); free(verify);
    if (failed) fprintf(stderr, "FAIL: IRQ/recovery regression\n");
    return failed;
}
