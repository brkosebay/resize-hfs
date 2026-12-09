// SPDX-License-Identifier: MIT
// Pure N42 layout logic, shared by the iOS 8 helper and the host dry run.
#include "n42.h"
#include <CommonCrypto/CommonDigest.h>
#include <stdio.h>
#include <string.h>

_Static_assert(N42_DATA_BEGIN + N42_DATA_BYTES == N42_VIRTUAL_END, "Stock Data ends at iOS's LwVM limit");

static const unsigned char lwvm_magic[16] = {
    0x6a,0x90,0x88,0xcf,0x8a,0xfd,0x63,0x0a,0xe3,0x51,0xe2,0x48,0x87,0xe0,0xb9,0x8b
};
static const unsigned char hfs_type[16] = {
    0x48,0x46,0x53,0x00,0x00,0x00,0x11,0xaa,0xaa,0x11,0x00,0x30,0x65,0x43,0xec,0xac
};
static const unsigned char xbootldr_type[16] = {
    0xbc,0x13,0xc2,0xff,0x59,0xe6,0x42,0x62,0xa3,0x52,0xb2,0x75,0xfd,0x6f,0x71,0x72
};
static const unsigned char linux_type[16] = {
    0x0f,0xc6,0x3d,0xaf,0x84,0x83,0x47,0x72,0x8e,0x79,0x3d,0x69,0xd8,0x47,0x7d,0xe4
};

uint64_t n42_le(const unsigned char *p, size_t n) {
    uint64_t v = 0;
    while (n) v = (v << 8) | p[--n];
    return v;
}

void n42_put_le(unsigned char *p, uint64_t v, size_t n) {
    for (size_t i = 0; i < n; ++i, v >>= 8) p[i] = (unsigned char)v;
}

uint32_t n42_be32(const unsigned char *p) {
    return (uint32_t)p[0] << 24 | (uint32_t)p[1] << 16 | (uint32_t)p[2] << 8 | p[3];
}

uint32_t n42_crc32(const unsigned char *b, size_t n) {
    uint32_t crc = UINT32_MAX;
    for (size_t i = 0; i < n; ++i) {
        crc ^= b[i];
        for (int j = 0; j < 8; ++j) crc = (crc >> 1) ^ ((crc & 1) ? 0xedb88320U : 0);
    }
    return ~crc;
}

// The 12H321 kernel clears bytes 0x2c..0x2f and runs crc32(0, header, 4096).
uint32_t n42_lwvm_crc(const unsigned char h[N42_BLOCK]) {
    unsigned char copy[N42_BLOCK];
    memcpy(copy, h, sizeof(copy));
    memset(copy + 44, 0, 4);
    return n42_crc32(copy, sizeof(copy));
}

static int fail(const char **why, const char *text) {
    if (why) *why = text;
    return 0;
}

static int descriptor(const unsigned char *p, const unsigned char type[16], const char *name,
                      uint64_t begin, uint64_t bytes, uint64_t attributes) {
    if (memcmp(p, type, 16) || !memcmp(p + 16, (unsigned char[16]){0}, 16) ||
        n42_le(p + 32, 8) != begin || n42_le(p + 40, 8) != begin + bytes ||
        n42_le(p + 48, 8) != attributes) return 0;
    size_t count = strlen(name);
    for (size_t i = 0; i < 36; ++i) {
        if (n42_le(p + 56 + 2*i, 2) != (i < count ? (unsigned char)name[i] : 0)) return 0;
    }
    return 1;
}

uint64_t n42_lwvm_data_bytes(const unsigned char h[N42_BLOCK]) {
    const unsigned char *d = h + 0x280;
    return n42_le(d + 40, 8) - n42_le(d + 32, 8);
}

static unsigned chunks_for(uint64_t bytes) {
    return (unsigned)((bytes + N42_CHUNK_BYTES - 1) / N42_CHUNK_BYTES);
}

