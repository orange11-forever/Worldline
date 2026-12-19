#include "linux_policy.hpp"

#include <cerrno>
#include <climits>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <linux/capability.h>
#include <linux/openat2.h>
#include <sched.h>
#include <seccomp.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

namespace worldline::isolation {

[[noreturn]] void fail(const char* stage, Fault fault, int number) {
    Report report{fault, number, {}};
    std::snprintf(report.stage, sizeof(report.stage), "%s", stage);
    if (write(report_fd, &report, sizeof(report)) != sizeof(report)) _exit(125);
    _exit(1);
}

namespace {

void check(long result, const char* stage) {
    if (result < 0) fail(stage, Fault::setup, errno);
}

void mapping(const char* path, const std::string& value) {
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    check(fd, path);
    if (write(fd, value.data(), value.size()) != static_cast<ssize_t>(value.size())) fail(path);
    check(close(fd), path);
}

void directory(const char* path) {
    check(mkdir(path, 0755), path);
}

void bind(const char* from, const char* to, unsigned long flags) {
    check(mount(from, to, nullptr, MS_BIND, nullptr), from);
    check(mount(nullptr, to, nullptr, MS_REMOUNT | MS_BIND | MS_NOSUID | MS_NODEV | flags, nullptr), to);
}

void filesystem() {
    // Overmount /tmp only in this private namespace. The original cwd stays
    // pinned even when the host staged the branch under /tmp.
    check(mount(nullptr, "/", nullptr, MS_REC | MS_PRIVATE, nullptr), "private mounts");
    check(mount("tmpfs", "/tmp", "tmpfs", MS_NODEV | MS_NOSUID | MS_NOEXEC,
                "size=1m,mode=0755"), "root tmpfs");
    directory("/tmp/work");
    bind(".", "/tmp/work", MS_NOEXEC);

    // Read-only Debian/Ubuntu runtime. Never bind /usr, /etc or /proc.
    char python[PATH_MAX];
    if (!realpath("/usr/bin/python3", python)) fail("system Python");
    std::string executable(python);
    const std::string prefix = "/usr/bin/python3.";
    if (executable.compare(0, prefix.size(), prefix) != 0 ||
        executable.find_first_not_of("0123456789", prefix.size()) != std::string::npos) {
        fail("unsupported system Python path");
    }
    auto library = "/usr/lib/" + executable.substr(std::strlen("/usr/bin/"));
    auto target = "/tmp" + library;
    directory("/tmp/usr");
    directory("/tmp/usr/bin");
    directory("/tmp/usr/lib");
    directory("/tmp/usr/lib/x86_64-linux-gnu");
    directory(target.c_str());
    directory("/tmp/lib64");
    int file = open("/tmp/usr/bin/python3", O_CREAT | O_EXCL | O_WRONLY, 0555);
    check(file, "interpreter mount point");
    close(file);
    bind(python, "/tmp/usr/bin/python3", MS_RDONLY);
    bind(library.c_str(), target.c_str(), MS_RDONLY);
    bind("/usr/lib/x86_64-linux-gnu", "/tmp/usr/lib/x86_64-linux-gnu", MS_RDONLY);
    check(symlink("usr/lib", "/tmp/lib"), "library path");
    check(symlink("/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2",
                  "/tmp/lib64/ld-linux-x86-64.so.2"), "loader path");
    check(mount(nullptr, "/tmp", nullptr, MS_REMOUNT | MS_NOSUID | MS_NODEV | MS_NOEXEC | MS_RDONLY,
                nullptr), "read-only root");
    check(chdir("/tmp"), "enter root");
    check(syscall(SYS_pivot_root, ".", "."), "pivot_root");
    check(umount2(".", MNT_DETACH), "detach host root");
    check(chdir("/work"), "enter workspace");
}

void limit(int resource, rlim_t value) {
    rlimit limits{value, value};
    check(setrlimit(resource, &limits), "setrlimit");
}

void restrict_worker(bool probe) {
    check(prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "no_new_privs");
    __user_cap_header_struct header{_LINUX_CAPABILITY_VERSION_3, 0};
    __user_cap_data_struct caps[2]{};
    check(syscall(SYS_capset, &header, caps), "drop capabilities");
    if (getuid() == 0 || geteuid() == 0) fail("non-root uid required");

    limit(RLIMIT_CORE, 0);
    limit(RLIMIT_CPU, 2);
    limit(RLIMIT_AS, 128 * 1024 * 1024);
    limit(RLIMIT_FSIZE, 8 * 1024 * 1024);
    limit(RLIMIT_NOFILE, 64);
    limit(RLIMIT_NPROC, 8);
    if (probe) {
        // Require real enforcement in this user namespace before accepting
        // project code, including on hosts where NPROC can be ineffective.
        rlimit one{1, 8};
        check(setrlimit(RLIMIT_NPROC, &one), "probe process limit");
        pid_t child = fork();
        if (child == 0) _exit(0);
        if (child > 0 || errno != EAGAIN) fail("process limit unenforced");
        limit(RLIMIT_NPROC, 8);
    }
}

void filter_syscalls() {
    auto filter = seccomp_init(SCMP_ACT_ERRNO(EPERM));
    if (!filter) fail("initialize seccomp");
    // Default deny includes sockets, namespaces, mount, ptrace, kernel IPC,
    // devices, privilege changes and reconfiguration of the sandbox itself.
    for (int nr : {
        SCMP_SYS(read), SCMP_SYS(write), SCMP_SYS(readv), SCMP_SYS(writev),
        SCMP_SYS(pread64), SCMP_SYS(pwrite64), SCMP_SYS(lseek), SCMP_SYS(close),
        SCMP_SYS(close_range), SCMP_SYS(fstat), SCMP_SYS(newfstatat), SCMP_SYS(statx),
        SCMP_SYS(stat), SCMP_SYS(lstat), SCMP_SYS(openat), SCMP_SYS(openat2),
        SCMP_SYS(access), SCMP_SYS(faccessat), SCMP_SYS(faccessat2), SCMP_SYS(getdents64),
        SCMP_SYS(getcwd), SCMP_SYS(chdir), SCMP_SYS(fchdir), SCMP_SYS(readlink),
        SCMP_SYS(readlinkat), SCMP_SYS(mkdir), SCMP_SYS(mkdirat), SCMP_SYS(rmdir),
        SCMP_SYS(rename), SCMP_SYS(renameat), SCMP_SYS(renameat2), SCMP_SYS(unlink),
        SCMP_SYS(unlinkat), SCMP_SYS(truncate), SCMP_SYS(ftruncate), SCMP_SYS(flock),
        SCMP_SYS(fsync), SCMP_SYS(fdatasync), SCMP_SYS(dup), SCMP_SYS(dup2),
        SCMP_SYS(dup3), SCMP_SYS(pipe), SCMP_SYS(pipe2), SCMP_SYS(umask),
        SCMP_SYS(mmap), SCMP_SYS(mprotect), SCMP_SYS(munmap), SCMP_SYS(mremap),
        SCMP_SYS(brk), SCMP_SYS(madvise), SCMP_SYS(arch_prctl), SCMP_SYS(futex),
        SCMP_SYS(set_tid_address), SCMP_SYS(set_robust_list), SCMP_SYS(rseq),
        SCMP_SYS(getrandom), SCMP_SYS(clock_gettime), SCMP_SYS(clock_nanosleep),
        SCMP_SYS(nanosleep), SCMP_SYS(gettimeofday), SCMP_SYS(times), SCMP_SYS(getrusage),
        SCMP_SYS(rt_sigaction), SCMP_SYS(rt_sigprocmask), SCMP_SYS(rt_sigreturn),
        SCMP_SYS(sigaltstack), SCMP_SYS(getpid), SCMP_SYS(getppid), SCMP_SYS(gettid),
        SCMP_SYS(getuid), SCMP_SYS(geteuid), SCMP_SYS(getgid), SCMP_SYS(getegid),
        SCMP_SYS(getgroups), SCMP_SYS(getpgrp), SCMP_SYS(getpgid), SCMP_SYS(setsid),
        SCMP_SYS(sched_yield), SCMP_SYS(sched_getaffinity), SCMP_SYS(poll),
        SCMP_SYS(ppoll), SCMP_SYS(select), SCMP_SYS(pselect6), SCMP_SYS(epoll_create1),
        SCMP_SYS(epoll_ctl), SCMP_SYS(epoll_wait), SCMP_SYS(epoll_pwait),
        SCMP_SYS(fork), SCMP_SYS(vfork), SCMP_SYS(wait4), SCMP_SYS(waitid),
        SCMP_SYS(execve), SCMP_SYS(exit), SCMP_SYS(exit_group)
    }) {
        check(seccomp_rule_add(filter, SCMP_ACT_ALLOW, nr, 0), "syscall allowlist");
    }
    for (int op : {F_GETFD, F_SETFD, F_GETFL, F_SETFL, F_DUPFD, F_DUPFD_CLOEXEC}) {
        check(seccomp_rule_add(filter, SCMP_ACT_ALLOW, SCMP_SYS(fcntl), 1,
                               SCMP_A1(SCMP_CMP_EQ, static_cast<unsigned>(op))), "fcntl rules");
    }
    check(seccomp_rule_add(filter, SCMP_ACT_ALLOW, SCMP_SYS(prlimit64), 2,
                           SCMP_A0(SCMP_CMP_EQ, 0), SCMP_A2(SCMP_CMP_EQ, 0)), "read limits");
    // Only fork-style clone. Never accept user-controlled clone3 structures.
    constexpr uint64_t fork_flags = CLONE_CHILD_CLEARTID | CLONE_CHILD_SETTID;
    check(seccomp_rule_add(filter, SCMP_ACT_ALLOW, SCMP_SYS(clone), 1,
                           SCMP_A0(SCMP_CMP_MASKED_EQ, ~fork_flags, SIGCHLD)), "fork rules");
    check(seccomp_rule_add(filter, SCMP_ACT_ERRNO(ENOSYS), SCMP_SYS(clone3), 0), "clone3 rule");
    check(seccomp_load(filter), "load seccomp");
    seccomp_release(filter);
}

int open_file(const char* path, bool edit) {
    open_how how{};
    how.flags = O_CLOEXEC | O_NONBLOCK | (edit ? O_WRONLY | O_CREAT : O_RDONLY);
    how.mode = edit ? 0600 : 0;
    how.resolve = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV;
    return static_cast<int>(syscall(SYS_openat2, AT_FDCWD, path, &how, sizeof(how)));
}

void write_all(int fd, const char* bytes, std::size_t size) {
    while (size) {
        auto written = write(fd, bytes, size);
        if (written <= 0) fail("cannot write file", Fault::file);
        bytes += written;
        size -= written;
    }
}

void file_tool(const Command& command) {
    bool edit = command.action == Action::edit;
    int fd = open_file(command.path.c_str(), edit);
    if (fd < 0) {
        if (errno == ENOENT) fail("file or parent not found", Fault::file);
        fail("file path rejected", Fault::denied);
    }
    struct stat st{};
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_nlink != 1) {
        fail("expected a single-link regular file", Fault::denied);
    }
    if (edit) {
        // Validate the opened inode before truncation. A failed edit discards
        // the host's entire staging directory.
        if (ftruncate(fd, 0)) fail("cannot truncate file", Fault::file);
        write_all(fd, command.content.data(), command.content.size());
    } else {
        if (st.st_size < 0 || st.st_size > static_cast<off_t>(max_text)) {
            fail("file exceeds 8192 bytes", Fault::file);
        }
        char bytes[max_text];
        auto count = read(fd, bytes, sizeof(bytes));
        if (count != st.st_size) fail("cannot read file", Fault::file);
        write_all(STDOUT_FILENO, bytes, count);
    }
    if (close(fd)) fail("cannot close file", Fault::file);
}

[[noreturn]] void worker(const Command& command) {
    const bool probe = command.action == Action::probe;
    restrict_worker(probe);
    filter_syscalls();
    if (command.action == Action::read || command.action == Action::edit) {
        file_tool(command);
        _exit(0);
    }

    const char* python = "/usr/bin/python3";
    const char* env[] = {"LANG=C.UTF-8", "PATH=/usr/bin", "HOME=/work", "TMPDIR=/work", nullptr};
    if (probe) {
        int fd = open_file(".", false);
        check(fd, "openat2");
        close(fd);
        // No project imports during the handshake.
        const char* args[] = {
            python, "-I", "-B", "-S", "-c",
            "import sys, unittest; print('python-%d.%d.%d' % sys.version_info[:3], end='')", nullptr
        };
        execve(python, const_cast<char**>(args), const_cast<char**>(env));
    } else {
        const char* args[] = {
            python, "-I", "-B", "-S", "-c",
            "import sys, unittest; sys.path.insert(0, '/work'); unittest.main(module=None)",
            "discover", "-s", "tests", "-v", nullptr
        };
        execve(python, const_cast<char**>(args), const_cast<char**>(env));
    }
    fail("exec system Python", Fault::setup, errno);
}

}  // namespace

