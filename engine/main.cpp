#include "engine.hpp"
#include "sandbox.hpp"

#include <iostream>

int main(int argc, char* argv[]) {
    const bool isolated = argc == 4 && std::string_view(argv[3]) == "--linux";
    if ((argc != 3 && !isolated) || !*argv[1] || !*argv[2]) {
        std::cerr << "usage: worldline-engine SESSION_ID BRANCH_ID [--linux]\n";
        return 2;
    }
    auto* backend = isolated ? &worldline::linux_sandbox() : nullptr;
    worldline::serve(argv[1], argv[2], std::cin, std::cout, backend);
    return std::cin.bad() || !std::cout ? 1 : 0;
}
