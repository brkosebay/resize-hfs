// SPDX-License-Identifier: MIT
// resize-hfs-n42: iPhone 5 (N42, iOS 8.4.1 12H321) Data shrink and LwVM tail release.
#define _DARWIN_C_SOURCE
#include "n42.h"
#include "n42_device.h"
#include "../ios9/mounted_geometry.h"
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

static const char shrink_journal[] = ".resize-hfs-n42-shrink-v1";
static const char release_journal[] = ".resize-hfs-n42-release-v1";
static const char before_copy[] = ".resize-hfs-n42-lwvm-before.bin";
static const char usage[] =
    "resize-hfs-n42 inspect | headers | gpt | status | release-probe | effaceable\n"
    "               plan --data-size SIZE\n"
    "               shrink --data-size SIZE PLAN_ID | verify-shrink --data-size SIZE PLAN_ID\n"
    "               release-plan --data-size SIZE\n"
    "               release --data-size SIZE PLAN_ID | verify-release --data-size SIZE PLAN_ID\n"
    "SIZE: bytes, or N MiB / N GiB written as 1536MiB, 3GiB, 1.5GiB (a multiple of 16 MiB).\n";

struct receipt {
    char id[N42_ID_LENGTH + 1];
    char state[48];
    int kernel_errno;
};

static int valid_id(const char *id) {
    return strlen(id) == N42_ID_LENGTH && strspn(id, "0123456789abcdef") == N42_ID_LENGTH;
}

