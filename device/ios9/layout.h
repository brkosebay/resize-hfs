// SPDX-License-Identifier: MIT
#ifndef RESIZE_HFS_LAYOUT_H
#define RESIZE_HFS_LAYOUT_H

#include <stdint.h>

#define LAYOUT_HEADER 4096
#define LAYOUT_SLOTS 8
enum partition_kind { PART_OTHER, PART_HFS, PART_LINUX, PART_BOOT };
enum space_choice { KEEP_PROVIDER, LEAVE_FREE, CREATE_LINUX };
enum { LAYOUT_RESERVED = -2, LAYOUT_FREE = -1 };

struct partition {
    uint64_t begin, end, attributes;
    enum partition_kind kind;
    char name[37];                 // Display only. Identity is the 16-byte UUID in the descriptor.
};

struct layout {
    unsigned char header[LAYOUT_HEADER];
    uint64_t media, chunk, free_bytes, orchard_bytes;
    unsigned count, data, empty_slots;
    struct partition parts[LAYOUT_SLOTS];
};

struct layout_plan {
    struct layout after;
    uint64_t target;
    unsigned erased;
    int created_linux;
};

// These functions only inspect supplied memory. A plan returns a new, CRC-checked header.
int layout_chunk_size(uint64_t media, uint64_t *chunk);
const char *layout_read(const unsigned char primary[LAYOUT_HEADER],
                        const unsigned char backup[LAYOUT_HEADER], struct layout *out);
// Physical slot in a checked table. Nonnegative owners index parts[].
int layout_chunk_owner(const struct layout *layout, unsigned slot);
int layout_can_replace_following(const struct layout *layout);
uint64_t layout_maximum(const struct layout *before, int replace_following);
// HFS checks the blocks available after its reserve and requires one to remain.
uint64_t hfs_space_floor(uint64_t filesystem, uint64_t available, uint32_t block);
const char *layout_plan(const struct layout *before, uint64_t filesystem, uint64_t used,
                        uint32_t block, uint64_t requested, enum space_choice space,
                        int replace_following, const unsigned char linux_id[16],
                        struct layout_plan *plan);

#endif
