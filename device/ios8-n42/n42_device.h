// SPDX-License-Identifier: MIT
#ifndef RESIZE_HFS_N42_DEVICE_H
#define RESIZE_HFS_N42_DEVICE_H

#include "n42.h"
#include <sys/types.h>

struct n42_release_io {
    int opened, staged, committed;
    ssize_t written;
    int open_errno, write_errno, commit_errno, close_errno;
};

int n42_open_data_mount(void);
int n42_open_state_directory(void);
int n42_media_size(const char *raw, uint32_t *block, uint64_t *count);
int n42_read_lwvm_pair(unsigned char primary[N42_BLOCK], unsigned char backup[N42_BLOCK]);
int n42_read_snapshot(int mount_fd, struct n42_snapshot *s);
int n42_request_resize(int mount_fd, uint64_t target);
int n42_read_gpt(unsigned char gpt[N42_GPT_BYTES]);
int n42_probe_writer(int *open_errno);

struct n42_effaceable {
    int found;
    int64_t group_count, units_per_group, unit_size, copies_per_unit, copy_size, capacity;
    int64_t generation, group_index, formatted;
    char class_name[128], disk0_class[128];
};
int n42_read_effaceable(struct n42_effaceable *e);
// The release is failure-safe only with an A/B effaceable store (>= 2 groups)
// and a plain IOMedia disk0 (the class whose vtable n42tool unmapguard patches).
int n42_effaceable_safe(const struct n42_effaceable *e, const char **why);
// Opens, stages and commits; leaves the writer open in *fd for verification.
int n42_stage_release(const unsigned char rewrite[2 * N42_BLOCK], struct n42_release_io *io, int *fd);
void n42_close_release(int fd, struct n42_release_io *io);

#endif
