// SPDX-License-Identifier: MIT
// Host dry run of the N42 plan on saved headers. Reads a capture directory with
// l0.bin (LwVM primary, 4 KiB), lwvm-backup.bin, hfs0.bin (Data block 0) and
// hfsend.bin (Data's last block); writes model outputs into OUTDIR.
//   host-dryrun CAPTURE_DIR OUTDIR TARGET_BYTES...
#include "n42.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int load(const char *dir, const char *name, unsigned char *buf, size_t size) {
    char path[1024];
    snprintf(path, sizeof(path), "%s/%s", dir, name);
    FILE *f = fopen(path, "rb");
    if (!f) { perror(path); return 0; }
    size_t n = fread(buf, 1, size, f);
    fclose(f);
    if (n != size) { fprintf(stderr, "%s: short\n", path); return 0; }
    return 1;
}

static int save(const char *dir, const char *name, const unsigned char *buf, size_t size) {
    char path[1024];
    snprintf(path, sizeof(path), "%s/%s", dir, name);
    FILE *f = fopen(path, "wb");
    if (!f || fwrite(buf, 1, size, f) != size) { perror(path); if (f) fclose(f); return 0; }
    return fclose(f) == 0;
}

static void put_be32(unsigned char *p, uint32_t v) {
    p[0] = v >> 24; p[1] = v >> 16; p[2] = v >> 8; p[3] = v;
}

// Host model of _gptReadFromFake (12H321 0x80a757b8), blocks 0..2. MAX is the
// LwVM virtual limit (+0xe8); the device supplies the real bytes.
static void gpt_model(const unsigned char *lwvm, uint64_t max, unsigned char gpt[N42_GPT_BYTES]) {
    static const unsigned char order[16] = {3,2,1,0,5,4,7,6,8,9,10,11,12,13,14,15};
    memset(gpt, 0, N42_GPT_BYTES);
    unsigned char *mbr = gpt, *hdr = gpt + N42_BLOCK, *ent = gpt + 2 * N42_BLOCK;
    mbr[0x1c2] = 0xee;
    mbr[0x1fe] = 0x55; mbr[0x1ff] = 0xaa;
    for (int i = 0; i < 2; ++i) {
        const unsigned char *l = lwvm + 0x200 + 0x80 * i;
        unsigned char *e = ent + 0x80 * i;
        for (int k = 0; k < 16; ++k) { e[k] = l[order[k]]; e[16 + k] = l[16 + order[k]]; }
        n42_put_le(e + 32, n42_le(l + 32, 8) / N42_BLOCK, 8);
        n42_put_le(e + 40, n42_le(l + 40, 8) / N42_BLOCK - 1, 8);
        memcpy(e + 48, l + 48, 8 + 72);
    }
    memcpy(hdr, "EFI PART", 8);
    n42_put_le(hdr + 8, 1, 4);
    n42_put_le(hdr + 12, 0x5c, 4);
    n42_put_le(hdr + 24, 1, 8);
    n42_put_le(hdr + 32, (max + 0x4000) / N42_BLOCK, 8);
    n42_put_le(hdr + 40, N42_FIRST_BYTE / N42_BLOCK, 8);
    n42_put_le(hdr + 48, max / N42_BLOCK - 1, 8);
    for (int k = 0; k < 16; ++k) hdr[56 + k] = lwvm[16 + order[k]];
    n42_put_le(hdr + 72, 2, 8);
    n42_put_le(hdr + 80, 2, 4);
    n42_put_le(hdr + 84, 0x80, 4);
    n42_put_le(hdr + 88, n42_crc32(ent, 0x100), 4);
    n42_put_le(hdr + 16, n42_crc32(hdr, 0x5c), 4);
}

static void diff(const char *what, const unsigned char *a, const unsigned char *b, size_t n) {
    for (size_t i = 0; i < n;) {
        if (a[i] == b[i]) { ++i; continue; }
        size_t j = i;
        while (j < n && (a[j] != b[j] || (j + 1 < n && a[j + 1] != b[j + 1]))) ++j;
        printf("  %s +0x%03zx:", what, i);
        for (size_t k = i; k < j && k < i + 24; ++k) printf(" %02x", a[k]);
        printf("  ->");
        for (size_t k = i; k < j && k < i + 24; ++k) printf(" %02x", b[k]);
        if (j - i > 24) printf(" ... (%zu bytes)", j - i);
        putchar('\n');
        i = j;
    }
}

