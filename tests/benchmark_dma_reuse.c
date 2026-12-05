#define _GNU_SOURCE
#include "../include/uapi/fpgagpu_ioctl.h"
#include <errno.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <fcntl.h>

#define BYTES (1024U * 1024U)
#define OPERATIONS 256U
#define WARMUP 16U

static uint64_t now_ns(void)
{
	struct timespec value;

	if (clock_gettime(CLOCK_MONOTONIC, &value)) {
		perror("clock_gettime");
		exit(1);
	}
	return (uint64_t)value.tv_sec * 1000000000ULL + value.tv_nsec;
}

static int sync_dma(int fd, void *buffer)
{
	struct fpgagpu_dma_param input = {
		.direction = FPGAGPU_DMA_TO_DEVICE,
		.size = BYTES,
		.ddr3_addr = 0,
		.host_vaddr = (uintptr_t)buffer,
	};

	return ioctl(fd, FPGAGPU_IOC_DMA_TRANSFER, &input) < 0 ? -errno : 0;
}

static int async_dma(int fd, void *buffer, uint64_t id)
{
	struct fpgagpu_dma_submit input = {
		.transfer = {
			.direction = FPGAGPU_DMA_TO_DEVICE,
			.size = BYTES,
			.ddr3_addr = 0,
			.host_vaddr = (uintptr_t)buffer,
		},
		.request_id = id,
	};
	struct fpgagpu_dma_wait output = {.request_id = id, .timeout_ms = 30000};

	if (ioctl(fd, FPGAGPU_IOC_DMA_SUBMIT, &input) < 0)
		return -errno;
	if (ioctl(fd, FPGAGPU_IOC_DMA_WAIT, &output) < 0)
		return -errno;
	return output.status;
}

static int run_phase(int fd, void *buffer, int asynchronous, unsigned operations)
{
	for (unsigned int i = 0; i < operations; ++i) {
		int ret = asynchronous ? async_dma(fd, buffer, i + 1) : sync_dma(fd, buffer);

		if (ret)
			return ret;
	}
	return 0;
}

int main(void)
{
	long page_size = sysconf(_SC_PAGESIZE);
	void *buffer = NULL;
	char command[32];
	int fd, ret = 1;

	if (page_size <= 0 || posix_memalign(&buffer, (size_t)page_size, BYTES))
		return 1;
	memset(buffer, 0x5a, BYTES);
	if (mlock(buffer, BYTES)) {
		perror("mlock");
		goto out_free;
	}
	fd = open("/dev/fpgagpu0", O_RDWR);
	if (fd < 0) {
		perror("open /dev/fpgagpu0");
		goto out_unlock;
	}
	for (unsigned int i = 0; i < WARMUP; ++i) {
		int error = sync_dma(fd, buffer);

		if (!error)
			error = async_dma(fd, buffer, i + 1);
		if (error) {
			fprintf(stderr, "warmup failed: %s\n", strerror(-error));
			goto out_close;
		}
	}
	printf("{\"stage\":\"ready\",\"pid\":%ld,\"buffer_addr\":%" PRIuPTR
	       ",\"bytes\":%u,\"operations\":%u}\n",
	       (long)getpid(), (uintptr_t)buffer, BYTES, OPERATIONS);
	fflush(stdout);
	while (fgets(command, sizeof(command), stdin)) {
		int asynchronous;
		uint64_t start, end;
		int error;

		if (command[0] == 'Q') {
			ret = 0;
			break;
		}
		if (command[0] == 'S' || command[0] == 'L')
			asynchronous = 0;
		else if (command[0] == 'A' || command[0] == 'Y')
			asynchronous = 1;
		else {
			fprintf(stderr, "unknown command: %s", command);
			break;
		}
		start = now_ns();
		error = run_phase(fd, buffer, asynchronous, OPERATIONS);
		end = now_ns();
		printf("{\"stage\":\"done\",\"variant\":\"%s\",\"wall_ns\":%" PRIu64
		       ",\"operations\":%u,\"error\":%d}\n",
		       command[0] == 'Y' ? "v3yield" : asynchronous ? "v3d1" :
		       command[0] == 'L' ? "v2locked" : "v2",
		       end - start, OPERATIONS, error);
		fflush(stdout);
		if (error) {
			fprintf(stderr, "phase failed: %s\n", strerror(-error));
			break;
		}
	}
out_close:
	close(fd);
out_unlock:
	munlock(buffer, BYTES);
out_free:
	free(buffer);
	return ret;
}
