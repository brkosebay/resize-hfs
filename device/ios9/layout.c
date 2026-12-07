// SPDX-License-Identifier: MIT
#include "layout.h"
#include <string.h>

#define MAP_OFFSET 0x800
#define FREE_CELL 0xf111
#define CELLS 1024
#define DESCRIPTOR(i) (0x200 + (i) * 128)

static const unsigned char magic[16] = {
    0x6a,0x90,0x88,0xcf,0x8a,0xfd,0x63,0x0a,0xe3,0x51,0xe2,0x48,0x87,0xe0,0xb9,0x8b
};
static const unsigned char hfs_type[16] = {
    0x48,0x46,0x53,0,0,0,0x11,0xaa,0xaa,0x11,0,0x30,0x65,0x43,0xec,0xac
};
static const unsigned char linux_type[16] = {
    0x0f,0xc6,0x3d,0xaf,0x84,0x83,0x47,0x72,0x8e,0x79,0x3d,0x69,0xd8,0x47,0x7d,0xe4
};
static const unsigned char boot_type[16] = {
    0xbc,0x13,0xc2,0xff,0x59,0xe6,0x42,0x62,0xa3,0x52,0xb2,0x75,0xfd,0x6f,0x71,0x72
};
static const unsigned char zero[128];

static uint64_t get_le(const unsigned char *p, unsigned n) {
    uint64_t value = 0;
    while (n) value = (value << 8) | p[--n];
    return value;
}

static void put_le(unsigned char *p, unsigned n, uint64_t value) {
    for (unsigned i = 0; i < n; ++i) { p[i] = (unsigned char)value; value >>= 8; }
}

static unsigned cell(const unsigned char *h, unsigned i) {
    return (unsigned)get_le(h + MAP_OFFSET + 2*i, 2);
}

static void set_cell(unsigned char *h, unsigned i, unsigned word) {
    put_le(h + MAP_OFFSET + 2*i, 2, word);
}

static uint32_t checksum(const unsigned char *p) {
    uint32_t crc = UINT32_MAX;
    for (unsigned i = 0; i < LAYOUT_HEADER; ++i) {
        if (i < 44 || i >= 48) crc ^= p[i];
        for (unsigned j = 0; j < 8; ++j) crc = (crc >> 1) ^ ((crc & 1) ? 0xedb88320U : 0);
    }
    return ~crc;
}

static uint64_t min64(uint64_t a, uint64_t b) { return a < b ? a : b; }

static unsigned chunks(uint64_t n, uint64_t chunk) {
    return (unsigned)((n - 1) / chunk + 1);
}

static uint64_t virtual_end(const struct layout *l, unsigned count) {
    uint64_t end = 0;
    for (unsigned i = 0; i < count; ++i)
        if (l->parts[i].end > end) end = l->parts[i].end;
    return end;
}

struct free_run { unsigned first, count, total; };

static struct free_run free_run(const unsigned char *h) {
    struct free_run best = {0};
    unsigned run = 0;
    for (unsigned i = 1; i < CELLS; ++i) {
        if (cell(h, i) == FREE_CELL) {
            ++run;
            ++best.total;
            if (run > best.count) { best.first = i + 1 - run; best.count = run; }
        } else run = 0;
    }
    return best;
}

int layout_chunk_size(uint64_t media, uint64_t *chunk) {
    if (media <= 4096U * 1024U || media > (UINT64_C(1) << 42) || media % 4096) return 0;
    *chunk = 8192;
    while (*chunk * CELLS < media) *chunk *= 2;
    return 1;
}