static int lwvm_valid(const unsigned char h[N42_BLOCK], uint64_t data_bytes, unsigned partitions,
                      const char **why) {
    if (memcmp(h, lwvm_magic, 16)) return fail(why, "LwVM magic differs");
    if (!memcmp(h + 16, (unsigned char[16]){0}, 16)) return fail(why, "LwVM GUID is zero");
    if (n42_le(h + 32, 8) != N42_MEDIA_BYTES) return fail(why, "LwVM media size differs");
    if (n42_le(h + 40, 4) != partitions) return fail(why, "Unsupported LwVM partition count");
    if (n42_le(h + 44, 4) != n42_lwvm_crc(h)) return fail(why, "LwVM CRC differs");
    for (size_t i = 48; i < 0x200; ++i) if (h[i]) return fail(why, "LwVM reserved bytes are set");
    for (size_t i = 0x200 + 0x80 * partitions; i < 0x800; ++i)
        if (h[i]) return fail(why, "LwVM bytes after the last entry are set");
    const unsigned char *system = h + 0x200, *data = h + 0x280;
    if (!descriptor(system, hfs_type, "System", N42_SYSTEM_BEGIN, N42_SYSTEM_BYTES, 0))
        return fail(why, "System entry differs from the N42 profile");
    if (data_bytes > N42_DATA_BYTES ||
        !descriptor(data, hfs_type, "Data", N42_DATA_BEGIN, data_bytes, N42_DATA_ATTRIBUTES))
        return fail(why, "Data entry differs from the expected size or identity");
    unsigned need[4] = {chunks_for(N42_SYSTEM_BYTES), chunks_for(data_bytes), 0, 0};
    if (partitions == 4) {
        const unsigned char *boot = h + 0x300, *linux = h + 0x380;
        const uint64_t boot_bytes = UINT64_C(512) << 20;
        uint64_t boot_begin = N42_DATA_BEGIN + data_bytes, linux_begin = boot_begin + boot_bytes;
        uint64_t linux_end = n42_le(linux + 40, 8);
        if (data_bytes < N42_MIN_TARGET || data_bytes % N42_CHUNK_BYTES ||
            linux_end <= linux_begin || linux_end > N42_VIRTUAL_END ||
            (linux_end - linux_begin) % N42_CHUNK_BYTES ||
            !descriptor(boot, xbootldr_type, "Boot", boot_begin, boot_bytes, 0) ||
            !descriptor(linux, linux_type, "Linux", linux_begin, linux_end - linux_begin, 0))
            return fail(why, "LwVM Boot and Linux entries differ from the Orchard layout");
        need[2] = chunks_for(boot_bytes);
        need[3] = chunks_for(linux_end - linux_begin);
    }
    for (unsigned i = 1; i < partitions; ++i)
        for (unsigned j = 0; j < i; ++j)
            if (!memcmp(system + 0x80 * i + 16, system + 0x80 * j + 16, 16))
                return fail(why, "LwVM entries share a GUID");
    unsigned char seen[4][1024] = {{0}};
    unsigned count[4] = {0}, first[4] = {0};
    for (unsigned slot = 0; slot < 1024; ++slot) {
        unsigned w = (unsigned)n42_le(h + 0x800 + 2*slot, 2);
        if (slot == 0) {
            if (w != 0xf000) return fail(why, "Chunk 0 is not the header");
        } else if (slot >= N42_CHUNKS) {
            if (w != 0xf3ff) return fail(why, "A slot past the medium is in use");
        } else if (w != 0xf111) {
            unsigned owner = w >> 12, logical = w & 0x3ff;
            if (owner >= partitions || (w & 0xc00) || logical >= need[owner] || seen[owner][logical])
                return fail(why, "Chunk map has a foreign, out-of-range or duplicate cell");
            // Orchard allocates each of Boot and Linux as one ordered physical run.
            if (owner >= 2) {
                if (!count[owner]) first[owner] = slot;
                if (slot != first[owner] + logical)
                    return fail(why, "Boot or Linux chunks are not in one ordered run");
            }
            seen[owner][logical] = 1;
            ++count[owner];
        }
    }
    for (unsigned i = 0; i < partitions; ++i)
        if (count[i] != need[i]) return fail(why, "Chunk map misses chunks");
    return 1;
}

int n42_lwvm_valid(const unsigned char h[N42_BLOCK], uint64_t data_bytes, const char **why) {
    return lwvm_valid(h, data_bytes, 2, why);
}

static int hfs_copy(const unsigned char *c, const unsigned char *primary, uint64_t fs_bytes) {
    uint32_t attributes = n42_be32(c + 4);
    // Journaled HFSX with content protection; no lock or inconsistency bits.
    return n42_be32(c) == UINT32_C(0x48580005) && (attributes & 0x40002000) == 0x40002000 &&
        !(attributes & 0x0000c880) && n42_be32(c + 40) == N42_BLOCK &&
        (uint64_t)n42_be32(c + 44) * N42_BLOCK == fs_bytes && n42_be32(c + 48) <= n42_be32(c + 44) &&
        !memcmp(c + 16, primary + 16, 4) && !memcmp(c + 104, primary + 104, 8);
}

