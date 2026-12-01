#include "../include/kmd/fpgagpu_core.h"

/* No coherent userspace allocation is exposed by this ioctl-only driver. */
int fpgagpu_mmap(struct file *file, struct vm_area_struct *vma)
{
	return -EOPNOTSUPP;
}
