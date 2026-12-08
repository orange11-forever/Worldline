import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from worldline import demo, session


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class WorldlineDemoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(temp.name) / "session"
        self.original = self.run_dir / "workspace" / "policy.json"

    def cli(self, command, *args, expect_success=True):
        result = subprocess.run(
            [sys.executable, "-m", "worldline", command, str(self.run_dir), *args],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
        )
        if expect_success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
        return result

    def test_both_branches_restore_the_same_files_and_history(self):
        self.run_dir.mkdir()
        task = demo.seed_workspace(self.original.parent)
        session.checkpoint(self.run_dir, task)
        session.run_branch(self.run_dir, "A", demo.PLANS["A"])
        # B 应从冻结的检查点启动，即使 A 已跑完且原工作区已有新编辑。
        self.original.write_text('{"max_attempts": 7}\n', encoding="utf-8")
        session.run_branch(self.run_dir, "B", demo.PLANS["B"])

        checkpoint = self.run_dir / "checkpoint"
        before = read_json(checkpoint / "state.json")
        self.assertEqual(read_json(checkpoint / "files/policy.json"), {"max_attempts": 1})
        self.assertEqual(before["step"], "choose_plan")
        self.assertEqual(len(before["tool_calls"]), 1)
        self.assertEqual(before["tool_calls"][0]["result"], {"max_attempts": 1})
        for name, expected_limit, passed in [("A", 3, True), ("B", 2, False)]:
            with self.subTest(branch=name):
                branch = self.run_dir / "branches" / name
                self.assertEqual(read_json(branch / "files/policy.json"), {"max_attempts": expected_limit})
                after = read_json(branch / "state.json")
                self.assertEqual(after["task"], before["task"])
                self.assertEqual(after["step"], "finished")
                history, edit, replay = after["tool_calls"]
                self.assertEqual(history, before["tool_calls"][0])
                self.assertEqual(edit["result"]["before"], 1)
                self.assertEqual(edit["result"]["after"], expected_limit)
                self.assertEqual(len(replay["result"]["observed"]), expected_limit)
                self.assertEqual(after["result"]["passed"], passed)

    def test_only_explicit_selection_changes_the_original(self):
        self.cli("demo")
        baseline = (self.run_dir / "checkpoint/files/policy.json").read_bytes()
        self.assertEqual(json.loads(baseline), {"max_attempts": 1})
        self.assertEqual({p.name for p in self.original.parent.iterdir()}, {"policy.json"})
        self.assertEqual(self.original.read_bytes(), baseline)
        report = self.cli("compare").stdout
        self.assertIn('+  "max_attempts": 3', report)
        self.assertIn('+  "max_attempts": 2', report)
        self.assertIn("通过", report)
        self.assertIn("失败原因：2 次尝试均超时", report)
        self.cli("apply", expect_success=False)
        self.assertEqual(self.original.read_bytes(), baseline)

        note = self.original.parent / "notes.txt"
        note.write_bytes(b"added after the checkpoint")
        self.cli("apply", "B")
        self.assertEqual(read_json(self.original), {"max_attempts": 2})
        self.assertEqual(note.read_bytes(), b"added after the checkpoint")
        self.assertEqual((self.run_dir / "checkpoint/files/policy.json").read_bytes(), baseline)

    def test_conflict_keeps_user_bytes_even_if_size_and_mtime_match(self):
        self.cli("demo")
        initial = self.original.stat()
        user_bytes = self.original.read_bytes().replace(b"1", b"9")
        self.original.write_bytes(user_bytes)
        os.utime(self.original, ns=(initial.st_atime_ns, initial.st_mtime_ns))
        result = self.cli("apply", "A", expect_success=False)
        self.assertIn("冲突", result.stderr)
        self.assertIn("policy.json", result.stderr)
        self.assertEqual(self.original.read_bytes(), user_bytes)
