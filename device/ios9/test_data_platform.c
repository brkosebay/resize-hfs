// SPDX-License-Identifier: MIT
// Test-only platform. It operates on ordinary files in an isolated directory.
#define _POSIX_C_SOURCE 200809L
#include "data_resize.h"
#include "shrink_steps.h"
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static int configured(const char *mode) {
    const char *value = getenv("P105_TEST_MODE");
    return value && !strcmp(value, mode);
}

int open_data_mount(int require_p105) {
    if (require_p105 && configured("outside-profile")) return -1;
    return open(getenv("P105_TEST_DIR"), O_RDONLY);
}
int open_state_directory(void) { return open_data_mount(1); }
int read_resize_percent(int mount_fd) {
    (void)mount_fd;
    return configured("progress") ? 37 : -1;
}
int sample_shrink_boundary(int fd, const struct data_snapshot *s, uint64_t floor,
                           uint64_t budget, uint64_t *boundary) {
    int raw = openat(fd,"bitmap-volume",O_RDONLY);
    if (raw < 0) return 0;
    int ok = hfs_bitmap_boundary(raw,s->headers.hfs,s->filesystem_bytes,floor,budget,boundary);
    close(raw);
    return ok;
}
int inspect_mounted(void) { return 0; }
int read_sysctl_string(const char *key, char *buffer, size_t capacity) {
    const char *value = !strcmp(key, "hw.machine") ?
        (configured("wrong-product") ? "iPad3,1" : "iPad2,5") :
        !strcmp(key, "kern.osversion") ?
        (configured("wrong-build") ? "13G37" : "13G36") : NULL;
    if (!value || strlen(value) + 1 > capacity) return 0;
    memcpy(buffer, value, strlen(value) + 1);
    return 1;
}
int read_platform_ecid(uint64_t *ecid) {
    if (configured("missing-ecid")) return 0;
    *ecid = configured("wrong-ecid") ? UINT64_C(0x123456789abd) : UINT64_C(0x123456789abc);
    return 1;
}

void sha256_hex(const void *bytes, size_t size, char hex[65]) {
    // Substitute a deterministic digest for CommonCrypto in the portable control-flow tests.
    uint32_t state = 2166136261U;
    for (size_t i = 0; i < size; ++i) state = (state ^ ((const unsigned char *)bytes)[i]) * 16777619U;
    for (unsigned i = 0; i < 8; ++i) snprintf(hex + 8*i, 9, "%08x", state + i);
}

int read_data_snapshot(int fd, struct data_snapshot *s) {
    int resized = faccessat(fd, "did-resize", F_OK, 0) == 0;
    int file = openat(fd, resized ? "target" : "source", O_RDONLY);
    if (file < 0) return 0;
    int ok = read(file, &s->headers, sizeof(s->headers)) == sizeof(s->headers);
    close(file);
    s->profile_mount = 1;
    s->provider_bytes = P105_DATA_BYTES;
    s->filesystem_bytes = resized ? P105_TARGET_BYTES : P105_DATA_BYTES;
    int current = openat(fd, "session-size", O_RDONLY);
    if (current >= 0) {
        if (read(current,&s->filesystem_bytes,sizeof(uint64_t)) != sizeof(uint64_t)) ok = 0;
        close(current);
        unsigned char *copies[] = {s->headers.hfs,s->headers.alternate,s->headers.provider_alternate};
        for (unsigned i = 0; i < 3; ++i) {
            uint32_t blocks = (uint32_t)(s->filesystem_bytes / P105_BLOCK);
            for (int j = 3; j >= 0; --j) { copies[i][44+j] = (unsigned char)blocks; blocks >>= 8; }
        }
    }
    s->free_bytes = configured("full") ? P105_BLOCK : s->filesystem_bytes - (UINT64_C(1) << 30);
    s->available_bytes = s->free_bytes;
    if (configured("reserved")) s->available_bytes = s->filesystem_bytes - P105_TARGET_BYTES;
    if (configured("reserve-all") || (configured("reserve-after-step") && current >= 0)) s->available_bytes = 0;
    if (configured("invalid-available")) s->available_bytes = s->free_bytes + P105_BLOCK;
    if (configured("expanded-tail") && s->filesystem_bytes < s->provider_bytes)
        memset(s->headers.provider_alternate, 0, sizeof(s->headers.provider_alternate));
    return ok;
}

int request_session_resize(int fd, uint64_t bytes) {
    int log = openat(fd, "calls", O_CREAT | O_APPEND | O_WRONLY, 0600);
    if (log < 0 || write(log,"call\n",5) != 5 || close(log)) return -1;
    if (configured("error")) { errno = EIO; return -1; }
    if (configured("crash")) _exit(77);
    if (configured("slow")) {
        struct timespec pause = {0, 350000000}; nanosleep(&pause,NULL);
    }
    int current = openat(fd, "session-size", O_CREAT | O_WRONLY | O_TRUNC, 0600);
    if (current < 0 || write(current,&bytes,sizeof(bytes)) != sizeof(bytes) || close(current)) return -1;
    if (configured("crash-after")) _exit(78);
    return 0;
}

int request_data_resize(int fd) {
    int log = openat(fd, "calls", O_CREAT | O_APPEND | O_WRONLY, 0600);
    if (log < 0 || write(log, "call\n", 5) != 5 || close(log)) return -1;
    if (configured("error")) { errno = EIO; return -1; }
    if (configured("crash")) _exit(77);
    if (configured("slow")) {
        struct timespec pause = {0, 500000000};
        nanosleep(&pause, NULL);
    }
    if (configured("unchanged")) return 0;
    int flag = openat(fd, "did-resize", O_CREAT | O_EXCL | O_WRONLY, 0600);
    if (flag < 0 || close(flag)) return -1;
    if (configured("crash-after")) _exit(78);
    return 0;
}