static enum n42_state check(const struct n42_snapshot *s, uint64_t target, unsigned partitions,
                            const char **why) {
    const struct n42_headers *h = &s->h;
    if (memcmp(h->primary, h->backup, N42_BLOCK)) return (enum n42_state)fail(why, "LwVM copies differ");
    uint64_t lwvm_data = n42_lwvm_data_bytes(h->primary);
    if (!lwvm_valid(h->primary, lwvm_data, partitions, why)) return N42_INVALID;
    if (!memcmp(h->hfs + 104, (unsigned char[8]){0}, 8)) return (enum n42_state)fail(why, "No HFSX volume identity");
    const unsigned char *copies[] = {h->hfs, h->fs_alternate, h->provider_alternate};
    for (int i = 0; i < 3; ++i) {
        if (!hfs_copy(copies[i], h->hfs, s->filesystem_bytes))
            return (enum n42_state)fail(why, "HFSX header copies differ from the mounted geometry");
    }
    if (s->free_bytes > s->filesystem_bytes) return (enum n42_state)fail(why, "Free count exceeds size");
    if (partitions == 4) {
        if (lwvm_data == s->filesystem_bytes && lwvm_data == s->provider_bytes &&
            (!target || lwvm_data == target)) return N42_RELEASED;
        return (enum n42_state)fail(why, "Installed Data size differs from the filesystem, provider or target");
    }
    // The partition IOMedia keeps its boot-time size until the GUID scheme re-probes.
    if (s->provider_bytes != lwvm_data && s->provider_bytes != N42_DATA_BYTES)
        return (enum n42_state)fail(why, "Data IOMedia size matches neither LwVM nor the original");
    if (lwvm_data == N42_DATA_BYTES && s->filesystem_bytes == N42_DATA_BYTES &&
        s->provider_bytes == N42_DATA_BYTES) return N42_ORIGINAL;
    // Read-only commands pass no size: take the filesystem's current one.
    if (!target) target = s->filesystem_bytes;
    if (target && lwvm_data == N42_DATA_BYTES && s->filesystem_bytes == target &&
        s->provider_bytes == N42_DATA_BYTES) return N42_SHRUNK;
    if (target && lwvm_data == target && s->filesystem_bytes == target) return N42_RELEASED;
    return (enum n42_state)fail(why, "Layout is outside the original, shrunk and released states for this target");
}

enum n42_state n42_check(const struct n42_snapshot *s, uint64_t target, const char **why) {
    return check(s, target, 2, why);
}

enum n42_state n42_check_plan(const struct n42_snapshot *s, uint64_t target, const char **why) {
    unsigned partitions = n42_le(s->h.primary + 40, 4) == 4 ? 4 : 2;
    return check(s, target, partitions, why);
}

int n42_target_ok(uint64_t target, uint64_t used, const char **why) {
    if (target % N42_CHUNK_BYTES) return fail(why, "Target must be a multiple of 16 MiB (one LwVM chunk)");
    if (target < N42_MIN_TARGET || target >= N42_DATA_BYTES) return fail(why, "Target outside 1 GiB .. current size");
    if (used > target || target - used < N42_MIN_HEADROOM)
        return fail(why, "Target leaves less than 256 MiB free in Data");
    return 1;
}

