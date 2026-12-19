#pragma once

#include "sandbox.hpp"

#include <sys/types.h>

namespace worldline::isolation {

// A private, close-on-exec pipe separates trusted status from project output.
constexpr int report_fd = 3;
enum class Fault { none, setup, denied, file, limit, signal };

struct Report {
    Fault fault;
    int number;
    char stage[96];
};

[[noreturn]] void fail(const char* stage, Fault fault = Fault::setup, int number = 0);
[[noreturn]] void supervise(const Command& command, uid_t uid, gid_t gid);

}  // namespace worldline::isolation
