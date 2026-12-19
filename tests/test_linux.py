"""用真实 Linux 后端运行无害探针。严格验收模式禁止因缺少能力而跳过。"""

import fcntl
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap
import time
import unittest

from worldline import engine_client, session


ROOT = Path(__file__).resolve().parents[1]
ENGINE = engine_client.BINARY
REQUIRED = os.environ.get("WORLDLINE_REQUIRE_LINUX") == "1"
PROFILE = {"profile": "python-unittest"}


def request(tool, args, rid="1"):
    return {"version": 1, "session_id": "s", "branch_id": "A", "request_id": rid,
            "op": "run_tool", "tool": tool, "args": args}


HELLO = {"version": 1, "session_id": "s", "branch_id": "A", "request_id": "hello",
         "op": "capabilities"}


@unittest.skipUnless(ENGINE.is_file() or REQUIRED, "请先构建 C++ 引擎")
class LinuxTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        (self.work / "tests").mkdir()
        self.run_dir = self.root / "run"
        self.host = self.root / "host"
        self.host.write_text("private", encoding="utf-8")

    def exchange(self, *messages, timeout=10):
        result = subprocess.run(
            [ENGINE, "s", "A", "--linux"], cwd=self.work, capture_output=True, timeout=timeout,
            input=b"".join(json.dumps(m).encode() + b"\n" for m in messages),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(replies), len(messages), result.stdout[:500])
        for sent, reply in zip(messages, replies):
            for key in ("version", "request_id", "session_id", "branch_id"):
                self.assertEqual(reply[key], sent[key])
        return replies

    def require_backend(self):
        reply, = self.exchange(HELLO)
        if reply.get("error", {}).get("code") == "sandbox_unavailable" and not REQUIRED:
            self.skipTest("未验证 Linux 隔离，" + reply["error"]["message"])
        self.assertEqual(reply["status"], "completed", reply)
        return reply["result"]

    def script(self, body):
        (self.work / "tests/test_probe.py").write_text(textwrap.dedent(body), encoding="utf-8")

    def run_tests(self, body):
        self.require_backend()
        self.script(body)
        reply, = self.exchange(request("run_tests", PROFILE))
        return reply

    def test_backend_advertises_only_isolated_tools_or_fails_closed(self):
        hello, edit = self.exchange(HELLO, request("edit_file", {"path": "new", "content": "x"}))
        if hello["status"] == "error":
            self.assertFalse(REQUIRED, hello)
            for reply in (hello, edit):
                self.assertEqual(reply["error"]["code"], "sandbox_unavailable")
                self.assertTrue(reply["error"]["message"])
            self.assertFalse((self.work / "new").exists())
            return
        self.assertEqual(hello["result"]["backend"], "linux")
        self.assertCountEqual(hello["result"]["tools"], ["read_file", "edit_file", "run_tests"])
        self.assertEqual(hello["result"]["test_profiles"], ["python-unittest"])
        self.assertEqual(edit["result"], {"bytes_written": 1})
        self.assertEqual((self.work / "new").read_bytes(), b"x")

    def test_read_edit_nested_text_and_cached_edit(self):
        self.require_backend()
        path = "tests/配置.txt"
        edit = request("edit_file", {"path": path, "content": "初版\n"})
        change = request("edit_file", {"path": path, "content": "x"}, "2")
        first, second, replay, read = self.exchange(edit, change, edit, request("read_file", {"path": path}, "3"))
        self.assertEqual(first["result"], {"bytes_written": 7})
        self.assertEqual(second["result"], {"bytes_written": 1})
        self.assertEqual(replay, first)
        self.assertEqual(read["result"], {"content": "x"})
        self.assertEqual((self.work / path).read_bytes(), b"x")

    def test_missing_capability_never_starts_project_code(self):
        def restrict_descriptors():
            resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))

        self.script("open('started', 'w').close()")
        result = subprocess.run(
            [ENGINE, "s", "A", "--linux"], cwd=self.work, capture_output=True, timeout=10,
            input=json.dumps(request("run_tests", PROFILE)).encode() + b"\n",
            preexec_fn=restrict_descriptors,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["error"]["code"], "sandbox_unavailable")
        self.assertFalse((self.work / "started").exists())

    def test_setup_failure_after_handshake_is_not_a_failed_project_test(self):
        self.require_backend()
        with subprocess.Popen(
            [ENGINE, "s", "A", "--linux"], cwd=self.work,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as engine:
            engine.stdin.write(json.dumps(HELLO).encode() + b"\n")
            engine.stdin.flush()
            self.assertEqual(json.loads(engine.stdout.readline())["status"], "completed")
            resource.prlimit(engine.pid, resource.RLIMIT_NOFILE, (10, 10))
            response, _ = engine.communicate(json.dumps(request("run_tests", PROFILE)).encode() + b"\n",
                                             timeout=5)
        reply = json.loads(response)
        self.assertEqual(reply.get("error", {}).get("code"), "sandbox_unavailable", reply)

    def test_project_may_itself_exit_with_status_125(self):
        reply = self.run_tests("import os; os._exit(125)")
        self.assertEqual(reply["status"], "completed", reply)
        self.assertEqual(reply["result"]["exit_code"], 125)

    def test_text_policy_handles_invalid_bytes_and_exact_length_boundary(self):
        self.require_backend()
        (self.work / "binary").write_bytes(b"\xff")
        (self.work / "large").write_bytes(b"x" * 8193)
        data = "\x01" * 8192
        invalid, large, denied, edit, read = self.exchange(
            request("read_file", {"path": "binary"}),
            request("read_file", {"path": "large"}, "2"),
            request("edit_file", {"path": "new", "content": "x" * 8193}, "3"),
            request("edit_file", {"path": "text", "content": data}, "4"),
            request("read_file", {"path": "text"}, "5"),
        )
        self.assertEqual(invalid["error"]["code"], "tool_error")
        self.assertEqual(large["error"]["code"], "tool_error")
        self.assertEqual(denied["error"]["code"], "policy_denied")
        self.assertFalse((self.work / "new").exists())
        self.assertEqual(edit["result"]["bytes_written"], 8192)
        self.assertEqual(read["result"]["content"], data)

    def test_policy_rejects_links_traversal_and_unregistered_commands(self):
        self.require_backend()
        (self.work / "link").symlink_to(self.host)
        (self.work / "parent").symlink_to(self.root)
        (self.work / "hard").hardlink_to(self.host)
        os.mkfifo(self.work / "fifo")
        cases = [
            ("run_tests", {"profile": "shell"}, "policy_denied"),
            ("run_tests", {"profile": "python-unittest", "argv": []}, "invalid_arguments"),
            ("run_tests", {"profile": 1}, "invalid_arguments"),
            ("edit_file", {"path": "x", "content": False}, "invalid_arguments"),
            ("read_file", {"path": "x", "cwd": "/"}, "invalid_arguments"),
            ("list_entries", {}, "unknown_tool"),
            ("shell", {}, "unknown_tool"),
        ]
        for path in ("../host", str(self.host), "link", "parent/host", "hard", "fifo",
                     "tests/../file", "tests//file", "file\0suffix", "./file"):
            cases.extend([("read_file", {"path": path}, "policy_denied"),
                          ("edit_file", {"path": path, "content": "bad"}, "policy_denied")])
        replies = self.exchange(*(request(tool, args, str(i)) for i, (tool, args, _) in enumerate(cases)))
        for case, reply in zip(cases, replies):
            with self.subTest(case=case):
                self.assertEqual(reply.get("error", {}).get("code"), case[2], reply)
        self.assertEqual(self.host.read_bytes(), b"private")
        self.assertFalse((self.work / "file").exists())

    def test_tests_see_only_branch_and_readonly_runtime_without_network_or_host_fds(self):
        (self.work / "outside").symlink_to(self.host)
        sibling = self.root / "B"
        sibling.write_bytes(b"private")
        reply = self.run_tests(f"""
            import errno, os, socket, sys, unittest
            from pathlib import Path

            class Isolation(unittest.TestCase):
                def test_view(self):
                    self.assertNotEqual(os.getuid(), 0)
                    self.assertEqual(os.getcwd(), "/work")
                    self.assertFalse(os.environ.get("HOME", "").startswith("/home"))
                    self.assertEqual(os.read(0, 1), b"")
                    for fd in range(3, 64):
                        with self.assertRaises(OSError):
                            os.fstat(fd)
                    for name in ({str(self.host)!r}, {str(sibling)!r}, "../host", "outside",
                                 "/etc/passwd", "/proc/self/environ", "/sys", "/bin/sh"):
                        self.assertFalse(Path(name).exists(), name)
                    with self.assertRaises(OSError):
                        Path("/usr/lib/python-test").write_text("x")
                    with self.assertRaises(OSError):
                        Path("/other").write_text("x")
                    for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
                        with self.assertRaises(PermissionError):
                            socket.socket(family)
                    Path("ran").write_text("ok")
                    print("from tests")
        """)
        self.assertEqual(reply["status"], "completed", reply)
        result = reply["result"]
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn("from tests", result["stdout"])
        self.assertIn("test_view", result["stderr"])
        self.assertFalse(result["truncated"])
        self.assertEqual((self.work / "ran").read_bytes(), b"ok")
        self.assertEqual(self.host.read_bytes(), b"private")

    def test_test_failure_and_excess_output_are_bounded_completed_results(self):
        reply = self.run_tests("""
            import os, unittest
            class Case(unittest.TestCase):
                def test_failure(self):
                    os.write(1, b"\\xff" + b"x" * 200000)
                    self.fail("deliberate failure")
        """)
        self.assertEqual(reply["status"], "completed", reply)
        result = reply["result"]
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("deliberate failure", result["stderr"])
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["stdout"]), 4096)

    def test_memory_process_and_file_limits_are_enforced(self):
        reply = self.run_tests("""
            import os, time, unittest, errno
            class Limits(unittest.TestCase):
                def test_resources(self):
                    with self.assertRaises(MemoryError):
                        bytearray(200 * 1024 * 1024)
                    with self.assertRaises(OSError) as exc:
                        os.truncate("tests/test_probe.py", 9 * 1024 * 1024)
                    self.assertEqual(exc.exception.errno, errno.EFBIG)
                    children = []
                    for _ in range(12):
                        try:
                            pid = os.fork()
                        except BlockingIOError:
                            break
                        if not pid:
                            time.sleep(20)
                            os._exit(0)
                        children.append(pid)
                    self.assertGreater(len(children), 0)
                    self.assertLessEqual(len(children), 7)
        """)
        self.assertEqual(reply["status"], "completed", reply)
        self.assertEqual(reply["result"]["exit_code"], 0, reply)

    def test_cpu_limit_terminates_busy_test_before_wall_timeout(self):
        reply = self.run_tests("while True: pass")
        self.assertEqual(reply.get("error", {}).get("code"), "resource_limit", reply)

    def cli(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "worldline", args[0], self.run_dir, *args[1:]],
            cwd=ROOT, text=True, capture_output=True, timeout=12,
        )
        self.assertEqual(result.returncode == 0, success, (result.stdout, result.stderr))
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_cli_forks_use_frozen_files_and_record_real_test_failure(self):
        self.require_backend()
        policy = self.work / "policy.json"
        policy.write_bytes(b'{"n":1}')
        self.script("""
            import json, unittest
            from pathlib import Path
            class Case(unittest.TestCase):
                def test_value(self):
                    self.assertEqual(json.loads(Path("policy.json").read_bytes())["n"], 2)
        """)
        actions = self.root / "actions.json"
        actions.write_text(json.dumps([
            {"tool": "read_file", "args": {"path": "policy.json"}},
            {"tool": "edit_file", "args": {"path": "policy.json", "content": '{"n":2}'}},
            {"tool": "run_tests", "args": PROFILE},
        ]))
        state = self.root / "state.json"
        session.write_json(state, {"task": {}, "step": "start", "tool_calls": [], "environment": "custom"})
        self.cli("checkpoint", "--workspace", self.work, "--id", "start", "--state", state)
        self.cli("fork", "start", "A", "--engine", "linux", "--actions", actions)
        self.cli("fork", "start", "B", "--engine", "linux")
        a = session.branch_state(self.run_dir, "A")
        b = session.branch_state(self.run_dir, "B")
        self.assertEqual(a["tool_calls"][0]["result"], {"content": '{"n":1}'})
        self.assertEqual(a["environment"], "custom")
        self.cli("checkpoint", "--from-branch", "A", "--id", "next")
        branch = session.read_json(self.run_dir / "branches/A/branch.json")
        checkpoint = session.read_json(self.run_dir / "checkpoints/next/checkpoint.json")
        self.assertIn("environment", branch)
        environment = branch["environment"]
        self.assertEqual(environment["backend"], "linux")
        self.assertEqual(environment["test_profiles"], ["python-unittest"])
        self.assertEqual(environment["policy_version"], 1)
        self.assertRegex(environment["runtime"], r"^python-3\.\d+\.\d+$")
        self.assertEqual(checkpoint["environment"], environment)
        self.assertEqual([call["branch_id"] for call in a["tool_calls"]], ["A"] * 3)
        self.assertTrue(a["result"]["passed"])
        self.assertFalse(b["result"]["passed"])
        self.assertEqual(b["tool_calls"][0]["result"]["exit_code"], 1)
        self.assertIn("AssertionError", b["tool_calls"][0]["result"]["stderr"])
        self.assertIn("失败", self.cli("compare", "B").stdout)
        self.assertEqual((self.run_dir / "branches/B/files/policy.json").read_bytes(), b'{"n":1}')
        self.assertEqual(policy.read_bytes(), b'{"n":1}')
        self.cli("apply", "A")
        self.assertEqual(policy.read_bytes(), b'{"n":2}')

    def test_actions_cannot_override_the_binding_or_silently_default_to_running_tests(self):
        self.cli("checkpoint", "--workspace", self.work, "--id", "start")
        for raw in ("[]", "null", '[{"tool":"read_file","args":{},"branch_id":"B"}]',
                    '[{"tool":"run_tests","args":{"profile":"x","profile":"python-unittest"}}]'):
            with self.subTest(raw=raw):
                actions = self.root / "actions.json"
                actions.write_text(raw)
                self.cli("fork", "start", "A", "--engine", "linux", "--actions", actions, success=False)
                self.assertFalse((self.run_dir / "engine").exists())
        self.assertEqual(session.branch_names(self.run_dir), [])

    def test_sandbox_file_and_test_side_effects_form_one_reviewed_result(self):
        self.require_backend()
        (self.work / "a.txt").write_bytes(b"source")
        (self.work / "z.txt").write_bytes(b"obsolete")
        self.script("""
            import unittest
            from pathlib import Path
            class Changes(unittest.TestCase):
                def test_build(self):
                    self.assertEqual(Path("a.txt").read_bytes(), b"updated")
                    Path("output.bin").write_bytes(b"\\x00\\xff")
                    Path("z.txt").unlink()
        """)
        actions = self.root / "actions.json"
        actions.write_text(json.dumps([
            {"tool": "edit_file", "args": {"path": "a.txt", "content": "updated"}},
            {"tool": "run_tests", "args": PROFILE},
        ]))
        self.cli("checkpoint", "--workspace", self.work, "--id", "start")
        self.cli("fork", "start", "A", "--engine", "linux", "--actions", actions)
        report = self.cli("compare", "A").stdout
        for fragment in ("通过", "修改 a.txt", "新增 output.bin", "删除 z.txt"):
            self.assertIn(fragment, report)
        self.assertFalse((self.work / "output.bin").exists())
        self.assertEqual((self.work / "a.txt").read_bytes(), b"source")
        self.assertTrue((self.work / "z.txt").exists())
        self.cli("apply", "A")
        self.assertEqual((self.work / "output.bin").read_bytes(), b"\x00\xff")
        self.assertEqual((self.work / "a.txt").read_bytes(), b"updated")
        self.assertFalse((self.work / "z.txt").exists())

    def test_script_requires_explicit_backend_and_never_publishes_denied_action(self):
        self.require_backend()
        self.cli("checkpoint", "--workspace", self.work, "--id", "start")
        actions = self.root / "actions.json"
        actions.write_text(json.dumps([
            {"tool": "edit_file", "args": {"path": "changed", "content": "unpublished"}},
            {"tool": "run_tests", "args": {"profile": "other"}},
        ]))
        for engine in ("python", "cpp", "linux"):
            result = self.cli("fork", "start", "A", "--engine", engine, "--actions", actions, success=False)
            if engine == "linux":
                self.assertIn("policy_denied", result.stderr)
        self.assertEqual(session.branch_names(self.run_dir), [])
        self.assertFalse((self.work / "changed").exists())
        self.assertEqual(list(self.run_dir.glob(".worldline-*")), [])
        log, = (self.run_dir / "engine").glob("*.jsonl")
        self.assertNotIn("unpublished", log.read_text())
        self.assertEqual(json.loads(log.read_bytes().splitlines()[-1])["code"], "policy_denied")

    def sleeping_child(self, *, finish=False):
        self.script(f"""
            import fcntl, os, time, unittest
            if os.fork() == 0:
                os.setsid()
                with open("lock", "w") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    with open("ready", "w") as ready:
                        ready.write("ready")
                    time.sleep(30)
                os._exit(0)
            while not os.path.exists("ready"):
                time.sleep(.01)
            if not {finish!r}:
                time.sleep(30)
            class Ready(unittest.TestCase):
                def test_marker(self):
                    self.assertTrue(os.path.exists("ready"))
        """)

    def test_normal_exit_also_reaps_detached_children(self):
        self.require_backend()
        self.sleeping_child(finish=True)
        reply, = self.exchange(request("run_tests", PROFILE))
        self.assertEqual(reply["result"]["exit_code"], 0, reply)
        with (self.work / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_engine_death_also_releases_detached_child_lock(self):
        self.require_backend()
        self.sleeping_child()
        with subprocess.Popen(
            [ENGINE, "s", "A", "--linux"], cwd=self.work,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as engine:
            try:
                engine.stdin.write(json.dumps(request("run_tests", PROFILE)).encode() + b"\n")
                engine.stdin.flush()
                deadline = time.monotonic() + 4
                while not (self.work / "ready").exists():
                    if time.monotonic() > deadline or engine.poll() is not None:
                        self.fail("测试子进程未就绪")
                    time.sleep(.01)
                with (self.work / "lock").open() as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    engine.kill()
                    engine.wait(timeout=2)
                    deadline = time.monotonic() + 2
                    while True:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            if time.monotonic() > deadline:
                                self.fail("引擎退出后子进程仍持有锁")
                            time.sleep(.01)
            finally:
                if engine.poll() is None:
                    engine.kill()

    def test_wall_timeout_kills_the_process_tree(self):
        self.require_backend()
        self.sleeping_child()
        reply, = self.exchange(request("run_tests", PROFILE))
        self.assertEqual(reply.get("error", {}).get("code"), "timeout", reply)
        with (self.work / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_interrupting_cli_reaps_detached_child_before_discarding_staging(self):
        self.require_backend()
        self.sleeping_child()
        self.cli("checkpoint", "--workspace", self.work, "--id", "start")
        with subprocess.Popen(
            [sys.executable, "-B", "-m", "worldline", "fork", self.run_dir, "start", "A",
             "--engine", "linux"], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as host:
            try:
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline and host.poll() is None:
                    marker = next(self.run_dir.glob(".worldline-*/A/files/ready"), None)
                    if marker is not None:
                        break
                    time.sleep(.01)
                else:
                    self.fail("工具子进程未就绪")
                with (marker.parent / "lock").open() as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    host.send_signal(signal.SIGINT)
                    _, err = host.communicate(timeout=3)
                    self.assertEqual(host.returncode, 130, err)
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                if host.poll() is None:
                    host.kill()
        self.assertEqual(session.branch_names(self.run_dir), [])
        self.assertEqual(list(self.run_dir.glob(".worldline-*")), [])
        log, = (self.run_dir / "engine").glob("*.jsonl")
        self.assertEqual(json.loads(log.read_bytes().splitlines()[-1])["code"], "cancelled")
