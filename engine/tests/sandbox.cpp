#include "engine.hpp"
#include "sandbox.hpp"

#include <sstream>
#include <stdexcept>
#include <string>

namespace {

// Exercise dispatch independently of this machine's namespace policy.
class Offline final : public worldline::Sandbox {
    worldline::Output run(const worldline::Command&) override {
        throw worldline::Error{"sandbox_unavailable", "no backend"};
    }
    bool cancelled() const override { return false; }
};

}  // namespace

int main() {
    std::istringstream requests(
        R"({"version":1,"session_id":"s","branch_id":"A","request_id":"1","op":"run_tool","tool":"edit_file","args":{"path":"../file","content":"x"}})" "\n"
        R"({"version":1,"session_id":"s","branch_id":"A","request_id":"2","op":"run_tool","tool":"run_tests","args":{"profile":"shell"}})" "\n"
        R"({"version":1,"session_id":"s","branch_id":"A","request_id":"3","op":"run_tool","tool":"list_entries","args":{}})" "\n"
        R"({"version":1,"session_id":"s","branch_id":"A","request_id":"4","op":"run_tool","tool":"read_file","args":{"path":"file"}})" "\n"
        R"({"version":1,"session_id":"s","branch_id":"A","request_id":"5","op":"capabilities"})" "\n");
    Offline offline;
    std::stringstream responses;
    worldline::serve("s", "A", requests, responses, &offline);
    for (auto code : {"policy_denied", "policy_denied", "unknown_tool",
                      "sandbox_unavailable", "sandbox_unavailable"}) {
        std::string line;
        if (!std::getline(responses, line) || line.find(code) == std::string::npos) {
            throw std::runtime_error(std::string("expected ") + code + ", got " + line);
        }
    }
}