const char *layout_read(const unsigned char a[LAYOUT_HEADER], const unsigned char b[LAYOUT_HEADER],
                        struct layout *l) {
    if (memcmp(a, b, LAYOUT_HEADER) || memcmp(a, magic, 16) || !memcmp(a + 16, zero, 16) ||
        get_le(a + 44, 4) != checksum(a)) return "The two LwVM copies must agree and pass their CRC checks.";
    memset(l, 0, sizeof(*l));
    l->media = get_le(a + 32, 8);
    l->count = (unsigned)get_le(a + 40, 4);
    if (!layout_chunk_size(l->media, &l->chunk) || !l->count || l->count > LAYOUT_SLOTS) return "Unsupported LwVM geometry.";
    l->data = LAYOUT_SLOTS;
    unsigned needed[LAYOUT_SLOTS] = {0}, counts[LAYOUT_SLOTS] = {0};
    unsigned char seen[LAYOUT_SLOTS][CELLS/8] = {{0}};
    for (unsigned i = 0; i < l->count; ++i) {
        const unsigned char *d = a + DESCRIPTOR(i);
        struct partition *p = &l->parts[i];
        p->begin = get_le(d + 32, 8);
        p->end = get_le(d + 40, 8);
        p->attributes = get_le(d + 48, 8);
        if (!memcmp(d, zero, 16) || !memcmp(d+16, zero, 16) || !p->begin || p->begin >= p->end ||
            p->end > l->media || p->begin % 4096 || p->end % 4096) return "Invalid LwVM descriptor.";
        for (unsigned j = 0; j < i; ++j) {
            if (!memcmp(d+16, a + DESCRIPTOR(j)+16, 16) ||
                (p->begin < l->parts[j].end && l->parts[j].begin < p->end))
                return "Overlapping partitions or repeated partition identity.";
        }
        for (unsigned j = 0; j < 36; ++j) {
            unsigned ch = (unsigned)get_le(d + 56 + 2*j, 2);
            p->name[j] = ch == 0 ? 0 : ch >= 32 && ch < 127 ? (char)ch : '?';
        }
        if (!memcmp(d, hfs_type, 16)) p->kind = PART_HFS;
        if (!memcmp(d, linux_type, 16)) p->kind = PART_LINUX;
        if (!memcmp(d, boot_type, 16)) p->kind = PART_BOOT;
        if (p->kind == PART_HFS && !memcmp(d+56, "D\0a\0t\0a\0", 8) && !memcmp(d+64, zero, 64)) {
            if (l->data != LAYOUT_SLOTS) return "More than one HFS Data descriptor.";
            l->data = i;
        }
        needed[i] = chunks(p->end - p->begin, l->chunk);
    }
    if (l->data == LAYOUT_SLOTS) return "The LwVM table has no HFS Data partition.";
    unsigned whole = (unsigned)(l->media / l->chunk);
    for (unsigned i = 0; i < CELLS; ++i) {
        unsigned word = cell(a, i);
        if (i == 0 || i >= whole) {
            if (word != (i == 0 ? 0xf000U : 0xf3ffU)) return "Invalid reserved LwVM chunk.";
        } else if (word != FREE_CELL) {
            unsigned owner = word >> 12, logical = word & 0xfff;
            if (owner >= l->count || logical >= needed[owner] ||
                (seen[owner][logical/8] & (1U << (logical%8)))) return "Invalid LwVM chunk mapping.";
            seen[owner][logical/8] |= (unsigned char)(1U << (logical%8));
            ++counts[owner];
        }
    }
    for (unsigned i = 0; i < l->count; ++i)
        if (counts[i] != needed[i]) return "Incomplete partition chunk coverage.";
    for (unsigned i = l->count; i < LAYOUT_SLOTS && !memcmp(a + DESCRIPTOR(i), zero, 128); ++i)
        ++l->empty_slots;
    struct free_run run = free_run(a);
    l->free_bytes = run.total * l->chunk;
    uint64_t room = (l->media - virtual_end(l, l->count)) / l->chunk;
    uint64_t usable = min64(run.count, room) * l->chunk;
    if (l->empty_slots && usable >= (UINT64_C(8) << 30)) l->orchard_bytes = usable;
    memcpy(l->header, a, LAYOUT_HEADER);
    return NULL;
}

int layout_chunk_owner(const struct layout *l, unsigned slot) {
    if (!slot || !l->chunk || slot >= l->media / l->chunk || slot >= CELLS) return LAYOUT_RESERVED;
    unsigned word = cell(l->header, slot);
    return word == FREE_CELL ? LAYOUT_FREE : (int)(word >> 12);
}

// Only a suffix of unencrypted Linux/boot entries can be replaced.
int layout_can_replace_following(const struct layout *l) {
    if (l->data + 1 == l->count) return 0;
    for (unsigned i = l->data + 1; i < l->count; ++i) {
        const struct partition *p = &l->parts[i];
        if (p->begin < l->parts[l->data].end || p->attributes ||
            (p->kind != PART_LINUX && p->kind != PART_BOOT)) return 0;
    }
    return 1;
}

uint64_t layout_maximum(const struct layout *l, int replace) {
    const struct partition *data = &l->parts[l->data];
    uint64_t physical = chunks(data->end - data->begin, l->chunk) * l->chunk + l->free_bytes;
    uint64_t end = l->media;
    for (unsigned i = 0; i < l->count; ++i) {
        const struct partition *p = &l->parts[i];
        if (p->begin < data->end) continue;
        if (replace && i > l->data && layout_can_replace_following(l))
            physical += chunks(p->end - p->begin, l->chunk) * l->chunk;
        else end = min64(end, p->begin);
    }
    return min64(physical, end - data->begin);
}

