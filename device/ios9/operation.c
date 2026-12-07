// SPDX-License-Identifier: MIT
#ifdef __APPLE__
#define _DARWIN_C_SOURCE
#else
#define _POSIX_C_SOURCE 200809L
#endif
#include "operation.h"
#include "data_resize.h"
#include "layout.h"
#include "shrink_steps.h"
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define ID_SIZE (P105_ID_LENGTH + 1)
#define HEAD ".resize-hfs-session-v2"
#define TEMP ".resize-hfs-session-v2.new"
#define LEASE ".resize-hfs-writer-v2"
// errnos from a kernel call fit in a positive int. This marks a stop before issuing the next call.
#define STOP_SPACE_CHANGED UINT32_MAX
enum phase { READY = 1, INTENT, RETURNED, CHECKPOINT, COMPLETE, STOPPED, FAILED };
struct operation {
    uint32_t version, phase, acknowledged, error_number;
    uint64_t before, target, observed, step, started;
    char id[ID_SIZE], binding[ID_SIZE];
    // Three little-endian 16-bit fields occupy the reserved bytes of existing v2 receipts.
    // Step number, previous call seconds, then the MiB budget (high bit marks a bitmap sample).
    unsigned char step_info[6];
    char digest[ID_SIZE];  // Hash of every preceding byte.
};

static int valid_id(const char *id) {
    return id && strlen(id) == 64 && strspn(id, "0123456789abcdef") == 64;
}

static int owned_file(int fd) {
    struct stat st;
    return fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_uid == geteuid() &&
        (st.st_mode & 0777) == 0600 && st.st_nlink == 1;
}

static int write_full(int fd, const void *buffer, size_t size) {
    const unsigned char *p = buffer;
    while (size) {
        ssize_t n = write(fd, p, size);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return 0;
        p += n; size -= (size_t)n;
    }
    return 1;
}

static int read_head(int dir, struct operation *op) {
    memset(op, 0, sizeof(*op));
    int fd = openat(dir, HEAD, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) return errno == ENOENT;
    struct stat st;
    int ok = owned_file(fd) && !fstat(fd, &st) && st.st_size == sizeof(*op) &&
        pread(fd, op, sizeof(*op), 0) == sizeof(*op);
    if (close(fd)) ok = 0;
    char hash[ID_SIZE];
    sha256_hex(op, offsetof(struct operation, digest), hash);
    if (!ok || op->version != 2 || op->phase < READY || op->phase > FAILED ||
        op->id[64] || op->binding[64] || !valid_id(op->id) || !valid_id(op->binding) ||
        memcmp(hash, op->digest, ID_SIZE)) {
        fputs("Damaged operation receipt. Preserve it and inspect the device.\n", stderr);
        return 0;
    }
    return 1;
}

// The lease holder is the only process that can replace the head. Readers get
// either complete record, including when the writer or the device loses power.
static int save_head(int dir, struct operation *op) {
    sha256_hex(op, offsetof(struct operation, digest), op->digest);
    int fd = openat(dir, TEMP, O_CREAT | O_WRONLY | O_NOFOLLOW | O_NONBLOCK, 0600);
    if (fd < 0) return 0;
    int ok = owned_file(fd) && ftruncate(fd, 0) == 0 && write_full(fd, op, sizeof(*op)) && fsync(fd) == 0;
    if (close(fd)) ok = 0;
    return ok && renameat(dir, TEMP, dir, HEAD) == 0 && fsync(dir) == 0;
}

static int lease(int dir) {
    int fd = openat(dir, LEASE, O_CREAT | O_RDWR | O_NOFOLLOW | O_NONBLOCK, 0600);
    struct flock lock = {.l_type = F_WRLCK, .l_whence = SEEK_SET};
    if (fd >= 0 && owned_file(fd) && fcntl(fd, F_SETLK, &lock) == 0) return fd;
    if (fd >= 0) close(fd);
    fputs("A storage worker already owns this operation. Check status.\n", stderr);
    return -1;
}

