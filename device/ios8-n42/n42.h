// SPDX-License-Identifier: MIT
// iPhone 5 (iPhone5,2, N42) on iOS 8.4.1 (12H321): Data shrink and LwVM tail release.
#ifndef RESIZE_HFS_N42_H
#define RESIZE_HFS_N42_H

#include <stddef.h>
#include <stdint.h>

#define N42_MODEL "iPhone5,2"
#define N42_BUILD "12H321"
#define N42_MEDIA_BYTES UINT64_C(16000000000)      // LwVM header media size
#define N42_CHUNK_BYTES (UINT64_C(16) << 20)       // LwVM allocation chunk
#define N42_CHUNKS 953u                            // usable map slots; 953..1023 are 0xf3ff
#define N42_BLOCK 4096u                            // LwVM media and HFS allocation block
#define N42_BLOCK_SHIFT 12u
#define N42_FIRST_BYTE UINT64_C(24576)             // first virtual byte after the fake GPT
#define N42_SYSTEM_BEGIN N42_FIRST_BYTE
#define N42_SYSTEM_BYTES UINT64_C(2384248832)
#define N42_DATA_BEGIN UINT64_C(2384273408)
#define N42_DATA_BYTES UINT64_C(13470220288)       // Data partition and HFSX before any change
#define N42_DATA_ATTRIBUTES UINT64_C(0x3000000000000)
#define N42_MIN_TARGET (UINT64_C(1) << 30)
#define N42_MIN_HEADROOM (UINT64_C(256) << 20)     // free bytes left in Data after the shrink
#define N42_ID_LENGTH 64
#define N42_GPT_BYTES (3u * N42_BLOCK)             // fake GPT blocks 0..2: PMBR, header, entries
// Where 12H321's LwVM lets a partition end (geometry FUN_80a71afc, header check
// FUN_80a71f30): whole chunks less eight, after the 2-block + 16 KiB reserve.
// Stock Data ends exactly here; a header with an entry past it fails
// "LwVM::probe - header fails sanity checks" and iOS waits for its root.
#define N42_VIRTUAL_END ((uint64_t)(N42_CHUNKS - 8) * N42_CHUNK_BYTES + 2 * N42_BLOCK + 0x4000)

// Physical metadata and the three Data HFSX header copies, as read from the device.
struct n42_headers {
    unsigned char primary[N42_BLOCK], backup[N42_BLOCK];
    unsigned char hfs[512], fs_alternate[512], provider_alternate[512];
};

struct n42_snapshot {
    struct n42_headers h;
    uint64_t filesystem_bytes, free_bytes, provider_bytes;
    uint64_t avail_bytes;    // statfs f_bavail = hfs_freeblks(hfsmp, 1), the kernel ENOSPC test
};

// Layout states the helper accepts.
enum n42_state { N42_INVALID = 0, N42_ORIGINAL, N42_SHRUNK, N42_RELEASED };

uint32_t n42_crc32(const unsigned char *bytes, size_t size);
uint32_t n42_lwvm_crc(const unsigned char header[N42_BLOCK]);
uint64_t n42_le(const unsigned char *p, size_t n);
void n42_put_le(unsigned char *p, uint64_t value, size_t n);
uint32_t n42_be32(const unsigned char *p);

// Checks a single LwVM header against the N42 two-partition profile with Data of
// `data_bytes`. The map must give System and Data exactly the chunks they need.
int n42_lwvm_valid(const unsigned char header[N42_BLOCK], uint64_t data_bytes, const char **why);
uint64_t n42_lwvm_data_bytes(const unsigned char header[N42_BLOCK]);
// Whole snapshot: pair equal, header valid, HFS copies consistent. Returns the state.
enum n42_state n42_check(const struct n42_snapshot *s, uint64_t target, const char **why);
// The read-only plan also recognises a released layout with Orchard's Boot and Linux entries.
enum n42_state n42_check_plan(const struct n42_snapshot *s, uint64_t target, const char **why);

int n42_target_ok(uint64_t target, uint64_t used_bytes, const char **why);
void n42_sha256_hex(const void *bytes, size_t size, char hex[N42_ID_LENGTH + 1]);
void n42_plan_id(const char *step, const unsigned char primary[N42_BLOCK],
                 const unsigned char hfs[512], uint64_t target, char id[N42_ID_LENGTH + 1]);

// The LwVM header the 12H321 kernel writes when Data's GPT end is lowered to
// begin + target: entries unchanged except Data's end, Data's chunks at
// logical index >= target / chunk become free (0xf111), CRC recomputed.
int n42_release_header(const unsigned char before[N42_BLOCK], uint64_t target,
                       unsigned char after[N42_BLOCK], const char **why);

// Fake GPT that LwVMMedia (disk0s1) synthesises from an LwVM header: compare
// the live bytes (blocks 0..2) with the model, and produce the blocks 1..2
// rewrite that lowers Data's last LBA. Only blocks 1 and 2 are staged by LwVM.
int n42_gpt_matches(const unsigned char gpt[N42_GPT_BYTES], const unsigned char lwvm[N42_BLOCK],
                    const char **why);
int n42_gpt_release(const unsigned char gpt[N42_GPT_BYTES], uint64_t target,
                    unsigned char rewrite[2 * N42_BLOCK], const char **why);

#endif
