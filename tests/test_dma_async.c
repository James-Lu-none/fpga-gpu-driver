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
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include "../include/uapi/fpgagpu_ioctl.h"

#define DEVICE "/dev/fpgagpu0"
#define SLOTS FPGAGPU_DMA_ASYNC_MAX_REQUESTS
#define BYTES 65536
#define ADDRESS 0x18000000ULL
#define REQUIRE(condition) do { if (!(condition)) { \
    fprintf(stderr, "FAIL: line %d: %s (errno=%d)\n", __LINE__, #condition, errno); \
    goto out; } } while (0)

_Static_assert(sizeof(struct fpgagpu_dma_submit) == 40, "stable SUBMIT ABI");
_Static_assert(sizeof(struct fpgagpu_dma_wait) == 16, "stable WAIT ABI");

static int submit(int fd, uint64_t id, unsigned direction, uint64_t address,
                  void *buffer, size_t bytes)
{
    struct fpgagpu_dma_submit input = {
        .transfer = {.direction = direction, .size = (uint32_t)bytes,
                     .ddr3_addr = address, .host_vaddr = (uintptr_t)buffer},
        .request_id = id,
    };
    return ioctl(fd, FPGAGPU_IOC_DMA_SUBMIT, &input) < 0 ? -errno : 0;
}

static int wait_result(int fd, uint64_t id, unsigned milliseconds, int *status)
{
    struct fpgagpu_dma_wait result = {.request_id = id, .timeout_ms = milliseconds};
    if (ioctl(fd, FPGAGPU_IOC_DMA_WAIT, &result) < 0) return -errno;
    *status = result.status;
    return 0;
}

static int sync_dma(int fd, unsigned direction, uint64_t address,
                    void *buffer, size_t bytes)
{
    struct fpgagpu_dma_param input = {
        .direction = direction, .size = (uint32_t)bytes,
        .ddr3_addr = address, .host_vaddr = (uintptr_t)buffer,
    };
    return ioctl(fd, FPGAGPU_IOC_DMA_TRANSFER, &input) < 0 ? -errno : 0;
}

static int check_idle(void)
{
    FILE *file = fopen("/sys/class/fpgagpu_class/fpgagpu0/dma_stats", "r");
    char text[2048];
    if (!file) return -1;
    int read = fgets(text, sizeof(text), file) != NULL;
    fclose(file);
    if (!read) return -1;
    printf("STATS: %s", text);
    const char *keys[] = {"live_requests=0", "async_jobs=0", "async_bytes=0"};
    for (unsigned i = 0; i < sizeof(keys) / sizeof(keys[0]); ++i) {
        const char *p = strstr(text, keys[i]);
        if (!p || (p[strlen(keys[i])] != ' ' && p[strlen(keys[i])] != '\n')) return -1;
    }
    return 0;
}

static int batch_test(void)
{
    int fd = -1, other = -1, failed = 1, status;
    uint8_t *tx = NULL, *rx = NULL;
    const size_t bytes = SLOTS * BYTES;
    REQUIRE(!posix_memalign((void **)&tx, 4096, bytes));
    REQUIRE(!posix_memalign((void **)&rx, 4096, bytes));
    for (size_t i = 0; i < bytes; ++i) tx[i] = (uint8_t)(i * 31 ^ (i >> 16));
    memset(rx, 0, bytes);
    fd = open(DEVICE, O_RDWR);
    other = open(DEVICE, O_RDWR);
    REQUIRE(fd >= 0 && other >= 0);
    for (unsigned direction = 0; direction < 2; ++direction) {
        for (unsigned i = 0; i < SLOTS; ++i)
            REQUIRE(!submit(fd, i + 1, direction, ADDRESS + i * BYTES,
                            (direction ? rx : tx) + i * BYTES, BYTES));
        REQUIRE(submit(fd, 1000, direction, ADDRESS, tx, BYTES) == -EAGAIN);
        REQUIRE(submit(fd, 1, direction, ADDRESS, tx, BYTES) == -EEXIST);
        REQUIRE(wait_result(other, 1, 0, &status) == -ENOENT);
        /* Old synchronous callers still share the engine safely with queued work. */
        REQUIRE(!sync_dma(other, FPGAGPU_DMA_TO_DEVICE, 0x1a000000, tx, BYTES));
        for (unsigned i = SLOTS; i > 0; --i) {
            REQUIRE(!wait_result(fd, i, 30000, &status) && !status);
            REQUIRE(wait_result(fd, i, 0, &status) == -ENOENT);
        }
        if (!direction) REQUIRE(!sync_dma(fd, 1, ADDRESS, rx, bytes));
        REQUIRE(!memcmp(tx, rx, bytes));
        memset(rx, 0, bytes);
    }
    REQUIRE(!submit(other, 1, 0, 0x1a000000, tx, BYTES));
    REQUIRE(!wait_result(other, 1, 30000, &status) && !status);
    REQUIRE(submit(fd, 0, 0, ADDRESS, tx, BYTES) == -EINVAL);
    REQUIRE(submit(fd, 77, 0, ADDRESS, (void *)(uintptr_t)1, BYTES) == -EFAULT);
    REQUIRE(submit(fd, 77, 0, 1ULL << 30, tx, BYTES) == -EINVAL);
    REQUIRE(!check_idle());
    puts("PASS: queued H2C/C2H, quotas, IDs, context isolation and sync coexistence");
    failed = 0;
out:
    /* Closing drains accepted work before its user buffers are freed. */
    if (fd >= 0) close(fd);
    if (other >= 0) close(other);
    free(tx);
    free(rx);
    return failed;
}