static int owner_pid(int dir) {
    int fd = openat(dir, LEASE, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) return errno == ENOENT ? 0 : -1;
    struct flock lock = {.l_type = F_WRLCK, .l_whence = SEEK_SET};
    int ok = owned_file(fd) && fcntl(fd, F_GETLK, &lock) == 0;
    close(fd);
    return ok ? (lock.l_type == F_UNLCK ? 0 : lock.l_pid) : -1;
}

static void stop_name(const char *id, char name[96]) {
    snprintf(name, 96, ".resize-hfs-stop-%s", id);
}

static int stop_requested(int dir, const struct operation *o) {
    char name[96];
    stop_name(o->id, name);
    int fd = openat(dir, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) return errno == ENOENT ? 0 : -1;
    int ok = owned_file(fd);
    close(fd);
    return ok ? 1 : -1;
}

static unsigned number16(const unsigned char *p) { return p[0] | (unsigned)p[1] << 8; }
static void put16(unsigned char *p, unsigned n) { p[0] = (unsigned char)n; p[1] = (unsigned char)(n >> 8); }

static uint64_t shrink_floor(uint64_t from, uint64_t target, uint64_t span) {
    return from - target > span ? from - span : target;
}

static int status(int mount, int dir, const struct operation *o) {
    int pid = owner_pid(dir), stop = stop_requested(dir, o);
    if (pid < 0 || stop < 0) return 0;
    const char *state = "outcome_unknown";
    if (o->phase == COMPLETE) state = "mounted_resize_verified";
    else if (o->phase == STOPPED) state = "stopped";
    else if (o->phase == FAILED) state = "kernel_error_outcome_unknown";
    else if (pid) state = o->phase == RETURNED ? "kernel_returned" : "running";
    int can_stop = pid && !stop && o->step != o->target && o->phase < COMPLETE;
    printf("{\"schemaVersion\":1,\"protocol\":2,\"state\":\"%s\",\"planID\":\"%s\",\"workerPID\":%d,"
           "\"beforeBytes\":%llu,\"targetBytes\":%llu,\"observedBytes\":%llu,\"stepBytes\":%llu,"
           "\"recordTime\":%llu,\"kernelErrno\":%u,\"canStop\":%s,\"stopRequested\":%s,\"acknowledged\":%s",
           state, o->id, pid, (unsigned long long)o->before, (unsigned long long)o->target,
           (unsigned long long)o->observed, (unsigned long long)o->step, (unsigned long long)o->started,
           o->error_number == STOP_SPACE_CHANGED ? 0 : o->error_number, can_stop ? "true":"false", stop ? "true":"false",
           o->acknowledged ? "true":"false");
    if (o->phase == STOPPED && o->error_number == STOP_SPACE_CHANGED)
        printf(",\"stopReason\":\"available_space_changed\"");
    unsigned step = number16(o->step_info);
    if (step) {
        unsigned budget = number16(o->step_info + 4);
        printf(",\"stepNumber\":%u",step);
        if (step > 1) printf(",\"previousStepSeconds\":%u",number16(o->step_info + 2));
        if (budget & 0x8000) printf(",\"stepDataBudgetBytes\":%llu",
                                    (unsigned long long)((budget & 0x7fff) * SHRINK_MIB));
    }
    if (pid > 0 && o->phase == INTENT && o->step < o->observed) {
        int percent = read_resize_percent(mount);
        struct operation sampled;
        // A fast step can finish while the kernel returns the percentage.
        if (percent >= 0 && read_head(dir, &sampled) && !memcmp(sampled.digest, o->digest, ID_SIZE))
            printf(",\"stepRelocatedPercent\":%d", percent);
    }
    puts("}");
    return 1;
}

static void plan_id(const char *binding, const char *prior, uint64_t before, uint64_t target, char id[ID_SIZE]) {
    char text[224];
    int n = snprintf(text, sizeof(text), "resize-hfs/2/%s/%s/%llu/%llu", binding, prior,
                     (unsigned long long)before, (unsigned long long)target);
    sha256_hex(text, (size_t)n, id);
}

