"""用真实文件和新 CLI 进程验证封存、审阅及多文件事务。"""

import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from worldline import session


ROOT = Path(__file__).resolve().parents[1]


def edit_three(files, state):
    (files / "a.txt").write_bytes(b"new\n")
    (files / "src/b.bin").write_bytes(b"\x00\xff")
    (files / "z.txt").unlink()
    state["step"] = "finished"
    state["tool_calls"].append({"tool": "run_tests", "result": {"exit_code": 1}})
    state["result"] = {"test": "sample", "passed": False, "reason": "assertion failed"}


class WritebackTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.project(self.base)

    def project(self, root):
        self.work = root / "project"
        self.run_dir = root / "run"
        (self.work / "src").mkdir(parents=True)
        (self.work / "a.txt").write_bytes(b"old\n")
        (self.work / "a.txt").chmod(0o640)
        (self.work / "z.txt").write_bytes(b"last\n")
        (self.work / "keep").write_bytes(b"unrelated")
        self.files = self.run_dir / "branches/A/files"
        session.create_checkpoint(self.run_dir, workspace=self.work, checkpoint_id="root")

    def fork(self, action=edit_three, *, name="A", checkpoint="root"):
        session.run_branch(self.run_dir, name, action, checkpoint_id=checkpoint)

    def cli(self, *args, success=True):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "worldline", args[0], self.run_dir, *args[1:]],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode == 0, success, (proc.stdout, proc.stderr))
        self.assertNotIn("Traceback", proc.stderr)
        return proc.stdout if success else proc.stderr

    def records(self):
        return [json.loads(path.read_bytes()) for path in (self.run_dir / "writebacks").glob("*/journal.json")]

    def assert_original(self):
        self.assertEqual((self.work / "a.txt").read_bytes(), b"old\n")
        self.assertFalse((self.work / "src/b.bin").exists())
        self.assertEqual((self.work / "z.txt").read_bytes(), b"last\n")

    def assert_applied(self):
        self.assertEqual((self.work / "a.txt").read_bytes(), b"new\n")
        self.assertEqual(stat.S_IMODE((self.work / "a.txt").stat().st_mode), 0o640)
        self.assertEqual((self.work / "src/b.bin").read_bytes(), b"\x00\xff")
        self.assertFalse((self.work / "z.txt").exists())
        self.assertEqual(list(self.work.rglob(".worldline-*")), [])

    def test_compare_displays_sealed_changes_and_failed_test_without_writing(self):
        self.fork()
        report = self.cli("compare", "A")
        for fragment in ("修改 a.txt", "-old", "+new", "新增 src/b.bin", "二进制", "2 字节",
                         "删除 z.txt", "-last", "run_tests", "assertion failed", "结果 ID"):
            self.assertIn(fragment, report)
        self.assertNotIn("keep", report)
        metadata = session.read_json(self.files.parent / "branch.json")
        self.assertIn(metadata["result_id"], report)
        self.assert_original()
        self.assertEqual(self.records(), [])

    def test_child_shows_only_own_diff_then_full_writeback_including_inherited_edits(self):
        self.fork()
        session.create_checkpoint(self.run_dir, from_branch="A", checkpoint_id="next")
        self.fork(lambda files, state: (files / "child.txt").write_bytes(b"child"), name="B", checkpoint="next")
        report = self.cli("compare", "B")
        self.assertIn("写回预览", report)
        changes, preview = report.split("写回预览")
        self.assertIn("child.txt", changes)
        self.assertNotIn("a.txt", changes)
        for path in ("a.txt", "src/b.bin", "z.txt", "child.txt"):
            self.assertIn(path, preview)
        self.cli("apply", "B")
        self.assert_applied()
        self.assertEqual((self.work / "child.txt").read_bytes(), b"child")

    def test_wrong_result_id_fails_and_exact_selection_only_writes_changed_files(self):
        self.fork()
        self.fork(name="B")
        result = session.read_json(self.files.parent / "branch.json").get("result_id")
        self.assertTrue(result)
        other = session.read_json(self.run_dir / "branches/B/branch.json")["result_id"]
        self.assertNotEqual(result, other)
        self.cli("apply", "A", "--result-id", other, success=False)
        self.assert_original()
        keep = self.work / "keep"
        keep.write_bytes(b"user edit")
        stamp = keep.stat()
        self.cli("apply", "A", "--result-id", result)
        self.assert_applied()
        self.assertEqual(keep.read_bytes(), b"user edit")
        self.assertEqual(keep.stat().st_ino, stamp.st_ino)
        self.assertEqual(keep.stat().st_mtime_ns, stamp.st_mtime_ns)
        self.assertEqual((self.run_dir / "branches/B/files/a.txt").read_bytes(), b"new\n")
        self.assertEqual((self.run_dir / "checkpoints/root/files/a.txt").read_bytes(), b"old\n")
        applied, = [r for r in self.records() if r["status"] == "applied"]
        self.assertEqual((applied["branch"], applied["result_id"], applied["written"]), ("A", result, 3))

    def test_last_conflict_even_with_matching_size_and_time_writes_zero_files(self):
        self.fork()
        target = self.work / "z.txt"
        original = target.stat()
        target.write_bytes(b"mine\n")
        os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
        before = self.work.stat().st_mtime_ns
        error = self.cli("apply", "A", success=False)
        self.assertIn("z.txt", error)
        self.assertIn("0", error)
        self.assertEqual((self.work / "a.txt").read_bytes(), b"old\n")
        self.assertFalse((self.work / "src/b.bin").exists())
        self.assertEqual(target.read_bytes(), b"mine\n")
        self.assertEqual(self.work.stat().st_mtime_ns, before)
        record, = self.records()
        self.assertEqual(record["conflicts"], ["z.txt"])
        self.assertEqual(record["written"], 0)
        self.assertEqual(record["status"], "conflict")

    def test_preflight_lists_mode_change_occupied_addition_and_missing_deletion(self):
        self.fork()
        (self.work / "a.txt").chmod(0o600)
        (self.work / "src/b.bin").write_bytes(b"occupied")
        (self.work / "z.txt").unlink()
        error = self.cli("apply", "A", success=False)
        for name in ("a.txt", "src/b.bin", "z.txt"):
            self.assertIn(name, error)
        self.assertEqual((self.work / "a.txt").read_bytes(), b"old\n")
        self.assertEqual((self.work / "src/b.bin").read_bytes(), b"occupied")

    def test_symlink_parent_and_dangling_destination_block_the_whole_batch(self):
        self.fork()
        outside = self.base / "outside"
        outside.mkdir()
        (self.work / "src").rmdir()
        (self.work / "src").symlink_to(outside, target_is_directory=True)
        self.assertIn("src/b.bin", self.cli("apply", "A", success=False))
        self.assertEqual(list(outside.iterdir()), [])
        self.assert_original()
        (self.work / "src").unlink()
        (self.work / "src").mkdir()
        (self.work / "src/b.bin").symlink_to(outside / "missing")
        self.assertIn("src/b.bin", self.cli("apply", "A", success=False))
        self.assertTrue((self.work / "src/b.bin").is_symlink())
        self.assertEqual(list(outside.iterdir()), [])

    def test_unsupported_link_change_is_visible_and_never_partially_applied(self):
        def link(files, state):
            edit_three(files, state)
            (files / "ref").symlink_to("/tmp/unknown")

        self.fork(link)
        report = self.cli("compare", "A")
        self.assertIn("不支持", report)
        self.assertIn("ref", report)
        self.assertIn("ref", self.cli("apply", "A", success=False))
        self.assert_original()
        self.assertFalse((self.work / "ref").is_symlink())

    def test_modified_candidate_rejected_for_compare_apply_and_child_checkpoint(self):
        self.fork()
        (self.files / "a.txt").write_bytes(b"changed after review")
        for args in [("compare", "A"), ("apply", "A"), ("checkpoint", "--from-branch", "A", "--id", "bad")]:
            self.assertIn("封存", self.cli(*args, success=False))
        self.assert_original()
        self.assertFalse((self.run_dir / "checkpoints/bad").exists())

    def test_tampered_baseline_or_result_state_cannot_change_selection(self):
        self.fork()
        baseline = self.run_dir / "checkpoints/root/files/a.txt"
        baseline.write_bytes(b"edited")
        (self.work / "a.txt").write_bytes(b"edited")
        self.cli("apply", "A", success=False)
        self.assertFalse((self.work / "src/b.bin").exists())
        (self.files.parent / "state.json").write_text('{"task":{},"step":"forged","tool_calls":[]}')
        self.assertIn("封存", self.cli("compare", "A", success=False))

    def test_new_directories_mode_only_change_and_empty_files(self):
        def nested(files, state):
            (files / "a.txt").chmod(0o750)
            (files / "new/deep").mkdir(parents=True)
            (files / "new/deep/empty").touch()

        self.fork(nested)
        report = self.cli("compare", "A")
        self.assertIn("new/deep/empty", report)
        self.assertIn("0750", report)
        self.cli("apply", "A")
        self.assertEqual(stat.S_IMODE((self.work / "a.txt").stat().st_mode), 0o750)
        self.assertEqual((self.work / "new/deep/empty").read_bytes(), b"")

    def test_workspace_lock_applies_even_to_another_session(self):
        self.fork()
        fd = os.open(self.work, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertIn("写回", self.cli("apply", "A", success=False))
            self.assert_original()
        finally:
            os.close(fd)
        self.cli("apply", "A")
        self.assert_applied()

    def test_replaced_real_parent_does_not_authorize_a_new_destination(self):
        self.fork()
        (self.work / "src").rename(self.work / "moved")
        (self.work / "src").mkdir()
        self.assertIn("src/b.bin", self.cli("apply", "A", success=False))
        self.assert_original()

    def test_replacing_the_entire_workspace_blocks_an_addition(self):
        self.fork(lambda files, state: (files / "note").write_bytes(b"branch"))
        self.work.rename(self.base / "original")
        self.work.mkdir()
        self.assertIn("冲突", self.cli("apply", "A", success=False))
        self.assertEqual(list(self.work.iterdir()), [])

    def test_unwritable_destination_is_rejected_before_the_first_change(self):
        directory = self.work / "src"
        directory.chmod(0o555)
        self.addCleanup(directory.chmod, 0o755)
        if os.access(directory, os.W_OK):
            self.skipTest("当前用户可以绕过目录权限")
        self.run_dir = self.base / "read-only"
        session.create_checkpoint(self.run_dir, workspace=self.work, checkpoint_id="root")

        def edit(files, state):
            (files / "src").chmod(0o755)
            edit_three(files, state)
            (files / "src").chmod(0o555)

        self.fork(edit)
        error = self.cli("apply", "A", success=False)
        self.assertIn("src/b.bin", error)
        self.assert_original()
        self.assertEqual(self.records()[0]["status"], "conflict")

    def test_late_edit_while_linking_staged_inode_is_not_overwritten(self):
        self.fork()
        link = os.link

        def edit_after_link(source, target, **options):
            link(source, target, **options)
            if str(target).startswith(".worldline-"):
                (self.work / "a.txt").write_bytes(b"external")

        with patch("os.link", side_effect=edit_after_link):
            with self.assertRaisesRegex(session.ConflictError, "a.txt"):
                session.apply_branch(self.run_dir, "A")
        self.assertEqual((self.work / "a.txt").read_bytes(), b"external")
        self.assertFalse((self.work / "src/b.bin").exists())
        self.assertEqual((self.work / "z.txt").read_bytes(), b"last\n")
        self.assertEqual(list(self.work.rglob(".worldline-*")), [])

    def test_modified_staging_inode_cannot_replace_reviewed_target(self):
        self.fork()
        link = os.link

        def change_stage(source, target, **options):
            link(source, target, **options)
            if str(target).startswith(".worldline-"):
                (self.work / target).write_bytes(b"unexpected bytes")

        with patch("os.link", side_effect=change_stage):
            with self.assertRaises(session.ConflictError):
                session.apply_branch(self.run_dir, "A")
        self.assert_original()
        staged, = self.work.glob(".worldline-*")
        self.assertEqual(staged.read_bytes(), b"unexpected bytes")

    def test_malformed_workspace_identity_cannot_trigger_writeback(self):
        self.fork()
        path = self.run_dir / "session.json"
        record = session.read_json(path)
        record["directory_ids"] = None
        session.write_json(path, record)
        self.cli("apply", "A", success=False)
        self.assert_original()

    def test_pre_m4_branch_keeps_its_original_write_scope(self):
        # 模拟磁盘上没有封存记录的 M1–M3 分支。
        self.fork(lambda files, state: (files / "policy.json").write_bytes(b"{}"))
        (self.files.parent / "result.json").unlink()
        metadata_path = self.files.parent / "branch.json"
        metadata = session.read_json(metadata_path)
        metadata.pop("result_id")
        session.write_json(metadata_path, metadata)
        self.assertIn("不支持", self.cli("compare", "A"))
        self.cli("apply", "A", success=False)
        self.assertFalse((self.work / "policy.json").exists())

    def test_binary_changes_and_deleted_non_utf8_name(self):
        self.work.joinpath("raw\udcff").write_bytes(b"raw")
        self.work.joinpath("x.bin").write_bytes(b"a\0b")
        self.run_dir = self.base / "raw"
        session.create_checkpoint(self.run_dir, workspace=self.work, checkpoint_id="root")

        def edit(files, state):
            (files / "x.bin").write_bytes(b"b\0a")
            (files / "raw\udcff").unlink()

        self.fork(edit)
        report = self.cli("compare", "A")
        self.assertIn("二进制", report)
        self.assertIn(r"raw\udcff", report)
        self.assertNotIn("\0", report)
        self.cli("apply", "A")
        self.assertEqual((self.work / "x.bin").read_bytes(), b"b\0a")
        self.assertFalse((self.work / "raw\udcff").exists())

    def interrupt(self, path, when="after", *options):
        # 在真正更改工作区的系统调用两侧退出，跳过 finally 和日志收尾。
        program = """
import os, sys
from worldline.__main__ import main
target, when = sys.argv[1:3]
del sys.argv[1:3]
def install(name, index):
    original = getattr(os, name)
    def wrapped(*args, **kwargs):
        hit = str(args[index]) == target and ('dir_fd' in kwargs or 'dst_dir_fd' in kwargs)
        if hit and when == 'before':
            os._exit(45)
        result = original(*args, **kwargs)
        if hit and when == 'after':
            os._exit(45)
        return result
    setattr(os, name, wrapped)
for name, index in [('replace', 1), ('link', 1), ('unlink', 0), ('mkdir', 0), ('rmdir', 0)]:
    install(name, index)
sys.exit(main())
"""
        proc = subprocess.run(
            [sys.executable, "-B", "-c", program, path, when, "apply", self.run_dir, "A", *options],
            cwd=ROOT, text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 45, (proc.stdout, proc.stderr))

    def test_resume_before_and_after_each_commit_boundary(self):
        for target in ("a.txt", "b.bin", "z.txt"):
            for when in ("before", "after"):
                with self.subTest(target=target, when=when):
                    self.project(self.base / f"{target}-{when}")
                    self.fork()
                    self.interrupt(target, when)
                    self.cli("apply", "A", "--resume")
                    self.assert_applied()
                    record, = self.records()
                    self.assertEqual((record["status"], record["written"]), ("applied", 3))
                    self.cli("apply", "A", "--resume", success=False)

    def test_edits_at_every_commit_boundary_survive_resume_and_rollback(self):
        for name in ("a.txt", "src/b.bin", "z.txt"):
            for when in ("before", "after"):
                with self.subTest(name=name, when=when):
                    self.project(self.base / f"{Path(name).name}-{when}")
                    self.fork()
                    self.interrupt(Path(name).name, when)
                    target = self.work / name
                    target.write_bytes(b"user content")
                    self.assertIn(name, self.cli("apply", "A", "--resume", success=False))
                    self.assertEqual(target.read_bytes(), b"user content")
                    self.assertIn(name, self.cli("apply", "A", "--rollback", success=False))
                    self.assertEqual(target.read_bytes(), b"user content")
                    self.assertEqual(list(self.work.rglob(".worldline-*")), [])
                    if name != "a.txt":
                        self.assertEqual((self.work / "a.txt").read_bytes(), b"old\n")
                    if name != "src/b.bin":
                        self.assertFalse((self.work / "src/b.bin").exists())
                    if name != "z.txt":
                        self.assertEqual((self.work / "z.txt").read_bytes(), b"last\n")

    def test_rollback_recovers_after_interrupt_and_restores_file_metadata(self):
        self.fork()
        stamp = (self.work / "a.txt").stat()
        self.interrupt("z.txt")
        self.assert_applied()
        self.interrupt("b.bin", "after", "--rollback")
        self.cli("apply", "A", "--resume", success=False)
        self.cli("apply", "A", "--rollback")
        self.assert_original()
        self.assertEqual((self.work / "a.txt").stat().st_mtime_ns, stamp.st_mtime_ns)
        self.assertEqual((self.work / "a.txt").stat().st_mode, stamp.st_mode)
        self.assertEqual(self.records()[0]["status"], "rolled_back")
        self.cli("apply", "A")
        self.assert_applied()

    def test_recovery_preserves_new_edits_without_committing_more_files(self):
        self.fork()
        self.fork(name="B")
        self.interrupt("b.bin")
        self.cli("apply", "B", "--resume", success=False)
        self.cli("apply", "B", success=False)
        self.cli("apply", "A", success=False)
        user = self.work / "a.txt"
        stamp = user.stat()
        user.write_bytes(b"usr\n")
        os.utime(user, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        error = self.cli("apply", "A", "--resume", success=False)
        self.assertIn("a.txt", error)
        self.assertEqual((self.work / "z.txt").read_bytes(), b"last\n")
        self.assertEqual(user.read_bytes(), b"usr\n")
        error = self.cli("apply", "A", "--rollback", success=False)
        self.assertIn("a.txt", error)
        self.assertFalse((self.work / "src/b.bin").exists())
        self.assertEqual(user.read_bytes(), b"usr\n")
        self.assertEqual(self.records()[0]["conflicts"], ["a.txt"])

    def test_recovery_preserves_recreated_deletion_and_unrelated_files(self):
        self.fork()
        self.interrupt("z.txt")
        (self.work / "z.txt").write_bytes(b"user restored")
        (self.work / "extra").write_bytes(b"extra")
        self.assertIn("z.txt", self.cli("apply", "A", "--rollback", success=False))
        self.assertEqual((self.work / "z.txt").read_bytes(), b"user restored")
        self.assertEqual((self.work / "extra").read_bytes(), b"extra")
        self.assertEqual((self.work / "a.txt").read_bytes(), b"old\n")
        self.assertFalse((self.work / "src/b.bin").exists())

    def test_resume_uses_prepared_payload_even_if_candidate_is_edited_later(self):
        self.fork()
        self.interrupt("a.txt")
        (self.files / "src/b.bin").write_bytes(b"new branch content")
        self.cli("apply", "A", "--resume")
        self.assert_applied()

    def test_corrupt_last_payload_is_detected_before_resuming_first_write(self):
        self.fork()
        self.interrupt("a.txt", "before")
        transaction, = (self.run_dir / "writebacks").iterdir()
        (transaction / "1.after").write_bytes(b"corrupt")
        self.assertIn("摘要", self.cli("apply", "A", "--resume", success=False))
        self.assert_original()
        self.cli("apply", "A", "--rollback")
        self.assertEqual(list(self.work.rglob(".worldline-*")), [])

    def test_modified_journal_cannot_redirect_recovery(self):
        self.fork()
        self.interrupt("a.txt")
        journal, = (self.run_dir / "writebacks").glob("*/journal.json")
        record = session.read_json(journal)
        record["branch"] = "B"
        session.write_json(journal, record)
        self.assertIn("校验", self.cli("apply", "B", "--resume", success=False))
        self.assertFalse((self.work / "src/b.bin").exists())

    def test_recovery_rejects_a_changed_path_in_the_frozen_plan(self):
        self.fork()
        self.interrupt("a.txt")
        plan_path = self.run_dir / "writebacks" / self.records()[0]["transaction_id"] / "plan.json"
        self.assertTrue(plan_path.is_file())
        plan = session.read_json(plan_path)
        plan["changes"][1]["path"] = "../outside"
        session.write_json(plan_path, plan)
        self.assertIn("校验", self.cli("apply", "A", "--resume", success=False))
        self.assertFalse((self.base / "outside").exists())
        self.assertFalse((self.work / "src/b.bin").exists())

    def test_resume_after_file_commit_but_before_durable_progress_update(self):
        self.fork()
        replace = os.replace

        def fail_progress(source, target, **kwargs):
            if Path(target).name == "journal.json" and (self.work / "a.txt").read_bytes() == b"new\n":
                raise OSError("journal unavailable")
            return replace(source, target, **kwargs)

        with patch("os.replace", side_effect=fail_progress):
            with self.assertRaisesRegex(session.ConflictError, "journal unavailable"):
                session.apply_branch(self.run_dir, "A")
        written = (self.work / "a.txt").stat()
        self.cli("apply", "A", "--resume")
        self.assert_applied()
        self.assertEqual((self.work / "a.txt").stat().st_ino, written.st_ino)

    def test_parent_swapped_during_interrupted_modify_preserves_outside_and_rolls_back_others(self):
        (self.work / "src/m.txt").write_bytes(b"initial")
        self.run_dir = self.base / "swapped"
        session.create_checkpoint(self.run_dir, workspace=self.work, checkpoint_id="root")

        def edit(files, state):
            (files / "a.txt").write_bytes(b"first")
            (files / "src/m.txt").write_bytes(b"second")

        self.fork(edit)
        self.interrupt("m.txt")
        moved = self.base / "moved"
        (self.work / "src").rename(moved)
        (self.work / "src").symlink_to(moved)
        self.assertIn("src/m.txt", self.cli("apply", "A", "--resume", success=False))
        self.assertIn("src/m.txt", self.cli("apply", "A", "--rollback", success=False))
        self.assertEqual((moved / "m.txt").read_bytes(), b"second")
        self.assertEqual((self.work / "a.txt").read_bytes(), b"old\n")

    def test_rollback_does_not_remove_new_user_members_of_added_directory(self):
        def nested(files, state):
            (files / "created").mkdir()
            (files / "created/test.txt").write_bytes(b"project")

        self.fork(nested)
        self.interrupt("test.txt")
        (self.work / "created/user.txt").write_bytes(b"user")
        self.assertIn("created", self.cli("apply", "A", "--rollback", success=False))
        self.assertFalse((self.work / "created/test.txt").exists())
        self.assertEqual((self.work / "created/user.txt").read_bytes(), b"user")
