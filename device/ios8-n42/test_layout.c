// SPDX-License-Identifier: MIT
#include "n42.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>

static const uint64_t target = UINT64_C(3) << 30;

static void snapshot(struct n42_snapshot *s, const char *path) {
    memset(s, 0, sizeof(*s));
    FILE *f = fopen(path, "rb");
    assert(f && fread(s->h.primary, 1, N42_BLOCK, f) == N42_BLOCK);
    assert(fgetc(f) == EOF && !ferror(f));
    assert(fclose(f) == 0);
    memcpy(s->h.backup, s->h.primary, N42_BLOCK);
    s->provider_bytes = s->filesystem_bytes = target;
    // Both captures have a 3 GiB Data partition. Model matching HFSX copies.
    unsigned char *hfs = s->h.hfs;
    hfs[0] = 'H'; hfs[1] = 'X'; hfs[3] = 5;
    hfs[4] = 0x40; hfs[6] = 0x20;
    hfs[42] = 0x10;
    hfs[45] = 0x0c;
    hfs[104] = 1;
    memcpy(s->h.fs_alternate, hfs, 512);
    memcpy(s->h.provider_alternate, hfs, 512);
}

static void update_pair(struct n42_snapshot *s) {
    n42_put_le(s->h.primary + 44, n42_lwvm_crc(s->h.primary), 4);
    memcpy(s->h.backup, s->h.primary, N42_BLOCK);
}

int main(int argc, char **argv) {
    assert(argc == 3);
    struct n42_snapshot installed, released;
    unsigned char after[N42_BLOCK];
    snapshot(&installed, argv[1]);
    snapshot(&released, argv[2]);
    assert(n42_check_plan(&released, target, NULL) == N42_RELEASED);
    assert(n42_check(&released, target, NULL) == N42_RELEASED);
    assert(n42_check_plan(&installed, target, NULL) == N42_RELEASED);
    assert(n42_check(&installed, target, NULL) == N42_INVALID);
    assert(!n42_release_header(installed.h.primary, target, after, NULL));
    assert(n42_check_plan(&installed, target - N42_CHUNK_BYTES, NULL) == N42_INVALID);

    struct n42_snapshot invalid = installed;
    invalid.h.backup[44] ^= 1;
    assert(n42_check_plan(&invalid, target, NULL) == N42_INVALID);

    invalid = installed;
    invalid.h.fs_alternate[104] ^= 1;
    assert(n42_check_plan(&invalid, target, NULL) == N42_INVALID);

    invalid = installed;
    n42_put_le(invalid.h.primary + 40, 3, 4);
    update_pair(&invalid);
    assert(n42_check_plan(&invalid, target, NULL) == N42_INVALID);

    invalid = installed;
    invalid.h.primary[0x300] ^= 1; // unrecognised Boot type
    update_pair(&invalid);
    assert(n42_check_plan(&invalid, target, NULL) == N42_INVALID);

    invalid = installed;
    n42_put_le(invalid.h.primary + 0x380 + 40, N42_VIRTUAL_END + N42_BLOCK, 8);
    update_pair(&invalid);
    assert(n42_check_plan(&invalid, target, NULL) == N42_INVALID);

    invalid = installed;
    n42_put_le(invalid.h.primary + 0x800 + 2 * 144, 0x2001, 2); // duplicate Boot logical chunk
    update_pair(&invalid);
    assert(n42_check_plan(&invalid, target, NULL) == N42_INVALID);

    puts("N42 saved-header layout tests passed");
    return 0;
}
