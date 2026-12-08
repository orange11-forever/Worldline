import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from worldline import session


def keep_state(files, state):
    pass


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.run = self.base / "session"
        self.workspace = self.base / "project"
        (self.workspace / "src").mkdir(parents=True)
        self.source = self.workspace / "src/draft.txt"
        self.source.write_bytes(b"uncommitted bytes")
        self.state = {
            "task": {"goal": "review"},
            "step": "ready",
            "tool_calls": [{"tool": "read", "result": "uncommitted bytes"}],
        }

    def import_root(self):
        return session.create_checkpoint(
            self.run, workspace=self.workspace, checkpoint_id="root", state=self.state
        )

    def test_sibling_and_descendant_restore_frozen_files_and_history(self):
        (self.workspace / "reference").symlink_to("src/draft.txt")
        root = self.import_root()

        def edit(files, state):
            (files / "src/draft.txt").write_bytes(b"branch A")
            state["step"] = "edited"
            state["tool_calls"].append({"tool": "edit", "result": "A"})

        session.run_branch(self.run, "A", edit, checkpoint_id=root)
        self.source.write_bytes(b"user edit")
        session.run_branch(self.run, "B", keep_state, checkpoint_id=root)
        child = session.create_checkpoint(self.run, from_branch="A", checkpoint_id="后继")
        session.run_branch(self.run, "复核", keep_state, checkpoint_id=child)

        parent, baseline, candidate, original = session.review_paths(self.run, "复核")
        self.assertEqual((parent / "src/draft.txt").read_bytes(), b"branch A")
        self.assertEqual((baseline / "src/draft.txt").read_bytes(), b"uncommitted bytes")
        self.assertEqual((candidate / "src/draft.txt").read_bytes(), b"branch A")
        self.assertEqual((original / "src/draft.txt").read_bytes(), b"user edit")
        self.assertEqual((candidate / "reference").readlink(), Path("src/draft.txt"))
        inherited = session.branch_state(self.run, "复核")
        self.assertEqual(inherited["step"], "edited")
        self.assertEqual(inherited["tool_calls"], self.state["tool_calls"] + [{"tool": "edit", "result": "A"}])
        self.assertEqual(session.branch_state(self.run, "B"), self.state)
        self.assertEqual((self.run / "branches/B/files/src/draft.txt").read_bytes(), b"uncommitted bytes")
        metadata = json.loads((self.run / "checkpoints/后继/checkpoint.json").read_text())
        self.assertEqual(metadata, {
            "id": child, "parent_checkpoint_id": root, "source_branch": "A", "root_checkpoint_id": root,
        })
        self.assertEqual(session.branch_names(self.run), ["A", "B", "复核"])

    def test_reimport_uses_current_workspace_and_retains_first_baseline(self):
        self.run.mkdir()
        root = self.import_root()
        self.source.write_bytes(b"revision 2")
        latest = session.create_checkpoint(self.run, workspace=self.workspace)
        self.assertNotEqual(latest, root)
        session.run_branch(self.run, "latest", keep_state, checkpoint_id=latest)
        parent, baseline, _, _ = session.review_paths(self.run, "latest")
        self.assertEqual((parent / "src/draft.txt").read_bytes(), b"revision 2")
        self.assertEqual((baseline / "src/draft.txt").read_bytes(), b"uncommitted bytes")
        self.assertEqual(session.branch_state(self.run, "latest"), {
            "task": {}, "step": "checkpoint", "tool_calls": [],
        })
        other = self.base / "another-project"
        other.mkdir()
        with self.assertRaises(ValueError):
            session.create_checkpoint(self.run, workspace=other)
        self.assertEqual({p.name for p in (self.run / "checkpoints").iterdir()}, {root, latest})

    def test_nonfinite_state_numbers_are_rejected_before_publication(self):
        self.state["tool_calls"].append({"result": float("nan")})
        with self.assertRaises(ValueError):
            self.import_root()
        self.assertFalse(self.run.exists())

    def test_linux_filename_bytes_round_trip_through_manifest_and_fork(self):
        name = os.fsdecode(b"draft-\xff")
        (self.workspace / name).write_bytes(b"draft")
        root = self.import_root()
        manifest = json.loads((self.run / "checkpoints/root/manifest.json").read_text("utf-8"))
        self.assertIn(name, manifest["entries"])
        session.run_branch(self.run, "restored", keep_state, checkpoint_id=root)
        self.assertEqual((self.run / "branches/restored/files" / name).read_bytes(), b"draft")

    def test_saved_manifest_detects_same_size_same_timestamp_corruption_before_fork(self):
        root = self.import_root()
        saved = self.run / "checkpoints/root/files/src/draft.txt"
        original = saved.stat()
        saved.write_bytes(b"X" * original.st_size)
        os.utime(saved, ns=(original.st_atime_ns, original.st_mtime_ns))

        def action(files, state):
            self.fail("corrupt checkpoint reached the executor")

        with self.assertRaisesRegex(ValueError, "src/draft.txt"):
            session.run_branch(self.run, "rejected", action, checkpoint_id=root)
        self.assertEqual(session.branch_names(self.run), [])

    def test_session_publication_keeps_new_and_prepared_directories_private(self):
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)
        prepared = self.base / "private"
        prepared.mkdir(mode=0o700)
        for run in (self.run, prepared):
            with self.subTest(run=run):
                session.create_checkpoint(run, workspace=self.workspace)
                self.assertEqual(stat.S_IMODE(run.stat().st_mode), 0o700)

    def test_concurrent_first_imports_share_one_original_baseline(self):
        ready = threading.Barrier(2)

        def publish(checkpoint_id):
            ready.wait(timeout=5)
            return session.create_checkpoint(self.run, workspace=self.workspace, checkpoint_id=checkpoint_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            checkpoints = list(pool.map(publish, ("first", "second")))
        info = json.loads((self.run / "session.json").read_text(encoding="utf-8"))
        root_id = info["root_checkpoint_id"]
        self.assertIn(root_id, checkpoints)
        for checkpoint_id in checkpoints:
            session.run_branch(self.run, checkpoint_id, keep_state, checkpoint_id=checkpoint_id)
            parent, root, _, _ = session.review_paths(self.run, checkpoint_id)
            self.assertEqual(parent, self.run / "checkpoints" / checkpoint_id / "files")
            self.assertEqual(root, self.run / "checkpoints" / root_id / "files")

    def test_process_interrupted_before_state_publish_can_retry(self):
        # 直接终止进程，验证旧检查点可恢复，未发布的 ID 可再次使用。
        program = textwrap.dedent("""\
            import os
            import sys
            from pathlib import Path
            from worldline import session
            write = session.write_json
            def interrupt(path, data):
                if path.name == "state.json":
                    os._exit(39)
                write(path, data)
            session.write_json = interrupt
            session.create_checkpoint(Path(sys.argv[1]), workspace=Path(sys.argv[2]), checkpoint_id="next")
        """)
        command = [sys.executable, "-c", program, str(self.run), str(self.workspace)]

        def interrupt():
            result = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], capture_output=True)
            self.assertEqual(result.returncode, 39, result.stderr.decode())

        interrupt()
        self.assertFalse(self.run.exists())
        root = self.import_root()
        interrupt()
        self.assertEqual({p.name for p in (self.run / "checkpoints").iterdir()}, {root})
        session.run_branch(self.run, "restored", keep_state, checkpoint_id=root)
        self.assertEqual(session.branch_state(self.run, "restored"), self.state)
        self.assertEqual(session.create_checkpoint(self.run, workspace=self.workspace, checkpoint_id="next"), "next")

    def test_failed_branch_and_duplicate_ids_preserve_published_results(self):
        root = self.import_root()

        def stop(files, state):
            (files / "src/draft.txt").write_bytes(b"partial")
            raise RuntimeError("interrupted")

        with self.assertRaises(RuntimeError):
            session.run_branch(self.run, "retry", stop, checkpoint_id=root)
        self.assertEqual(session.branch_names(self.run), [])
        with self.assertRaises((OSError, ValueError)):
            session.branch_state(self.run, "retry")
        session.run_branch(self.run, "retry", keep_state, checkpoint_id=root)
        with self.assertRaises((OSError, ValueError)):
            session.run_branch(self.run, "retry", stop, checkpoint_id=root)
        self.source.write_bytes(b"changed")
        with self.assertRaises((OSError, ValueError)):
            self.import_root()
        self.assertEqual((self.run / "checkpoints/root/files/src/draft.txt").read_bytes(), b"uncommitted bytes")
        self.assertEqual((self.run / "branches/retry/files/src/draft.txt").read_bytes(), b"uncommitted bytes")

    def test_concurrent_same_name_branches_publish_one_complete_result(self):
        root = self.import_root()
        ready = threading.Barrier(2)

        def publish(value):
            def edit(files, state):
                (files / "src/draft.txt").write_text(value)
                state["step"] = value
                ready.wait(timeout=5)
            try:
                session.run_branch(self.run, "chosen", edit, checkpoint_id=root)
            except (OSError, ValueError):
                return None
            return value

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [value for value in pool.map(publish, ("alpha", "beta")) if value is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(session.branch_state(self.run, "chosen")["step"], winners[0])
        self.assertEqual((self.run / "branches/chosen/files/src/draft.txt").read_text(), winners[0])

    def test_overlapping_paths_and_unrelated_directory_are_refused_before_copying(self):
        alias = self.base / "alias"
        alias.symlink_to(self.workspace, target_is_directory=True)
        for storage in (self.workspace, self.workspace / "runs/inner", alias / "nested", self.base):
            with self.subTest(storage=storage), self.assertRaises(ValueError):
                session.create_checkpoint(storage, workspace=self.workspace)
        self.assertEqual({p.name for p in self.workspace.iterdir()}, {"src"})
        self.run.mkdir()
        marker = self.run / "other-project.txt"
        marker.write_text("keep")
        with self.assertRaises(ValueError):
            self.import_root()
        self.assertEqual(list(self.run.iterdir()), [marker])

    def test_component_ids_and_explicit_checkpoint_are_required(self):
        root = self.import_root()
        for invalid in ("", ".", "..", "../outside", "child/name", "child\\name", "line\nbreak", "/absolute"):
            with self.subTest(identifier=invalid):
                with self.assertRaises(ValueError):
                    session.create_checkpoint(self.run, workspace=self.workspace, checkpoint_id=invalid)
                with self.assertRaises(ValueError):
                    session.run_branch(self.run, invalid, keep_state, checkpoint_id=root)
                with self.assertRaises(ValueError):
                    session.run_branch(self.run, "branch", keep_state, checkpoint_id=invalid)
                with self.assertRaises(ValueError):
                    session.branch_state(self.run, invalid)
                with self.assertRaises(ValueError):
                    session.review_paths(self.run, invalid)
        with self.assertRaises(ValueError):
            session.run_branch(self.run, "implicit", keep_state)
        with self.assertRaises((ValueError, OSError)):
            session.run_branch(self.run, "missing", keep_state, checkpoint_id="unknown")
        self.assertEqual(session.branch_names(self.run), [])

    def test_checkpoint_source_state_and_version_validation(self):
        for options in (
            {}, {"workspace": self.workspace, "from_branch": "A"},
            {"workspace": self.workspace, "state": {}},
            {"workspace": self.workspace, "state": {"task": [], "step": "", "tool_calls": []}},
            {"workspace": self.workspace, "state": {"task": {}, "step": 1, "tool_calls": []}},
            {"workspace": self.workspace, "state": {"task": {}, "step": "", "tool_calls": {}}},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                session.create_checkpoint(self.run, **options)
        self.assertFalse(self.run.exists())
        root = self.import_root()
        session.run_branch(self.run, "A", keep_state, checkpoint_id=root)
        with self.assertRaises(ValueError):
            session.create_checkpoint(self.run, from_branch="A", state=self.state)
        (self.run / "session.json").write_text('{"format_version":37}')
        with self.assertRaises(ValueError):
            session.branch_state(self.run, "A")
        with self.assertRaises(ValueError):
            session.create_checkpoint(self.run, workspace=self.workspace)
        self.assertEqual(json.loads((self.run / "session.json").read_text()), {"format_version": 37})