int main(int argc, char **argv) {
    if (argc < 4) { fputs("host-dryrun CAPTURE_DIR OUTDIR TARGET_BYTES...\n", stderr); return 2; }
    struct n42_snapshot s;
    unsigned char hfs0[N42_BLOCK], hfsend[N42_BLOCK];
    if (!load(argv[1], "l0.bin", s.h.primary, N42_BLOCK) ||
        !load(argv[1], "fixture/lwvm-backup.bin", s.h.backup, N42_BLOCK) ||
        !load(argv[1], "hfs0.bin", hfs0, N42_BLOCK) || !load(argv[1], "hfsend.bin", hfsend, N42_BLOCK)) return 1;
    memcpy(s.h.hfs, hfs0 + 1024, 512);
    memcpy(s.h.fs_alternate, hfsend + 3072, 512);
    memcpy(s.h.provider_alternate, hfsend + 3072, 512);
    s.filesystem_bytes = (uint64_t)n42_be32(s.h.hfs + 44) * N42_BLOCK;
    s.free_bytes = (uint64_t)n42_be32(s.h.hfs + 48) * N42_BLOCK;
    s.avail_bytes = s.free_bytes;   // no reserve information in a saved header
    s.provider_bytes = N42_DATA_BYTES;
    const char *why = NULL;
    enum n42_state st = n42_check(&s, 0, &why);
    uint64_t used = s.filesystem_bytes - s.free_bytes;
    printf("capture: state=%d (1=original) fs=%llu used=%llu free=%llu %s\n", st,
           (unsigned long long)s.filesystem_bytes, (unsigned long long)used,
           (unsigned long long)s.free_bytes, why ? why : "");
    if (st != N42_ORIGINAL) return 1;
    // The fake GPT's last usable byte: 952 chunks after the GPT area. LwVM's own
    // limit on partition ends is lower (N42_VIRTUAL_END, 945 chunks + 0x6000).
    uint64_t max = N42_FIRST_BYTE + (uint64_t)(N42_CHUNKS - 1) * N42_CHUNK_BYTES;
    unsigned char gpt[N42_GPT_BYTES];
    gpt_model(s.h.primary, max, gpt);
    int gm = n42_gpt_matches(gpt, s.h.primary, &why);
    printf("fake GPT model matches the LwVM header: %s %s\n", gm ? "yes" : "no", gm ? "" : why);
    if (!gm || !save(argv[2], "gpt-before.bin", gpt, sizeof(gpt))) return 1;
    for (int a = 3; a < argc; ++a) {
        uint64_t target = strtoull(argv[a], NULL, 0);
        printf("\n== target %llu bytes (%.2f GiB)\n", (unsigned long long)target, target / 1073741824.0);
        if (!n42_target_ok(target, used, &why)) { printf("  refused: %s\n", why); continue; }
        uint64_t reclaim = (s.filesystem_bytes - target) / N42_BLOCK, freeb = s.free_bytes / N42_BLOCK;
        printf("  kernel precheck: reclaim %llu blocks < free %llu blocks (margin %lld blocks, %.0f MiB left in Data)\n",
               (unsigned long long)reclaim, (unsigned long long)freeb, (long long)freeb - (long long)reclaim,
               (target - used) / 1048576.0);
        char id[N42_ID_LENGTH + 1];
        n42_plan_id("shrink", s.h.primary, s.h.hfs, target, id);
        printf("  shrink plan ID (this capture): %s\n", id);
        // Shrunk state: hfs_truncatefs rewrites totalBlocks/freeBlocks in the
        // primary and writes a new alternate at the filesystem end.
        struct n42_snapshot k = s;
        unsigned char *copies[] = {k.h.hfs, k.h.fs_alternate};
        for (int i = 0; i < 2; ++i) {
            put_be32(copies[i] + 44, (uint32_t)(target / N42_BLOCK));
            put_be32(copies[i] + 48, (uint32_t)(freeb - reclaim));
        }
        k.filesystem_bytes = target;
        k.free_bytes = (freeb - reclaim) * N42_BLOCK;
        // The partition-end alternate keeps the old geometry until the release;
        // the helper reads it with the filesystem's live counters.
        memcpy(k.h.provider_alternate, k.h.hfs, 512);
        printf("  after shrink: state=%d (2=shrunk)\n", n42_check(&k, target, &why));
        n42_plan_id("release", k.h.primary, k.h.hfs, target, id);
        printf("  release plan ID (this capture): %s\n", id);
        unsigned char rewrite[2 * N42_BLOCK], after[N42_BLOCK];
        if (!n42_gpt_release(gpt, target, rewrite, &why) || !n42_release_header(s.h.primary, target, after, &why)) {
            printf("  release model failed: %s\n", why);
            return 1;
        }
        printf("  fake GPT rewrite (blocks 1..2), changed bytes:\n");
        diff("gpt", gpt + N42_BLOCK, rewrite, sizeof(rewrite));
        printf("  LwVM header after commit (model), changed bytes:\n");
        diff("lwvm", s.h.primary, after, N42_BLOCK);
        unsigned freed = 0, run_first = 0, best_first = 0, best = 0, run = 0;
        for (unsigned slot = 1; slot <= N42_CHUNKS; ++slot) {
            int f = slot < N42_CHUNKS && n42_le(after + 0x800 + 2*slot, 2) == 0xf111;
            if (slot < N42_CHUNKS && f && n42_le(s.h.primary + 0x800 + 2*slot, 2) != 0xf111) ++freed;
            if (f) { if (!run) run_first = slot; ++run; }
            else if (run) {
                printf("  free run: chunks %u..%u (%u chunks, %llu bytes)\n", run_first, run_first + run - 1, run,
                       (unsigned long long)run * N42_CHUNK_BYTES);
                if (run > best) { best = run; best_first = run_first; }
                run = 0;
            }
        }
        printf("  newly freed chunks %u; longest run %u at %u\n", freed, best, best_first);
        // A new entry starts at Data's end and must end by iOS's limit.
        uint64_t room = (N42_VIRTUAL_END - (N42_DATA_BEGIN + target)) / N42_CHUNK_BYTES;
        printf("  virtual room iOS allows: %llu chunks; installable run %llu chunks\n",
               (unsigned long long)room, (unsigned long long)(room < best ? room : best));
        char name[64];
        snprintf(name, sizeof(name), "gpt-rewrite-%llu.bin", (unsigned long long)target);
        if (!save(argv[2], name, rewrite, sizeof(rewrite))) return 1;
        snprintf(name, sizeof(name), "lwvm-after-%llu.bin", (unsigned long long)target);
        if (!save(argv[2], name, after, sizeof(after))) return 1;
    }
    return 0;
}
