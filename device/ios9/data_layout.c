// SPDX-License-Identifier: MIT
#include "data_resize.h"
#include "layout.h"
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

static int checked_volume(const struct data_snapshot *s, int for_resize, size_t copies_required) {
    const unsigned char *primary = s->headers.hfs;
    const unsigned char *copies[] = {primary, s->headers.alternate, s->headers.provider_alternate};
    if (!memcmp(primary + 104, (unsigned char[8]){0}, 8)) {
        fputs("Data lacks a persistent HFSX volume identity.\n", stderr);
        return 0;
    }
    if (for_resize && (s->filesystem_bytes > P105_DATA_BYTES || s->filesystem_bytes < P105_TARGET_BYTES)) {
        fputs("Data is outside the P105 filesystem range.\n", stderr);
        return 0;
    }
    for (size_t i = 0; i < copies_required; ++i) {
        const unsigned char *h = copies[i];
        uint32_t attributes = be32(h + 4);
        // Journaled HFSX with content protection. The clean-unmount bit and free counters can change live.
        uint32_t block = be32(h + 40);
        if (be32(h) != be32(primary) || (be32(h) != UINT32_C(0x48580005) && be32(h) != UINT32_C(0x482b0004)) ||
            (for_resize && (be32(h) != UINT32_C(0x48580005) || (attributes & 0x40002000) != 0x40002000 ||
                (attributes & 0x00008880) || block != P105_BLOCK)) ||
            block < 512 || (block & (block-1)) || block != be32(primary + 40) ||
            (uint64_t)be32(h + 44) * block != s->filesystem_bytes ||
            be32(h + 48) > be32(h + 44) || memcmp(h + 16, primary + 16, 4) ||
            memcmp(h + 104, primary + 104, 8)) {
            fputs("Data's primary, filesystem-end and provider-end HFSX headers must match its mounted geometry and identity.\n", stderr);
            return 0;
        }
    }
    return s->available_bytes <= s->free_bytes && s->free_bytes <= s->filesystem_bytes;
}

int check_layout_inspection(const struct data_snapshot *s) {
    struct layout layout;
    const char *issue = layout_read(s->headers.primary, s->headers.backup, &layout);
    if (issue) { fprintf(stderr,"%s\n",issue); return 0; }
    const struct partition *data = &layout.parts[layout.data];
    return data->end - data->begin == s->provider_bytes && s->filesystem_bytes <= s->provider_bytes &&
        checked_volume(s, 0, s->filesystem_bytes == s->provider_bytes ? 3 : 2);
}

int check_session_layout(const struct data_snapshot *s, int expanding_provider) {
    struct layout layout;
    const char *issue = layout_read(s->headers.primary, s->headers.backup, &layout);
    if (issue) { fprintf(stderr,"%s\n",issue); return 0; }
    const struct partition *data = &layout.parts[layout.data];
    if (!s->profile_mount || layout.media != P105_MEDIA_BYTES || layout.data != 1 ||
        layout.chunk != P105_CHUNK_BYTES || !descriptor(layout.header + 0x200,"System",P105_SYSTEM_BYTES) ||
        layout.parts[0].attributes || layout.parts[0].end > data->begin ||
        data->attributes != UINT64_C(0x3000000000000) || data->end-data->begin != s->provider_bytes ||
        s->provider_bytes < P105_TARGET_BYTES || s->filesystem_bytes > s->provider_bytes) {
        fputs("Data differs from the P105 HFS resize profile.\n",stderr);
        return 0;
    }
    return checked_volume(s, 1, expanding_provider && s->filesystem_bytes < s->provider_bytes ? 2 : 3);
}

int check_data_layout(const struct data_snapshot *s) {
    if (s->filesystem_bytes != P105_DATA_BYTES && s->filesystem_bytes != P105_TARGET_BYTES) {
        fputs("The one-step CLI requires its measured starting or target size.\n", stderr);
        return 0;
    }
    if (!s->profile_mount || s->provider_bytes != P105_DATA_BYTES || !valid_pair(&s->headers)) {
        fputs("The physical LwVM pair or ownership map differs from the measured full Data partition.\n",stderr);
        return 0;
    }
    return checked_volume(s, 1, 3);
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
