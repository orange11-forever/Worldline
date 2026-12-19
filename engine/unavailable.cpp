#include "sandbox.hpp"

namespace worldline {

Sandbox& linux_sandbox() {
    static class Unavailable final : public Sandbox {
        Output run(const Command&) override {
            throw Error{"sandbox_unavailable", "rebuild on Linux x86-64 with libseccomp-dev"};
        }
        bool cancelled() const override { return false; }
    } backend;
    return backend;
}

}  // namespace worldline
