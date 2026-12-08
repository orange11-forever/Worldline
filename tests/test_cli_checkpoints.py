import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class CheckpointCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "working tree"
        self.workspace.mkdir()
        self.run_dir = self.root / "session"

    def cli(self, command, *arguments, success=True):
        result = subprocess.run(
            [sys.executable, "-m", "worldline", command, self.run_dir, *arguments],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(result.stderr.strip())
            self.assertNotIn("Traceback", result.stderr)
        return result

    def test_reopen_plain_workspace_and_compare_named_forks(self):
        nested = self.workspace / "notes" / "draft.txt"
        nested.parent.mkdir()
        nested.write_bytes(b"draft at checkpoint\n")
        checkpoint_id = self.cli("checkpoint", "--workspace", self.workspace).stdout.strip()
        self.assertTrue(checkpoint_id)
        self.assertIn("分支", self.cli("compare").stdout)
        self.cli("fork", checkpoint_id, "first")
        nested.write_bytes(b"new local edit\n")
        self.cli("fork", checkpoint_id, "second")
        for name in ("first", "second"):
            copy = self.run_dir / "branches" / name / "files/notes/draft.txt"
            self.assertEqual(copy.read_bytes(), b"draft at checkpoint\n")

        together = self.cli("compare").stdout
        self.assertIn("分支 first", together)
        self.assertIn("分支 second", together)
        selected = self.cli("compare", "second").stdout
        self.assertNotIn("分支 first", selected)
        self.assertIn("分支 second", selected)
        self.assertIn("无改动", selected)
        self.assertIn("1 个顶层条目", selected)
        self.assertIn("无改动", self.cli("apply", "second").stdout)
        self.assertEqual(nested.read_bytes(), b"new local edit\n")
        self.assertFalse((self.workspace / "policy.json").exists())

    def test_child_compares_to_parent_and_applies_inherited_change(self):
        policy = self.workspace / "policy.json"
        original = b'{\n  "max_attempts": 1\n}\n'
        policy.write_bytes(original)
        state = self.root / "state.json"
        state.write_text(
            json.dumps({"task": {"responses": ["timeout"]}, "step": "choose_plan", "tool_calls": []}),
            encoding="utf-8",
        )
        self.cli("checkpoint", "--workspace", self.workspace, "--id", "start", "--state", state)
        self.cli("fork", "start", "tune", "--plan", "A")
        self.assertIn("失败原因：1 次尝试均超时", self.cli("compare", "tune").stdout)
        self.cli("checkpoint", "--from-branch", "tune", "--id", "reviewed")
        self.cli("fork", "reviewed", "keep")
        selected = self.cli("compare", "keep").stdout
        self.assertIn("无改动", selected)
        self.assertIn("写回预览", selected)
        self.assertIn('+  "max_attempts": 3', selected)
        self.assertIn('-  "max_attempts": 1', selected)
        self.assertEqual(policy.read_bytes(), original)

        self.cli("apply", success=False)
        self.assertEqual(policy.read_bytes(), original)
        self.cli("apply", "keep")
        self.assertEqual(json.loads(policy.read_text(encoding="utf-8")), {"max_attempts": 3})

    def test_invalid_checkpoint_arguments_or_state_leave_run_unpublished(self):
        missing = self.cli("checkpoint", success=False)
        self.assertIn("--workspace", missing.stderr)
        self.assertIn("--from-branch", missing.stderr)
        duplicate = self.cli(
            "checkpoint", "--workspace", self.workspace, "--from-branch", "first", success=False,
        )
        self.assertIn("--from-branch", duplicate.stderr)
        state = self.root / "broken.json"
        for contents in (
            "{", "null", "[]",
            '{"task":{"value":1700000000.123456789},"step":"start","tool_calls":[]}',
            '{"task":{},"step":"first","step":"last","tool_calls":[]}',
        ):
            with self.subTest(contents=contents):
                state.write_text(contents, encoding="utf-8")
                result = self.cli(
                    "checkpoint", "--workspace", self.workspace, "--state", state, success=False,
                )
                self.assertIn(state.name, result.stderr)
                self.assertFalse(self.run_dir.exists())

    def test_unknown_plan_checkpoint_or_branch_reports_an_error(self):
        self.cli("checkpoint", "--workspace", self.workspace, "--id", "start")
        self.cli("fork", "start", "bad", "--plan", "unknown", success=False)
        self.cli("fork", "unknown", "bad", success=False)
        self.cli("compare", "unknown", success=False)
        self.cli("apply", "unknown", success=False)
        self.assertNotIn("分支 bad", self.cli("compare").stdout)

    def test_archived_v0_layout_can_be_compared_and_applied_through_an_alias(self):
        # 直接构造已发布的旧磁盘格式，以便此测试独立于当前版本的写入逻辑。
        archived = self.root / "archive"
        original = archived / "workspace/policy.json"
        baseline = archived / "checkpoint/files/policy.json"
        candidate = archived / "branches/B/files/policy.json"
        for path in (original, baseline, candidate):
            path.parent.mkdir(parents=True)
        original.write_bytes(b'{"max_attempts":1}\n')
        shutil.copy2(original, baseline)
        candidate.write_bytes(b'{"max_attempts":2}\n')
        prior = {"task": {}, "step": "choose_plan", "tool_calls": []}
        (archived / "checkpoint/state.json").write_text(json.dumps(prior))
        after = {**prior, "step": "finished", "result": {"test": "replay", "passed": False, "reason": "timeout"}}
        (archived / "branches/B/state.json").write_text(json.dumps(after))
        self.run_dir.symlink_to(archived, target_is_directory=True)

        self.assertIn("失败原因：timeout", self.cli("compare").stdout)
        self.assertEqual(original.read_bytes(), baseline.read_bytes())
        self.cli("apply", "B")
        self.assertEqual(original.read_bytes(), candidate.read_bytes())