static int set_drop(unsigned mask)
{
    FILE *file = fopen("/sys/module/fpgagpu_driver/parameters/irq_drop_mask", "w");
    if (!file) return -1;
    int ret = fprintf(file, "%u\n", mask) < 0 ? -1 : 0;
    if (fclose(file)) ret = -1;
    return ret;
}

static void reset_drop(void) { (void)set_drop(0); }
static volatile sig_atomic_t signal_seen;
static void on_signal(int signal) { (void)signal; signal_seen = 1; }
static void *send_signal(void *opaque)
{
    struct timespec delay = {.tv_nsec = 20000000};
    nanosleep(&delay, NULL);
    return (void *)(intptr_t)pthread_kill(*(pthread_t *)opaque, SIGUSR1);
}

static int recovery_test(void)
{
    int fd = -1, failed = 1, status;
    uint8_t *tx = NULL, *rx = NULL;
    REQUIRE(!posix_memalign((void **)&tx, 4096, BYTES));
    REQUIRE(!posix_memalign((void **)&rx, 4096, BYTES));
    memset(tx, 0x6b, BYTES);
    memset(rx, 0, BYTES);
    fd = open(DEVICE, O_RDWR);
    REQUIRE(fd >= 0 && !set_drop(1));
    REQUIRE(!submit(fd, 1, 0, ADDRESS, tx, BYTES));
    REQUIRE(!submit(fd, 2, 0, ADDRESS + BYTES, tx, BYTES));
    REQUIRE(wait_result(fd, 2, 0, &status) == -EAGAIN);
    REQUIRE(wait_result(fd, 1, 1, &status) == -ETIMEDOUT);

    struct sigaction action = {.sa_handler = on_signal}, previous;
    REQUIRE(!sigemptyset(&action.sa_mask));
    REQUIRE(!sigaction(SIGUSR1, &action, &previous));
    pthread_t target = pthread_self(), sender;
    int error = pthread_create(&sender, NULL, send_signal, &target);
    if (error) {
        sigaction(SIGUSR1, &previous, NULL);
        goto out;
    }
    int waited = wait_result(fd, 1, 30000, &status);
    void *signal_error;
    pthread_join(sender, &signal_error);
    sigaction(SIGUSR1, &previous, NULL);
    REQUIRE(waited == -EINTR && signal_seen && !(intptr_t)signal_error);
    /* WAIT interruptions did not cancel the transfer or consume either ID. */
    REQUIRE(!wait_result(fd, 1, 30000, &status) && status == -ETIMEDOUT);
    REQUIRE(!wait_result(fd, 2, 30000, &status) && !status);
    REQUIRE(!sync_dma(fd, 1, ADDRESS + BYTES, rx, BYTES));
    REQUIRE(!memcmp(tx, rx, BYTES) && !check_idle());
    puts("PASS: WAIT retry/signal, IRQ timeout result and next queued transfer");

    REQUIRE(!set_drop(1));
    REQUIRE(!submit(fd, 3, 0, ADDRESS, tx, BYTES));
    REQUIRE(!submit(fd, 4, 0, ADDRESS + BYTES, tx, BYTES));
    REQUIRE(wait_result(fd, 3, 1, &status) == -ETIMEDOUT);
    close(fd);
    fd = -1;
    REQUIRE(!set_drop(0) && !check_idle());
    puts("PASS: close drains/cancels outstanding requests before freeing buffers");
    failed = 0;
out:
    if (fd >= 0) close(fd);
    reset_drop();
    free(tx);
    free(rx);
    return failed;
}

