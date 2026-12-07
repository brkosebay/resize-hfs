// SPDX-License-Identifier: MIT
// Rebuild an exported UIKit proposal on the host before using it in recovery.
#include "../device/ios9/layout.h"
#include "../device/ios9/data_resize.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int reject(const char *issue) {
    fprintf(stderr,"%s\n",issue);
    return 1;
}

int main(int argc, char **argv) {
    if (argc != 7 || (strcmp(argv[5],"free") && strcmp(argv[5],"linux")) ||
        (strcmp(argv[6],"0") && strcmp(argv[6],"1")))
        return reject("Expected filesystem bytes, used bytes, block size, target, free|linux and 0|1.");
    for (int i = 1; i <= 4; ++i)
        if (!*argv[i] || strlen(argv[i]) > 12 || strspn(argv[i],"0123456789") != strlen(argv[i]))
            return reject("Invalid capacity in recovery plan.");
    unsigned char a[LAYOUT_HEADER], b[LAYOUT_HEADER];
    if (fread(a,1,sizeof(a),stdin) != sizeof(a) || fread(b,1,sizeof(b),stdin) != sizeof(b) || fgetc(stdin) != EOF)
        return reject("Expected the complete before and after headers.");
    struct layout disk, supplied;
    const char *issue = layout_read(a,a,&disk);
    if (issue) return reject(issue);
    issue = layout_read(b,b,&supplied);
    if (issue) return reject(issue);
    uint64_t fs = strtoull(argv[1],NULL,10), used = strtoull(argv[2],NULL,10);
    uint64_t block = strtoull(argv[3],NULL,10), requested = strtoull(argv[4],NULL,10);
    uint64_t target = requested - requested % P105_BLOCK;
    const struct partition *system = &disk.parts[0], *data = &disk.parts[disk.data];
    if (block != P105_BLOCK || fs < P105_TARGET_BYTES || fs > P105_DATA_BYTES || fs % block ||
        target < P105_TARGET_BYTES || target > P105_DATA_BYTES || disk.media != P105_MEDIA_BYTES ||
        disk.chunk != P105_CHUNK_BYTES || disk.data != 1 || system->kind != PART_HFS ||
        system->end-system->begin != P105_SYSTEM_BYTES || strcmp(system->name,"System") ||
        system->attributes || data->attributes != UINT64_C(0x3000000000000) || system->end > data->begin)
        return reject("The proposal differs from the measured 64 GB P105 profile.");
    enum space_choice choice = !strcmp(argv[5],"linux") ? CREATE_LINUX : LEAVE_FREE;
    struct layout_plan plan;
    const unsigned char *linux_id = b + 0x200 + (supplied.count-1)*128 + 16;
    issue = layout_plan(&disk,fs,used,(uint32_t)block,requested,choice,!strcmp(argv[6],"1"),linux_id,&plan);
    if (issue) return reject(issue);
    if (memcmp(b,plan.after.header,sizeof(b)) || !memcmp(a,b,sizeof(a)))
        return reject("The exported partition changes differ from the reviewed request.");
    printf("{\"targetBytes\":%llu,\"dataBefore\":%llu,\"dataAfter\":%llu,\"freeBefore\":%llu,"
           "\"freeAfter\":%llu,\"orchardAfter\":%llu,\"erased\":%u,\"createdLinux\":%s}\n",
           (unsigned long long)target,(unsigned long long)(data->end-data->begin),
           (unsigned long long)(plan.after.parts[disk.data].end-data->begin),
           (unsigned long long)disk.free_bytes,(unsigned long long)plan.after.free_bytes,
           (unsigned long long)plan.after.orchard_bytes,plan.erased,plan.created_linux ? "true":"false");
    return 0;
}
