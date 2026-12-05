CC ?= gcc
CFLAGS ?= -Wall -O2
CL_CFLAGS = $(CFLAGS) -I../include -I../include/CL
TEST_COMMON = raw_data.c
TEST_COMMON_HEADERS = raw_data.h
CL_LDFLAGS = -L../umd -lfpgagpu_opencl -Wl,-rpath,../umd -pthread

TESTS = test_ioctl test_dma test_dma_irq test_dma_async test_dma_unbind test_dma_concurrent test_opencl_buffer_copy test_opencl_vector_add test_opencl_matmul test_opencl_matmul_occupancy test_opencl_branch_divergence
BENCHMARKS = benchmark_dma benchmark_dma_process benchmark_dma_reuse

all: $(TESTS) $(BENCHMARKS)

benchmark_dma: benchmark_dma.c ../include/uapi/fpgagpu_ioctl.h
	$(CC) $(CFLAGS) -Wextra -Werror -std=c11 $< -o $@ -pthread

PROCESS_SOURCES = benchmark_dma_process.c dma_process_io.c dma_process_loop.c \
                  dma_process_worker.c dma_process_output.c
benchmark_dma_process: $(PROCESS_SOURCES) dma_process_bench.h ../include/uapi/fpgagpu_ioctl.h
	$(CC) $(CFLAGS) -Wextra -Werror -std=c11 $(PROCESS_SOURCES) -o $@

benchmark_dma_reuse: benchmark_dma_reuse.c ../include/uapi/fpgagpu_ioctl.h
	$(CC) $(CFLAGS) -Wextra -Werror -std=c11 $< -o $@

test_ioctl: test_ioctl.c
	$(CC) $(CFLAGS) $< -o $@ -pthread

test_dma_irq: test_dma_irq.c ../include/uapi/fpgagpu_ioctl.h
	$(CC) $(CFLAGS) $< -o $@ -pthread

test_dma_async: test_dma_async.c ../include/uapi/fpgagpu_ioctl.h
	$(CC) $(CFLAGS) -Wextra -Werror $< -o $@ -pthread

test_dma_unbind: test_dma_unbind.c ../include/uapi/fpgagpu_ioctl.h
	$(CC) $(CFLAGS) $< -o $@ -pthread

test_dma: test_dma.c test_dma_concurrent.c test_dma_concurrent.h ../include/uapi/fpgagpu_ioctl.h
	$(CC) $(CFLAGS) -DFPGAGPU_DMA_CONCURRENT_EMBEDDED test_dma.c test_dma_concurrent.c -o $@

test_opencl_buffer_copy: test_opencl_buffer_copy.c $(TEST_COMMON) $(TEST_COMMON_HEADERS)
	$(CC) $(CL_CFLAGS) $< $(TEST_COMMON) -o $@ $(CL_LDFLAGS)

test_opencl_vector_add: test_opencl_vector_add.c kernel_source.h $(TEST_COMMON) $(TEST_COMMON_HEADERS)
	$(CC) $(CL_CFLAGS) $< $(TEST_COMMON) -o $@ $(CL_LDFLAGS)

test_opencl_matmul: test_opencl_matmul.c kernel_source.h $(TEST_COMMON) $(TEST_COMMON_HEADERS)
	$(CC) $(CL_CFLAGS) $< $(TEST_COMMON) -o $@ $(CL_LDFLAGS)

test_opencl_matmul_occupancy: test_opencl_matmul_occupancy.c kernel_source.h $(TEST_COMMON) $(TEST_COMMON_HEADERS)
	$(CC) $(CL_CFLAGS) $< $(TEST_COMMON) -o $@ $(CL_LDFLAGS)

clean:
	rm -f $(TESTS) $(BENCHMARKS)

.PHONY: all clean

test_opencl_branch_divergence: test_opencl_branch_divergence.c kernel_source.h $(TEST_COMMON) $(TEST_COMMON_HEADERS)
	$(CC) $(CL_CFLAGS) $< $(TEST_COMMON) -o $@ $(CL_LDFLAGS)

# Standalone entry point for focused concurrency tests.
test_dma_concurrent: test_dma_concurrent.c test_dma_concurrent.h ../include/uapi/fpgagpu_ioctl.h
	$(CC) $(CFLAGS) $< -o $@