static int copyout_test(void)
{
    int fd = -1, failed = 1, status;
    void *buffer = NULL;
    const size_t page = (size_t)sysconf(_SC_PAGESIZE);
    struct fpgagpu_dma_wait *readonly = MAP_FAILED;
    REQUIRE(!posix_memalign(&buffer, 4096, BYTES));
    memset(buffer, 0x37, BYTES);
    fd = open(DEVICE, O_RDWR);
    REQUIRE(fd >= 0);
    struct fpgagpu_dma_submit invalid = {
        .transfer = {.direction = 0, .size = BYTES, .ddr3_addr = ADDRESS,
                     .host_vaddr = (uintptr_t)buffer},
        .request_id = 77, .flags = 1,
    };
    REQUIRE(ioctl(fd, FPGAGPU_IOC_DMA_SUBMIT, &invalid) == -1 && errno == EINVAL);
    REQUIRE(!submit(fd, 77, 0, ADDRESS, buffer, BYTES));
    REQUIRE(wait_result(fd, 77, 30001, &status) == -EINVAL);
    readonly = mmap(NULL, page, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    REQUIRE(readonly != MAP_FAILED);
    *readonly = (struct fpgagpu_dma_wait){.request_id = 77, .timeout_ms = 30000};
    REQUIRE(!mprotect(readonly, page, PROT_READ));
    REQUIRE(ioctl(fd, FPGAGPU_IOC_DMA_WAIT, readonly) == -1 && errno == EFAULT);
    /* A failed copyout must leave the result retryable, without retaining DMA pins. */
    {
        FILE *f = fopen("/sys/class/fpgagpu_class/fpgagpu0/dma_stats", "r");
        char stats[2048];
        REQUIRE(f != NULL);
        int ok = fgets(stats, sizeof(stats), f) != NULL;
        fclose(f);
        REQUIRE(ok && strstr(stats, "live_requests=0 ") && strstr(stats, "async_jobs=1 "));
    }
    REQUIRE(!wait_result(fd, 77, 30000, &status) && !status);
    REQUIRE(wait_result(fd, 77, 0, &status) == -ENOENT);
    REQUIRE(!check_idle());
    puts("PASS: WAIT copy-out failure preserves the result for retry");
    failed = 0;
out:
    if (fd >= 0) close(fd);
    if (readonly != MAP_FAILED) munmap(readonly, page);
    free(buffer);
    return failed;
}

static int device_budget_test(int byte_limit)
{
    enum { MAX_CONTEXTS = FPGAGPU_DMA_DEVICE_MAX_REQUESTS / SLOTS };
    int fds[MAX_CONTEXTS + 1], failed = 1, status;
    void *buffer = NULL;
    size_t bytes = byte_limit ? 8 * 1024 * 1024 : 4096;
    unsigned jobs = byte_limit ? 4 : SLOTS;
    unsigned contexts = byte_limit ? 4 : MAX_CONTEXTS;
    for (unsigned i = 0; i <= MAX_CONTEXTS; ++i) fds[i] = -1;
    REQUIRE(!posix_memalign(&buffer, 4096, bytes));
    memset(buffer, 0x81, bytes);
    for (unsigned i = 0; i <= contexts; ++i) {
        fds[i] = open(DEVICE, O_RDWR);
        REQUIRE(fds[i] >= 0);
    }
    /* Exhaust request metadata independently of the unchanged byte ceiling. */
    for (unsigned i = 0; i < contexts; ++i) {
        for (unsigned j = 1; j <= jobs; ++j)
            REQUIRE(!submit(fds[i], j, 0, ADDRESS, buffer, bytes));
        if (byte_limit)
            REQUIRE(submit(fds[i], 1000, 0, ADDRESS, buffer, 4096) == -EAGAIN);
    }
    REQUIRE(submit(fds[contexts], 1, 0, ADDRESS, buffer, bytes) == -EAGAIN);
    REQUIRE(!wait_result(fds[0], 1, 30000, &status) && !status);
    REQUIRE(!submit(fds[contexts], 1, 0, ADDRESS, buffer, bytes));
    for (unsigned i = 0; i <= contexts; ++i) {
        close(fds[i]);
        fds[i] = -1;
    }
    REQUIRE(!check_idle());
    printf("PASS: device-wide %s budget and capacity recovered after reaping\n",
           byte_limit ? "byte" : "request-count");
    failed = 0;
out:
    for (unsigned i = 0; i <= contexts; ++i)
        if (fds[i] >= 0) close(fds[i]);
    free(buffer);
    return failed;
}

int main(void)
{
    atexit(reset_drop);
    return batch_test() || recovery_test() || copyout_test() ||
           device_budget_test(0) || device_budget_test(1);
}
