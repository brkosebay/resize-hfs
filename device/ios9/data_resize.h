// SPDX-License-Identifier: MIT
#ifndef RESIZE_HFS_DATA_RESIZE_H
#define RESIZE_HFS_DATA_RESIZE_H

#include <stddef.h>
#include <stdint.h>

#define P105_MEDIA_BYTES UINT64_C(64000000000)
#define P105_SYSTEM_BYTES UINT64_C(2716160000)
#define P105_DATA_BYTES UINT64_C(60701716480)
#define P105_TARGET_BYTES (UINT64_C(40) << 30)
#define P105_CHUNK_BYTES (UINT64_C(64) << 20)
#define P105_BLOCK 4096
#define P105_ID_LENGTH 64

// The headers command emits these five extracts, in this order. No padding.
struct data_headers {
    unsigned char primary[P105_BLOCK], backup[P105_BLOCK];
    unsigned char hfs[512], alternate[512], provider_alternate[512];
};
_Static_assert(sizeof(struct data_headers) == 9728, "Unexpected header wire size");

struct data_snapshot {
    struct data_headers headers;
    int profile_mount;
    uint64_t filesystem_bytes, free_bytes, available_bytes, provider_bytes;
};

int open_data_mount(int require_p105);
int read_data_snapshot(int mount_fd, struct data_snapshot *snapshot);
int request_data_resize(int mount_fd);
int request_session_resize(int mount_fd, uint64_t bytes);
int read_resize_percent(int mount_fd);
int sample_shrink_boundary(int mount_fd, const struct data_snapshot *snapshot, uint64_t floor,
                           uint64_t budget, uint64_t *boundary);
int open_state_directory(void);
int check_data_layout(const struct data_snapshot *snapshot);
int check_layout_inspection(const struct data_snapshot *snapshot);
int check_session_layout(const struct data_snapshot *snapshot, int expanding_provider);
void data_plan_id(const struct data_snapshot *snapshot, char id[P105_ID_LENGTH + 1]);
void sha256_hex(const void *bytes, size_t size, char hex[P105_ID_LENGTH + 1]);

#endif
