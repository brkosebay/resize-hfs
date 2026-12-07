// SPDX-License-Identifier: MIT
#ifdef __APPLE__
#define _DARWIN_C_SOURCE
#else
#define _POSIX_C_SOURCE 200809L
#endif
#include "data_resize.h"
#include "layout.h"
#include "operation.h"
#include "mounted_geometry.h"
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

static const char journal_name[] = ".resize-hfs-data-v1";
static const char done_name[] = ".resize-hfs-data-done-v1";
static const char usage[] =
    "resize-hfs identity | identity-bound ECID | inspect | headers | plan --data-size 40GiB | apply PLAN_ID | status [PLAN_ID] | verify PLAN_ID | done PLAN_ID\n"
    "resize-hfs recovery-ticket-bound PLAN_ID ECID linux 0 TARGET_BYTES\n"
    "resize-hfs session plan BYTES | session start|apply BYTES PLAN_ID | session start-bound BYTES PLAN_ID ECID | session status | session stop|verify|result|done PLAN_ID\n";

struct receipt {
    char id[P105_ID_LENGTH + 1];
    const char *state;
    int kernel_errno;
    int worker_pid, acknowledged;
    long long started_at;
};

static int valid_id(const char *id) {
    return strlen(id) == P105_ID_LENGTH && strspn(id, "0123456789abcdef") == P105_ID_LENGTH;
}

static int parse_ecid(const char *text, uint64_t *value) {
    size_t length = strlen(text);
    if (!length || length > 16 || text[0] == '0' || strspn(text, "0123456789abcdef") != length)
        return 0;
    char *end = NULL;
    unsigned long long parsed = strtoull(text, &end, 16);
    if (!parsed || !end || *end) return 0;
    *value = (uint64_t)parsed;
    return (unsigned long long)*value == parsed;
}

static int platform_identity(const char *expected, char product[32], char build[32],
                             uint64_t *observed) {
    uint64_t wanted = 0;
    if (!read_platform_ecid(observed) ||
        !read_sysctl_string("hw.machine", product, 32) ||
        !read_sysctl_string("kern.osversion", build, 32) ||
        (expected && (!parse_ecid(expected, &wanted) || *observed != wanted))) {
        fputs("The device identity differs from the bound request.\n", stderr);
        return 0;
    }
    return 1;
}

static int report_identity(const char *expected) {
    uint64_t observed = 0;
    char product[32], build[32];
    if (!platform_identity(expected, product, build, &observed)) return 0;
    printf("{\"schemaVersion\":1,\"scope\":\"device_identity\","
           "\"productType\":\"%s\",\"buildVersion\":\"%s\",\"ecid\":\"0x%llx\"}\n",
           product, build, (unsigned long long)observed);
    return 1;
}

static int write_all(int fd, const void *bytes, size_t size) {
    const unsigned char *p = bytes;
    while (size) {
        ssize_t n = write(fd, p, size);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return 0;
        p += n;
        size -= (size_t)n;
    }
    return 1;
}

static int record(int fd, const char *text) {
    return write_all(fd, text, strlen(text)) && fsync(fd) == 0;
}