uint64_t hfs_space_floor(uint64_t fs, uint64_t available, uint32_t block) {
    const uint64_t format_minimum = UINT64_C(32) << 20;
    if (block < 512 || (block & (block - 1)) || fs % block || available > fs ||
        available < block || fs <= format_minimum) return fs;
    uint64_t floor = fs - (available / block - 1) * block;
    return floor < format_minimum ? format_minimum : floor;
}

const char *layout_plan(const struct layout *l, uint64_t fs, uint64_t used, uint32_t block,
                        uint64_t requested, enum space_choice space, int replace,
                        const unsigned char linux_id[16], struct layout_plan *plan) {
    const struct partition *data = &l->parts[l->data];
    uint64_t provider = data->end - data->begin;
    if (block < 512 || (block & (block-1)) || !fs || fs % block || used > fs || fs > provider)
        return "The HFS geometry disagrees with the Data partition.";
    *plan = (struct layout_plan){0};
    plan->target = requested - requested % block;
    if (plan->target < 2560 || plan->target < used || plan->target / block > UINT32_MAX)
        return "The selected size cannot hold the allocated HFS blocks.";
    if (plan->target < fs && plan->target < hfs_space_floor(fs,fs-used,block))
        return "HFS needs at least 32 MiB and a free allocation block after shrinking.";
    if (replace && !layout_can_replace_following(l)) return "Only following unencrypted Linux or boot partitions can be erased.";
    if (plan->target > layout_maximum(l, replace)) return "The selected size exceeds the available partition space.";
    if (space == KEEP_PROVIDER && (replace || plan->target > provider))
        return "Growing past Data requires a larger backing partition.";
    unsigned char h[LAYOUT_HEADER];
    memcpy(h, l->header, sizeof(h));
    unsigned count = replace ? l->data + 1 : l->count;
    plan->erased = l->count - count;
    if (replace) memset(h + DESCRIPTOR(count), 0, 128 * plan->erased);
    // The descriptor ends at the HFS alternate header. Its final physical
    // chunk still belongs to Data even when HFS occupies only part of it.
    uint64_t retained = space == KEEP_PROVIDER ? provider : plan->target;
    unsigned old_chunks = chunks(provider, l->chunk), needed = chunks(retained, l->chunk);
    for (unsigned i = 1; i < l->media / l->chunk; ++i) {
        unsigned word = cell(h, i), owner = word >> 12;
        if (word != FREE_CELL && (owner >= count || (owner == l->data && (word & 0xfff) >= needed)))
            set_cell(h, i, FREE_CELL);
    }
    for (unsigned i = 1; old_chunks < needed && i < l->media / l->chunk; ++i)
        if (cell(h, i) == FREE_CELL) set_cell(h, i, (l->data << 12) | old_chunks++);
    if (old_chunks < needed) return "Too few free physical chunks to expand Data.";
    put_le(h + DESCRIPTOR(l->data) + 40, 8, data->begin + retained);
    if (space == CREATE_LINUX) {
        if (count == LAYOUT_SLOTS || memcmp(h + DESCRIPTOR(count), zero, 128))
            return "A free descriptor is required for Linux.";
        uint64_t begin = data->begin + retained;
        for (unsigned i = 0; i < count; ++i)
            if (i != l->data && l->parts[i].end > begin) begin = l->parts[i].end;
        struct free_run run = free_run(h);
        uint64_t available = min64(run.count, (l->media - begin) / l->chunk) * l->chunk;
        // When splitting Data, allocate the former Data tail. Its final
        // physical chunk can be only partly addressable by the descriptor.
        uint64_t length = retained < provider ? min64(available, provider-retained) : available;
        unsigned n = length ? chunks(length,l->chunk) : 0;
        if (!n) return "Linux needs a whole free chunk and virtual address space.";
        unsigned char *d = h + DESCRIPTOR(count);
        memcpy(d, linux_type, 16);
        memcpy(d + 16, linux_id, 16);
        put_le(d + 32, 8, begin);
        put_le(d + 40, 8, begin + length);
        memcpy(d + 56, "L\0i\0n\0u\0x\0", 10);
        for (unsigned j = 0; j < n; ++j) set_cell(h, run.first + j, (count << 12) | j);
        ++count;
        plan->created_linux = 1;
    }
    put_le(h + 40, 4, count);
    put_le(h + 44, 4, checksum(h));
    return layout_read(h, h, &plan->after);
}