static int reviewed_expansion(int dir, const struct data_snapshot *s, const char *binding, uint64_t target,
                              const char *prior, const char *worker_id) {
    if (target != s->provider_bytes || target <= s->filesystem_bytes) return 0;
    // The recovery host installs this root-owned record only after reading the
    // expanded pair and the original, fsck-checked HFS volume back in iOS.
    char planned[ID_SIZE], received[ID_SIZE];
    if (!worker_id) {
        plan_id(binding, prior, s->filesystem_bytes, target, planned);
        worker_id = planned;
    }
    int fd = openat(dir, ".resize-hfs-expanded-v1", O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) return 0;
    struct stat st;
    int ok = owned_file(fd) && !fstat(fd, &st) && st.st_size == 64 &&
        pread(fd, received, 64, 0) == 64 && !memcmp(worker_id, received, 64);
    close(fd);
    return ok;
}

static int observe(int fd, int dir, struct data_snapshot *s, char binding[ID_SIZE], uint64_t target,
                   const char *prior, const char *worker_id) {
    if (!read_data_snapshot(fd, s)) return 0;
    data_plan_id(s, binding);
    return check_session_layout(s, reviewed_expansion(dir, s, binding, target, prior, worker_id));
}

static int parse_bytes(const char *s, uint64_t *value) {
    if (!s || !*s || strlen(s) > 12 || strspn(s, "0123456789") != strlen(s)) return 0;
    *value = strtoull(s, NULL, 10);
    return *value && *value <= P105_MEDIA_BYTES;
}

static uint64_t minimum_target(const struct data_snapshot *s) {
    uint64_t floor = hfs_space_floor(s->filesystem_bytes,s->available_bytes,P105_BLOCK);
    return floor < P105_TARGET_BYTES ? P105_TARGET_BYTES : floor;
}

static const char *supported(const struct data_snapshot *s, uint64_t target) {
    if (target % P105_BLOCK || target < P105_TARGET_BYTES || target > P105_DATA_BYTES || target > s->provider_bytes)
        return "Choose an allocation-block aligned target from 40 GiB to the measured Data partition size.";
    if (target == s->filesystem_bytes) return "The filesystem already has the requested size.";
    if (target < minimum_target(s))
        return "The target must leave the HFS reserve and one available allocation block.";
    return NULL;
}

static const char *legacy_limit(const char *prior, const char *state, int active, int ack) {
    if (!*prior) return NULL;
    if (active || (!ack && strcmp(state, "mounted_resize_verified")))
        return "The previous filesystem request needs a verified readback.";
    if (!ack) return "Open the previous result and choose Done before starting a new resize.";
    return NULL;
}

// The first v2 operation also reserves the v1 name. Previously shipped binaries
// therefore reject a competing write even on a device with no earlier v1 shrink.
static int reserve_legacy(int dir, const char *prior, const char *id) {
    if (*prior) return 1;
    int fd = openat(dir, ".resize-hfs-data-v1", O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW, 0600);
    if (fd < 0) return 0;
    char guard[96];
    int n = snprintf(guard, sizeof(guard), "%s\nowned by session v2\n", id);
    int ok = write_full(fd, guard, (size_t)n) && fsync(fd) == 0;
    if (close(fd)) ok = 0;
    return ok && fsync(dir) == 0;
}

