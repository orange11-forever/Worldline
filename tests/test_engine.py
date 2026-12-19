"""运行本机构建的 C++ 引擎，覆盖协议和真实 CLI 的分支发布边界。"""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from worldline import session


ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "build/engine/worldline-engine"
EXAMPLES = ROOT / "protocol/v1"


def request(request_id, tool, args, **fields):
    return {
        "version": 1, "request_id": request_id, "session_id": "s1", "branch_id": "B",
        "op": "run_tool", "tool": tool, "args": args, **fields,
    }


@unittest.skipUnless(ENGINE.is_file(), "请先按 README 构建 C++ 引擎，以运行跨进程测试")
class EngineTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.workspace = self.base / "工作目录 with spaces"
        self.workspace.mkdir()
        self.run = self.base / "session"
        self.policy = self.workspace / "policy.json"
        self.original = (
            b'{\r\n "nested":{"max_attempts":8}, "max_\\u0061ttempts"  :  1,'
            b' "amount":1700000000.123456789, "name":"old", "name":"current"}\r\n'
        )
        self.policy.write_bytes(self.original)

    def exchange(self, *messages, tail=b""):
        lines = [m if isinstance(m, bytes) else json.dumps(m).encode() for m in messages]
        result = subprocess.run(
            [ENGINE, "s1", "B"], cwd=self.workspace, timeout=5, capture_output=True,
            input=b"".join(line + b"\n" for line in lines) + tail,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = [json.loads(line.decode("utf-8")) for line in result.stdout.splitlines()]
        self.assertEqual(len(replies), len(messages), result.stdout[:500])
        return replies

    def cli(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "worldline", args[0], self.run, *args[1:]],
            cwd=ROOT, timeout=10, capture_output=True, text=True,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", result.stderr)
        return result

    def test_protocol_examples_edit_only_the_top_level_integer(self):
        def load_lines(name):
            return [json.loads(line) for line in (EXAMPLES / name).read_bytes().splitlines()]

        self.assertEqual(self.exchange(*load_lines("requests.jsonl")), load_lines("responses.jsonl"))
        self.assertEqual(self.policy.read_bytes(), self.original.replace(b":  1,", b":  2,"))

    def test_duplicate_id_cannot_repeat_an_edit_or_change_its_arguments(self):
        edit = request("edit", "set_max_attempts", {"limit": 3})
        change = request("change", "set_max_attempts", {"limit": 2})
        first, second, replay, conflict = self.exchange(
            edit, change, dict(reversed(list(edit.items()))), dict(change, request_id="edit"),
        )
        self.assertEqual(first["result"], {"before": 1, "after": 3})
        self.assertEqual(second["result"], {"before": 3, "after": 2})
        self.assertEqual(replay, first)
        self.assertEqual(conflict["error"]["code"], "request_conflict")
        self.assertEqual(self.policy.read_bytes(), self.original.replace(b":  1,", b":  2,"))

    def test_rejections_are_correlated_and_never_write_the_file(self):
        cases = [
            ({"version": 42}, "unsupported_version"),
            ({"session_id": "other"}, "wrong_binding"),
            ({"branch_id": "A"}, "wrong_binding"),
            ({"op": "apply"}, "unknown_op"),
            ({"tool": "shell"}, "unknown_tool"),
            ({"args": {"limit": True}}, "invalid_arguments"),
            ({"args": {"limit": 2.0}}, "invalid_arguments"),
            ({"args": {"limit": 0}}, "invalid_arguments"),
            ({"args": {"limit": 3, "path": "../other"}}, "invalid_arguments"),
            ({"tool": "replay_request", "args": {"responses": ["ok", "other"]}}, "invalid_arguments"),
        ]
        messages = [request(str(i), "set_max_attempts", {"limit": 2}) | changes
                    for i, (changes, _) in enumerate(cases)]
        for sent, reply, (_, code) in zip(messages, self.exchange(*messages), cases):
            with self.subTest(code=code, request=sent):
                for key in ("request_id", "session_id", "branch_id"):
                    self.assertEqual(reply[key], sent[key])
                self.assertEqual(reply["status"], "error")
                self.assertEqual(reply["error"]["code"], code)
        self.assertEqual(self.policy.read_bytes(), self.original)

    def test_malformed_oversized_and_truncated_frames_never_execute(self):
        edit = json.dumps(request("edit", "set_max_attempts", {"limit": 3})).encode()
        replies = self.exchange(
            b"{", b"null", edit + b"\0", edit[:-1] + b',"op":"run_tool"}',
            b" " * 65536 + edit, request("list", "list_entries", {}), tail=edit,
        )
        self.assertTrue(all(r["status"] == "error" for r in replies[:-1]))
        self.assertEqual(replies[-1]["result"], {"entries": ["policy.json"]})
        self.assertEqual(self.policy.read_bytes(), self.original)

    def test_invalid_identifiers_never_reach_a_tool_or_break_response_encoding(self):
        for request_id in ("", "x" * 256, "bad\nid", "\udc80"):
            with self.subTest(request_id=request_id):
                reply, = self.exchange(request(request_id, "set_max_attempts", {"limit": 3}))
                self.assertEqual(reply["status"], "error")
                self.assertEqual(reply["error"]["code"], "invalid_request")
                self.assertEqual(self.policy.read_bytes(), self.original)

    def test_request_limit_does_not_evict_old_results(self):
        edit = request("first", "set_max_attempts", {"limit": 3})
        listings = [request(str(i), "list_entries", {}) for i in range(31)]
        extra = request("extra", "set_max_attempts", {"limit": 2})
        replies = self.exchange(edit, *listings, extra, edit)
        self.assertEqual(replies[-3]["result"], {"entries": ["policy.json"]})
        self.assertEqual(replies[-2]["error"]["code"], "request_limit")
        self.assertEqual(replies[-1], replies[0])
        self.assertEqual(self.policy.read_bytes(), self.original.replace(b":  1,", b":  3,"))

    def test_listing_preserves_unicode_and_rejects_non_utf8_bytes(self):
        (self.workspace / "草案").mkdir()
        (self.workspace / 'a"b').symlink_to("missing")
        listing = request("files", "list_entries", {})
        result, = self.exchange(listing)
        self.assertEqual(result["result"]["entries"], ['a"b', "policy.json", "草案"])
        (self.workspace / "\udcff").touch()
        failure, = self.exchange(listing)
        self.assertEqual(failure["error"]["code"], "tool_error")

    def test_invalid_files_and_external_links_are_rejected(self):
        edit = request("edit", "set_max_attempts", {"limit": 2})
        for contents in (
            b'{"max_attempts":1,"max_\\u0061ttempts":3}', b'{"max_attempts":"1"}',
            b'{"max_attempts":1.0}', b'{"max_attempts":true}', b'{"max_attempts":1}x',
            b'{"inner":{"max_attempts":3}}', b'{"max_attempts": 1}\x00',
        ):
            with self.subTest(contents=contents):
                self.policy.write_bytes(contents)
                self.assertEqual(self.exchange(edit)[0]["error"]["code"], "tool_error")
                self.assertEqual(self.policy.read_bytes(), contents)
        outside = self.base / "outside"
        outside.write_bytes(self.original)
        for link in (self.policy.symlink_to, self.policy.hardlink_to):
            self.policy.unlink()
            link(outside)
            self.assertEqual(self.exchange(edit)[0]["error"]["code"], "tool_error")
            self.assertEqual(outside.read_bytes(), self.original)

    def test_demo_binds_history_to_each_branch_and_requires_selection(self):
        output = self.cli("demo", "--engine", "cpp").stdout
        self.assertIn("通过", output)
        self.assertIn("2 次尝试均超时", output)
        original = self.run / "workspace/policy.json"
        self.assertEqual(session.read_json(original), {"max_attempts": 1})
        ids = set()
        sessions = set()
        for name, limit, passed in (("A", 3, True), ("B", 2, False)):
            state = session.branch_state(self.run, name)
            self.assertIs(state["result"]["passed"], passed)
            inherited, edit, replay = state["tool_calls"]
            self.assertEqual(inherited["tool"], "read_policy")
            self.assertEqual(edit["result"], {"before": 1, "after": limit})
            self.assertEqual(replay["result"]["observed"], ["timeout", "timeout", "ok"][:limit])
            for call in (edit, replay):
                self.assertEqual(call["branch_id"], name)
                self.assertEqual(call["status"], "completed")
                ids.add(call["request_id"])
                sessions.add(call["session_id"])
        self.assertEqual(len(ids), 4)
        self.assertEqual(len(sessions), 1)
        self.cli("apply", "B")
        self.assertEqual(session.read_json(original), {"max_attempts": 2})

    def test_forks_inherit_history_and_use_frozen_responses(self):
        state = self.base / "state.json"
        session.write_json(state, {"task": {"responses": ["ok", "timeout"]}, "step": "go", "tool_calls": []})
        self.cli("checkpoint", "--workspace", self.workspace, "--id", "root", "--state", state)
        self.cli("fork", "root", "尝试", "--plan", "B", "--engine", "cpp")
        parent = session.branch_state(self.run, "尝试")["tool_calls"]
        self.assertEqual(parent[1]["result"]["observed"], ["ok"])
        self.assertEqual(parent[1]["branch_id"], "尝试")
        self.cli("checkpoint", "--from-branch", "尝试", "--id", "next")
        self.cli("fork", "next", "check", "--engine", "cpp")
        calls = session.branch_state(self.run, "check")["tool_calls"]
        self.assertEqual(calls[:-1], parent)
        self.assertEqual(calls[-1]["result"], {"entries": ["policy.json"]})
        self.assertEqual(calls[-1]["branch_id"], "check")
        self.assertEqual(calls[-1]["session_id"], parent[0]["session_id"])
        self.policy.write_bytes(b"local edit")
        self.assertIn("冲突", self.cli("apply", "check", success=False).stderr)
        self.assertEqual(self.policy.read_bytes(), b"local edit")

    def test_engine_failure_does_not_publish_or_fall_back(self):
        self.policy.unlink()
        self.policy.symlink_to("../missing")
        self.cli("checkpoint", "--workspace", self.workspace, "--id", "root")
        failed = self.cli("fork", "root", "bad", "--plan", "A", "--engine", "cpp", success=False)
        self.assertIn("tool_error", failed.stderr)
        self.assertEqual(session.branch_names(self.run), [])
        self.assertTrue(self.policy.is_symlink())
