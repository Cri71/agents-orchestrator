// Linux host observer for one validation-enabled hardened launch.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ptrace.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/wait.h>
#include <unistd.h>

static const char validator[] = "/bin/sh\0/orch-public-validation/bin/orch-validate";
static const char runner[] = "/usr/bin/python3\0-I\0-B\0/orch-public-validation/run.py";
static const unsigned long options = PTRACE_O_TRACEFORK | PTRACE_O_TRACEVFORK |
    PTRACE_O_TRACECLONE | PTRACE_O_TRACEEXEC | PTRACE_O_TRACEEXIT | PTRACE_O_EXITKILL;
static struct {
    pid_t pid;
    unsigned sequence;
    bool started;
    bool python;
    char reason[16];
    char receipt[224];
    char digest[65];
    struct stat artifact;
} processes[4096];
static unsigned sequence;
static pid_t active;

static void require(bool condition, const char *reason) {
    if (!condition) {
        fprintf(stderr, "executor observer stopped: %s (%d)\n", reason, errno);
        exit(125);
    }
}

static size_t index_for(pid_t pid) {
    size_t empty = sizeof(processes) / sizeof(processes[0]);
    for (size_t i = 0; i < sizeof(processes) / sizeof(processes[0]); i++) {
        if (processes[i].pid == pid)
            return i;
        if (processes[i].pid == 0 && empty == sizeof(processes) / sizeof(processes[0]))
            empty = i;
    }
    require(empty < sizeof(processes) / sizeof(processes[0]), "tracee capacity reached");
    processes[empty].pid = pid;
    return empty;
}

static bool same_file(const struct stat *a, const struct stat *b) {
    return a->st_dev == b->st_dev && a->st_ino == b->st_ino;
}

static bool same_artifact(const struct stat *a, const struct stat *b) {
    return same_file(a, b) && a->st_size == b->st_size && b->st_nlink == 1 &&
        a->st_mtim.tv_sec == b->st_mtim.tv_sec && a->st_mtim.tv_nsec == b->st_mtim.tv_nsec &&
        a->st_ctim.tv_sec == b->st_ctim.tv_sec && a->st_ctim.tv_nsec == b->st_ctim.tv_nsec;
}

static bool file_identity(pid_t pid, const char *leaf, const struct stat *approved, bool read_only) {
    char path[128];
    struct stat actual;
    struct statvfs mount;
    snprintf(path, sizeof(path), "/proc/%d/%s", pid, leaf);
    return stat(path, &actual) == 0 && same_file(&actual, approved) &&
        (!read_only || (statvfs(path, &mount) == 0 && (mount.f_flag & ST_RDONLY)));
}

static void check_artifact_view(pid_t pid, const char *name, const struct stat *approved) {
    char path[64];
    struct stat actual;
    snprintf(path, sizeof(path), "/proc/%d/cwd", pid);
    int cwd = open(path, O_PATH | O_DIRECTORY | O_CLOEXEC);
    require(cwd >= 0 && fstatat(cwd, name, &actual, AT_SYMLINK_NOFOLLOW) == 0 &&
        same_artifact(approved, &actual), "validator artifact identity");
    close(cwd);
}

