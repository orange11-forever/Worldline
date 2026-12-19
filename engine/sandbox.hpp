#pragma once

#include <cstddef>
#include <string>
#include <string_view>

namespace worldline {

struct Error {
    const char* code;
    std::string message;
};

// Only validated, registered actions cross this boundary. No host paths,
// environment variables, commands or policy overrides come from a request.
enum class Action { probe, read, edit, unittest };

struct Command {
    Action action;
    std::string path{};
    std::string content{};
};

struct Output {
    int exit_code = 0;
    std::string out;
    std::string err;
    bool truncated = false;
};

constexpr std::size_t max_text = 8192;
constexpr std::size_t max_output = 4096;

class Sandbox {
public:
    virtual ~Sandbox() = default;
    // Return only after the complete process tree has been reaped.
    virtual Output run(const Command& command) = 0;
    virtual bool cancelled() const = 0;
};

Sandbox& linux_sandbox();

}  // namespace worldline
