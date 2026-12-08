import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from worldline import demo, session


class WorkspaceActionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name) / "work"
        self.workspace.mkdir()
        self.run_dir = Path(temp.name) / "session"
        self.policy = self.workspace / "policy.json"

    def test_retry_updates_only_the_selected_setting_in_an_imported_policy(self):
        self.policy.write_bytes(b'{"note":"keep","max_attempts":1}')
        state = {"task": {"goal": "recover"}, "tool_calls": [], "step": "start"}
        demo.PLANS["A"](self.workspace, state)
        self.assertEqual(json.loads(self.policy.read_bytes()), {"note": "keep", "max_attempts": 3})
        self.assertTrue(state["result"]["passed"])
        self.assertEqual(state["task"], {"goal": "recover"})

    def test_retry_refuses_a_link_in_place_of_its_policy(self):
        outside = self.workspace.parent / "outside.json"
        outside.write_bytes(b'{"max_attempts":1}')
        self.policy.symlink_to(outside)
        state = {"task": {"responses": ["ok"]}, "step": "start", "tool_calls": []}
        with self.assertRaisesRegex(ValueError, "policy.json"):
            demo.PLANS["B"](self.workspace, state)
        self.assertEqual(outside.read_bytes(), b'{"max_attempts":1}')

    def test_retry_preserves_json_spelling_and_precision_outside_the_setting(self):
        original = (
            b'{\r\n  "max_\\u0061ttempts"  :  1, "reading":1700000000.123456789,'
            b'"other":{"max_attempts":9}, "name":"old", "name":"current"}\r\n'
        )
        self.policy.write_bytes(original)
        state = {"task": {}, "step": "start", "tool_calls": []}
        demo.PLANS["A"](self.workspace, state)
        self.assertEqual(self.policy.read_bytes(), original.replace(b":  1,", b":  3,"))

    def test_inspection_of_a_dangling_link_has_no_writeback(self):
        self.policy.symlink_to("missing.json")
        cp = session.create_checkpoint(self.run_dir, workspace=self.workspace)
        session.run_branch(self.run_dir, "查看", demo.ACTIONS["inspect"], checkpoint_id=cp)
        self.assertEqual(session.file_diff(self.run_dir, "查看", "policy.json"), "")
        self.assertFalse(session.apply_file(self.run_dir, "查看", "policy.json"))
        self.assertTrue(self.policy.is_symlink())

    def test_review_retains_the_exact_target_of_a_symbolic_link(self):
        self.policy.symlink_to("missing")
        session.create_checkpoint(self.run_dir, workspace=self.workspace)
        self.policy.unlink()
        self.policy.symlink_to("missing/")
        cp = session.create_checkpoint(self.run_dir, workspace=self.workspace)
        session.run_branch(self.run_dir, "checked", demo.ACTIONS["inspect"], checkpoint_id=cp)
        self.assertTrue(session.file_diff(self.run_dir, "checked", "policy.json", for_apply=True))
        with self.assertRaises(ValueError):
            session.apply_file(self.run_dir, "checked", "policy.json")

    def test_apply_refuses_a_replaced_ancestor_of_the_original_workspace(self):
        project = self.workspace / "project"
        project.mkdir()
        initial = b'{"max_attempts":1}\n'
        (project / "policy.json").write_bytes(initial)
        cp = session.create_checkpoint(self.run_dir, workspace=project)
        session.run_branch(self.run_dir, "A", demo.PLANS["A"], checkpoint_id=cp)

        moved = self.workspace.parent / "moved"
        self.workspace.rename(moved)
        self.workspace.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(session.ConflictError):
            session.apply_file(self.run_dir, "A", "policy.json")
        self.assertEqual((moved / "project/policy.json").read_bytes(), initial)
        self.workspace.unlink()
        self.workspace.symlink_to(self.workspace.name)
        with self.assertRaises(session.ConflictError):
            session.apply_file(self.run_dir, "A", "policy.json")
