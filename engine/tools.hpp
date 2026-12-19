#pragma once

#include <cstddef>
#include <cstdint>
#include <optional>
#include <string>
#include <vector>

namespace worldline {

constexpr std::size_t max_frame = 65536;
std::vector<std::string> list_entries();
// Read the limit from policy.json. If replacing, return the previous value.
std::int64_t attempt_limit(std::optional<int> replacement = std::nullopt);

}  // namespace worldline
