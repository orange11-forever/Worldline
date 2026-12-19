#pragma once

#include <iosfwd>
#include <string_view>

namespace worldline {

class Sandbox;

// One process, one host-selected branch directory, one request cache.
void serve(std::string_view session, std::string_view branch, std::istream& in, std::ostream& out,
           Sandbox* sandbox = nullptr);

}  // namespace worldline