static int parse_size(const char *s, uint64_t *out) {
    char *end = NULL;
    errno = 0;
    unsigned long long whole = strtoull(s, &end, 10);
    if (errno || end == s) return 0;
    uint64_t v = whole, half = 0;
    if (*end == '.' && end[1] == '5') { half = 1; end += 2; }
    if (!strcmp(end, "GiB")) v = (v << 30) + (half << 29);
    else if (!strcmp(end, "MiB") && !half) v <<= 20;
    else if (*end || half) return 0;
    *out = v;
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

static void hex_line(const char *label, const unsigned char *p, size_t n) {
    printf("%s", label);
    for (size_t i = 0; i < n; ++i) printf("%02x", p[i]);
}

// An existing journal owns the one permitted request, even if its last record tore.
static int read_receipt(int dir, const char *name, struct receipt *r) {
    memset(r, 0, sizeof(*r));
    strcpy(r->state, "no_request");
    int fd = openat(dir, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) {
        if (errno == ENOENT) return 1;
        perror("open journal");
        return 0;
    }
    struct stat st;
    char text[256] = {0};
    ssize_t n = -1;
    if (!fstat(fd, &st) && S_ISREG(st.st_mode) && st.st_uid == geteuid() &&
        (st.st_mode & 0777) == 0600 && st.st_nlink == 1 && st.st_size < (off_t)sizeof(text))
        do { n = pread(fd, text, sizeof(text) - 1, 0); } while (n < 0 && errno == EINTR);
    if (close(fd) || n < N42_ID_LENGTH + 1 || memchr(text, '\0', (size_t)n) || text[N42_ID_LENGTH] != '\n') {
        fprintf(stderr, "Incomplete journal %s. The previous request outcome is unknown.\n", name);
        return 0;
    }
    text[N42_ID_LENGTH] = '\0';
    if (!valid_id(text)) { fputs("Invalid plan ID in the journal.\n", stderr); return 0; }
    memcpy(r->id, text, sizeof(r->id));
    const char *tail = text + N42_ID_LENGTH + 1;
    strcpy(r->state, "outcome_unknown");
    if (!strcmp(tail, "returned\n")) strcpy(r->state, "kernel_returned");
    else if (!strcmp(tail, "returned\nverified\n")) strcpy(r->state, "verified");
    else if (!strncmp(tail, "staged\n", 7) || !strncmp(tail, "committed\n", 10)) {
        strcpy(r->state, strstr(tail, "verified\n") ? "verified" :
               strstr(tail, "committed\n") ? "committed_unverified" : "staged_outcome_unknown");
    } else if (!strncmp(tail, "errno ", 6)) {
        char *end = NULL;
        long v = strtol(tail + 6, &end, 10);
        if (v > 0 && v <= 65535 && !strcmp(end, "\n")) {
            strcpy(r->state, "kernel_error_outcome_unknown");
            r->kernel_errno = (int)v;
        }
    } else if (!strncmp(tail, "refused ", 8)) {
        strcpy(r->state, "refused_before_write");
    }
    return 1;
}

static void print_receipt(const char *step, const struct receipt *r) {
    printf("{\"step\":\"%s\",\"state\":\"%s\",\"planID\":\"%s\",\"kernelErrno\":%d}", step, r->state,
           r->id, r->kernel_errno);
}

static int create_intent(int dir, const char *name, const char *id) {
    int fd = openat(dir, name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
    if (fd < 0) return -1;
    char intent[N42_ID_LENGTH + 2];
    memcpy(intent, id, N42_ID_LENGTH);
    intent[N42_ID_LENGTH] = '\n';
    intent[N42_ID_LENGTH + 1] = '\0';
    if (!record(fd, intent) || fsync(dir)) { close(fd); return -1; }
    return fd;
}

static void record_errno(int fd, const char *prefix, int error) {
    char line[64];
    snprintf(line, sizeof(line), "%s%d\n", prefix, error > 0 && error <= 65535 ? error : EIO);
    (void)record(fd, line);
}

struct ctx {
    int mount_fd, dir;
    uint64_t target;
    struct n42_snapshot s;
    enum n42_state state;
    const char *why;
    char shrink_id[N42_ID_LENGTH + 1], release_id[N42_ID_LENGTH + 1];
};

static int observe(struct ctx *c, int for_plan) {
    c->why = NULL;
    if (!n42_read_snapshot(c->mount_fd, &c->s)) return 0;
    c->state = for_plan ? n42_check_plan(&c->s, c->target, &c->why) : n42_check(&c->s, c->target, &c->why);
    if (c->state == N42_INVALID) { fprintf(stderr, "%s.\n", c->why); return 0; }
    n42_plan_id("shrink", c->s.h.primary, c->s.h.hfs, c->target, c->shrink_id);
    n42_plan_id("release", c->s.h.primary, c->s.h.hfs, c->target, c->release_id);
    return 1;
}

static const char *state_name(enum n42_state s) {
    return s == N42_ORIGINAL ? "original" : s == N42_SHRUNK ? "shrunk" :
        s == N42_RELEASED ? "released" : "invalid";
}

static const char *shrink_unavailable(const struct ctx *c, const struct receipt *r) {
    static const char *why;
    if (r->id[0]) return "A shrink is already recorded. Use status and verify-shrink.";
    if (c->state != N42_ORIGINAL) return "Data is not in its original layout.";
    if (!n42_target_ok(c->target, c->s.filesystem_bytes - c->s.free_bytes, &why)) return why;
    // hfs_truncatefs refuses ENOSPC when reclaimblks >= hfs_freeblks(hfsmp, 1).
    uint64_t reclaim = (c->s.filesystem_bytes - c->target) / N42_BLOCK, free = c->s.avail_bytes / N42_BLOCK;
    if (reclaim >= free) return "The kernel would refuse: blocks to reclaim reach the free count.";
    return NULL;
}

static int cmd_plan(struct ctx *c) {
    struct receipt rs, rr;
    if (!read_receipt(c->dir, shrink_journal, &rs) || !read_receipt(c->dir, release_journal, &rr) ||
        !observe(c, 1)) return 0;
    const char *why = shrink_unavailable(c, &rs);
    uint64_t used = c->s.filesystem_bytes - c->s.free_bytes;
    long long margin = (long long)(c->s.avail_bytes / N42_BLOCK) -
        (long long)((c->s.filesystem_bytes > c->target ? c->s.filesystem_bytes - c->target : 0) / N42_BLOCK);
    printf("{\"schemaVersion\":1,\"device\":\"%s/%s\",\"state\":\"%s\",\"filesystemBytes\":%llu,"
           "\"usedBytes\":%llu,\"freeBytes\":%llu,\"providerBytes\":%llu,\"targetBytes\":%llu,"
           "\"kernelPrecheckMarginBlocks\":%lld,\"freeAfterShrinkBytes\":%lld,"
           "\"shrinkPlanID\":\"%s\",\"shrinkAvailable\":%s,\"reason\":\"%s\","
           "\"releasePlanID\":\"%s\",\"releaseAvailable\":%s,\"journals\":[",
           N42_MODEL, N42_BUILD, state_name(c->state), (unsigned long long)c->s.filesystem_bytes,
           (unsigned long long)used, (unsigned long long)c->s.free_bytes,
           (unsigned long long)c->s.provider_bytes, (unsigned long long)c->target, margin,
           (long long)c->target - (long long)used, c->shrink_id, why ? "false" : "true", why ? why : "",
           c->release_id, (c->state == N42_SHRUNK && !rr.id[0]) ? "true" : "false");
    print_receipt("shrink", &rs);
    putchar(',');
    print_receipt("release", &rr);
    puts("]}");
    return 1;
}

static int shrink_once(struct ctx *c, const char *wanted) {
    struct receipt none = {{0}, "", 0};
    if (!observe(c, 0) || strcmp(wanted, c->shrink_id) || shrink_unavailable(c, &none)) return 0;
    int fd = create_intent(c->dir, shrink_journal, wanted);
    if (fd < 0) return errno == EEXIST;
    int ok;
    // Only this path holds the fresh, durable intent. Never retry the request.
    if (n42_request_resize(c->mount_fd, c->target)) {
        record_errno(fd, "errno ", errno);
        ok = 0;
    } else {
        ok = record(fd, "returned\n") && observe(c, 0) && c->state == N42_SHRUNK &&
            !strcmp(c->shrink_id, wanted) && record(fd, "verified\n");
    }
    if (close(fd)) ok = 0;
    return ok;
}

static int spawn_worker(char *exe, char **env, char *const args[], int close1, int close2) {
    if (signal(SIGHUP, SIG_IGN) == SIG_ERR) return 0;
    posix_spawn_file_actions_t a;
    if (posix_spawn_file_actions_init(&a)) return 0;
    int e = posix_spawn_file_actions_addopen(&a, 0, "/dev/null", O_RDONLY, 0);
    if (!e) e = posix_spawn_file_actions_addopen(&a, 1, "/dev/null", O_WRONLY, 0);
    if (!e) e = posix_spawn_file_actions_addopen(&a, 2, "/dev/null", O_WRONLY, 0);
    if (!e) e = posix_spawn_file_actions_addclose(&a, close1);
    if (!e) e = posix_spawn_file_actions_addclose(&a, close2);
    pid_t pid = 0;
    if (!e) e = posix_spawnp(&pid, exe, &a, NULL, args, env);
    posix_spawn_file_actions_destroy(&a);
    if (e) { errno = e; perror("start worker"); return 0; }
    int status;
    pid_t w;
    do { w = waitpid(pid, &status, 0); } while (w < 0 && errno == EINTR);
    return w == pid && WIFEXITED(status) && WEXITSTATUS(status) == 0;
}

static int release_once(struct ctx *c, const char *wanted) {
    struct receipt rs;
    if (!observe(c, 0) || c->state != N42_SHRUNK || strcmp(wanted, c->release_id) ||
        !read_receipt(c->dir, shrink_journal, &rs) || strcmp(rs.state, "verified")) return 0;
    unsigned char gpt[N42_GPT_BYTES], rewrite[2 * N42_BLOCK], after[N42_BLOCK];
    unsigned char p[N42_BLOCK], b[N42_BLOCK];
    const char *why = NULL;
    struct n42_effaceable e0, e1;
    if (!n42_read_effaceable(&e0) || !n42_effaceable_safe(&e0, &why)) {
        fprintf(stderr, "%s.\n", why ? why : "effaceable storage unreadable");
        return 0;
    }
    if (!n42_read_gpt(gpt) || !n42_gpt_matches(gpt, c->s.h.primary, &why) ||
        !n42_gpt_release(gpt, c->target, rewrite, &why) ||
        !n42_release_header(c->s.h.primary, c->target, after, &why)) {
        if (why) fprintf(stderr, "%s.\n", why);
        return 0;
    }
    // Keep the exact pre-image beside the journal before any device write.
    int bf = openat(c->dir, before_copy, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
    if (bf < 0) return 0;
    int ok = write_all(bf, c->s.h.primary, N42_BLOCK) && write_all(bf, gpt, N42_GPT_BYTES) && !fsync(bf);
    if (close(bf) || !ok) return 0;
    int fd = create_intent(c->dir, release_journal, wanted);
    if (fd < 0) return errno == EEXIST;
    struct n42_release_io io;
    int wfd = -1;
    ok = n42_stage_release(rewrite, &io, &wfd);
    // A failed commit locks out partition I/O (Data included), so these records
    // may never land; the intent alone then marks the outcome unknown.
    if (!io.opened) {
        record_errno(fd, "refused open errno ", io.open_errno);
    } else if (!io.staged) {
        record_errno(fd, "refused write errno ", io.write_errno);
    } else {
        (void)record(fd, "staged\n");
        if (io.written != 2 * N42_BLOCK) record_errno(fd, "short write errno ", io.write_errno);
        else if (!io.committed) record_errno(fd, "commit errno ", io.commit_errno);
        else (void)record(fd, "committed\n");
    }
    // Fresh reads with the writer still open: both physical copies must be the
    // modelled header, and the fake GPT must now be generated from it.
    ok = ok && n42_read_lwvm_pair(p, b) && !memcmp(p, after, N42_BLOCK) && !memcmp(b, after, N42_BLOCK) &&
        n42_read_gpt(gpt) && n42_gpt_matches(gpt, after, &why);
    // LwVM re-stored Data's key: the generation rose (by one unless another commit raced it).
    if (ok) {
        char line[96];
        ok = n42_read_effaceable(&e1) && e1.generation >= e0.generation + 1 && e1.formatted == 1;
        snprintf(line, sizeof(line), "effaceable generation %lld group %lld -> %lld group %lld\n",
                 (long long)e0.generation, (long long)e0.group_index, (long long)e1.generation,
                 (long long)e1.group_index);
        (void)record(fd, line);
    }
    n42_close_release(wfd, &io);
    ok = ok && !io.close_errno && record(fd, "verified\n");
    if (close(fd)) ok = 0;
    return ok;
}

static int cmd_verify(struct ctx *c, const char *step, const char *wanted) {
    struct receipt r;
    const char *name = !strcmp(step, "shrink") ? shrink_journal : release_journal;
    if (!read_receipt(c->dir, name, &r)) return 0;
    if (!r.id[0] || strcmp(r.id, wanted)) { fputs("The journal has no operation for that plan ID.\n", stderr); return 0; }
    if (!n42_read_snapshot(c->mount_fd, &c->s)) return 0;
    c->state = n42_check(&c->s, c->target, &c->why);
    int ok;
    if (!strcmp(step, "shrink")) {
        n42_plan_id("shrink", c->s.h.primary, c->s.h.hfs, c->target, c->shrink_id);
        ok = (c->state == N42_SHRUNK && !strcmp(c->shrink_id, wanted)) || c->state == N42_RELEASED;
    } else {
        unsigned char before[N42_BLOCK + N42_GPT_BYTES], after[N42_BLOCK];
        int bf = openat(c->dir, before_copy, O_RDONLY | O_NOFOLLOW);
        ok = bf >= 0 && read(bf, before, sizeof(before)) == (ssize_t)sizeof(before);
        if (bf >= 0) close(bf);
        char id[N42_ID_LENGTH + 1];
        if (ok) n42_plan_id("release", before, c->s.h.hfs, c->target, id);
        ok = ok && !strcmp(id, wanted) && n42_release_header(before, c->target, after, &c->why) &&
            c->state == N42_RELEASED && !memcmp(c->s.h.primary, after, N42_BLOCK);
    }
    printf("{\"schemaVersion\":1,\"step\":\"%s\",\"planID\":\"%s\",\"journalState\":\"%s\","
           "\"layoutState\":\"%s\",\"filesystemBytes\":%llu,\"providerBytes\":%llu,"
           "\"lwvmDataBytes\":%llu,\"freeBytes\":%llu,\"matches\":%s}\n",
           step, wanted, r.state, state_name(c->state), (unsigned long long)c->s.filesystem_bytes,
           (unsigned long long)c->s.provider_bytes, (unsigned long long)n42_lwvm_data_bytes(c->s.h.primary),
           (unsigned long long)c->s.free_bytes, ok ? "true" : "false");
    if (!ok && c->why) fprintf(stderr, "%s.\n", c->why);
    return ok;
}

static int cmd_gpt(struct ctx *c, int with_release) {
    unsigned char gpt[N42_GPT_BYTES], rewrite[2 * N42_BLOCK], after[N42_BLOCK];
    if (!observe(c, 0) || !n42_read_gpt(gpt)) return 0;
    const char *why = NULL;
    int match = n42_gpt_matches(gpt, c->s.h.primary, &why);
    printf("{\"schemaVersion\":1,\"state\":\"%s\",\"gptMatchesLwvm\":%s,\"reason\":\"%s\",",
           state_name(c->state), match ? "true" : "false", why ? why : "");
    hex_line("\"gptHeader\":\"", gpt + N42_BLOCK, 0x5c);
    hex_line("\",\"gptEntries\":\"", gpt + 2 * N42_BLOCK, 0x100);
    printf("\"");
    if (with_release) {
        struct receipt rr;
        int ok = c->state == N42_SHRUNK && match && read_receipt(c->dir, release_journal, &rr) && !rr.id[0] &&
            n42_gpt_release(gpt, c->target, rewrite, &why) &&
            n42_release_header(c->s.h.primary, c->target, after, &why);
        char hs[N42_ID_LENGTH + 1], as[N42_ID_LENGTH + 1];
        if (ok) {
            n42_sha256_hex(rewrite, sizeof(rewrite), hs);
            n42_sha256_hex(after, sizeof(after), as);
        }
        printf(",\"releasePlanID\":\"%s\",\"releaseAvailable\":%s,\"targetBytes\":%llu,"
               "\"gptRewriteSHA256\":\"%s\",\"expectedLwvmSHA256\":\"%s\"",
               c->release_id, ok ? "true" : "false", (unsigned long long)c->target, ok ? hs : "", ok ? as : "");
        if (ok) {
            hex_line(",\"gptHeaderAfter\":\"", rewrite, 0x5c);
            hex_line("\",\"dataEntryAfter\":\"", rewrite + N42_BLOCK + 0x80, 0x80);
            printf("\"");
        } else if (why) printf(",\"reason2\":\"%s\"", why);
    }
    puts("}");
    return match;
}

static int cmd_inspect(void) {
    if (inspect_mounted()) return 0;
    const char *raw[] = {"/dev/rdisk0", "/dev/rdisk0s1", "/dev/rdisk0s1s1", "/dev/rdisk0s1s2"};
    printf("{\"rawMedia\":[");
    for (int i = 0; i < 4; ++i) {
        uint32_t block = 0;
        uint64_t count = 0;
        int ok = n42_media_size(raw[i], &block, &count);
        printf("%s{\"node\":\"%s\",\"ok\":%s,\"blockBytes\":%u,\"blockCount\":%llu}", i ? "," : "", raw[i],
               ok ? "true" : "false", block, (unsigned long long)count);
    }
    puts("]}");
    return 1;
}

int main(int argc, char **argv, char **env) {
    if (argc == 2 && !strcmp(argv[1], "--help")) { fputs(usage, stdout); return 0; }
    if (argc == 2 && !strcmp(argv[1], "inspect")) return cmd_inspect() ? 0 : 1;
    struct ctx c = {.mount_fd = -1, .dir = -1};
    const char *action = argc > 1 ? argv[1] : "";
    const char *id = NULL;
    int sized = argc >= 4 && !strcmp(argv[2], "--data-size");
    if (sized && !parse_size(argv[3], &c.target)) { fputs(usage, stderr); return 2; }
    int worker = !strcmp(action, "_shrink") || !strcmp(action, "_release");
    int with_id = !strcmp(action, "shrink") || !strcmp(action, "release") || !strcmp(action, "verify-shrink") ||
        !strcmp(action, "verify-release") || worker;
    int plain = argc == 2 && (!strcmp(action, "headers") || !strcmp(action, "gpt") || !strcmp(action, "status") ||
        !strcmp(action, "release-probe") || !strcmp(action, "effaceable"));
    int sized_only = argc == 4 && sized && (!strcmp(action, "plan") || !strcmp(action, "release-plan"));
    if (with_id) {
        if (argc != 5 || !sized || !valid_id(argv[4])) { fputs(usage, stderr); return 2; }
        id = argv[4];
    } else if (!plain && !sized_only) { fputs(usage, stderr); return 2; }
    if (worker && setsid() < 0) return 1;
    c.mount_fd = n42_open_data_mount();
    if (c.mount_fd < 0) return 1;
    int ok = 0;
    if (!strcmp(action, "headers")) {
        struct n42_snapshot s;
        unsigned char gpt[N42_GPT_BYTES];
        ok = n42_read_snapshot(c.mount_fd, &s) && n42_read_gpt(gpt) &&
            write_all(STDOUT_FILENO, &s.h, sizeof(s.h)) && write_all(STDOUT_FILENO, gpt, sizeof(gpt));
    } else if (!strcmp(action, "gpt")) {
        ok = cmd_gpt(&c, 0);
    } else if (!strcmp(action, "effaceable")) {
        struct n42_effaceable e;
        const char *why = NULL;
        int found = n42_read_effaceable(&e);
        ok = found && n42_effaceable_safe(&e, &why);
        printf("{\"schemaVersion\":1,\"found\":%s,\"class\":\"%s\",\"groupCount\":%lld,\"unitsPerGroup\":%lld,"
               "\"unitSize\":%lld,\"copiesPerUnit\":%lld,\"copySize\":%lld,\"capacity\":%lld,"
               "\"generation\":%lld,\"groupIndex\":%lld,\"isFormatted\":%lld,\"disk0Class\":\"%s\","
               "\"releaseSafe\":%s,\"reason\":\"%s\"}\n", found ? "true" : "false", e.class_name,
               (long long)e.group_count, (long long)e.units_per_group, (long long)e.unit_size,
               (long long)e.copies_per_unit, (long long)e.copy_size, (long long)e.capacity,
               (long long)e.generation, (long long)e.group_index, (long long)e.formatted, e.disk0_class,
               ok ? "true" : "false", why ? why : "");
    } else if (!strcmp(action, "release-probe")) {
        int e = 0;
        ok = n42_probe_writer(&e);
        printf("{\"schemaVersion\":1,\"sharedWriterOpen\":%s,\"openErrno\":%d}\n", ok ? "true" : "false", e);
    } else {
        c.dir = n42_open_state_directory();
        struct stat home, mount;
        if (c.dir < 0 || fstat(c.dir, &home) || fstat(c.mount_fd, &mount) || !S_ISDIR(home.st_mode) ||
            home.st_uid != geteuid() || (home.st_mode & 0022) || home.st_dev != mount.st_dev) {
            fputs("A root-owned state directory on Data is required.\n", stderr);
        } else if (!strcmp(action, "status")) {
            struct receipt rs, rr;
            ok = read_receipt(c.dir, shrink_journal, &rs) && read_receipt(c.dir, release_journal, &rr);
            if (ok) { putchar('['); print_receipt("shrink", &rs); putchar(','); print_receipt("release", &rr); puts("]"); }
        } else if (!strcmp(action, "plan")) {
            ok = cmd_plan(&c);
        } else if (!strcmp(action, "release-plan")) {
            ok = cmd_gpt(&c, 1);
        } else if (!strcmp(action, "_shrink")) {
            ok = shrink_once(&c, id);
        } else if (!strcmp(action, "_release")) {
            ok = release_once(&c, id);
        } else if (!strcmp(action, "verify-shrink")) {
            ok = cmd_verify(&c, "shrink", id);
        } else if (!strcmp(action, "verify-release")) {
            ok = cmd_verify(&c, "release", id);
        } else {
            // shrink / release: check in the foreground, then run one detached worker.
            int is_shrink = !strcmp(action, "shrink");
            struct receipt r;
            const char *name = is_shrink ? shrink_journal : release_journal;
            if (read_receipt(c.dir, name, &r)) {
                if (r.id[0]) {
                    print_receipt(is_shrink ? "shrink" : "release", &r);
                    puts("");
                    ok = !strcmp(r.id, id) && !strcmp(r.state, "verified");
                } else if (observe(&c, 0)) {
                    struct receipt rs;
                    const char *why = is_shrink ? shrink_unavailable(&c, &r) :
                        (c.state != N42_SHRUNK ? "Data is not in the shrunk layout." :
                         (!read_receipt(c.dir, shrink_journal, &rs) || strcmp(rs.state, "verified")) ?
                         "The shrink journal is not verified." : NULL);
                    struct n42_effaceable e;
                    const char *ewhy = NULL;
                    if (!why && !is_shrink && (!n42_read_effaceable(&e) || !n42_effaceable_safe(&e, &ewhy)))
                        why = ewhy ? ewhy : "effaceable storage unreadable";
                    if (why || strcmp(id, is_shrink ? c.shrink_id : c.release_id)) {
                        fprintf(stderr, "%s\n", why ? why : "The reviewed plan ID differs from the current device.");
                    } else {
                        char *args[] = {argv[0], is_shrink ? "_shrink" : "_release", "--data-size", argv[3],
                                        (char *)id, NULL};
                        int worker_ok = spawn_worker(argv[0], env, args, c.mount_fd, c.dir);
                        ok = read_receipt(c.dir, name, &r) && worker_ok && !strcmp(r.id, id) &&
                            !strcmp(r.state, "verified");
                        print_receipt(is_shrink ? "shrink" : "release", &r);
                        puts("");
                    }
                }
            }
        }
        if (c.dir >= 0 && close(c.dir)) ok = 0;
    }
    if (close(c.mount_fd)) ok = 0;
    return ok ? 0 : 1;
}
