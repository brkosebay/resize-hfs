// SPDX-License-Identifier: MIT
// Test-only platform. It operates on ordinary files in an isolated directory.
#define _POSIX_C_SOURCE 200809L
#include "data_resize.h"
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

int open_data_mount(void) { return open(getenv("P105_TEST_DIR"), O_RDONLY); }
int open_state_directory(void) { return open_data_mount(); }
int inspect_mounted(void) { return 0; }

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
    s->filesystem_bytes = resized ? P105_TARGET_BYTES : P105_DATA_BYTES;
    s->free_bytes = configured("full") ? P105_BLOCK : s->filesystem_bytes - (UINT64_C(1) << 30);
    return ok;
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