static int resize_steps(int mount, int dir, struct operation *op) {
    struct data_snapshot s;
    char binding[ID_SIZE];
    uint64_t budget = SHRINK_FIRST_BUDGET;
    unsigned seconds = 0, number = 0;
    while (op->observed != op->target) {
        if (!observe(mount, dir, &s, binding, op->target, NULL, op->id) || strcmp(binding, op->binding) ||
            s.filesystem_bytes != op->observed)
            return 0;
        if (stop_requested(dir, op) != 0) { op->phase = STOPPED; return save_head(dir, op); }
        if (op->target < op->observed && op->target < minimum_target(&s)) {
            op->phase = STOPPED;
            op->error_number = STOP_SPACE_CHANGED;
            return save_head(dir, op);
        }
        op->step = op->target;
        int sampled = 0;
        if (op->target < op->observed) {
            uint64_t floor = shrink_floor(op->observed,op->target,SHRINK_MAX_SPAN);
            uint64_t boundary = 0;
            sampled = sample_shrink_boundary(mount,&s,floor,budget,&boundary) &&
                boundary >= floor && boundary < op->observed && !(boundary % P105_BLOCK);
            uint64_t fallback = budget * 8 < SHRINK_MAX_SPAN ? budget * 8 : SHRINK_MAX_SPAN;
            op->step = sampled ? boundary : shrink_floor(op->observed,op->target,fallback);
        }
        if (supported(&s, op->step)) return 0;
        put16(op->step_info, ++number);
        put16(op->step_info + 2,seconds);
        put16(op->step_info + 4,(unsigned)(budget / SHRINK_MIB) | (sampled ? 0x8000U : 0));
        op->phase = INTENT;
        if (!save_head(dir, op)) return 0;
        time_t started = time(NULL);
        if (request_session_resize(mount, op->step)) {
            op->error_number = errno > 0 ? (uint32_t)errno : EIO;
            op->phase = FAILED;
            (void)save_head(dir, op);
            return 0;
        }
        time_t finished = time(NULL);
        if (started >= 0 && finished >= started) {
            uint64_t duration = (uint64_t)(finished - started);
            seconds = duration > UINT16_MAX ? UINT16_MAX : (unsigned)duration;
            budget = shrink_adjust_budget(budget,seconds);
        }
        op->phase = RETURNED;
        if (!save_head(dir, op) || !observe(mount, dir, &s, binding, 0, NULL, NULL) ||
            strcmp(binding, op->binding) || s.filesystem_bytes != op->step) return 0;
        op->observed = s.filesystem_bytes;
        op->phase = op->observed == op->target ? COMPLETE : CHECKPOINT;
        if (!save_head(dir, op)) return 0;
    }
    return 1;
}

static int spawn_worker(char *exe, char **env, char *bytes, char *id, int mount, int dir, int wait_for_exit) {
    if (signal(SIGHUP, SIG_IGN) == SIG_ERR) return 0;
    posix_spawn_file_actions_t actions;
    if (posix_spawn_file_actions_init(&actions)) return 0;
    int err = posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0);
    for (int i = 1; !err && i <= 2; ++i) err = posix_spawn_file_actions_addopen(&actions,i,"/dev/null",O_WRONLY,0);
    if (!err) err = posix_spawn_file_actions_addclose(&actions, mount);
    if (!err) err = posix_spawn_file_actions_addclose(&actions, dir);
    char *args[] = {exe, "session", "_worker", bytes, id, NULL};
    pid_t worker;
    if (!err) err = posix_spawnp(&worker, exe, &actions, NULL, args, env);
    posix_spawn_file_actions_destroy(&actions);
    if (err) { errno = err; perror("start HFS worker"); return 0; }
    if (wait_for_exit) {
        int result;
        pid_t waited;
        do { waited = waitpid(worker, &result, 0); } while (waited < 0 && errno == EINTR);
        return waited == worker && WIFEXITED(result) && !WEXITSTATUS(result);
    }
    printf("{\"schemaVersion\":1,\"state\":\"submitted\",\"planID\":\"%s\"}\n", id);
    return 1;
}

void report_completed_history(const char *id, uint64_t recorded, uint64_t current, uint64_t provider) {
    printf("{\"schemaVersion\":1,\"scope\":\"completed_history\",\"planID\":\"%s\","
           "\"recordedFilesystemBytes\":%llu,\"filesystemBytes\":%llu,\"providerBytes\":%llu}\n",
           id,(unsigned long long)recorded,(unsigned long long)current,(unsigned long long)provider);
}