[[noreturn]] void supervise(const Command& command, uid_t uid, gid_t gid) {
    mapping("/proc/self/uid_map", "1000 " + std::to_string(uid) + " 1\n");
    mapping("/proc/self/setgroups", "deny\n");
    mapping("/proc/self/gid_map", "1000 " + std::to_string(gid) + " 1\n");
    umask(0077);
    check(setsid(), "detach terminal");
    filesystem();

    // Only this trusted process is PID 1. Its death also terminates detached
    // descendants. The worker cannot signal or inspect it through the filter.
    pid_t child = fork();
    check(child, "fork worker");
    if (child == 0) worker(command);
    int status;
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) fail("wait for worker");
    }
    if (WIFSIGNALED(status)) {
        int sig = WTERMSIG(status);
        bool limit = sig == SIGKILL || sig == SIGXCPU || sig == SIGXFSZ;
        fail("worker terminated by signal", limit ? Fault::limit : Fault::signal, sig);
    }
    // A setup/exec error reported by the worker always precedes this record.
    // Keep every project exit code distinct from the supervisor's own status.
    Report finished{Fault::none, WEXITSTATUS(status), {}};
    if (write(report_fd, &finished, sizeof(finished)) != sizeof(finished)) _exit(125);
    _exit(0);
}

}  // namespace worldline::isolation
