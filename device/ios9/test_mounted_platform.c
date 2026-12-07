// SPDX-License-Identifier: MIT
// Synthetic inputs for the portable command tests. Linked only by the tests.
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "mounted_geometry.h"

static int scenario(const char *value) {
    const char *setting = getenv("TEST_SCENARIO");
    return setting && !strcmp(value, setting);
}

int read_sysctl_string(const char *key, char *buffer, size_t capacity) {
    const char *value = !strcmp(key, "hw.machine") ? "iPad2,5" : "13G36";
    if (scenario("invalid_build")) value = "bad\"build";
    return snprintf(buffer, capacity, "%s", value) < (int)capacity;
}

int read_mounted_volume(const char *path, struct mounted_volume *volume) {
    static unsigned reads;
    int data = !strcmp(path, "/private/var");
    if (!data && strcmp(path, "/")) abort();
    ++reads;
    *volume = (struct mounted_volume){0};
    strcpy(volume->bsd_name, data ? "disk0s1s2" : "disk0s1s1");
    volume->fsid[0] = data ? 2 : 1;
    volume->registry_id = data ? 9 : 8;
    volume->block_bytes = 4096;
    volume->blocks = data ? (UINT64_C(40) << 30) / 4096 : 663125;
    volume->free_blocks = data ? 19 : 4;
    volume->provider_bytes = data ? UINT64_C(60701716480) : UINT64_C(2716160000);
    if (data && reads == 4) ++volume->free_blocks;
    volume->available_blocks = volume->free_blocks - 1;
    if (data && scenario("unavailable")) volume->available_blocks = 0;
    if (data && scenario("invalid_available")) volume->available_blocks = volume->free_blocks + 1;
    if (data && scenario("overflow")) volume->blocks = UINT64_MAX;
    if (data && scenario("invalid_free")) volume->free_blocks = volume->blocks + 1;
    if (data && scenario("small_provider")) volume->provider_bytes = 4096;
    if (data && scenario("not_partition")) strcpy(volume->bsd_name, "disk0");
    if (data && scenario("alias")) volume->registry_id = 8;
    if (data && reads == 4 && scenario("reopened")) ++volume->registry_id;
    if (data && reads == 4 && scenario("resized")) --volume->provider_bytes;
    return !(data && scenario("missing_data"));
}