static int verify(int mount, int dir, struct operation *op, int acknowledge, int allow_history) {
    struct data_snapshot s;
    char binding[ID_SIZE];
    if (!observe(mount, dir, &s, binding, 0, NULL, NULL)) return 0;
    int changed = strcmp(op->binding,binding) != 0;
    if (allow_history && op->phase == COMPLETE && op->observed == op->target &&
        (changed || s.filesystem_bytes != op->target)) {
        if (!acknowledge) {
            report_completed_history(op->id,op->target,s.filesystem_bytes,s.provider_bytes);
            return 1;
        }
        op->acknowledged = 1;
        return save_head(dir,op) && status(mount,dir,op);
    }
    if (changed) return 0;
    // Recover only at an independently observed boundary. Never reissue an intent.
    if (s.filesystem_bytes != op->step && s.filesystem_bytes != op->observed) {
        fputs("HFS is between the recorded boundaries. Preserve the receipt for recovery.\n", stderr);
        return 0;
    }
    if (op->phase == COMPLETE && s.filesystem_bytes != op->target) return 0;
    if (op->phase == STOPPED && s.filesystem_bytes != op->observed) return 0;
    if (op->phase == FAILED || op->phase == INTENT) {
        // A failed/uncertain kernel call with the previous size can have moved data.
        // Mounted geometry alone cannot qualify an unchanged or mixed outcome.
        if (s.filesystem_bytes != op->step || op->step == op->observed) {
            fputs("Uncertain resize. An offline filesystem check is required before another request.\n", stderr);
            return 0;
        }
    }
    uint32_t phase = s.filesystem_bytes == op->target ? COMPLETE : STOPPED;
    if (op->observed != s.filesystem_bytes || op->phase != phase || (acknowledge && !op->acknowledged)) {
        op->observed = s.filesystem_bytes;
        op->phase = phase;
        op->acknowledged = acknowledge || op->acknowledged;
        if (!save_head(dir, op)) return 0;
    }
    if (acknowledge) return status(mount, dir, op);
    printf("{\"schemaVersion\":1,\"planID\":\"%s\",\"scope\":\"mounted_geometry_and_headers\","
           "\"filesystemBytes\":%llu,\"providerBytes\":%llu,\"stopped\":%s,\"newlyReleasedBytes\":0,"
           "\"unmountedFsckPerformed\":false}\n", op->id, (unsigned long long)op->observed,
           (unsigned long long)s.provider_bytes, op->phase == STOPPED ? "true":"false");
    return 1;
}

int operation_recovery_snapshot(int mount, int dir, const char *plan_id,
                                struct data_snapshot *snapshot) {
    struct operation op;
    char binding[ID_SIZE];
    if (!snapshot || !valid_id(plan_id) || !read_head(dir, &op) ||
        strcmp(op.id, plan_id) || op.phase != COMPLETE || op.target != P105_TARGET_BYTES ||
        op.observed != op.target || op.error_number || owner_pid(dir) != 0 ||
        !observe(mount, dir, snapshot, binding, 0, NULL, NULL) ||
        strcmp(binding, op.binding) || snapshot->filesystem_bytes != op.target ||
        snapshot->provider_bytes != P105_DATA_BYTES)
        return 0;
    return 1;
}

