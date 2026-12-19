#include "engine.hpp"
#include "sandbox.hpp"
#include "tools.hpp"

#include <rapidjson/document.h>
#include <rapidjson/memorystream.h>
#include <rapidjson/stringbuffer.h>
#include <rapidjson/writer.h>

#include <istream>
#include <limits>
#include <map>
#include <ostream>
#include <stdexcept>
#include <utility>

namespace worldline {
namespace {

using rapidjson::Document;
using rapidjson::Value;
using Allocator = Document::AllocatorType;
using rapidjson::kArrayType;
using rapidjson::kObjectType;

std::string encode(const Value& value) {
    rapidjson::StringBuffer buffer;
    rapidjson::Writer<rapidjson::StringBuffer> writer(buffer);
    value.Accept(writer);
    return {buffer.GetString(), buffer.GetSize()};
}

std::string_view string_field(const Value& obj, const char* name) {
    if (!obj.IsObject() || !obj.HasMember(name) || !obj[name].IsString()) return {};
    const auto& value = obj[name];
    return {value.GetString(), value.GetStringLength()};
}

Value text(std::string_view s, Allocator& alloc) {
    return Value(s.data(), s.size(), alloc);
}

bool valid_utf8(std::string_view input) {
    rapidjson::MemoryStream bytes(input.data(), input.size());
    while (bytes.Tell() < input.size()) {
        unsigned codepoint;
        if (!rapidjson::UTF8<>::Decode(bytes, &codepoint)) return false;
    }
    return true;
}

bool valid_id(std::string_view id) {
    // An escaped lone surrogate can decode to invalid UTF-8 in RapidJSON 1.1.
    if (id.empty() || id.size() > 255 || !valid_utf8(id)) return false;
    for (unsigned char byte : id) {
        if (byte < 0x20 || byte == 0x7f) return false;
    }
    return true;
}

Document envelope(const Value& request) {
    Document reply(kObjectType);
    auto& alloc = reply.GetAllocator();
    reply.AddMember("version", 1, alloc);
    for (const auto* key : {"request_id", "session_id", "branch_id"}) {
        auto id = string_field(request, key);
        if (valid_id(id)) {
            reply.AddMember(rapidjson::StringRef(key), text(id, alloc), alloc);
        }
    }
    return reply;
}

std::string failure(const Value& request, Error error) {
    auto reply = envelope(request);
    auto& alloc = reply.GetAllocator();
    Value details(kObjectType);
    details.AddMember("code", text(error.code, alloc), alloc);
    details.AddMember("message", text(error.message, alloc), alloc);
    reply.AddMember("status", "error", alloc);
    reply.AddMember("error", details, alloc);
    return encode(reply);
}

// Exact member counts plus required fields reject extra or duplicate keys.
// Only these shallow, typed documents can reach the cache or a tool.
void validate(const Value& request, std::string_view session, std::string_view branch, bool isolated) {
    const Error invalid{"invalid_request", "invalid protocol envelope"};
    const Error bad_args{"invalid_arguments", "invalid tool arguments"};
    if (!request.IsObject() || !request.HasMember("version") || !request["version"].IsInt()) {
        throw invalid;
    }
    if (request["version"].GetInt() != 1) throw Error{"unsupported_version", "expected version 1"};
    for (const auto* key : {"request_id", "session_id", "branch_id"}) {
        if (!valid_id(string_field(request, key))) throw invalid;
    }
    if (string_field(request, "session_id") != session || string_field(request, "branch_id") != branch) {
        throw Error{"wrong_binding", "session or branch does not match this engine"};
    }
    const auto op = string_field(request, "op");
    if (op.empty()) throw invalid;
    if (op == "capabilities") {
        if (request.MemberCount() != 5) throw invalid;
        return;
    }
    if (op != "run_tool") throw Error{"unknown_op", "unknown operation"};
    const auto tool = string_field(request, "tool");
    if (request.MemberCount() != 7 || tool.empty() || !request.HasMember("args")) throw invalid;
    const auto& args = request["args"];
    if (!args.IsObject()) throw bad_args;
    if (isolated) return;  // Validated against the isolated tool registry below.
    if (tool == "list_entries") {
        if (!args.ObjectEmpty()) throw bad_args;
    } else if (tool == "set_max_attempts") {
        if (args.MemberCount() != 1 || !args.HasMember("limit") || !args["limit"].IsInt() ||
            (args["limit"] != 2 && args["limit"] != 3)) throw bad_args;
    } else if (tool == "replay_request") {
        if (args.MemberCount() != 1 || !args.HasMember("responses") || !args["responses"].IsArray()) {
            throw bad_args;
        }
        for (const auto& item : args["responses"].GetArray()) {
            if (item != "timeout" && item != "ok") throw bad_args;
        }
    } else {
        throw Error{"unknown_tool", "tool not registered"};
    }
}

// Test output can contain arbitrary bytes, including a split UTF-8 code point
// at the capture limit. Never let it corrupt the JSONL transport.
std::string clean_output(std::string_view input) {
    rapidjson::MemoryStream bytes(input.data(), input.size());
    std::string result;
    while (bytes.Tell() < input.size()) {
        auto start = bytes.Tell();
        unsigned codepoint;
        if (rapidjson::UTF8<>::Decode(bytes, &codepoint)) {
            result.append(input.substr(start, bytes.Tell() - start));
        } else {
            result += "\xef\xbf\xbd";
        }
    }
    return result;
}

struct Registration {
    const char* name;
    Action action;
};

constexpr Registration registry[] = {
    {"read_file", Action::read}, {"edit_file", Action::edit}, {"run_tests", Action::unittest}
};
constexpr std::string_view test_profile = "python-unittest";

Command parse_command(const Value& request) {
    if (request["op"] == "capabilities") return {Action::probe};
    const Registration* tool = nullptr;
    for (const auto& entry : registry) {
        if (string_field(request, "tool") == entry.name) tool = &entry;
    }
    if (!tool) throw Error{"unknown_tool", "tool not registered"};
    const Error bad_args{"invalid_arguments", "invalid tool arguments"};
    const auto& args = request["args"];
    if (tool->action == Action::unittest) {
        auto profile = string_field(args, "profile");
        if (args.MemberCount() != 1 || profile.empty() || !valid_utf8(profile)) throw bad_args;
        if (profile != test_profile) throw Error{"policy_denied", "test profile not allowed"};
        return {tool->action};
    }
    const bool edit = tool->action == Action::edit;
    auto path = string_field(args, "path");
    auto content = string_field(args, "content");
    if (args.MemberCount() != (edit ? 2u : 1u) || path.empty() || !valid_utf8(path)) throw bad_args;
    if (edit && (!args.HasMember("content") || !args["content"].IsString() || !valid_utf8(content))) {
        throw bad_args;
    }
    if (content.size() > max_text || content.find('\0') != content.npos) {
        throw Error{"policy_denied", "expected UTF-8 text up to 8192 bytes"};
    }
    if (path.find('\0') != path.npos || path.find('\\') != path.npos) {
        throw Error{"policy_denied", "invalid file path"};
    }
    for (auto rest = path;;) {
        auto end = rest.find('/');
        auto part = rest.substr(0, end);
        if (part.empty() || part == "." || part == "..") {
            throw Error{"policy_denied", "expected a relative path without traversal"};
        }
        if (end == rest.npos) break;
        rest.remove_prefix(end + 1);
    }
    return {tool->action, std::string(path), std::string(content)};
}

Value isolated_tool(const Command& command, Allocator& alloc, Sandbox& sandbox, std::string_view runtime) {
    Value result(kObjectType);
    if (command.action == Action::probe) {
        Value tools(kArrayType), profiles(kArrayType);
        for (const auto& entry : registry) tools.PushBack(text(entry.name, alloc), alloc);
        profiles.PushBack(text(test_profile, alloc), alloc);
        result.AddMember("backend", "linux", alloc);
        result.AddMember("policy_version", 1, alloc);
        result.AddMember("runtime", text(runtime, alloc), alloc);
        result.AddMember("tools", tools, alloc);
        result.AddMember("test_profiles", profiles, alloc);
        return result;
    }
    auto output = sandbox.run(command);
    if (command.action == Action::unittest) {
        result.AddMember("exit_code", output.exit_code, alloc);
        result.AddMember("stdout", text(clean_output(output.out), alloc), alloc);
        result.AddMember("stderr", text(clean_output(output.err), alloc), alloc);
        result.AddMember("truncated", output.truncated, alloc);
    } else if (command.action == Action::edit) {
        result.AddMember("bytes_written", static_cast<unsigned>(command.content.size()), alloc);
    } else {
        if (output.truncated || !valid_utf8(output.out) || output.out.find('\0') != std::string::npos) {
            throw Error{"tool_error", "expected UTF-8 text up to 8192 bytes"};
        }
        result.AddMember("content", text(output.out, alloc), alloc);
    }
    return result;
}

Value execute(const Value& request, Allocator& alloc) {
    Value result(kObjectType);
    if (request["op"] == "capabilities") {
        Value tools(kArrayType);
        for (auto name : {"list_entries", "set_max_attempts", "replay_request"}) {
            tools.PushBack(text(name, alloc), alloc);
        }
        result.AddMember("tools", tools, alloc);
    } else if (request["tool"] == "list_entries") {
        Value entries(kArrayType);
        for (const auto& name : list_entries()) {
            if (!valid_utf8(name)) throw std::runtime_error("directory entry is not UTF-8");
            entries.PushBack(text(name, alloc), alloc);
        }
        result.AddMember("entries", entries, alloc);
    } else if (request["tool"] == "set_max_attempts") {
        int limit = request["args"]["limit"].GetInt();
        result.AddMember("before", attempt_limit(limit), alloc);
        result.AddMember("after", limit, alloc);
    } else {
        const auto limit = attempt_limit();
        Value observed(kArrayType);
        for (const auto& item : request["args"]["responses"].GetArray()) {
            if (observed.Size() >= limit) break;
            observed.PushBack(Value(item, alloc), alloc);
            if (item == "ok") break;
        }
        result.AddMember("observed", observed, alloc);
    }
    return result;
}

struct Cached {
    Document request;
    std::string response;
};

using Cache = std::map<std::string, Cached>;

std::string respond(std::string_view line, std::string_view session, std::string_view branch,
                    Cache& cache, Sandbox* sandbox, std::string& runtime) {
    Document request;
    constexpr auto flags = rapidjson::kParseValidateEncodingFlag | rapidjson::kParseIterativeFlag;
    if (line.find('\0') != line.npos || request.Parse<flags>(line.data(), line.size()).HasParseError()) {
        return failure(Value(), {"invalid_request", "invalid JSON"});
    }
    Command command{Action::probe};
    try {
        validate(request, session, branch, sandbox != nullptr);
        if (sandbox) command = parse_command(request);
    } catch (const Error& error) {
        return failure(request, error);
    }

    const std::string id(string_field(request, "request_id"));
    auto previous = cache.find(id);
    if (previous != cache.end()) {
        if (previous->second.request == request) return previous->second.response;
        return failure(request, {"request_conflict", "request_id already used for a different request"});
    }
    // Never evict an old response: an evicted request could execute twice.
    if (cache.size() >= 32) return failure(request, {"request_limit", "too many requests"});

    std::string response;
    try {
        auto reply = envelope(request);
        auto& alloc = reply.GetAllocator();
        reply.AddMember("status", "completed", alloc);
        if (sandbox && runtime.empty()) {
            auto probe = sandbox->run({Action::probe});
            if (probe.exit_code || probe.truncated || probe.out.empty() || !valid_utf8(probe.out)) {
                throw Error{"sandbox_unavailable", "invalid runtime probe"};
            }
            runtime = std::move(probe.out);
        }
        auto result = sandbox ? isolated_tool(command, alloc, *sandbox, runtime) : execute(request, alloc);
        reply.AddMember("result", result, alloc);
        response = encode(reply);
        if (response.size() > max_frame) throw std::runtime_error("result exceeds frame limit");
    } catch (const Error& error) {
        response = failure(request, error);
    } catch (const std::runtime_error& error) {
        response = failure(request, {"tool_error", error.what()});
    }
    cache.emplace(id, Cached{std::move(request), response});
    return response;
}

}  // namespace

void serve(std::string_view session, std::string_view branch, std::istream& in, std::ostream& out,
           Sandbox* sandbox) {
    Cache cache;
    std::string runtime;
    char line[max_frame + 1];
    while (out && !(sandbox && sandbox->cancelled())) {
        in.getline(line, sizeof(line));
        if (in.eof() || in.bad()) break;  // Never dispatch an unterminated frame.
        if (in.fail()) {
            in.clear();
            in.ignore(std::numeric_limits<std::streamsize>::max(), '\n');
            if (!in.good()) break;
            out << failure(Value(), {"frame_too_large", "request exceeds frame limit"});
        } else {
            const auto size = static_cast<std::size_t>(in.gcount() - 1);
            out << respond({line, size}, session, branch, cache, sandbox, runtime);
        }
        out << '\n' << std::flush;
    }
}

}  // namespace worldline
