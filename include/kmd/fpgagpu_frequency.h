#ifndef FPGAGPU_FREQUENCY_H
#define FPGAGPU_FREQUENCY_H

#include "fpgagpu_core.h"

void fpgagpu_frequency_init(struct fpgagpu_dev *dev);
void fpgagpu_frequency_irq(struct fpgagpu_dev *dev);
extern struct device_attribute dev_attr_gpc_frequency_hz;
extern struct device_attribute dev_attr_gpc_frequency_status;

#endif
