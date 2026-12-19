"""故障引擎只在测试临时目录中运行。验证宿主在通信中断后的发布和回收行为。"""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import textwrap
import unittest

from worldline import demo, session


class EngineClientTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.policy = self.workspace / "policy.json"
        self.policy.write_bytes(b'{"max_attempts":1}\n')
        self.run_dir = self.root / "run"
        self.cp = session.create_checkpoint(self.run_dir, workspace=self.workspace)
        self.binary = self.root / "test-engine"
        self.pid = self.root / "pid"

    def make_engine(self, action):
        # 先完成真实的管道握手。让分支内的修改先于异常，检验宿主不会发布半成品。
        self.binary.write_text(
            f"#!{sys.executable} -I\n"
            "import json, os, sys, time\n"
            "from pathlib import Path\n"
            f"Path({str(self.pid)!r}).write_text(str(os.getpid()))\n"
            "def response(request, result):\n"
            "    fields = ('version', 'request_id', 'session_id', 'branch_id')\n"
            "    return {**{k: request[k] for k in fields}, 'status': 'completed', 'result': result}\n"
            "hello = json.loads(input())\n"
            "tools = ['list_entries', 'set_max_attempts', 'replay_request']\n"
            "print(json.dumps(response(hello, {'tools': tools})), flush=True)\n"
            "request = json.loads(input())\n"
            "Path('policy.json').write_bytes(b'partial')\n"
            "reply = response(request, {'before': 1, 'after': 3})\n"
            + textwrap.dedent(action), encoding="utf-8",
        )
        self.binary.chmod(0o700)

    def events(self):
        logs = list((self.run_dir / "engine").glob("*.jsonl"))
        self.assertEqual(len(logs), 1)
        return [json.loads(line) for line in logs[0].read_bytes().splitlines()]

    def assert_reaped(self):
        with self.assertRaises(ProcessLookupError):
            os.kill(int(self.pid.read_text()), 0)

    def failed_branch(self, code):
        with self.assertRaisesRegex(ValueError, code):
            session.run_branch(
                self.run_dir, "A", demo.PLANS["A"], checkpoint_id=self.cp, engine=self.binary,
            )
        self.assert_reaped()
        self.assertEqual(session.branch_names(self.run_dir), [])
        self.assertEqual(self.policy.read_bytes(), b'{"max_attempts":1}\n')
        self.assertEqual(list(self.run_dir.glob(".worldline-*")), [])

    def test_exit_after_an_edit_is_unknown_and_never_retried(self):
        self.make_engine("sys.exit(7)")
        self.failed_branch("engine_exited")
        events = [e for e in self.events() if e.get("tool") == "set_max_attempts"]
        self.assertEqual([e["status"] for e in events], ["started", "unknown"])
        self.assertEqual(events[1]["code"], "engine_exited")
        self.assertEqual(events[0]["request_id"], events[1]["request_id"])
        self.assertEqual(events[0]["branch_id"], "A")
        session.run_branch(self.run_dir, "A", demo.PLANS["A"], checkpoint_id=self.cp)
        self.assertEqual(session.branch_state(self.run_dir, "A")["tool_calls"][0]["result"]["before"], 1)

    def test_reply_must_have_the_expected_identity_and_shape(self):
        for change in (
            "reply['version'] = True", "reply['version'] = 2", "reply['branch_id'] = 'B'",
            "reply['session_id'] = 'other'", "reply['request_id'] = 'old'",
            "reply['result'] = {}", "reply['status'] = 'pending'",
            "reply['tool'] = 'different'", "reply['args'] = {'limit': 2}",
            "reply['result']['extra'] = 'unrequested'",
        ):
            with self.subTest(change=change):
                self.make_engine(change + "\nprint(json.dumps(reply), flush=True)")
                self.failed_branch("protocol_error")

    def test_invalid_json_and_oversized_frames_abort_the_branch(self):
        for action in (
            "print('not JSON')",
            """print(json.dumps(reply)[:-1] + ',"version":1}')""",
            "print('x' * 65537)",
        ):
            with self.subTest(action=action):
                self.make_engine(action)
                self.failed_branch("protocol_error")

    def test_clean_replies_do_not_hide_a_nonzero_engine_exit(self):
        self.make_engine("""
            print(json.dumps(reply), flush=True)
            replay = json.loads(input())
            observed = {'observed': ['timeout', 'timeout', 'ok']}
            print(json.dumps(response(replay, observed)), flush=True)
            sys.exit(7)
        """)
        self.failed_branch("engine_exited")
        last = self.events()[-1]
        self.assertEqual(last["status"], "error")
        self.assertEqual(last["code"], "engine_exited")

    def test_timeout_while_reading_a_partial_line_kills_the_engine(self):
        from worldline.engine_client import connect

        self.make_engine("print('{', end='', flush=True)\ntime.sleep(30)")
        log = self.root / "events.jsonl"
        with self.assertRaisesRegex(ValueError, "timeout"):
            with connect(self.binary, self.workspace, "s1", "A", log, timeout=0.5) as client:
                client.run_tool("set_max_attempts", {"limit": 3})
        self.assert_reaped()
        last = json.loads(log.read_bytes().splitlines()[-1])
        self.assertEqual(last["status"], "unknown")
        self.assertEqual(last["code"], "timeout")

    def test_failure_to_start_never_uses_the_python_action(self):
        with self.assertRaisesRegex(ValueError, "engine_unavailable"):
            session.run_branch(
                self.run_dir, "A", demo.PLANS["A"], checkpoint_id=self.cp, engine=self.binary,
            )
        self.assertEqual(session.branch_names(self.run_dir), [])
        self.assertEqual(self.policy.read_bytes(), b'{"max_attempts":1}\n')
        self.assertEqual(self.events()[-1]["code"], "engine_unavailable")

    def test_isolated_request_rejects_trusted_engine_before_dispatch(self):
        from worldline.engine_client import connect

        self.make_engine("sys.exit(0)")
        with self.assertRaisesRegex(ValueError, "protocol_error"):
            with connect(self.binary, self.workspace, "s", "A", self.root / "log", isolated=True):
                self.fail("可信目录引擎不可用于 Linux 工具")
        self.assert_reaped()
        self.assertEqual(self.policy.read_bytes(), b'{"max_attempts":1}\n')
