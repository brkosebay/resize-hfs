// SPDX-License-Identifier: MIT
#include "data_resize.h"
#include "mounted_geometry.h"
#include <CommonCrypto/CommonDigest.h>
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
#define HFS_RESIZE _IOW('h', 2, uint64_t)
_Static_assert(HFS_RESIZE == 0x80086802UL && sizeof(off_t) == 8, "Unexpected iOS 9 HFS ABI");

void sha256_hex(const void *bytes, size_t size, char hex[P105_ID_LENGTH + 1]) {
    const char digits[] = "0123456789abcdef";
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(bytes, (CC_LONG)size, digest);
    for (size_t i = 0; i < sizeof(digest); ++i) {
        hex[2*i] = digits[digest[i] >> 4];
        hex[2*i + 1] = digits[digest[i] & 15];
    }
    hex[P105_ID_LENGTH] = '\0';
}

int open_data_mount(void) {
    char model[64], build[64];
    if (geteuid() != 0 || !read_sysctl_string("hw.machine", model, sizeof(model)) ||
        strcmp(model, "iPad2,5") || !read_sysctl_string("kern.osversion", build, sizeof(build)) ||
        strcmp(build, "13G36")) {
        fputs("The Data operation requires root on iPad2,5 build 13G36.\n", stderr);
        return -1;
    }
    int fd = open("/private/var", O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    if (fd < 0) perror("open /private/var");
    return fd;
}

int open_state_directory(void) {
    int fd = open("/private/var/root", O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    if (fd < 0) perror("open iPad root home");
    return fd;
}

static int check_mount(int fd, struct statfs *fs) {
    struct mounted_volume system, data;
    if (fstatfs(fd, fs) || !read_mounted_volume("/", &system) ||
        !read_mounted_volume("/private/var", &data)) return 0;
    return !strcmp(fs->f_fstypename, "hfs") && !strcmp(fs->f_mntonname, "/private/var") &&
        !strcmp(fs->f_mntfromname, "/dev/disk0s1s2") && !(fs->f_flags & MNT_RDONLY) &&
        !strcmp(system.bsd_name, "disk0s1s1") && !strcmp(data.bsd_name, "disk0s1s2") &&
        system.registry_id != data.registry_id && system.provider_bytes == P105_SYSTEM_BYTES &&
        system.block_bytes == P105_BLOCK && system.blocks == P105_SYSTEM_BYTES / P105_BLOCK &&
        data.provider_bytes == P105_DATA_BYTES && data.block_bytes == P105_BLOCK &&
        data.fsid[0] == fs->f_fsid.val[0] && data.fsid[1] == fs->f_fsid.val[1] &&
        fs->f_bsize == P105_BLOCK && data.blocks == fs->f_blocks &&
        (data.blocks == P105_DATA_BYTES/P105_BLOCK || data.blocks == P105_TARGET_BYTES/P105_BLOCK) &&
        fs->f_bfree <= fs->f_blocks;
}

static int open_medium(const char *block_path, const char *raw_path, uint64_t bytes, const dev_t *device) {
    struct stat block_node;
    if (lstat(block_path, &block_node) || !S_ISBLK(block_node.st_mode) ||
        (device && block_node.st_rdev != *device)) {
        fprintf(stderr, "The block node %s does not match the expected device.\n", block_path);
        return -1;
    }
    const char *path = raw_path ? raw_path : block_path;
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) { perror(path); return -1; }
    struct stat st;
    uint32_t block = 0;
    uint64_t count = 0;
    if (fstat(fd, &st) || (raw_path ? !S_ISCHR(st.st_mode) : !S_ISBLK(st.st_mode)) ||
        st.st_rdev != block_node.st_rdev ||
        ioctl(fd, _IOR('d', 24, uint32_t), &block) ||
        ioctl(fd, _IOR('d', 25, uint64_t), &count) || block < 512 || block > P105_BLOCK ||
        (block & (block - 1)) || count > UINT64_MAX / P105_BLOCK || count * block != bytes) {
        fprintf(stderr, "Block device identity or capacity differs at %s.\n", path);
        close(fd);
        return -1;
    }
    return fd;
}

static int read_block(int fd, uint64_t offset, unsigned char block[P105_BLOCK]) {
    ssize_t n;
    do { n = pread(fd, block, P105_BLOCK, (off_t)offset); } while (n < 0 && errno == EINTR);
    if (n == P105_BLOCK) return 1;
    if (n < 0) perror("read P105 metadata");
    else fputs("Short read of P105 metadata.\n", stderr);
    return 0;
}

static int read_hfs(int fd, uint64_t offset, size_t within, unsigned char header[512]) {
    unsigned char block[P105_BLOCK];
    if (!read_block(fd, offset, block)) return 0;
    memcpy(header, block + within, 512);
    return 1;
}

int read_data_snapshot(int mount_fd, struct data_snapshot *s) {
    struct statfs fs, after;
    if (!check_mount(mount_fd, &fs)) {
        fputs("The mounted System and Data volumes must match the measured 64 GB P105 profile.\n", stderr);
        return 0;
    }
    dev_t device = (dev_t)fs.f_fsid.val[0];
    int whole = open_medium("/dev/disk0", NULL, P105_MEDIA_BYTES, NULL);
    if (whole < 0) return 0;
    // The mounted Data block device returns EBUSY. Its read-only character
    // counterpart has the same P105 device number and supports aligned reads.
    int data = open_medium("/dev/disk0s1s2", "/dev/rdisk0s1s2", P105_DATA_BYTES, &device);
    if (data < 0) { close(whole); return 0; }
    s->filesystem_bytes = fs.f_blocks * (uint64_t)fs.f_bsize;
    struct data_headers *h = &s->headers;
    unsigned char again[P105_BLOCK], primary[512];
    const uint64_t backup = P105_CHUNK_BYTES - P105_BLOCK;
    int ok = read_block(whole, 0, h->primary) && read_block(whole, backup, h->backup) &&
        read_hfs(data, 0, 1024, h->hfs) &&
        read_hfs(data, s->filesystem_bytes - P105_BLOCK, P105_BLOCK - 1024, h->alternate) &&
        read_hfs(data, P105_DATA_BYTES - P105_BLOCK, P105_BLOCK - 1024, h->provider_alternate) &&
        read_hfs(data, 0, 1024, primary) && !memcmp(primary, h->hfs, 4) &&
        !memcmp(primary + 16, h->hfs + 16, 4) && !memcmp(primary + 40, h->hfs + 40, 8) &&
        !memcmp(primary + 104, h->hfs + 104, 8) &&
        read_block(whole, 0, again) && !memcmp(again, h->primary, P105_BLOCK) &&
        read_block(whole, backup, again) && !memcmp(again, h->backup, P105_BLOCK) &&
        check_mount(mount_fd, &after) && fs.f_blocks == after.f_blocks &&
        !memcmp(&fs.f_fsid, &after.f_fsid, sizeof(fs.f_fsid));
    if (close(data)) ok = 0;
    if (close(whole)) ok = 0;
    if (!ok) { fputs("Could not obtain stable P105 headers and mount geometry.\n", stderr); return 0; }
    s->free_bytes = after.f_bfree * (uint64_t)after.f_bsize;
    return 1;
}

int request_data_resize(int mount_fd) {
    uint64_t target = P105_TARGET_BYTES;
    return ffsctl(mount_fd, HFS_RESIZE, &target, 0);
}
