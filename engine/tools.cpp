#include "tools.hpp"

#include <rapidjson/memorystream.h>
#include <rapidjson/reader.h>

#include <algorithm>
#include <charconv>
#include <cstdio>
#include <filesystem>
#include <memory>
#include <stdexcept>
#include <string_view>

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

namespace worldline {
namespace {

// SAX gives us the decoded key and the original number's byte range. Rewriting
// a parsed JSON object would change whitespace, duplicate keys and precision.
struct LimitField : rapidjson::BaseReaderHandler<rapidjson::UTF8<>, LimitField> {
    explicit LimitField(rapidjson::MemoryStream& source) : source(source) {}
    rapidjson::MemoryStream& source;
    int depth = 0;
    bool found = false;
    bool target = false;
    std::int64_t value = 0;
    std::size_t offset = 0;
    std::size_t length = 0;

    bool StartObject() { return ++depth <= 128; }
    bool StartArray() { return ++depth <= 128; }
    bool EndObject(unsigned) { --depth; return true; }
    bool EndArray(unsigned) { --depth; return true; }

    bool Key(const char* key, unsigned size, bool) {
        target = depth == 1 && std::string_view(key, size) == "max_attempts";
        if (target && found) return false;
        found |= target;
        return true;
    }

    bool RawNumber(const char* digits, unsigned size, bool) {
        if (depth != 1 || !target) return true;
        auto parsed = std::from_chars(digits, digits + size, value);
        if (parsed.ec != std::errc{} || parsed.ptr != digits + size) return false;
        offset = source.Tell() - size;
        length = size;
        return true;
    }
};

constexpr std::size_t max_policy = 1024 * 1024;

}  // namespace

std::int64_t attempt_limit(std::optional<int> replacement) {
    // Keep one descriptor from validation through writing. Partial writes only
    // affect the disposable branch, which the host discards on any error.
    int fd = open("policy.json", (replacement ? O_RDWR : O_RDONLY) | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) throw std::runtime_error("cannot open branch policy.json");
    std::unique_ptr<FILE, int (*)(FILE*)> file(fdopen(fd, replacement ? "r+" : "r"), &fclose);
    if (!file) {
        close(fd);
        throw std::runtime_error("cannot open policy.json stream");
    }
    struct stat info{};
    if (fstat(fd, &info) != 0 || !S_ISREG(info.st_mode) || info.st_nlink != 1 ||
        info.st_size < 0 || static_cast<std::size_t>(info.st_size) > max_policy) {
        throw std::runtime_error("expected a regular policy.json with one link, up to 1 MiB");
    }
    std::string text(info.st_size, '\0');
    if (fread(text.data(), 1, text.size(), file.get()) != text.size() ||
        fgetc(file.get()) != EOF || ferror(file.get())) {
        throw std::runtime_error("cannot read policy.json");
    }

    rapidjson::MemoryStream input(text.data(), text.size());
    LimitField field(input);
    rapidjson::Reader reader;
    constexpr auto flags = rapidjson::kParseNumbersAsStringsFlag | rapidjson::kParseValidateEncodingFlag;
    if (!reader.Parse<flags>(input, field) || input.Tell() != text.size() || !field.length) {
        throw std::runtime_error("policy.json requires one top-level integer max_attempts");
    }
    if (replacement) {
        text.replace(field.offset, field.length, std::to_string(*replacement));
        if (fseek(file.get(), 0, SEEK_SET) != 0 ||
            fwrite(text.data(), 1, text.size(), file.get()) != text.size() ||
            fflush(file.get()) != 0 || ftruncate(fd, text.size()) != 0 || fclose(file.release()) != 0) {
            throw std::runtime_error("cannot update policy.json");
        }
    }
    return field.value;
}

std::vector<std::string> list_entries() {
    std::vector<std::string> result;
    std::size_t size = 0;
    for (const auto& entry : std::filesystem::directory_iterator(".")) {
        std::string name = entry.path().filename().string();
        size += name.size() + 3;
        if (size > max_frame) throw std::runtime_error("directory listing exceeds frame limit");
        result.push_back(std::move(name));
    }
    std::sort(result.begin(), result.end());
    return result;
}

}  // namespace worldline
