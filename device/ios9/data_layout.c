// SPDX-License-Identifier: MIT
#include "data_resize.h"
#include <stdio.h>
#include <string.h>

static uint32_t be32(const unsigned char *p) {
    return (uint32_t)p[0] << 24 | (uint32_t)p[1] << 16 | (uint32_t)p[2] << 8 | p[3];
}

static uint64_t little(const unsigned char *p, size_t n) {
    uint64_t value = 0;
    while (n) value = (value << 8) | p[--n];
    return value;
}

static uint32_t header_crc(const unsigned char *header) {
    uint32_t crc = UINT32_MAX;
    for (size_t i = 0; i < P105_BLOCK; ++i) {
        if (i < 44 || i >= 48) crc ^= header[i];
        for (int j = 0; j < 8; ++j) crc = (crc >> 1) ^ ((crc & 1) ? 0xedb88320U : 0);
    }
    return ~crc;
}

static int descriptor(const unsigned char *p, const char *name, uint64_t bytes) {
    static const unsigned char hfs_type[16] = {
        0x48,0x46,0x53,0x00,0x00,0x00,0x11,0xaa,0xaa,0x11,0x00,0x30,0x65,0x43,0xec,0xac
    };
    uint64_t begin = little(p + 32, 8), end = little(p + 40, 8);
    if (memcmp(p, hfs_type, 16) || !memcmp(p + 16, (unsigned char[16]){0}, 16) ||
        begin < P105_BLOCK || begin % P105_BLOCK || end > P105_MEDIA_BYTES ||
        end <= begin || end - begin != bytes) return 0;
    size_t count = strlen(name);
    for (size_t i = 0; i < 36; ++i) {
        if (little(p + 56 + 2*i, 2) != (i < count ? (unsigned char)name[i] : 0)) return 0;
    }
    return 1;
}

// Account for every logical chunk, including the partly used final Data chunk.
static int valid_map(const unsigned char *p) {
    unsigned char seen[2][1024] = {{0}};
    const uint64_t sizes[] = {P105_SYSTEM_BYTES, P105_DATA_BYTES};
    unsigned counts[2] = {0, 0}, needed[2];
    for (int i = 0; i < 2; ++i) needed[i] = (unsigned)((sizes[i] + P105_CHUNK_BYTES - 1) / P105_CHUNK_BYTES);
    for (unsigned slot = 0; slot < 1024; ++slot) {
        unsigned word = (unsigned)little(p + slot * 2, 2);
        if (slot == 0) {
            if (word != 0xf000) return 0;
        } else if (slot >= P105_MEDIA_BYTES / P105_CHUNK_BYTES) {
            if (word != 0xf3ff) return 0;
        } else if (word != 0xf111) {
            unsigned owner = word >> 12, logical = word & 0xfff;
            if (owner > 1 || logical >= needed[owner] || seen[owner][logical]) return 0;
            seen[owner][logical] = 1;
            ++counts[owner];
        }
    }
    return counts[0] == needed[0] && counts[1] == needed[1];
}

static int valid_pair(const struct data_headers *h) {
    static const unsigned char magic[] = {
        0x6a,0x90,0x88,0xcf,0x8a,0xfd,0x63,0x0a,0xe3,0x51,0xe2,0x48,0x87,0xe0,0xb9,0x8b
    };
    const unsigned char *p = h->primary, *system = p + 0x200, *data = system + 128;
    return !memcmp(p, h->backup, P105_BLOCK) && !memcmp(p, magic, 16) &&
        memcmp(p + 16, (unsigned char[16]){0}, 16) &&
        little(p + 32, 8) == P105_MEDIA_BYTES && little(p + 40, 4) == 2 &&
        little(p + 44, 4) == header_crc(p) && descriptor(system, "System", P105_SYSTEM_BYTES) &&
        descriptor(data, "Data", P105_DATA_BYTES) && memcmp(system + 16, data + 16, 16) &&
        little(system + 48, 8) == 0 && little(data + 48, 8) == UINT64_C(0x3000000000000) &&
        little(system + 40, 8) <= little(data + 32, 8) && valid_map(p + 0x800);
}

int check_data_layout(const struct data_snapshot *s) {
    if (!valid_pair(&s->headers)) {
        fputs("The physical LwVM pair or ownership map does not match the two-partition P105 profile.\n", stderr);
        return 0;
    }
    const unsigned char *primary = s->headers.hfs;
    const unsigned char *copies[] = {primary, s->headers.alternate, s->headers.provider_alternate};
    if (!memcmp(primary + 104, (unsigned char[8]){0}, 8)) {
        fputs("Data lacks a persistent HFSX volume identity.\n", stderr);
        return 0;
    }
    if (s->filesystem_bytes != P105_DATA_BYTES && s->filesystem_bytes != P105_TARGET_BYTES) {
        fputs("Data is outside the measured starting and target sizes.\n", stderr);
        return 0;
    }
    for (size_t i = 0; i < 3; ++i) {
        const unsigned char *h = copies[i];
        uint32_t attributes = be32(h + 4);
        // Journaled HFSX with content protection. The clean-unmount bit and free counters can change live.
        if (be32(h) != UINT32_C(0x48580005) || (attributes & 0x40002000) != 0x40002000 ||
            (attributes & 0x00008880) || be32(h + 40) != P105_BLOCK ||
            (uint64_t)be32(h + 44) * P105_BLOCK != s->filesystem_bytes ||
            be32(h + 48) > be32(h + 44) || memcmp(h + 16, primary + 16, 4) ||
            memcmp(h + 104, primary + 104, 8)) {
            fputs("Data's primary, filesystem-end and provider-end HFSX headers must match its mounted geometry and identity.\n", stderr);
            return 0;
        }
    }
    return s->free_bytes <= s->filesystem_bytes;
}

void data_plan_id(const struct data_snapshot *s, char id[P105_ID_LENGTH + 1]) {
    // Bind the transition to the complete table, HFS creation date and volume ID.
    // These bytes survive the measured resize, a reboot and live counter changes.
    static const char transition[] = "resize-hfs/1/iPad2,5/13G36/Data/60701716480->42949672960";
    unsigned char binding[sizeof(transition) + P105_BLOCK + 12];
    memcpy(binding, transition, sizeof(transition));
    memcpy(binding + sizeof(transition), s->headers.primary, P105_BLOCK);
    memcpy(binding + sizeof(transition) + P105_BLOCK, s->headers.hfs + 16, 4);
    memcpy(binding + sizeof(transition) + P105_BLOCK + 4, s->headers.hfs + 104, 8);
    sha256_hex(binding, sizeof(binding), id);
}
