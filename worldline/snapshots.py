"""Linux 工作区的完整文件副本和逐路径清单。"""

import errno
import hashlib
import os
import stat
from contextlib import contextmanager, nullcontext
from pathlib import Path


def _stamp(info: os.stat_result) -> tuple:
    # 读取可能更新 atime。ctime 和 inode 可以识别恢复了 mtime 的编辑和替换。
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _changed(path: Path) -> ValueError:
    return ValueError(f"创建快照时路径已变化：{path}")


@contextmanager
def open_directory(path: Path, parent: int | None = None):
    """逐级打开目录，不跟随任何一层的链接。调用方持有返回的描述符直到退出。"""
    if (parent is not None and path.is_absolute()) or ".." in path.parts:
        raise ValueError(f"目录路径越界：{path}")
    parts = path.absolute().parts if parent is None else path.parts
    fd = parent
    try:
        # 祖先只需搜索权限。逐级固定目录，最后才打开需要列举的目录。
        for index, part in enumerate(parts, start=1):
            access = os.O_RDONLY if index == len(parts) else os.O_PATH
            child = os.open(part, access | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            if fd != parent:
                os.close(fd)
            fd = child
        yield fd
    finally:
        if fd != parent:
            os.close(fd)


def file_digest(parent: int, path: Path, info: os.stat_result, target: Path | None = None) -> str:
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    fd = os.open(path.name, flags, dir_fd=parent)
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(info.st_mode) or _stamp(os.fstat(fd)) != _stamp(info):
            raise _changed(path)
        with target.open("xb") if target is not None else nullcontext() as output:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                if output is not None:
                    output.write(chunk)
        if _stamp(os.fstat(fd)) != _stamp(info):
            raise _changed(path)
    return digest.hexdigest()


def _set_metadata(target: Path, info: os.stat_result, path: Path) -> None:
    mode = stat.S_IMODE(info.st_mode)
    try:
        if not stat.S_ISLNK(info.st_mode):
            target.chmod(mode)
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)
        stored = target.lstat()
    except (OSError, NotImplementedError) as error:
        raise ValueError(f"快照无法保存 {path} 的权限和修改时间：{error}") from error
    if stat.S_IMODE(stored.st_mode) != mode or stored.st_mtime_ns != info.st_mtime_ns:
        raise ValueError(f"快照存储无法完整保留 {path} 的权限和修改时间")


def _scan(parent: int, prefix: Path, destination: Path | None, entries: dict) -> None:
    for name in sorted(os.listdir(parent)):
        if name == ".git":
            continue
        path = prefix / name
        target = destination / name if destination is not None else None
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            mode = info.st_mode
            entry = {"mode": stat.S_IMODE(mode), "mtime_ns": info.st_mtime_ns}
            if stat.S_ISREG(mode):
                entry.update(type="file", sha256=file_digest(parent, path, info, target))
            elif stat.S_ISDIR(mode):
                entry["type"] = "directory"
                with open_directory(Path(name), parent) as child:
                    if _stamp(os.fstat(child)) != _stamp(info):
                        raise _changed(path)
                    if target is not None:
                        target.mkdir(mode=0o700)
                    _scan(child, path, target, entries)
            elif stat.S_ISLNK(mode):
                link = os.readlink(name, dir_fd=parent)
                entry.update(type="symlink", target=link)
                if target is not None:
                    target.symlink_to(link)
            elif destination is None:
                # 允许审阅特殊条目。检查点复制和写回仍拒绝它们。
                entry.update(type="special", kind=stat.S_IFMT(mode))
            else:
                raise ValueError(f"快照不支持特殊文件：{path}")
            if _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stamp(info):
                raise _changed(path)
            entries[path] = (_stamp(info), entry)
            if target is not None:
                _set_metadata(target, info, path)
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EINVAL):
                raise _changed(path) from error
            raise


def capture_tree(source: Path, destination: Path | None = None, *,
                 directory_ids: dict | None = None) -> dict[str, dict]:
    """两次扫描生成清单。指定目标时同时复制到调用方的新暂存目录。"""
    if destination is not None and destination.resolve().is_relative_to(source.resolve()):
        raise ValueError(f"快照目标位于源工作区内：{destination}")
    with open_directory(source) as root:
        initial = os.fstat(root)
        if destination is not None:
            destination.mkdir(mode=0o700)
        captured = {}
        _scan(root, Path(), destination, captured)
        # 再遍历一次，能发现已复制的子树被改写，也能核对成员增删。
        current = {}
        _scan(root, Path(), None, current)
        changed_names = captured.keys() ^ current.keys()
        if changed_names:
            raise _changed(min(changed_names))
        for path, observation in captured.items():
            if current[path] != observation:
                raise _changed(path)
        with open_directory(source) as current_root:
            if _stamp(os.fstat(current_root)) != _stamp(initial):
                raise _changed(source)
        if destination is not None:
            _set_metadata(destination, initial, source)
        if directory_ids is not None:
            # 只记录导入时的原目录身份。副本会有新 inode，不能用它来判断原路径被替换。
            directory_ids["."] = [initial.st_dev, initial.st_ino]
            for path, (stamp, entry) in captured.items():
                if entry["type"] == "directory":
                    directory_ids[path.as_posix()] = list(stamp[:2])
        return {path.as_posix(): entry for path, (_, entry) in captured.items()}
