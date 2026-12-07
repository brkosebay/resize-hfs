// SPDX-License-Identifier: MIT
// launchd hands this process one connected local socket. Only the installed
// UIKit executable can request the fixed storage commands below.
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

#define CLIENT "/Applications/ResizeHFS.app/ResizeHFS"
#define HELPER "/usr/libexec/resize-hfs-cli"
extern int proc_pidpath(int, void *, unsigned int);

static int is_client(int fd) {
    uid_t uid;
    gid_t gid;
    pid_t pid = 0;
    socklen_t size = sizeof(pid);
    char path[4096] = {0}, installed[PATH_MAX];
    struct stat executable;
    if (getpeereid(fd, &uid, &gid) || uid != 501 ||
        getsockopt(fd, SOL_LOCAL, LOCAL_PEERPID, &pid, &size) || size != sizeof(pid) || pid <= 0 ||
        proc_pidpath(pid, path, sizeof(path)) <= 0) return 0;
    int app = open(CLIENT, O_RDONLY | O_NOFOLLOW);
    if (app < 0) return 0;
    int matches = (!strcmp(path, CLIENT) || (!fcntl(app, F_GETPATH, installed) && !strcmp(path, installed))) &&
        !fstat(app, &executable) &&
        S_ISREG(executable.st_mode) && executable.st_uid == 0 && !(executable.st_mode & 0022);
    close(app);
    return matches;
}

int main(void) {
    if (!is_client(STDIN_FILENO)) return 1;
    struct timeval timeout = {.tv_sec = 4};
    if (setsockopt(0, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) || dup2(1, 2) < 0) return 1;
    char request[100];
    size_t used = 0;
    while (used < sizeof(request)) {
        ssize_t n = read(0, request + used, sizeof(request) - used);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) return 1;
        if (!n) break;
        used += (size_t)n;
    }
    if (!used || used == sizeof(request) || request[used-1] != '\n' || memchr(request, 0, used)) return 1;
    request[used-1] = 0;
    char *args[6] = {HELPER, request};
    unsigned count = 2;
    for (char *p = request; *p; ++p) {
        if (*p != ' ') continue;
        if (count >= 5 || p[1] == 0 || p[1] == ' ') return 1;
        *p = 0;
        args[count++] = p + 1;
    }
    if (count != 2 || (strcmp(request, "identity") && strcmp(request, "inspect") &&
                       strcmp(request, "layout-headers"))) {
        if (strcmp(request,"session") || count < 3) return 1;
        const char *act = args[2];
        int has_bytes = !strcmp(act,"plan") || !strcmp(act,"start");
        int has_id = !strcmp(act,"start") || !strcmp(act,"verify") || !strcmp(act,"result") ||
                     !strcmp(act,"done") || !strcmp(act,"stop");
        if (!has_id && !has_bytes && strcmp(act,"status")) return 1;
        if (count != (unsigned)(3 + has_bytes + has_id)) return 1;
        if (has_bytes && (strlen(args[3]) > 12 || strspn(args[3],"0123456789") != strlen(args[3]))) return 1;
        const char *id = args[count-1];
        if (has_id && (strlen(id) != 64 || strspn(id,"0123456789abcdef") != 64)) return 1;
    }
    char *environment[] = {"PATH=/usr/bin:/bin", NULL};
    execve(HELPER, args, environment);
    perror("open installed HFS helper");
    return 1;
}
