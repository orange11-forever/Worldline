import hashlib
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worldline import snapshots


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "workspace"
        self.source.mkdir()
        self.files = Path(temp.name) / "files"

    def test_copies_working_files_and_directory_metadata(self):
        nested = self.source / "nested"
        nested.mkdir()
        (nested / "empty").mkdir()
        data = b"\x00\xffuncommitted\n"
        original = nested / ".local"
        original.write_bytes(data)
        alias = self.source / "alias"
        os.link(original, alias)
        (self.source / ".git").mkdir()
        (self.source / ".git/config").write_text("git metadata")
        (nested / ".git").write_text("gitdir: elsewhere")
        timestamp = 1_670_000_000_123_456_789
        for path, mode in [(nested, 0o550), (original, 0o640)]:
            path.chmod(mode)
            os.utime(path, ns=(timestamp, timestamp))

        manifest = snapshots.capture_tree(self.source, self.files)

        self.assertEqual(set(manifest), {"alias", "nested", "nested/.local", "nested/empty"})
        self.assertEqual(manifest["nested/.local"], {
            "type": "file", "mode": 0o640, "mtime_ns": timestamp,
            "sha256": hashlib.sha256(data).hexdigest(),
        })
        self.assertEqual(manifest["nested"], {
            "type": "directory", "mode": 0o550, "mtime_ns": timestamp,
        })
        self.assertTrue((self.files / "nested/empty").is_dir())
        self.assertFalse((self.files / ".git").exists())
        self.assertFalse((self.files / "nested/.git").exists())
        for name in ("nested", "nested/.local"):
            actual = (self.files / name).stat()
            self.assertEqual(stat.S_IMODE(actual.st_mode), manifest[name]["mode"])
            self.assertEqual(actual.st_mtime_ns, timestamp)
        original.write_bytes(b"new bytes")
        copied = self.files / "nested/.local"
        self.assertEqual(copied.read_bytes(), data)
        self.assertFalse(copied.samefile(self.files / "alias"))

    def test_preserves_symlinks_including_external_and_dangling_targets(self):
        outside = self.source.parent / "outside"
        outside.mkdir()
        (outside / "data").write_text("outside")
        targets = {"external": "../outside", "dangling": "missing", "cycle": "."}
        for name, target in targets.items():
            (self.source / name).symlink_to(target)
        timestamp = 1_570_000_000_123_456_789
        os.utime(self.source / "external", ns=(timestamp, timestamp), follow_symlinks=False)
        outside_stat = outside.stat()

        manifest = snapshots.capture_tree(self.source, self.files)

        self.assertEqual(set(manifest), set(targets))
        for name, target in targets.items():
            source_stat = (self.source / name).lstat()
            self.assertEqual(manifest[name], {
                "type": "symlink", "target": target, "mode": stat.S_IMODE(source_stat.st_mode),
                "mtime_ns": source_stat.st_mtime_ns,
            })
            self.assertEqual(os.readlink(self.files / name), target)
            self.assertEqual((self.files / name).lstat().st_mtime_ns, source_stat.st_mtime_ns)
        self.assertEqual(outside.stat().st_mtime_ns, outside_stat.st_mtime_ns)

    def test_rejects_special_file_with_its_path(self):
        (self.source / "build").mkdir()
        os.mkfifo(self.source / "build/events")
        with self.assertRaisesRegex(ValueError, "build/events"):
            snapshots.capture_tree(self.source, self.files)

    def test_rejects_a_file_whose_executable_bit_is_lost_in_storage(self):
        (self.source / "bin").mkdir()
        script = self.source / "bin/task"
        script.write_bytes(b"run")
        script.chmod(0o750)
        chmod = os.chmod

        def drop_execute_bit(path, mode, **kwargs):
            if path == self.files / "bin/task":
                mode &= ~stat.S_IXUSR
            chmod(path, mode, **kwargs)

        with patch("os.chmod", side_effect=drop_execute_bit):
            with self.assertRaisesRegex(ValueError, "bin/task"):
                snapshots.capture_tree(self.source, self.files)
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o750)

    def test_rejects_a_link_whose_mtime_is_rounded_in_storage(self):
        (self.source / "links").mkdir()
        link = self.source / "links/pointer"
        link.symlink_to("unknown")
        timestamp = 1_670_000_000_123_456_789
        os.utime(link, ns=(timestamp, timestamp), follow_symlinks=False)
        utime = os.utime

        def round_mtime(path, *, ns, **kwargs):
            if path == self.files / "links/pointer":
                ns = (ns[0], ns[1] - ns[1] % 1_000)
            utime(path, ns=ns, **kwargs)

        with patch("os.utime", side_effect=round_mtime):
            with self.assertRaisesRegex(ValueError, "links/pointer"):
                snapshots.capture_tree(self.source, self.files)
        self.assertEqual(link.lstat().st_mtime_ns, timestamp)

    def test_symlink_replacement_cannot_open_the_external_target(self):
        open_path = os.open
        for kind in ("file", "directory"):
            with self.subTest(kind=kind):
                workspace = self.source / kind
                workspace.mkdir()
                item = workspace / "item"
                outside = self.source.parent / ("outside-" + kind)
                for path in (item, outside):
                    if kind == "file":
                        path.write_bytes(b"data")
                    else:
                        path.mkdir()
                outside_stat = outside.stat()
                opened_outside = []

                def replace_then_open(path, *args, **kwargs):
                    if os.fspath(path) == "item" and not item.is_symlink():
                        item.rename(workspace / "moved")
                        item.symlink_to(outside)
                    fd = open_path(path, *args, **kwargs)
                    if os.path.samestat(os.fstat(fd), outside_stat):
                        opened_outside.append(path)
                    return fd

                with patch("os.open", side_effect=replace_then_open):
                    with self.assertRaisesRegex(ValueError, "item"):
                        snapshots.capture_tree(workspace, self.files.with_name("copy-" + kind))
                self.assertEqual(opened_outside, [])

    def test_rejects_a_replaced_ancestor_when_opening_the_workspace(self):
        holder = self.source / "holder"
        workspace = holder / "project"
        workspace.mkdir(parents=True)
        outside = self.source.parent / "outside"
        (outside / "project").mkdir(parents=True)
        (outside / "project/private").write_bytes(b"outside content")
        open_path = os.open

        def move_parent_then_open(*args, **kwargs):
            if not holder.is_symlink():
                holder.rename(self.source / "moved")
                holder.symlink_to(outside)
            return open_path(*args, **kwargs)

        with patch("os.open", side_effect=move_parent_then_open):
            with self.assertRaises((OSError, ValueError)):
                snapshots.capture_tree(workspace, self.files)
        self.assertFalse((self.files / "private").exists())

    def test_imports_a_readable_workspace_below_a_search_only_directory(self):
        parent = self.source / "shared"
        workspace = parent / "project"
        workspace.mkdir(parents=True)
        (workspace / "input").write_bytes(b"accessible")
        parent.chmod(0o111)
        self.addCleanup(parent.chmod, 0o700)

        manifest = snapshots.capture_tree(workspace, self.files)

        self.assertEqual(set(manifest), {"input"})
        self.assertEqual((self.files / "input").read_bytes(), b"accessible")

    def test_detects_edits_and_new_members_after_copying_a_directory(self):
        early = self.source / "early"
        early.mkdir()
        original = early / "input"
        original.write_bytes(b"before")
        initial = original.stat()
        (self.source / "trigger").symlink_to("missing")
        readlink = os.readlink

        def edit_file():
            original.write_bytes(b"edited")
            os.utime(original, ns=(initial.st_atime_ns, initial.st_mtime_ns))

        def add_file():
            (early / "new").touch()

        for mutate, changed_path in [(edit_file, "early/input"), (add_file, "early/new")]:
            with self.subTest(path=changed_path):
                def read_then_mutate(*args, **kwargs):
                    target = readlink(*args, **kwargs)
                    mutate()
                    return target

                with patch("os.readlink", side_effect=read_then_mutate):
                    with self.assertRaisesRegex(ValueError, changed_path):
                        snapshots.capture_tree(self.source, self.files.with_name(mutate.__name__))

    def test_keeps_existing_destination_intact(self):
        self.files.mkdir()
        marker = self.files / "keep"
        marker.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            snapshots.capture_tree(self.source, self.files)
        self.assertEqual(marker.read_bytes(), b"existing")
