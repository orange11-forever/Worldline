#include "engine.hpp"

#include <iostream>
#include <sstream>
#include <stdexcept>

int main() {
    const std::string hello =
        R"({"version":1,"request_id":"r","session_id":"s","branch_id":"A","op":"capabilities"})";
    const std::string list =
        R"({"version":1,"request_id":"r","session_id":"s","branch_id":"A","op":"run_tool","tool":"list_entries","args":{}})";

    std::istringstream stream(hello + "\n" + hello + "\n" + list + "\n" + hello);
    std::stringstream replies;
    worldline::serve("s", "A", stream, replies);
    std::string first, repeated, conflict, extra;
    std::getline(replies, first);
    std::getline(replies, repeated);
    std::getline(replies, conflict);
    if (first.find("set_max_attempts") == std::string::npos || repeated != first ||
        conflict.find("request_conflict") == std::string::npos || std::getline(replies, extra)) {
        throw std::runtime_error("unexpected capability, duplicate or EOF handling");
    }

    std::istringstream next(list + "\n");
    std::ostringstream fresh;
    worldline::serve("s", "A", next, fresh);
    if (fresh.str().find("\"entries\"") == std::string::npos) {
        throw std::runtime_error("response cache leaked into a new engine");
    }
}