// An existing file owns the one permitted request, even if its final record tore.
static int read_receipt(int directory, struct receipt *r) {
    *r = (struct receipt){.state = "no_request"};
    int fd = openat(directory, journal_name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) {
        if (errno == ENOENT) return 1;
        perror("open resize journal");
        return 0;
    }
    struct stat st;
    char text[128] = {0};
    ssize_t n = -1;
    if (!fstat(fd, &st) && S_ISREG(st.st_mode) && st.st_uid == geteuid() &&
        (st.st_mode & 0777) == 0600 && st.st_nlink == 1 && st.st_size < (off_t)sizeof(text)) {
        struct flock owner = {.l_type = F_WRLCK, .l_whence = SEEK_SET};
        if (fcntl(fd, F_GETLK, &owner) == -1) { perror("check resize worker"); close(fd); return 0; }
        r->worker_pid = owner.l_type == F_UNLCK ? 0 : owner.l_pid;
        r->started_at = (long long)st.st_ctime;
        do { n = pread(fd, text, sizeof(text) - 1, 0); } while (n < 0 && errno == EINTR);
    }
    if (close(fd) || n < P105_ID_LENGTH + 1 || n >= (ssize_t)sizeof(text) - 1 ||
        memchr(text, '\0', (size_t)n) || text[P105_ID_LENGTH] != '\n') {
        fputs("Incomplete resize journal. The previous request outcome is unknown.\n", stderr);
        return 0;
    }
    text[P105_ID_LENGTH] = '\0';
    if (!valid_id(text)) { fputs("Invalid plan ID in the resize journal.\n", stderr); return 0; }
    memcpy(r->id, text, sizeof(r->id));
    int done = openat(directory, done_name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (done >= 0) {
        char saved[P105_ID_LENGTH];
        if (!fstat(done, &st) && S_ISREG(st.st_mode) && st.st_uid == geteuid() &&
            (st.st_mode & 0777) == 0600 && st.st_nlink == 1 && st.st_size == sizeof(saved) &&
            pread(done, saved, sizeof(saved), 0) == sizeof(saved))
            r->acknowledged = !memcmp(saved, r->id, sizeof(saved));
        close(done);
    }
    const char *tail = text + P105_ID_LENGTH + 1;
    r->state = "outcome_unknown";
    if (!strcmp(tail, "returned\n")) r->state = "kernel_returned";
    else if (!strcmp(tail, "returned\nverified\n")) r->state = "mounted_resize_verified";
    else if (!strncmp(tail, "errno ", 6)) {
        char *end = NULL;
        long value = strtol(tail + 6, &end, 10);
        if (value > 0 && value <= 65535 && !strcmp(end, "\n")) {
            r->state = "kernel_error_outcome_unknown";
            r->kernel_errno = (int)value;
        }
    }
    return 1;
}

static int matches(const struct receipt *r, const char *id) {
    if (r->id[0] && !strcmp(r->id, id)) return 1;
    fputs("The journal has no operation for that plan ID.\n", stderr);
    return 0;
}

static void print_status(const struct receipt *r) {
    printf("{\"schemaVersion\":1,\"state\":\"%s\",\"planID\":\"%s\",\"kernelErrno\":%d,"
           "\"workerPID\":%d,\"recordTime\":%lld,\"acknowledged\":%s}\n",
           r->state, r->id, r->kernel_errno, r->worker_pid, r->started_at, r->acknowledged ? "true" : "false");
}

static int observe(int fd, struct data_snapshot *s, char id[P105_ID_LENGTH + 1]) {
    if (!read_data_snapshot(fd, s) || !check_data_layout(s)) return 0;
    data_plan_id(s, id);
    return 1;
}

static const char *unavailable(const struct data_snapshot *s, const struct receipt *r) {
    if (r->id[0]) return "An operation is already recorded. Use status and verify.";
    if (s->filesystem_bytes == P105_TARGET_BYTES) return "The filesystem already has the requested size.";
    if (P105_TARGET_BYTES < hfs_space_floor(s->filesystem_bytes,s->available_bytes,P105_BLOCK))
        return "The requested size would use blocks reserved by HFS or its last available block.";
    return NULL;
}

static int verify(int mount_fd, const char *wanted, const struct receipt *r, int report, int allow_history) {
    struct data_snapshot s;
    char id[P105_ID_LENGTH + 1];
    if (!matches(r, wanted)) return 0;
    if (allow_history && !r->worker_pid && !strcmp(r->state,"mounted_resize_verified")) {
        if (!read_data_snapshot(mount_fd,&s) || !check_session_layout(&s,0)) return 0;
        data_plan_id(&s,id);
        if (strcmp(wanted,id) || s.filesystem_bytes != P105_TARGET_BYTES) {
            if (report) report_completed_history(wanted,P105_TARGET_BYTES,s.filesystem_bytes,s.provider_bytes);
            return 1;
        }
    } else if (!observe(mount_fd, &s, id)) return 0;
    if (strcmp(wanted, id) || s.filesystem_bytes != P105_TARGET_BYTES) {
        fputs("The current table, volume identity or mounted size does not match the reviewed target.\n", stderr);
        return 0;
    }
    if (report) printf("{\"schemaVersion\":1,\"scope\":\"mounted_geometry_and_headers\",\"planID\":\"%s\","
           "\"journalState\":\"%s\",\"filesystemBytes\":%llu,\"providerBytes\":%llu,"
           "\"newlyReleasedBytes\":0,\"unmountedFsckPerformed\":false}\n",
           id, r->state, (unsigned long long)s.filesystem_bytes, (unsigned long long)P105_DATA_BYTES);
    return 1;
}

static int hex_nibble(char value) {
    return value >= '0' && value <= '9' ? value - '0' :
        value >= 'a' && value <= 'f' ? value - 'a' + 10 : -1;
}

static int print_hex(const unsigned char *bytes, size_t size) {
    static const char digits[] = "0123456789abcdef";
    char output[2 * LAYOUT_HEADER + 1];
    if (size > LAYOUT_HEADER) return 0;
    for (size_t i = 0; i < size; ++i) {
        output[2*i] = digits[bytes[i] >> 4];
        output[2*i+1] = digits[bytes[i] & 15];
    }
    output[2*size] = '\0';
    return fputs(output, stdout) >= 0;
}

static unsigned little16(const unsigned char *p) {
    return (unsigned)p[0] | (unsigned)p[1] << 8;
}

static int exact_p105_map(const struct layout *layout, int allocated) {
    unsigned whole = (unsigned)(P105_MEDIA_BYTES / P105_CHUNK_BYTES);
    for (unsigned slot = 0; slot < 1024; ++slot) {
        unsigned expected;
        if (!slot) expected = 0xf000;
        else if (slot >= whole) expected = 0xf3ff;
        else if (slot <= 41) expected = slot - 1;
        else if (slot <= 681) expected = 0x1000 | (slot - 42);
        else if (slot <= 946)
            expected = allocated ? 0x2000 | (slot - 682) : 0x1000 | (slot - 42);
        else expected = 0xf111;
        if (little16(layout->header + 0x800 + 2 * slot) != expected) return 0;
    }
    return 1;
}

static int exact_p105_layout(const struct layout *layout, int allocated) {
    const struct partition *system = &layout->parts[0], *data = &layout->parts[1];
    if (layout->media != P105_MEDIA_BYTES || layout->chunk != P105_CHUNK_BYTES ||
        layout->data != 1 || layout->count != (allocated ? 3U : 2U) ||
        system->kind != PART_HFS || strcmp(system->name, "System") ||
        system->begin != UINT64_C(24576) || system->end != UINT64_C(2716184576) ||
        system->attributes || data->kind != PART_HFS || strcmp(data->name, "Data") ||
        data->begin != UINT64_C(2716184576) ||
        data->end != (allocated ? UINT64_C(45665857536) : UINT64_C(63417901056)) ||
        data->attributes != UINT64_C(0x3000000000000) || !exact_p105_map(layout, allocated))
        return 0;
    if (!allocated) return layout->empty_slots == 6;
    const struct partition *linux = &layout->parts[2];
    return layout->empty_slots == 5 && linux->kind == PART_LINUX &&
        !strcmp(linux->name, "Linux") && linux->begin == UINT64_C(45665857536) &&
        linux->end == UINT64_C(63417901056) && !linux->attributes;
}

static int recovery_ticket_material(int mount_fd, int directory, const char *resize_id,
                                    const char *expected_ecid) {
    struct data_snapshot s;
    struct layout before;
    struct layout_plan plan;
    char product[32], build[32], binding[P105_ID_LENGTH + 1];
    uint64_t ecid = 0;
    unsigned char linux_id[16], identity[12];
    if (!platform_identity(expected_ecid, product, build, &ecid) ||
        !operation_recovery_snapshot(mount_fd, directory, resize_id, &s))
        return 0;
    const char *issue = layout_read(s.headers.primary, s.headers.backup, &before);
    if (issue || !exact_p105_layout(&before, 0)) {
        fputs(issue ? issue : "The live table differs from the qualified physical P105 profile.\n", stderr);
        return 0;
    }
    char seed[192];
    int seed_length = snprintf(seed, sizeof(seed),
                               "resize-hfs/recovery-ticket/1/%s/%s",
                               resize_id, expected_ecid);
    if (seed_length <= 0 || (size_t)seed_length >= sizeof(seed)) return 0;
    sha256_hex(seed, (size_t)seed_length, binding);
    for (size_t i = 0; i < sizeof(linux_id); ++i) {
        int high = hex_nibble(binding[2*i]), low = hex_nibble(binding[2*i+1]);
        if (high < 0 || low < 0) return 0;
        linux_id[i] = (unsigned char)(high << 4 | low);
    }
    linux_id[6] = (unsigned char)((linux_id[6] & 0x0f) | 0x40);
    linux_id[8] = (unsigned char)((linux_id[8] & 0x3f) | 0x80);
    // Recovery allocates the released tail after the completed HFS shrink. Treat
    // the entire current filesystem as retained so this ticket cannot authorize
    // another shrink from a mutable free-space observation.
    issue = layout_plan(&before, s.filesystem_bytes, s.filesystem_bytes,
                        P105_BLOCK, P105_TARGET_BYTES, CREATE_LINUX, 0, linux_id, &plan);
    if (issue) { fprintf(stderr, "%s\n", issue); return 0; }
    uint64_t linux_bytes = P105_DATA_BYTES - P105_TARGET_BYTES;
    unsigned mapped = 0;
    for (unsigned i = 1; i < before.media / before.chunk; ++i)
        if (layout_chunk_owner(&plan.after, i) == 2) ++mapped;
    if (!exact_p105_layout(&plan.after, 1) || !plan.created_linux || plan.erased ||
        plan.after.count != 3 ||
        plan.after.parts[2].kind != PART_LINUX ||
        plan.after.parts[2].begin != before.parts[before.data].begin + P105_TARGET_BYTES ||
        plan.after.parts[2].end != before.parts[before.data].end ||
        plan.after.parts[2].end - plan.after.parts[2].begin != linux_bytes || mapped != 265) {
        fputs("The allocated Linux ticket differs from the P105 policy.\n", stderr);
        return 0;
    }
    memcpy(identity, s.headers.hfs + 16, 4);
    memcpy(identity + 4, s.headers.hfs + 104, 8);
    if (printf("{\"schemaVersion\":1,\"scope\":\"recovery_ticket_material\","
           "\"product\":\"%s\",\"build\":\"%s\",\"ecid\":\"0x%llx\","
           "\"resizePlanID\":\"%s\",\"filesystemBytes\":%llu,\"usedBytes\":%llu,"
           "\"blockBytes\":%u,\"requestedBytes\":%llu,\"targetBytes\":%llu,"
           "\"space\":\"linux\",\"replaceFollowing\":false,\"linuxBytes\":%llu,"
           "\"mappedChunks\":%u,\"beforeHex\":\"",
           product, build, (unsigned long long)ecid, resize_id,
           (unsigned long long)s.filesystem_bytes,
           (unsigned long long)s.filesystem_bytes, P105_BLOCK,
           (unsigned long long)P105_TARGET_BYTES, (unsigned long long)P105_TARGET_BYTES,
           (unsigned long long)linux_bytes, mapped) < 0 ||
        !print_hex(before.header, LAYOUT_HEADER) ||
        fputs("\",\"afterHex\":\"", stdout) < 0 ||
        !print_hex(plan.after.header, LAYOUT_HEADER) ||
        fputs("\",\"volumeIdentityHex\":\"", stdout) < 0 ||
        !print_hex(identity, sizeof(identity)) || fputs("\"}\n", stdout) < 0)
        return 0;
    return 1;
}

static int acknowledge(int mount_fd, int directory, const char *id, struct receipt *r, int allow_history) {
    if (r->worker_pid || !verify(mount_fd, id, r, 0, allow_history)) return 0;
    if (!r->acknowledged) {
        int fd = openat(directory, done_name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
        if (fd < 0) { perror("record Done"); return 0; }
        int ok = record(fd, id) && fsync(directory) == 0;
        if (close(fd) || !ok) return 0;
        r->acknowledged = 1;
    }
    print_status(r);
    return 1;
}

static int resize_once(int mount_fd, int directory, const char *wanted) {
    struct data_snapshot s;
    char id[P105_ID_LENGTH + 1];
    struct receipt empty = {0};
    if (!observe(mount_fd, &s, id) || strcmp(wanted, id) || unavailable(&s, &empty)) return 0;
    int fd = openat(directory, journal_name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
    if (fd < 0) return errno == EEXIST;  // Another worker owns this operation.
    char intent[P105_ID_LENGTH + 2];
    memcpy(intent, id, P105_ID_LENGTH);
    intent[P105_ID_LENGTH] = '\n';
    intent[P105_ID_LENGTH + 1] = '\0';
    struct flock owner = {.l_type = F_WRLCK, .l_whence = SEEK_SET};
    int ok = fcntl(fd, F_SETLK, &owner) == 0 && record(fd, intent) && fsync(directory) == 0;
    if (ok) {
        // Only this path holds the freshly-created, durable intent. Never retry the request.
        if (request_data_resize(mount_fd)) {
            char detail[] = "errno 00000\n";
            unsigned error = errno > 0 && errno <= 65535 ? (unsigned)errno : EIO;
            for (int i = 10; i >= 6; --i) {
                detail[i] = (char)('0' + error % 10);
                error /= 10;
            }
            (void)record(fd, detail);
            ok = 0;
        } else {
            ok = record(fd, "returned\n") && observe(mount_fd, &s, id) && !strcmp(id, wanted) &&
                s.filesystem_bytes == P105_TARGET_BYTES && record(fd, "verified\n");
        }
    }
    if (close(fd)) ok = 0;
    return ok;
}

static int apply(int mount_fd, int directory, const char *wanted, struct receipt *r,
                 char *executable, char **environment, int background) {
    if (r->id[0]) {
        if (!matches(r, wanted)) return 0;
        print_status(r);
        return !strcmp(r->state, "mounted_resize_verified");
    }
    struct data_snapshot s;
    char id[P105_ID_LENGTH + 1];
    if (!observe(mount_fd, &s, id)) return 0;
    const char *why = unavailable(&s, r);
    if (strcmp(id, wanted) || why) {
        fprintf(stderr, "%s\n", why ? why : "The reviewed plan ID differs from the current device.");
        return 0;
    }
    // A cable loss can end this foreground client. The worker has its own session and no SSH streams.
    if (signal(SIGHUP, SIG_IGN) == SIG_ERR) return 0;
    posix_spawn_file_actions_t actions;
    if (posix_spawn_file_actions_init(&actions)) return 0;
    int error = posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0);
    if (!error) error = posix_spawn_file_actions_addopen(&actions, 1, "/dev/null", O_WRONLY, 0);
    if (!error) error = posix_spawn_file_actions_addopen(&actions, 2, "/dev/null", O_WRONLY, 0);
    if (!error) error = posix_spawn_file_actions_addclose(&actions, mount_fd);
    if (!error) error = posix_spawn_file_actions_addclose(&actions, directory);
    char *args[] = {executable, "_worker", (char *)wanted, NULL};
    pid_t worker = 0;
    if (!error) error = posix_spawnp(&worker, executable, &actions, NULL, args, environment);
    posix_spawn_file_actions_destroy(&actions);
    if (error) { errno = error; perror("start resize worker"); return 0; }
    if (background) {
        struct receipt submitted = {.state = "submitted"};
        memcpy(submitted.id, wanted, sizeof(submitted.id));
        print_status(&submitted);
        return 1;
    }
    int status;
    pid_t waited;
    do { waited = waitpid(worker, &status, 0); } while (waited < 0 && errno == EINTR);
    if (!read_receipt(directory, r)) return 0;
    print_status(r);
    return waited == worker && WIFEXITED(status) && WEXITSTATUS(status) == 0 &&
        !strcmp(r->id, wanted) && !strcmp(r->state, "mounted_resize_verified");
}

static int command(const char *action, const char *wanted, int mount_fd, int directory,
                   char *executable, char **environment, int session) {
    struct receipt r;
    if (!read_receipt(directory, &r)) return 0;
    if (!strcmp(action, "status")) {
        if (wanted && !matches(&r, wanted)) return 0;
        print_status(&r);
        return 1;
    }
    if (!strcmp(action, "_worker")) return resize_once(mount_fd, directory, wanted);
    if (!strcmp(action, "apply") || !strcmp(action, "start"))
        return apply(mount_fd, directory, wanted, &r, executable, environment, !strcmp(action, "start"));
    if (!strcmp(action, "verify") || !strcmp(action, "result"))
        return verify(mount_fd, wanted, &r, 1, !strcmp(action,"result"));
    if (!strcmp(action, "done")) return acknowledge(mount_fd, directory, wanted, &r, session);
    struct data_snapshot s;
    char id[P105_ID_LENGTH + 1];
    if (!observe(mount_fd, &s, id)) return 0;
    const char *why = unavailable(&s, &r);
    printf("{\"schemaVersion\":1,\"scope\":\"mounted_data_filesystem\",\"planID\":\"%s\","
           "\"filesystemBytes\":%llu,\"providerBytes\":%llu,\"targetBytes\":%llu,"
           "\"applyAvailable\":%s,\"reason\":\"%s\",\"newlyReleasedBytes\":0}\n",
           id, (unsigned long long)s.filesystem_bytes, (unsigned long long)P105_DATA_BYTES,
           (unsigned long long)P105_TARGET_BYTES, why ? "false" : "true", why ? why : "");
    return 1;
}

int main(int argc, char **argv, char **environment) {
    if (argc == 2 && !strcmp(argv[1], "--help")) { fputs(usage, stdout); return 0; }
    if (argc == 2 && !strcmp(argv[1], "identity")) return report_identity(NULL) ? 0 : 1;
    if (argc == 3 && !strcmp(argv[1], "identity-bound")) return report_identity(argv[2]) ? 0 : 1;
    if (argc == 2 && !strcmp(argv[1], "inspect")) return inspect_mounted();
    int bound_ticket = argc == 7 && !strcmp(argv[1], "recovery-ticket-bound") &&
        valid_id(argv[2]) && !strcmp(argv[4], "linux") && !strcmp(argv[5], "0") &&
        !strcmp(argv[6], "42949672960");
    if (bound_ticket) {
        char product[32], build[32];
        uint64_t observed = 0;
        if (!platform_identity(argv[3], product, build, &observed)) return 1;
    }
    int bound_start = argc == 6 && !strcmp(argv[1], "session") &&
        !strcmp(argv[2], "start-bound") && valid_id(argv[4]);
    if (bound_start) {
        uint64_t expected = 0, observed = 0;
        if (!parse_ecid(argv[5], &expected) || !read_platform_ecid(&observed) || observed != expected) {
            fputs("The device ECID differs from the bound resize request.\n", stderr);
            return 1;
        }
        argv[2] = "start";
        argc = 5;
    }
    int headers = argc == 2 && (!strcmp(argv[1], "headers") || !strcmp(argv[1], "layout-headers"));
    int session = argc >= 3 && !strcmp(argv[1], "session");
    int plan = argc == 4 && !strcmp(argv[1], "plan") && !strcmp(argv[2], "--data-size") &&
        (!strcmp(argv[3], "40GiB") || !strcmp(argv[3], "42949672960"));
    int status = (argc == 2 || argc == 3) && !strcmp(argv[1], "status");
    int worker = argc == 3 && !strcmp(argv[1], "_worker");
    int with_id = argc == 3 && (status || worker || !strcmp(argv[1], "apply") || !strcmp(argv[1], "start") ||
                                 !strcmp(argv[1], "verify") || !strcmp(argv[1], "done"));
    if (!(headers || plan || status || with_id || session || bound_ticket) ||
        (with_id && !valid_id(argv[2]))) {
        fputs(usage, stderr);
        return 2;
    }
    if (worker && setsid() < 0) return 1;
    int inspection = headers && !strcmp(argv[1], "layout-headers");
    int mount_fd = open_data_mount(!inspection);
    if (mount_fd < 0) return 1;
    int ok = 0;
    if (headers) {
        struct data_snapshot s;
        if (read_data_snapshot(mount_fd, &s) &&
            (inspection ? check_layout_inspection(&s) : check_data_layout(&s)))
            ok = write_all(STDOUT_FILENO, &s.headers, sizeof(s.headers));
    } else {
        int directory = open_state_directory();
        struct stat home, mount;
        if (directory >= 0 && !fstat(directory, &home) && !fstat(mount_fd, &mount) &&
            S_ISDIR(home.st_mode) && home.st_uid == geteuid() && !(home.st_mode & 0022) &&
            home.st_dev == mount.st_dev) {
            if (bound_ticket) {
                struct receipt old;
                if (read_receipt(directory, &old)) {
                    char *status_args[] = {argv[0], "session", "status", NULL};
                    ok = operation_command(3, status_args, environment, mount_fd, directory,
                                           old.id, old.state, old.worker_pid, old.acknowledged);
                    if (ok) ok = recovery_ticket_material(mount_fd, directory, argv[2], argv[3]);
                }
            } else if (session) {
                struct receipt old;
                if (read_receipt(directory, &old)) {
                    ok = operation_command(argc, argv, environment, mount_fd, directory, old.id, old.state,
                                           old.worker_pid, old.acknowledged);
                    if (ok == -1)
                        ok = command(argv[2], argc == 4 ? argv[3] : NULL, mount_fd, directory, argv[0], environment, 1);
                }
            } else ok = command(argv[1], with_id ? argv[2] : NULL, mount_fd, directory, argv[0], environment, 0);
        }
        else fputs("A root-owned state directory on Data is required.\n", stderr);
        if (directory >= 0 && close(directory)) ok = 0;
    }
    if (close(mount_fd)) ok = 0;
    return ok ? 0 : 1;
}