void n42_sha256_hex(const void *bytes, size_t size, char hex[N42_ID_LENGTH + 1]) {
    static const char digits[] = "0123456789abcdef";
    unsigned char d[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(bytes, (CC_LONG)size, d);
    for (size_t i = 0; i < sizeof(d); ++i) {
        hex[2*i] = digits[d[i] >> 4];
        hex[2*i + 1] = digits[d[i] & 15];
    }
    hex[N42_ID_LENGTH] = '\0';
}

// Binds a step to the complete LwVM table, the HFS creation date and volume ID,
// and the target. These survive the shrink, a reboot and live counter changes.
void n42_plan_id(const char *step, const unsigned char primary[N42_BLOCK],
                 const unsigned char hfs[512], uint64_t target, char id[N42_ID_LENGTH + 1]) {
    char label[160];
    int n = snprintf(label, sizeof(label), "resize-hfs/n42/1/%s/%s/Data/%s/%llu->%llu", N42_MODEL,
                     N42_BUILD, step, (unsigned long long)N42_DATA_BYTES, (unsigned long long)target);
    unsigned char binding[sizeof(label) + N42_BLOCK + 12];
    memcpy(binding, label, (size_t)n + 1);
    memcpy(binding + n + 1, primary, N42_BLOCK);
    memcpy(binding + n + 1 + N42_BLOCK, hfs + 16, 4);
    memcpy(binding + n + 1 + N42_BLOCK + 4, hfs + 104, 8);
    n42_sha256_hex(binding, (size_t)n + 1 + N42_BLOCK + 12, id);
}

int n42_release_header(const unsigned char before[N42_BLOCK], uint64_t target,
                       unsigned char after[N42_BLOCK], const char **why) {
    if (!n42_lwvm_valid(before, N42_DATA_BYTES, why)) return 0;
    if (target % N42_CHUNK_BYTES || target < N42_MIN_TARGET || target >= N42_DATA_BYTES)
        return fail(why, "Release target must be a chunk multiple below the Data size");
    memcpy(after, before, N42_BLOCK);
    n42_put_le(after + 0x280 + 40, N42_DATA_BEGIN + target, 8);
    unsigned keep = (unsigned)(target / N42_CHUNK_BYTES);
    for (unsigned slot = 1; slot < N42_CHUNKS; ++slot) {
        unsigned w = (unsigned)n42_le(after + 0x800 + 2*slot, 2);
        if ((w >> 12) == 1 && (w & 0x3ff) >= keep) n42_put_le(after + 0x800 + 2*slot, 0xf111, 2);
    }
    n42_put_le(after + 44, n42_lwvm_crc(after), 4);
    return n42_lwvm_valid(after, target, why);
}

// LwVM keeps GUIDs in RFC byte order; the fake GPT stores them mixed-endian.
static void gpt_guid(unsigned char out[16], const unsigned char in[16]) {
    static const unsigned char order[16] = {3,2,1,0,5,4,7,6,8,9,10,11,12,13,14,15};
    for (int i = 0; i < 16; ++i) out[i] = in[order[i]];
}

int n42_gpt_matches(const unsigned char gpt[N42_GPT_BYTES], const unsigned char lwvm[N42_BLOCK],
                    const char **why) {
    const unsigned char *mbr = gpt, *hdr = gpt + N42_BLOCK, *ent = gpt + 2 * N42_BLOCK;
    if (mbr[0x1fe] != 0x55 || mbr[0x1ff] != 0xaa || mbr[0x1c2] != 0xee)
        return fail(why, "Fake GPT protective MBR differs");
    if (memcmp(hdr, "EFI PART", 8) || n42_le(hdr + 12, 4) != 0x5c || n42_le(hdr + 24, 8) != 1 ||
        n42_le(hdr + 72, 8) != 2 || n42_le(hdr + 80, 4) != 2 || n42_le(hdr + 84, 4) != 0x80)
        return fail(why, "Fake GPT header fields differ from the 12H321 generator");
    unsigned char copy[0x5c];
    memcpy(copy, hdr, sizeof(copy));
    memset(copy + 16, 0, 4);
    if (n42_le(hdr + 16, 4) != n42_crc32(copy, sizeof(copy)) ||
        n42_le(hdr + 88, 4) != n42_crc32(ent, 2 * 0x80))
        return fail(why, "Fake GPT CRCs differ");
    if (n42_le(hdr + 40, 8) != N42_FIRST_BYTE / N42_BLOCK) return fail(why, "Fake GPT first usable LBA differs");
    unsigned char g[16];
    gpt_guid(g, lwvm + 16);
    if (memcmp(hdr + 56, g, 16)) return fail(why, "Fake GPT disk GUID differs from LwVM");
    for (int i = 0; i < 2; ++i) {
        const unsigned char *l = lwvm + 0x200 + 0x80 * i, *e = ent + 0x80 * i;
        unsigned char t[16], u[16];
        gpt_guid(t, l);
        gpt_guid(u, l + 16);
        if (memcmp(e, t, 16) || memcmp(e + 16, u, 16) ||
            n42_le(e + 32, 8) != n42_le(l + 32, 8) / N42_BLOCK ||
            n42_le(e + 40, 8) != n42_le(l + 40, 8) / N42_BLOCK - 1 || memcmp(e + 48, l + 48, 8) ||
            memcmp(e + 56, l + 56, 72)) return fail(why, "Fake GPT entry differs from the LwVM entry");
    }
    for (size_t i = 2 * 0x80; i < N42_BLOCK; ++i) if (ent[i]) return fail(why, "Fake GPT has extra entries");
    return 1;
}

int n42_gpt_release(const unsigned char gpt[N42_GPT_BYTES], uint64_t target,
                    unsigned char rewrite[2 * N42_BLOCK], const char **why) {
    if (target % N42_CHUNK_BYTES || target < N42_MIN_TARGET || target >= N42_DATA_BYTES)
        return fail(why, "Release target must be a chunk multiple below the Data size");
    memcpy(rewrite, gpt + N42_BLOCK, 2 * N42_BLOCK);
    unsigned char *hdr = rewrite, *data = rewrite + N42_BLOCK + 0x80;
    if (n42_le(data + 32, 8) != N42_DATA_BEGIN / N42_BLOCK ||
        n42_le(data + 40, 8) != (N42_DATA_BEGIN + N42_DATA_BYTES) / N42_BLOCK - 1)
        return fail(why, "Fake GPT Data entry is not at its original range");
    n42_put_le(data + 40, (N42_DATA_BEGIN + target) / N42_BLOCK - 1, 8);
    n42_put_le(hdr + 88, n42_crc32(rewrite + N42_BLOCK, 2 * 0x80), 4);
    memset(hdr + 16, 0, 4);
    n42_put_le(hdr + 16, n42_crc32(hdr, 0x5c), 4);
    return 1;
}
