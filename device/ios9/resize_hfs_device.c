// SPDX-License-Identifier: MIT
#include <stdio.h>
#include <string.h>
#include "mounted_geometry.h"

// Accept ordinary BSD partition names from statfs, with at least one slice.
static int partition_name(const char *name) {
    if (strncmp(name, "disk", 4)) return 0;
    const char *p = name + 4;
    if (*p < '0' || *p > '9') return 0;
    while (*p >= '0' && *p <= '9') ++p;
    if (*p != 's') return 0;
    while (*p == 's') {
        ++p;
        if (*p < '0' || *p > '9') return 0;
        while (*p >= '0' && *p <= '9') ++p;
    }
    return *p == '\0';
}

static int system_identifier(const char *value) {
    if (!*value) return 0;
    for (; *value; ++value) {
        if (!((*value >= 'A' && *value <= 'Z') || (*value >= 'a' && *value <= 'z') ||
              (*value >= '0' && *value <= '9') || *value == ',')) return 0;
    }
    return 1;
}

static int valid_volume(const struct mounted_volume *volume) {
    // HFS volume headers store the allocation block count in a 32-bit field.
    return partition_name(volume->bsd_name) && volume->registry_id != 0 &&
        volume->block_bytes >= 512 && !(volume->block_bytes & (volume->block_bytes - 1)) &&
        volume->blocks > 0 && volume->blocks <= UINT32_MAX &&
        volume->available_blocks <= volume->free_blocks && volume->free_blocks <= volume->blocks &&
        volume->blocks * volume->block_bytes <= volume->provider_bytes;
}

static int same_mount(const struct mounted_volume *a, const struct mounted_volume *b) {
    return !strcmp(a->bsd_name, b->bsd_name) && a->registry_id == b->registry_id &&
        a->fsid[0] == b->fsid[0] && a->fsid[1] == b->fsid[1] &&
        a->blocks == b->blocks && a->block_bytes == b->block_bytes &&
        a->provider_bytes == b->provider_bytes;
}

static void print_volume(const struct mounted_volume *volume) {
    unsigned long long block = volume->block_bytes;
    printf("{\"bsdName\":\"%s\",\"filesystemType\":\"hfs\",\"blockBytes\":%u,"
           "\"filesystemBytes\":%llu,\"filesystemFreeBytes\":%llu,\"filesystemAvailableBytes\":%llu,\"providerBytes\":%llu}",
           volume->bsd_name, volume->block_bytes, volume->blocks * block,
           volume->free_blocks * block, volume->available_blocks * block, (unsigned long long)volume->provider_bytes);
}

int inspect_mounted(void) {
    char model[64], build[64];
    if (!read_sysctl_string("hw.machine", model, sizeof(model)) ||
        !read_sysctl_string("kern.osversion", build, sizeof(build)) ||
        !system_identifier(model) || !system_identifier(build)) {
        fputs("Device model or build unavailable.\n", stderr);
        return 1;
    }
    const char *paths[] = {"/", "/private/var"};
    struct mounted_volume current[2], first[2];
    for (int pass = 0; pass < 2; ++pass) {
        for (int i = 0; i < 2; ++i) {
            if (!read_mounted_volume(paths[i], &current[i]) || !valid_volume(&current[i])) {
                fprintf(stderr, "HFS mount or IOMedia size unavailable at %s.\n", paths[i]);
                return 1;
            }
            if (pass == 0) first[i] = current[i];
            else if (!same_mount(&first[i], &current[i])) {
                fputs("Mount identity or geometry changed during inspection.\n", stderr);
                return 1;
            }
        }
    }
    if (!strcmp(current[0].bsd_name, current[1].bsd_name) ||
        current[0].registry_id == current[1].registry_id ||
        (current[0].fsid[0] == current[1].fsid[0] && current[0].fsid[1] == current[1].fsid[1])) {
        fputs("Expected distinct System and Data mounts.\n", stderr);
        return 1;
    }
    printf("{\"schemaVersion\":1,\"scope\":\"mounted_geometry\",\"productType\":\"%s\","
           "\"buildVersion\":\"%s\",\"system\":", model, build);
    print_volume(&current[0]);
    printf(",\"data\":");
    print_volume(&current[1]);
    puts("}");
    return 0;
}

#ifndef RESIZE_HFS_DATA_CLI
int main(int argc, char **argv) {
    if (argc == 2 && !strcmp(argv[1], "inspect")) return inspect_mounted();
    fputs("Usage: resize-hfs-device inspect\n", stderr);
    return 2;
}
#endif
