obj-m += fpgagpu_driver.o
fpgagpu_driver-objs := fpgagpu_main.o fpgagpu_ioctl.o fpgagpu_dma.o fpgagpu_dma_queue.o \
                      fpgagpu_mmap.o fpgagpu_sched.o
fpgagpu_driver-objs += fpgagpu_profile.o fpgagpu_lock_profile.o fpgagpu_memory.o
fpgagpu_driver-objs += fpgagpu_frequency.o

KDIR ?= /lib/modules/$(shell uname -r)/build
PWD := $(shell pwd)

all:
	$(MAKE) -C $(KDIR) M=$(PWD) modules

clean:
	$(MAKE) -C $(KDIR) M=$(PWD) clean
