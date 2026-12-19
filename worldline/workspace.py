"""写回的 Linux 文件操作。目标均相对于已打开且不跟随链接的父目录。"""

import errno
import fcntl
import hashlib
import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import review, snapshots


class ConflictError(Exception):
    """原工作区的目标文件或父目录已偏离预期。"""


@contextmanager
def locked(path: Path, directory_ids: dict):
    """锁住工作区目录本身，不在原目录创建锁文件。不同会话也共用此锁。"""
    with ExitStack() as stack:
        try:
            root = stack.enter_context(snapshots.open_directory(path))
            if "." in directory_ids and not _same_directory(root, directory_ids["."]):
                raise ConflictError(f"写回冲突，原工作区目录被替换：{path}")
            fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ConflictError("另一个 Worldline 进程正在写回此工作区") from error
        except OSError as error:
            raise ConflictError(f"写回冲突，无法安全打开原工作区 {path}") from error
        yield Workspace(path, root, directory_ids)


def _same_directory(fd: int, identity: list[int]) -> bool:
    info = os.fstat(fd)
    return identity == [info.st_dev, info.st_ino]


def sync_directory(path: Path) -> None:
    with snapshots.open_directory(path) as fd:
        os.fsync(fd)


def prepare_file(root: Path, name: str, expected: dict, target: Path) -> None:
    """在会话内持久化恢复所需的文件内容，复制时再次核对摘要。"""
    path = review.relative_path(name)
    with snapshots.open_directory(root / path.parent) as parent:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != expected["mode"]
                or info.st_mtime_ns != expected["mtime_ns"]
                or snapshots.file_digest(parent, path, info, target) != expected["sha256"]):
            raise ValueError(f"准备写回时封存内容发生变化：{name}")
    with target.open("rb") as stream:
        os.fsync(stream.fileno())


def _matches(parent: int, name: str, expected: dict | None) -> bool:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return expected is None
    if expected is None or stat.S_IMODE(info.st_mode) != expected["mode"]:
        return False
    if expected["type"] == "directory":
        return stat.S_ISDIR(info.st_mode)
    if (not stat.S_ISREG(info.st_mode) or info.st_mtime_ns != expected["mtime_ns"]
            or snapshots.file_digest(parent, Path(name), info) != expected["sha256"]):
        return False
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    return os.path.samestat(info, current) and info.st_ctime_ns == current.st_ctime_ns


@contextmanager
def _prepared_inode(parent: int, source: Path, expected: dict):
    # 匿名文件在写完之前没有路径。进程在复制中途退出也不会留下半个文件。
    fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=parent)
    with os.fdopen(fd, "wb") as output:
        digest = hashlib.sha256()
        source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(source_fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(source_fd).st_mode):
                raise ValueError("写回暂存文件类型不符")
            while block := stream.read(1024 * 1024):
                digest.update(block)
                output.write(block)
        if digest.hexdigest() != expected["sha256"]:
            raise ValueError("写回暂存文件摘要不符")
        output.flush()
        os.fchmod(fd, expected["mode"])
        os.utime(fd, ns=(expected["mtime_ns"], expected["mtime_ns"]))
        os.fsync(fd)
        ready = os.fstat(fd)
        if stat.S_IMODE(ready.st_mode) != expected["mode"] or ready.st_mtime_ns != expected["mtime_ns"]:
            raise ValueError("工作区不能精确保留候选权限或时间")
        yield fd


def _replace(parent: int, temp: str, leaf: str, fd: int, after: dict, verify) -> None:
    def is_ours():
        try:
            staged = os.stat(temp, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return os.path.samestat(staged, os.fstat(fd))

    try:
        if not is_ours() or not _matches(parent, temp, after):
            raise ConflictError(f"临时文件被替换或编辑：{leaf}")
        verify()
        os.replace(temp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException:
        if is_ours() and _matches(parent, temp, after):
            os.unlink(temp, dir_fd=parent)
        raise


class Workspace:
    def __init__(self, path: Path, root: int, directory_ids: dict):
        self.path = path
        self.root = root
        self.directory_ids = directory_ids

    @contextmanager
    def parent(self, name: str, modes: dict):
        path = review.relative_path(name)
        with ExitStack() as stack:
            try:
                current = stack.enter_context(snapshots.open_directory(self.path))
                if not os.path.samestat(os.fstat(self.root), os.fstat(current)):
                    raise ConflictError(f"工作区目录被替换：{name}")
                prefix = Path()
                for part in path.parent.parts:
                    prefix /= part
                    current = stack.enter_context(snapshots.open_directory(Path(part), current))
                    identity = self.directory_ids.get(str(prefix))
                    if identity is not None and not _same_directory(current, identity):
                        raise ConflictError(f"父目录被替换：{name}")
                    if stat.S_IMODE(os.fstat(current).st_mode) != modes.get(str(prefix)):
                        raise ConflictError(f"父目录权限已变化：{name}")
            except OSError as error:
                raise ConflictError(f"父目录不可用：{name}") from error
            yield current, path.name

    def matches(self, name: str, expected: dict | None, modes: dict, *, writable=False) -> bool:
        try:
            with self.parent(name, modes) as (parent, leaf):
                if writable and not os.access(".", os.W_OK | os.X_OK, dir_fd=parent, effective_ids=True):
                    return False
                return _matches(parent, leaf, expected)
        except (ConflictError, OSError, ValueError):
            return False

    def discard_stage(self, name: str, modes: dict, temporary: str, expected: dict) -> None:
        """替换前被终止时，只清理仍与本次准备内容完全一致的临时文件。"""
        with self.parent(name, modes) as (parent, _):
            if _matches(parent, temporary, None):
                return
            if not _matches(parent, temporary, expected):
                raise ConflictError(f"临时文件已变化，请保留并检查：{temporary}")
            os.unlink(temporary, dir_fd=parent)
            os.fsync(parent)

    def install(self, name: str, modes: dict, before: dict | None, after: dict | None,
                source: Path, temporary: str) -> None:
        """提交一个已预检条目。回滚交换 before 和 after，沿用相同的保护。"""
        with self.parent(name, modes) as (parent, leaf):
            def verify():
                with self.parent(name, modes) as (current, _):
                    if (not os.path.samestat(os.fstat(current), os.fstat(parent))
                            or not _matches(current, leaf, before)):
                        raise ConflictError(f"提交前路径已变化：{name}")

            try:
                if after is None:
                    verify()
                    if before["type"] == "directory":
                        os.rmdir(leaf, dir_fd=parent)  # 只撤销本次创建且仍为空的目录。
                    else:
                        os.unlink(leaf, dir_fd=parent)
                elif after["type"] == "directory":
                    verify()
                    os.mkdir(leaf, after["mode"], dir_fd=parent)
                    with snapshots.open_directory(Path(leaf), parent) as created:
                        os.fchmod(created, after["mode"])
                        os.fsync(created)
                else:
                    with _prepared_inode(parent, source, after) as fd:
                        verify()
                        # 新增文件通过 linkat 排他创建，竞争者已占用时不会被覆盖。
                        os.link(f"/proc/self/fd/{fd}", temporary if before else leaf,
                                dst_dir_fd=parent, follow_symlinks=True)
                        if before:
                            _replace(parent, temporary, leaf, fd, after, verify)
                os.fsync(parent)
            except OSError as error:
                if error.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOENT, errno.EISDIR, errno.ENOTDIR):
                    raise ConflictError(f"提交时路径发生冲突：{name}") from error
                raise
