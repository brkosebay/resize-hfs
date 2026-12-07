// SPDX-License-Identifier: MIT
#ifndef RESIZE_HFS_SHRINK_STEPS_H
#define RESIZE_HFS_SHRINK_STEPS_H
#include <stdint.h>

#define SHRINK_MIB (UINT64_C(1) << 20)
#define SHRINK_FIRST_BUDGET (256 * SHRINK_MIB)
#define SHRINK_MAX_SPAN (4096 * SHRINK_MIB)

// The descriptor is a read-only HFS volume. Bounds and the result are filesystem bytes.
// Return zero when a trustworthy sample of the allocation fork is unavailable.
int hfs_bitmap_boundary(int fd, const unsigned char header[512], uint64_t from,
                        uint64_t floor, uint64_t budget, uint64_t *boundary);
uint64_t shrink_adjust_budget(uint64_t previous, unsigned call_seconds);
#endif