static int handle(int argc, char **argv, char **env, int mount, int dir, const char *legacy,
                  const char *legacy_state, int active, int ack) {
    struct operation head;
    if (!read_head(dir, &head)) return 0;
    const char *action = argv[2];
    if (argc == 3 && !strcmp(action, "status"))
        return head.version ? status(mount, dir, &head) : -1;  // Ask caller for the v1 receipt.
    if (argc == 4 && valid_id(argv[3]) && (!strcmp(action,"verify") || !strcmp(action,"result") ||
                                          !strcmp(action,"done") || !strcmp(action,"stop"))) {
        if (!head.version) {
            if (strcmp(action,"stop")) return -1;
            fputs("The single-step helper has no verified boundary at which to stop.\n", stderr);
            return 0;
        }
        if (strcmp(head.id,argv[3])) { fputs("The current operation ID differs.\n",stderr); return 0; }
        if (!strcmp(action,"stop")) {
            if (owner_pid(dir) <= 0 || head.phase >= COMPLETE || head.step == head.target) return 0;
            char name[96]; stop_name(head.id,name);
            int fd = openat(dir,name,O_CREAT|O_EXCL|O_NOFOLLOW|O_WRONLY,0600);
            if (fd < 0 && errno != EEXIST) return 0;
            if (fd >= 0) {
                int ok = fsync(fd) == 0 && fsync(dir) == 0;
                if (close(fd) || !ok) return 0;
            }
            return status(mount,dir,&head);
        }
        return verify(mount,dir,&head,!strcmp(action,"done"),strcmp(action,"verify") != 0);
    }
    int worker = !strcmp(action,"_worker"), start = !strcmp(action,"start"), apply = !strcmp(action,"apply");
    if (!((argc == 4 && !strcmp(action,"plan")) ||
          (argc == 5 && (worker || start || apply) && valid_id(argv[4])))) return 0;
    uint64_t target;
    if (!parse_bytes(argv[3],&target)) return 0;
    if ((worker || start || apply) && head.version && !strcmp(head.id,argv[4])) return status(mount,dir,&head);
    struct data_snapshot s;
    char binding[ID_SIZE], id[ID_SIZE];
    const char *prior = head.version ? head.id : legacy;
    if (!observe(mount,dir,&s,binding,target,prior,NULL)) return 0;
    const char *why = supported(&s,target);
    if (!why && head.version && !head.acknowledged) why = "The current operation needs a verified result and Done.";
    if (!why && !head.version) why = legacy_limit(legacy,legacy_state,active,ack);
    plan_id(binding,prior,s.filesystem_bytes,target,id);
    if (!worker && !start && !apply) {
        printf("{\"schemaVersion\":1,\"protocol\":2,\"planID\":\"%s\",\"layoutID\":\"%s\",\"filesystemBytes\":%llu,"
               "\"targetBytes\":%llu,\"providerBytes\":%llu,\"minimumTargetBytes\":%llu,"
               "\"filesystemAvailableBytes\":%llu,\"applyAvailable\":%s,\"reason\":\"%s\"}\n",
               id,binding,(unsigned long long)s.filesystem_bytes,(unsigned long long)target,(unsigned long long)s.provider_bytes,
               (unsigned long long)minimum_target(&s),(unsigned long long)s.available_bytes,
               why ? "false":"true",why ? why:"");
        return 1;
    }
    if (why || strcmp(id,argv[4])) { fprintf(stderr,"%s\n",why ? why:"The reviewed HFS plan is stale."); return 0; }
    if (!worker) {
        if (!spawn_worker(argv[0],env,argv[3],argv[4],mount,dir,apply)) return 0;
        return !apply || (read_head(dir,&head) && head.version && !strcmp(head.id,id) && status(mount,dir,&head));
    }
    if (!reserve_legacy(dir,legacy,id)) return 0;
    struct operation op = {.version=2,.phase=READY,.before=s.filesystem_bytes,.observed=s.filesystem_bytes,
                           .target=target,.step=s.filesystem_bytes,.started=(uint64_t)time(NULL)};
    memcpy(op.id,id,ID_SIZE); memcpy(op.binding,binding,ID_SIZE);
    return save_head(dir,&op) && resize_steps(mount,dir,&op);
}

int operation_command(int argc, char **argv, char **env, int mount, int dir, const char *legacy,
                      const char *state, int active, int ack) {
    if (argc < 3) return 0;
    const char *action = argv[2];
    int lock = -1;
    if (!strcmp(action,"_worker") && setsid() < 0) return 0;
    if (!strcmp(action,"_worker") || !strcmp(action,"verify") || !strcmp(action,"result") || !strcmp(action,"done")) {
        lock = lease(dir);
        if (lock < 0) return 0;
    }
    int result = handle(argc,argv,env,mount,dir,legacy,state,active,ack);
    if (lock >= 0) close(lock);
    return result;
}
