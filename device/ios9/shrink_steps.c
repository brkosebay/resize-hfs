// SPDX-License-Identifier: MIT
#define _POSIX_C_SOURCE 200809L
#include "shrink_steps.h"
#include "data_resize.h"
#include <errno.h>
#include <string.h>
#include <unistd.h>

static uint64_t big(const unsigned char *p, unsigned count) {
    uint64_t value = 0;
    while (count--) value = (value << 8) | *p++;
    return value;
}

struct extent { uint32_t start, count; };

// TN1150 defines the allocation fork at offset 112 in the volume header.
// Use its eight inline extents only if they account for every allocated fork block.
static int bitmap_extents(const unsigned char *fork, uint32_t volume_blocks, struct extent extents[8]) {
    uint64_t size = big(fork, 8), allocated = big(fork + 12, 4);
    if (!allocated || size < (volume_blocks + UINT64_C(7))/8 || size > allocated * P105_BLOCK) return 0;
    uint64_t total = 0;
    int ended = 0;
    for (unsigned i = 0; i < 8; ++i) {
        struct extent e = {(uint32_t)big(fork + 16 + i*8,4), (uint32_t)big(fork + 20 + i*8,4)};
        extents[i] = e;
        if (!e.count) { if (e.start) return 0; ended = 1; continue; }
        if (ended || !e.start || e.start >= volume_blocks || e.count > volume_blocks - e.start) return 0;
        for (unsigned j = 0; j < i; ++j) {
            struct extent other = extents[j];
            if (e.start < other.start + other.count && other.start < e.start + e.count) return 0;
        }
        total += e.count;
    }
    return total == allocated;
}

static int read_bitmap_page(int fd, const struct extent extents[8], uint32_t page, unsigned char *bits) {
    for (unsigned i = 0; i < 8 && extents[i].count; ++i) {
        if (page < extents[i].count) {
            off_t at = (off_t)(extents[i].start + page) * P105_BLOCK;
            ssize_t n;
            do { n = pread(fd, bits, P105_BLOCK, at); } while (n < 0 && errno == EINTR);
            return n == P105_BLOCK;
        }
        page -= extents[i].count;
    }
    return 0;
}

int hfs_bitmap_boundary(int fd, const unsigned char h[512], uint64_t from,
                        uint64_t floor, uint64_t budget, uint64_t *boundary) {
    uint32_t blocks = (uint32_t)big(h + 44,4);
    if ((memcmp(h,"HX\0\5",4) && memcmp(h,"H+\0\4",4)) || big(h + 40,4) != P105_BLOCK ||
        from != (uint64_t)blocks * P105_BLOCK || floor >= from || from-floor > SHRINK_MAX_SPAN ||
        floor % P105_BLOCK || budget < P105_BLOCK) return 0;
    struct extent extents[8];
    if (!bitmap_extents(h + 112, blocks, extents)) return 0;

    unsigned char bits[P105_BLOCK];
    uint32_t loaded = UINT32_MAX, first = (uint32_t)(floor / P105_BLOCK), cursor = blocks;
    uint64_t remaining = budget / P105_BLOCK;
    while (cursor > first) {
        uint32_t index = cursor - 1, byte = index / 8, page = byte / P105_BLOCK;
        if (page != loaded) {
            if (!read_bitmap_page(fd, extents, page, bits)) return 0;
            loaded = page;
        }
        unsigned char word = bits[byte % P105_BLOCK];
        if (index % 8 == 7 && cursor - first >= 8 && (word == 0 || (word == 255 && remaining >= 8))) {
            if (word) remaining -= 8;
            cursor -= 8;
        } else {
            if (word & (0x80U >> (index % 8))) {
                if (!remaining) break;
                --remaining;
            }
            --cursor;
        }
    }
    *boundary = (uint64_t)cursor * P105_BLOCK;
    return 1;
}

uint64_t shrink_adjust_budget(uint64_t previous, unsigned seconds) {
    const uint64_t minimum = 64 * SHRINK_MIB;
    if (seconds >= 60) return previous / 2 < minimum ? minimum : previous / 2;
    if (seconds < 30) return previous * 2 > SHRINK_MAX_SPAN ? SHRINK_MAX_SPAN : previous * 2;
    return previous;
}
