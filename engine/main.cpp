#include "engine.hpp"

#include <iostream>

int main(int argc, char* argv[]) {
    if (argc != 3 || !*argv[1] || !*argv[2]) {
        std::cerr << "usage: worldline-engine SESSION_ID BRANCH_ID\n";
        return 2;
    }
    worldline::serve(argv[1], argv[2], std::cin, std::cout);
    return std::cin.bad() || !std::cout ? 1 : 0;
}
