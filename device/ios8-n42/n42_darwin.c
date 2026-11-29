// SPDX-License-Identifier: MIT
// iOS 8.4.1 (12H321) device I/O for the N42 Data shrink and LwVM tail release.
#include "n42.h"
#include "n42_device.h"
#include "../ios9/mounted_geometry.h"
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <unistd.h>

#if !defined(__arm__) || defined(__LP64__)
#error This adapter targets ARMv7 iOS.
#endif
int ffsctl(int, unsigned long, void *, unsigned int);
// xnu-2782/2784 bsd/hfs/hfs_fsctl.h: HFSIOC_RESIZE_VOLUME. The 12H321 hfs_vnop_ioctl
// switch sees IOCBASECMD() of it, 0x80006802 (jump-table index 0 at 0x80217702).
#define HFS_RESIZE _IOW('h', 2, uint64_t)
_Static_assert(HFS_RESIZE == 0x80086802UL && sizeof(off_t) == 8, "Unexpected iOS 8 HFS ABI");
#define DKIOCGETBLOCKSIZE _IOR('d', 24, uint32_t)
#define DKIOCGETBLOCKCOUNT _IOR('d', 25, uint64_t)

int n42_open_data_mount(void) {
    char model[64], build[64];
    if (geteuid() != 0 || !read_sysctl_string("hw.machine", model, sizeof(model)) ||
        strcmp(model, N42_MODEL) || !read_sysctl_string("kern.osversion", build, sizeof(build)) ||
        strcmp(build, N42_BUILD)) {
        fputs("The N42 operation requires root on " N42_MODEL " build " N42_BUILD ".\n", stderr);
        return -1;
    }
    int fd = open("/private/var", O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    if (fd < 0) perror("open /private/var");
    return fd;
}

int n42_open_state_directory(void) {
    int fd = open("/private/var/root", O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    if (fd < 0) perror("open /private/var/root");
    return fd;
}

int n42_media_size(const char *raw, uint32_t *block, uint64_t *count) {
    int fd = open(raw, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) return 0;
    struct stat st;
    int ok = !fstat(fd, &st) && S_ISCHR(st.st_mode) && !ioctl(fd, DKIOCGETBLOCKSIZE, block) &&
        !ioctl(fd, DKIOCGETBLOCKCOUNT, count);
    if (close(fd)) ok = 0;
    return ok;
}

// Raw (character) node of a medium whose block node has the expected device number.
static int open_raw(const char *block_path, const char *raw_path, int flags, const dev_t *device) {
    struct stat node, st;
    if (lstat(block_path, &node) || !S_ISBLK(node.st_mode) || (device && node.st_rdev != *device)) {
        fprintf(stderr, "The block node %s does not match the expected device.\n", block_path);
        return -1;
    }
    int fd = open(raw_path, flags | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) { perror(raw_path); return -1; }
    uint32_t block = 0;
    if (fstat(fd, &st) || !S_ISCHR(st.st_mode) || st.st_rdev != node.st_rdev ||
        ioctl(fd, DKIOCGETBLOCKSIZE, &block) || block != N42_BLOCK) {
        fprintf(stderr, "Raw node %s is not the expected 4 KiB medium.\n", raw_path);
        close(fd);
        return -1;
    }
    return fd;
}

static int read_at(int fd, uint64_t offset, void *buf, size_t size) {
    ssize_t n;
    do { n = pread(fd, buf, size, (off_t)offset); } while (n < 0 && errno == EINTR);
    if (n == (ssize_t)size) return 1;
    if (n < 0) perror("read N42 metadata");
    else fputs("Short read of N42 metadata.\n", stderr);
    return 0;
}

static int read_hfs(int fd, uint64_t block_offset, size_t within, unsigned char out[512]) {
    unsigned char block[N42_BLOCK];
    if (!read_at(fd, block_offset, block, sizeof(block))) return 0;
    memcpy(out, block + within, 512);
    return 1;
}

static int check_mounts(int mount_fd, struct statfs *fs, struct mounted_volume *data) {
    struct mounted_volume system;
    if (fstatfs(mount_fd, fs) || !read_mounted_volume("/", &system) ||
        !read_mounted_volume("/private/var", data)) return 0;
    return !strcmp(fs->f_fstypename, "hfs") && !strcmp(fs->f_mntonname, "/private/var") &&
        !strcmp(fs->f_mntfromname, "/dev/disk0s1s2") && !(fs->f_flags & MNT_RDONLY) &&
        !strcmp(system.bsd_name, "disk0s1s1") && !strcmp(data->bsd_name, "disk0s1s2") &&
        system.registry_id != data->registry_id && system.provider_bytes == N42_SYSTEM_BYTES &&
        system.block_bytes == N42_BLOCK && data->block_bytes == N42_BLOCK &&
        data->fsid[0] == fs->f_fsid.val[0] && data->fsid[1] == fs->f_fsid.val[1] &&
        fs->f_bsize == N42_BLOCK && data->blocks == fs->f_blocks && fs->f_bfree <= fs->f_blocks &&
        data->blocks * N42_BLOCK <= data->provider_bytes;
}

int n42_read_lwvm_pair(unsigned char primary[N42_BLOCK], unsigned char backup[N42_BLOCK]) {
    int whole = open_raw("/dev/disk0", "/dev/rdisk0", O_RDONLY, NULL);
    if (whole < 0) return 0;
    int ok = read_at(whole, 0, primary, N42_BLOCK) &&
        read_at(whole, N42_CHUNK_BYTES - N42_BLOCK, backup, N42_BLOCK);
    if (close(whole)) ok = 0;
    return ok;
}

int n42_read_snapshot(int mount_fd, struct n42_snapshot *s) {
    struct statfs fs, after;
    struct mounted_volume data, data_after;
    if (!check_mounts(mount_fd, &fs, &data)) {
        fputs("The mounted System and Data volumes do not match the N42 12H321 profile.\n", stderr);
        return 0;
    }
    dev_t device = (dev_t)fs.f_fsid.val[0];
    s->filesystem_bytes = fs.f_blocks * (uint64_t)fs.f_bsize;
    s->provider_bytes = data.provider_bytes;
    struct n42_headers *h = &s->h;
    unsigned char again[N42_BLOCK], again2[N42_BLOCK], primary[512];
    if (!n42_read_lwvm_pair(h->primary, h->backup)) return 0;
    // The mounted Data block node returns EBUSY; its raw node reads aligned blocks.
    int d = open_raw("/dev/disk0s1s2", "/dev/rdisk0s1s2", O_RDONLY, &device);
    if (d < 0) return 0;
    int ok = read_hfs(d, 0, 1024, h->hfs) &&
        read_hfs(d, s->filesystem_bytes - N42_BLOCK, N42_BLOCK - 1024, h->fs_alternate) &&
        read_hfs(d, s->provider_bytes - N42_BLOCK, N42_BLOCK - 1024, h->provider_alternate) &&
        read_hfs(d, 0, 1024, primary) && !memcmp(primary, h->hfs, 4) &&
        !memcmp(primary + 16, h->hfs + 16, 4) && !memcmp(primary + 40, h->hfs + 40, 8) &&
        !memcmp(primary + 104, h->hfs + 104, 8);
    if (close(d)) ok = 0;
    ok = ok && n42_read_lwvm_pair(again, again2) && !memcmp(again, h->primary, N42_BLOCK) &&
        !memcmp(again2, h->backup, N42_BLOCK) && check_mounts(mount_fd, &after, &data_after) &&
        fs.f_blocks == after.f_blocks && !memcmp(&fs.f_fsid, &after.f_fsid, sizeof(fs.f_fsid)) &&
        data.provider_bytes == data_after.provider_bytes;
    if (!ok) { fputs("Could not obtain stable N42 headers and mount geometry.\n", stderr); return 0; }
    s->free_bytes = after.f_bfree * (uint64_t)after.f_bsize;
    s->avail_bytes = after.f_bavail * (uint64_t)after.f_bsize;
    return 1;
}

int n42_request_resize(int mount_fd, uint64_t target) {
    return ffsctl(mount_fd, HFS_RESIZE, &target, 0);
}

int n42_read_gpt(unsigned char gpt[N42_GPT_BYTES]) {
    int fd = open_raw("/dev/disk0s1", "/dev/rdisk0s1", O_RDONLY, NULL);
    if (fd < 0) return 0;
    int ok = read_at(fd, 0, gpt, N42_GPT_BYTES);
    if (close(fd)) ok = 0;
    return ok;
}

// Admission only: a shared-lock writer open of the LwVM media and an immediate
// close. IOMedia (0x8072dbf4) admits RW|shared against the GUID scheme's
// RW|shared; a plain RW open is refused while System and Data are mounted.
int n42_probe_writer(int *open_errno) {
    *open_errno = 0;
    int fd = open_raw("/dev/disk0s1", "/dev/rdisk0s1", O_RDWR | O_SHLOCK, NULL);
    if (fd < 0) { *open_errno = errno ? errno : EIO; return 0; }
    return close(fd) == 0;
}

int n42_stage_release(const unsigned char rewrite[2 * N42_BLOCK], struct n42_release_io *io, int *out) {
    memset(io, 0, sizeof(*io));
    *out = -1;
    int fd = open_raw("/dev/disk0s1", "/dev/rdisk0s1", O_RDWR | O_SHLOCK, NULL);
    if (fd < 0) { io->open_errno = errno ? errno : EIO; return 0; }
    io->opened = 1;
    *out = fd;
    // One 8 KiB write covering fake-GPT blocks 1 and 2, so LwVM stages the header
    // and the entry array in a single locked call (0x80a76b7c).
    ssize_t n;
    do { n = pwrite(fd, rewrite, 2 * N42_BLOCK, N42_BLOCK); } while (n < 0 && errno == EINTR);
    io->written = n;
    if (n != 2 * N42_BLOCK) {
        io->write_errno = n < 0 ? errno : EIO;
        // Any byte accepted may have staged block 1: the outcome is unknown.
        io->staged = n > 0;
        return 0;
    }
    io->staged = 1;
    // A read inside System commits the staged table now (lazy repartition at
    // 0x80a76c68) instead of on the next unrelated iOS I/O.
    unsigned char block[N42_BLOCK];
    do { n = pread(fd, block, sizeof(block), N42_SYSTEM_BEGIN); } while (n < 0 && errno == EINTR);
    if (n != N42_BLOCK) io->commit_errno = n < 0 ? errno : EIO;
    else io->committed = 1;
    return io->committed;
}

// Closing the writer makes IOMedia ask the GUID scheme to re-probe disk0s1
// (0x8072dea8 -> requestProbe -> juxtaposeMediaObjects 0x80731d10, which
// re-inits a same-base child in place; a mounted Data is never terminated).
void n42_close_release(int fd, struct n42_release_io *io) {
    if (fd >= 0 && close(fd)) io->close_errno = errno ? errno : EIO;
}

// --- AppleEffaceableStorage geometry and generation (registry, read-only) -------
// 12H321 AppleEffaceableStorage (kext 0x80a69000) publishes GroupCount,
// UnitsPerGroup, UnitSize, CopiesPerUnit, CopySize, Capacity at start (0x80a69df0)
// and Generation, GroupIndex, IsFormatted after every commit (0x80a6b270).
#include <CoreFoundation/CoreFoundation.h>
#include <mach/mach.h>
CFMutableDictionaryRef IOServiceMatching(const char *);
CFMutableDictionaryRef IOBSDNameMatching(mach_port_t, uint32_t, const char *);
mach_port_t IOServiceGetMatchingService(mach_port_t, CFDictionaryRef);
CFTypeRef IORegistryEntryCreateCFProperty(mach_port_t, CFStringRef, CFAllocatorRef, uint32_t);
kern_return_t IOObjectGetClass(mach_port_t, char name[128]);
kern_return_t IOObjectRelease(mach_port_t);

static int64_t number_property(mach_port_t entry, const char *key) {
    int64_t v = -1;
    CFStringRef k = CFStringCreateWithCString(NULL, key, kCFStringEncodingASCII);
    if (!k) return -1;
    CFTypeRef p = IORegistryEntryCreateCFProperty(entry, k, NULL, 0);
    CFRelease(k);
    if (!p) return -1;
    if (CFGetTypeID(p) == CFNumberGetTypeID()) {
        if (!CFNumberGetValue(p, kCFNumberSInt64Type, &v)) v = -1;
    } else if (CFGetTypeID(p) == CFBooleanGetTypeID()) {
        v = CFBooleanGetValue(p) ? 1 : 0;
    }
    CFRelease(p);
    return v;
}

int n42_read_effaceable(struct n42_effaceable *e) {
    memset(e, 0, sizeof(*e));
    mach_port_t s = IOServiceGetMatchingService(MACH_PORT_NULL, IOServiceMatching("AppleEffaceableStorage"));
    if (s) {
        e->found = 1;
        e->group_count = number_property(s, "GroupCount");
        e->units_per_group = number_property(s, "UnitsPerGroup");
        e->unit_size = number_property(s, "UnitSize");
        e->copies_per_unit = number_property(s, "CopiesPerUnit");
        e->copy_size = number_property(s, "CopySize");
        e->capacity = number_property(s, "Capacity");
        e->generation = number_property(s, "Generation");
        e->group_index = number_property(s, "GroupIndex");
        e->formatted = number_property(s, "IsFormatted");
        if (IOObjectGetClass(s, e->class_name) != KERN_SUCCESS) e->class_name[0] = '\0';
        IOObjectRelease(s);
    }
    mach_port_t d = IOServiceGetMatchingService(MACH_PORT_NULL, IOBSDNameMatching(MACH_PORT_NULL, 0, "disk0"));
    if (d) {
        if (IOObjectGetClass(d, e->disk0_class) != KERN_SUCCESS) e->disk0_class[0] = '\0';
        IOObjectRelease(d);
    }
    return e->found;
}

int n42_effaceable_safe(const struct n42_effaceable *e, const char **why) {
    const char *w = !e->found ? "AppleEffaceableStorage not found" :
        e->formatted != 1 ? "effaceable storage is not formatted" :
        e->group_count < 2 ? "effaceable storage has fewer than 2 groups: a commit would rewrite the live group" :
        e->generation <= 0 || e->group_index < 0 || e->group_index >= e->group_count ?
            "effaceable generation or group index unavailable" :
        strcmp(e->disk0_class, "IOMedia") ? "disk0 is not a plain IOMedia" : NULL;
    if (why) *why = w;
    return !w;
}
