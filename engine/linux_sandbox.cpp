#include "linux_policy.hpp"

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <climits>
#include <csignal>
#include <fcntl.h>
#include <poll.h>
#include <sched.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>
#include <vector>

namespace worldline {
namespace {

using namespace isolation;
using Clock = std::chrono::steady_clock;
volatile sig_atomic_t interrupted = 0;

void cancel(int) {
    interrupted = 1;
}

[[noreturn]] void unavailable(const char* stage) {
    throw Error{"sandbox_unavailable", std::string(stage) + " (errno " + std::to_string(errno) + ")"};
}

struct Pipe {
    int reader;
    int writer;

    Pipe() {
        int fds[2];
        if (pipe2(fds, O_CLOEXEC)) unavailable("pipe");
        reader = fds[0];
        writer = fds[1];
    }
    Pipe(const Pipe&) = delete;
    ~Pipe() {
        close(reader);
        finish_writing();
    }
    void finish_writing() {
        if (writer != -1) close(writer);
        writer = -1;
    }
};

struct Launch {
    const Command& command;
    uid_t uid;
    gid_t gid;
    int parent;
    int out;
    int err;
    int report;
};

int init(void* argument) {
    auto& launch = *static_cast<Launch*>(argument);
    // getppid() is zero across the PID namespace boundary. A pidfd covers
    // the window before PDEATHSIG is installed, without trusting PID reuse.
    pollfd parent{launch.parent, POLLIN, 0};
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) || poll(&parent, 1, 0) != 0) return 125;
    int input = open("/dev/null", O_RDONLY | O_CLOEXEC);
    if (input < 0 || dup2(input, STDIN_FILENO) < 0 ||
        dup2(launch.out, STDOUT_FILENO) < 0 || dup2(launch.err, STDERR_FILENO) < 0 ||
        dup3(launch.report, report_fd, O_CLOEXEC) < 0) return 125;
    if (syscall(SYS_close_range, 4, UINT_MAX, 0)) fail("close inherited descriptors", Fault::setup, errno);
    supervise(launch.command, launch.uid, launch.gid);
}

// Every return/exception, including cancellation and output errors, passes
// through this owner. Keep the PID waitable until we have stopped using it.
struct Child {
    pid_t pid;
    ~Child() {
        if (pid > 0) {
            kill(pid, SIGKILL);
            while (waitpid(pid, nullptr, 0) < 0 && errno == EINTR) {}
        }
    }
};

void capture(pollfd& source, std::string& target, std::size_t limit, bool& truncated) {
    if (!source.revents) return;
    char buffer[8192];
    auto count = read(source.fd, buffer, sizeof(buffer));
    if (count < 0) {
        if (errno == EINTR) return;
        throw Error{"engine_error", "cannot read worker output"};
    }
    if (count == 0) {
        source.fd = -1;
        return;
    }
    auto size = static_cast<std::size_t>(count);
    auto remaining = limit - target.size();
    target.append(buffer, std::min(remaining, size));
    truncated |= size > remaining;
}

int worker_status(int fd) {
    Report report{};
    auto size = read(fd, &report, sizeof(report));
    if (!size) throw Error{"sandbox_unavailable", "supervisor failed before worker startup"};
    if (size != sizeof(report)) throw Error{"engine_error", "invalid supervisor report"};
    std::string message = report.stage;
    if (report.number) message += " (" + std::to_string(report.number) + ")";
    switch (report.fault) {
        case Fault::none: return report.number;
        case Fault::setup: throw Error{"sandbox_unavailable", message};
        case Fault::denied: throw Error{"policy_denied", message};
        case Fault::limit: throw Error{"resource_limit", message};
        case Fault::signal:
        case Fault::file: throw Error{"tool_error", message};
    }
    throw Error{"engine_error", "unknown supervisor report"};
}

class LinuxSandbox final : public Sandbox {
public:
    LinuxSandbox() {
        struct sigaction action{};
        action.sa_handler = cancel;
        sigemptyset(&action.sa_mask);
        pid_t parent = getppid();
        armed = !sigaction(SIGTERM, &action, nullptr) && !sigaction(SIGINT, &action, nullptr) &&
                !prctl(PR_SET_PDEATHSIG, SIGTERM) && parent == getppid();
    }

    bool cancelled() const override { return interrupted != 0; }

    Output run(const Command& command) override {
        if (!armed) throw Error{"sandbox_unavailable", "cannot arm cancellation"};
        if (cancelled()) throw Error{"cancelled", "tool cancelled"};
        auto deadline = Clock::now() + std::chrono::seconds(5);
        Pipe out, err, report;
        std::vector<char> stack(1024 * 1024);
        int parent = static_cast<int>(syscall(SYS_pidfd_open, getpid(), 0));
        if (parent < 0) unavailable("pidfd_open");
        Launch launch{command, getuid(), getgid(), parent, out.writer, err.writer, report.writer};
        constexpr int flags = CLONE_NEWUSER | CLONE_NEWPID | CLONE_NEWNS | CLONE_NEWNET |
                              CLONE_NEWIPC | CLONE_NEWUTS | SIGCHLD;
        Child child{clone(init, stack.data() + stack.size(), flags, &launch)};
        int error = errno;
        close(parent);
        if (child.pid < 0) {
            errno = error;
            unavailable("create Linux namespaces");
        }
        out.finish_writing();
        err.finish_writing();
        report.finish_writing();

        Output output;
        pollfd pipes[] = {{out.reader, POLLIN, 0}, {err.reader, POLLIN, 0}};
        auto limit = command.action == Action::read ? max_text : max_output;
        int status = 0;
        while (true) {
            if (cancelled()) throw Error{"cancelled", "tool cancelled"};
            if (Clock::now() >= deadline) throw Error{"timeout", "tool exceeded 5 seconds"};
            if (pipes[0].fd < 0 && pipes[1].fd < 0) {
                auto done = waitpid(child.pid, &status, WNOHANG);
                if (done > 0) {
                    child.pid = -1;
                    break;
                }
                if (done < 0 && errno != EINTR) throw Error{"engine_error", "waitpid failed"};
            }
            // Keep draining after truncation. One bounded read per stream per
            // iteration prevents noisy workers from starving the deadline.
            if (poll(pipes, 2, pipes[0].fd < 0 && pipes[1].fd < 0 ? 1 : 50) < 0) {
                if (errno == EINTR) continue;
                throw Error{"engine_error", "poll failed"};
            }
            capture(pipes[0], output.out, limit, output.truncated);
            capture(pipes[1], output.err, max_output, output.truncated);
        }
        if (!WIFEXITED(status)) throw Error{"engine_error", "sandbox supervisor terminated"};
        output.exit_code = worker_status(report.reader);
        if (WEXITSTATUS(status) != 0) throw Error{"engine_error", "sandbox supervisor failed"};
        if (command.action != Action::unittest && output.exit_code != 0) {
            throw Error{"sandbox_unavailable", "sandbox startup or runtime probe failed"};
        }
        return output;
    }

private:
    bool armed;
};

}  // namespace

Sandbox& linux_sandbox() {
    static LinuxSandbox instance;
    return instance;
}

}  // namespace worldline
