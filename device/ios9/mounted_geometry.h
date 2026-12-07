// SPDX-License-Identifier: MIT
#ifndef RESIZE_HFS_MOUNTED_GEOMETRY_H
#define RESIZE_HFS_MOUNTED_GEOMETRY_H

#include <stddef.h>
#include <stdint.h>

struct mounted_volume {
    char bsd_name[32];
    int32_t fsid[2];
    uint32_t block_bytes;
    uint64_t blocks;
    uint64_t free_blocks;
    uint64_t available_blocks;
    uint64_t provider_bytes;
    uint64_t registry_id;
};

int read_sysctl_string(const char *key, char *buffer, size_t capacity);
int read_mounted_volume(const char *path, struct mounted_volume *volume);
int read_platform_ecid(uint64_t *ecid);
int inspect_mounted(void);

#endif
