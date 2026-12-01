#include "../include/kmd/fpgagpu_core.h"

/*
 * No driver-owned buffer is exposed through mmap(); DMA pins caller buffers.
 * Return EOPNOTSUPP instead of mapping an allocation the driver does not own.
 */
int fpgagpu_mmap(struct file *file, struct vm_area_struct *vma)
{
	return -EOPNOTSUPP;
}