static void digest_artifact(int workspace, const char *name, struct stat *before, char digest[65]) {
    int artifact = openat(workspace, name, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
    struct stat after, current;
    require(artifact >= 0 && fstat(artifact, before) == 0 && S_ISREG(before->st_mode) &&
        before->st_nlink == 1 && before->st_size <= 1024 * 1024, "artifact unavailable");
    int response[2];
    require(pipe2(response, O_CLOEXEC) == 0, "hash pipe");
    pid_t hash = fork();
    require(hash >= 0, "hash fork");
    if (hash == 0) {
        if (dup2(artifact, STDIN_FILENO) < 0 || dup2(response[1], STDOUT_FILENO) < 0)
            _exit(125);
        char *argv[] = {"/usr/bin/sha256sum", NULL};
        char *environment[] = {NULL};
        execve(argv[0], argv, environment);
        _exit(125);
    }
    close(response[1]);
    char line[69];
    FILE *reader = fdopen(response[0], "r");
    bool read_hash = reader != NULL && fgets(line, sizeof(line), reader) != NULL;
    if (reader)
        fclose(reader);
    else
        close(response[0]);
    int status;
    pid_t reaped;
    do {
        reaped = waitpid(hash, &status, 0);
    } while (reaped < 0 && errno == EINTR);
    require(read_hash && reaped == hash && WIFEXITED(status) && WEXITSTATUS(status) == 0, "hash failed");
    require(fstat(artifact, &after) == 0 && same_artifact(before, &after) &&
        fstatat(workspace, name, &current, AT_SYMLINK_NOFOLLOW) == 0 &&
        same_artifact(before, &current), "artifact changed during hash");
    close(artifact);
    require(strspn(line, "0123456789abcdef") == 64, "invalid hash output");
    memcpy(digest, line, 64);
    digest[64] = '\0';
}

// A loader override could execute unreviewed code even with Python -I.
static void check_loader(pid_t pid) {
    char proc[64], env[65536];
    snprintf(proc, sizeof(proc), "/proc/%d/environ", pid);
    FILE *file = fopen(proc, "r");
    require(file != NULL, "open environment");
    size_t n = fread(env, 1, sizeof(env), file);
    require(feof(file) && !ferror(file) && n < sizeof(env) && (!n || !env[n-1]), "bounded environment");
    fclose(file);
    for (size_t i = 0; i < n; i += strlen(env+i) + 1)
        require(strncmp(env+i, "LD_", 3) && strncmp(env+i, "GCONV_PATH=", 11), "loader override");
}

// The trusted parent seals this descriptor after reaping the test child.
// A marker printed by the test alone has no matching parent descriptor.
static void read_receipt(pid_t pid, char *receipt, size_t capacity) {
    char path[64];
    snprintf(path, sizeof(path), "/proc/%d/fd/198", pid);
    int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    int seals = F_SEAL_WRITE | F_SEAL_GROW | F_SEAL_SHRINK | F_SEAL_SEAL;
    require(fd >= 0 && fcntl(fd, F_GET_SEALS) == seals, "unsealed parent receipt");
    ssize_t length = read(fd, receipt, capacity);
    close(fd);
    require(length > 0 && (size_t)length < capacity &&
        strspn(receipt, "0123456789abcdef -") == (size_t)length, "invalid parent receipt");
}

int main(int argc, char **argv) {
    require(argc >= 7 && strcmp(argv[5], "--") == 0, "usage: observer WORKSPACE RUNTIME_DIR ARTIFACT LOG -- EXEC");
    int fd = open(argv[4], O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    require(fd >= 0, "open observer log");
    FILE *log = fdopen(fd, "w");
    require(log != NULL, "observer log stream");
    pid_t root = fork();
    require(root >= 0, "trace root fork");
    if (root == 0) {
        close(fd);
        if (ptrace(PTRACE_TRACEME, 0, NULL, NULL) != 0 || raise(SIGSTOP) != 0)
            _exit(125);
        execv(argv[6], &argv[6]);
        _exit(125);
    }
    int status, result = 125, root_signal = 0;
    pid_t startup;
    do {
        startup = waitpid(root, &status, 0);
    } while (startup < 0 && errno == EINTR);
    require(startup == root && WIFSTOPPED(status), "trace root startup");
    processes[index_for(root)].started = true;
    if (ptrace(PTRACE_SETOPTIONS, root, NULL, options) != 0) {
        kill(root, SIGKILL);
        require(false, "trace options");
    }
    require(fd >= 3 && (fd == 3 || close_range(3, (unsigned)fd - 1, 0) == 0) &&
        close_range((unsigned)fd + 1, UINT_MAX, 0) == 0, "close observer-side launch descriptors");
    const char *name = strrchr(argv[3], '/');
    require(name && (size_t)(name - argv[3]) == strlen(argv[1]) &&
        !strncmp(argv[3], argv[1], strlen(argv[1])) && name[1], "artifact outside workspace root");
    name++;
    int workspace = open(argv[1], O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    char script_path[PATH_MAX], runner_path[PATH_MAX];
    require(snprintf(script_path, sizeof(script_path), "%s/bin/orch-validate", argv[2]) < (int)sizeof(script_path) &&
        snprintf(runner_path, sizeof(runner_path), "%s/run.py", argv[2]) < (int)sizeof(runner_path), "runtime paths");
    struct stat project, runtime, shell, python, script, runner_file;
    require(workspace >= 0 && fstat(workspace, &project) == 0 && stat(argv[2], &runtime) == 0 &&
        stat("/bin/sh", &shell) == 0 && stat("/usr/bin/python3", &python) == 0 &&
        stat(script_path, &script) == 0 && stat(runner_path, &runner_file) == 0, "approved identities");
    require(ptrace(PTRACE_CONT, root, NULL, NULL) == 0, "trace resume");
    while (true) {
        pid_t pid = waitpid(-1, &status, __WALL);
        if (pid < 0 && errno == EINTR)
            continue;
        if (pid < 0 && errno == ECHILD)
            break;
        require(pid > 0, "trace wait");
        size_t i = index_for(pid);
        if (WIFEXITED(status) || WIFSIGNALED(status)) {
            int code = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
            if (processes[i].sequence) {
                require(processes[i].python, "incomplete validator exec chain");
                char after[65];
                struct stat artifact;
                digest_artifact(workspace, name, &artifact, after);
                require(same_artifact(&processes[i].artifact, &artifact) &&
                    !strcmp(after, processes[i].digest) && active == pid, "validation artifact drift");
                active = 0;
                // A signal to the wrapper cannot establish what happened to its child.
                if (WIFSIGNALED(status))
                    snprintf(processes[i].reason, sizeof(processes[i].reason), "wrapper_sig%d", WTERMSIG(status));
                const struct stat *bound = &processes[i].artifact;
                fprintf(log, "%u %d %d %s %s %lu %lu %lld %s\n", processes[i].sequence, pid, code,
                    after, processes[i].reason, (unsigned long)bound->st_dev, (unsigned long)bound->st_ino,
                    (long long)bound->st_ctim.tv_sec * 1000000000 + bound->st_ctim.tv_nsec,
                    processes[i].receipt);
                require(fflush(log) == 0, "write observed exit");
            }
            if (pid == root) {
                result = code;
                root_signal = WIFSIGNALED(status) ? WTERMSIG(status) : 0;
            }
            memset(&processes[i], 0, sizeof(processes[i]));
            continue;
        }
        require(WIFSTOPPED(status), "unknown trace status");
        unsigned event = (unsigned)status >> 16;
        if (event == PTRACE_EVENT_EXEC) {
            unsigned long former;
            require(ptrace(PTRACE_GETEVENTMSG, pid, NULL, &former) == 0, "read exec identity");
            if (former != (unsigned long)pid) {
                size_t old = index_for((pid_t)former);
                require(!processes[i].sequence && !processes[old].sequence, "validator thread changed identity");
                memset(&processes[old], 0, sizeof(processes[old]));
            }
            char proc[64], command[512];
            snprintf(proc, sizeof(proc), "/proc/%d/cmdline", pid);
            int file = open(proc, O_RDONLY | O_CLOEXEC);
            require(file >= 0, "open tracee arguments");
            ssize_t length = read(file, command, sizeof(command));
            close(file);
            require(length >= 0, "read tracee arguments");
            if (length == sizeof(validator) && memcmp(command, validator, sizeof(validator)) == 0) {
                require(!processes[i].sequence && sequence < 32 && file_identity(pid, "cwd", &project, false) &&
                    file_identity(pid, "exe", &shell, false) &&
                    file_identity(pid, "root/orch-public-validation", &runtime, true) &&
                    file_identity(pid, "root/orch-public-validation/bin/orch-validate", &script, true),
                    "validator identity");
                require(!active, "overlapping validations");
                active = pid;
                check_loader(pid);
                digest_artifact(workspace, name, &processes[i].artifact, processes[i].digest);
                check_artifact_view(pid, name, &processes[i].artifact);
                processes[i].sequence = ++sequence;
            } else if (processes[i].sequence) {
                require(!processes[i].python && length == sizeof(runner) &&
                    memcmp(command, runner, sizeof(runner)) == 0 &&
                    file_identity(pid, "exe", &python, false) && file_identity(pid, "cwd", &project, false) &&
                    file_identity(pid, "root/orch-public-validation", &runtime, true) &&
                    file_identity(pid, "root/orch-public-validation/run.py", &runner_file, true),
                    "runner identity");
                check_loader(pid);
                check_artifact_view(pid, name, &processes[i].artifact);
                processes[i].python = true;
            }
        } else if (event == PTRACE_EVENT_EXIT && processes[i].python) {
            check_artifact_view(pid, name, &processes[i].artifact);
            // Only a thread of this process can set its comm. Never consume
            // child stdout, candidate files or arbitrary process names.
            char proc[64], name[18];
            snprintf(proc, sizeof(proc), "/proc/%d/comm", pid);
            FILE *file = fopen(proc, "r");
            require(file && fgets(name, sizeof(name), file), "read runner termination");
            fclose(file);
            if (!strncmp(name, "orch:", 5) && name[strlen(name)-1] == '\n' &&
                strspn(name + 5, "abcdefghijklmnopqrstuvwxyz0123456789") == strlen(name + 5) - 1) {
                name[strlen(name)-1] = 0;
                strcpy(processes[i].reason, name + 5);
                read_receipt(pid, processes[i].receipt, sizeof(processes[i].receipt));
            } else {
                strcpy(processes[i].reason, "unknown");
            }
        }
        int signal = event || (!processes[i].started && WSTOPSIG(status) == SIGSTOP) ? 0 : WSTOPSIG(status);
        processes[i].started = true;
        require(ptrace(PTRACE_CONT, pid, NULL, (unsigned long)signal) == 0, "continue tracee");
    }
    require(!active, "unfinished validation");
    fprintf(log, "done %u\n", sequence);
    require(fclose(log) == 0, "close observer log");
    close(workspace);
    if (root_signal) {
        sigset_t unblocked;
        sigemptyset(&unblocked);
        sigaddset(&unblocked, root_signal);
        sigprocmask(SIG_UNBLOCK, &unblocked, NULL);
        if (root_signal != SIGKILL)
            signal(root_signal, SIG_DFL);
        raise(root_signal);
    }
    return result;
}
