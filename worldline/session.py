"""本地目录后端。检查点、分支和原工作区各自拥有独立的文件。"""

import errno
import json
import os
import shutil
import stat
from collections.abc import Callable
from difflib import unified_diff
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from . import engine_client, snapshots


FORMAT_VERSION = 1


class ConflictError(Exception):
    """原工作区的目标文件已偏离检查点。"""


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    contents = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2)
    path.write_text(contents + "\n", encoding="utf-8", errors="backslashreplace")


def _identifier(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or not value.isprintable()
        or value in (".", "..")
        or "/" in value
        or "\\" in value
    ):
        raise ValueError(f"{label}必须是单个有效路径名：{value!r}")
    return value


def _resolved(path: Path, *, strict: bool = True) -> Path:
    try:
        return path.resolve(strict=strict)
    except RuntimeError as error:  # Python 3.10–3.12 的符号链接循环。
        raise ValueError(f"无法解析路径：{path}") from error


def _directory(path: Path) -> Path:
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError(f"需要普通目录：{path}")
    return path


def _record(path: Path) -> dict:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"需要普通 JSON 文件：{path}")
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"需要 JSON 对象：{path}")
    return data


def _versioned_record(path: Path) -> dict:
    data = _record(path)
    version = data.get("format_version")
    if type(version) is not int or version != FORMAT_VERSION:
        raise ValueError(f"不支持的格式版本 {version!r}：{path}")
    return data


def _state(data: dict) -> dict:
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("task"), dict)
        or not isinstance(data.get("step"), str)
        or not isinstance(data.get("tool_calls"), list)
    ):
        raise ValueError("状态需要 task 对象、step 字符串和 tool_calls 数组")
    return data


def _check_separate(run: Path, workspace: Path) -> None:
    if run.is_relative_to(workspace) or workspace.is_relative_to(run):
        raise ValueError(f"会话目录与工作区路径重叠：{run}、{workspace}")


def _session_info(run: Path) -> dict | None:
    path = run / "session.json"
    if not os.path.lexists(path):
        return None
    info = _versioned_record(path)
    _identifier(info.get("root_checkpoint_id"), "原始检查点 ID")
    workspace = info.get("workspace")
    if not isinstance(workspace, str) or not Path(workspace).is_absolute() or ".." in Path(workspace).parts:
        raise ValueError(f"会话缺少有效的工作区绝对路径：{path}")
    _check_separate(run.resolve(), Path(workspace))
    _directory(run / "checkpoints")
    _directory(run / "branches")
    return info


def _read_checkpoint(run: Path, checkpoint_id: str, info: dict) -> tuple[Path, dict]:
    path = _directory(run / "checkpoints" / _identifier(checkpoint_id, "检查点 ID"))
    metadata = _record(path / "checkpoint.json")
    if metadata.get("id") != checkpoint_id or metadata.get("root_checkpoint_id") != info["root_checkpoint_id"]:
        raise ValueError(f"检查点引用与会话不符：{path}")
    manifest = _versioned_record(path / "manifest.json")
    if not isinstance(manifest.get("entries"), dict):
        raise ValueError(f"文件清单缺少 entries 对象：{path}")
    _directory(path / "files")
    return path, manifest["entries"]


def _legacy_checkpoint_dir(run: Path) -> Path:
    path = _directory(run / "checkpoint")
    _directory(path / "files")
    return path


def _branch_record(run: Path, name: str, info: dict | None) -> tuple[Path, dict | None]:
    name = _identifier(name, "分支名")
    if info is None:
        _legacy_checkpoint_dir(run)
    path = _directory(_directory(run / "branches") / name)
    _directory(path / "files")
    if info is None:
        return path, None
    metadata = _record(path / "branch.json")
    if metadata.get("name") != name or metadata.get("root_checkpoint_id") != info["root_checkpoint_id"]:
        raise ValueError(f"分支引用与会话不符：{path}")
    _identifier(metadata.get("checkpoint_id"), "检查点 ID")
    return path, metadata


def _require_unused(path: Path) -> None:
    if os.path.lexists(path):
        raise FileExistsError(f"名称已存在：{path}")


def _publish(staged: Path, destination: Path) -> None:
    # 已发布的对象目录始终非空；两个发布者竞争时，rename 只允许其中一个成功。
    _require_unused(destination)
    staged.rename(destination)


def create_checkpoint(
    run: Path,
    *,
    workspace: Path | None = None,
    from_branch: str | None = None,
    checkpoint_id: str | None = None,
    state: dict | None = None,
) -> str:
    """从原工作区或已发布的分支保存一份 v1 检查点。"""
    if (workspace is None) == (from_branch is None):
        raise ValueError("必须选择一个检查点来源：工作区或分支")
    if checkpoint_id is None:
        checkpoint_id = f"cp-{uuid4().hex}"
    _identifier(checkpoint_id, "检查点 ID")
    run = _resolved(run, strict=False)
    if workspace is not None:
        workspace = _directory(_resolved(workspace))
        _check_separate(run, workspace)
    info = None
    session_mode = 0o700
    if run.exists():
        if any(run.iterdir()):
            info = _session_info(run)
            if info is None:
                raise ValueError(f"目录已被使用，创建会话需要新目录或空目录：{run}")
        else:
            session_mode &= run.stat().st_mode

    parent_id = None
    environment = None
    if from_branch is not None:
        if state is not None:
            raise ValueError("从分支建检查点时必须继承已保存的状态")
        if info is None:
            raise ValueError(f"没有可恢复的 v1 会话：{run}")
        branch, metadata = _branch_record(run, from_branch, info)
        parent_id = metadata["checkpoint_id"]
        environment = metadata.get("environment")
        source = branch / "files"
        state = _record(branch / "state.json")
    else:
        source = workspace
        if info is not None and str(source) != info["workspace"]:
            raise ValueError(f"工作区与会话记录不符：{source}")
        if state is None:
            state = {"task": {}, "step": "checkpoint", "tool_calls": []}
    _state(state)

    if info is None:
        run.parent.mkdir(parents=True, exist_ok=True)
        staging_parent = run.parent
    else:
        _require_unused(run / "checkpoints" / checkpoint_id)
        staging_parent = run
    with TemporaryDirectory(dir=staging_parent, prefix=".worldline-") as staging:
        staged_run = Path(staging) / "session"
        staged_run.mkdir(mode=0o700)
        checkpoint = staged_run / "checkpoints" / checkpoint_id
        checkpoint.mkdir(parents=True)
        entries = snapshots.capture_tree(source, checkpoint / "files")
        write_json(checkpoint / "manifest.json", {"format_version": FORMAT_VERSION, "entries": entries})
        write_json(checkpoint / "state.json", state)
        metadata = {
            "id": checkpoint_id,
            "parent_checkpoint_id": parent_id,
            "source_branch": from_branch,
            "root_checkpoint_id": checkpoint_id if info is None else info["root_checkpoint_id"],
        }
        if environment is not None:
            metadata["environment"] = environment
        write_json(checkpoint / "checkpoint.json", metadata)
        if info is None:
            (staged_run / "branches").mkdir()
            write_json(staged_run / "session.json", {
                "format_version": FORMAT_VERSION,
                "workspace": str(source),
                "root_checkpoint_id": checkpoint_id,
            })
            staged_run.chmod(session_mode)
            try:
                staged_run.rename(run)
            except OSError as error:
                if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
                # 同一工作区的另一份导入先发布了会话，沿用它的原始基线。
                info = _session_info(run)
                if info is None or info["workspace"] != str(source):
                    raise ValueError(f"会话目录已被其他任务使用：{run}") from error
                metadata["root_checkpoint_id"] = info["root_checkpoint_id"]
                write_json(checkpoint / "checkpoint.json", metadata)
            else:
                return checkpoint_id
        _publish(checkpoint, run / "checkpoints" / checkpoint_id)
    return checkpoint_id


def checkpoint(run: Path, state: dict) -> None:
    """按旧演示格式发布 run/workspace 的检查点。"""
    if _session_info(run) is not None:
        raise ValueError("v1 会话需要使用 create_checkpoint")
    snapshot = run / "checkpoint"
    _require_unused(snapshot)
    with TemporaryDirectory(dir=run, prefix=".worldline-") as staging:
        ready = Path(staging) / "checkpoint"
        shutil.copytree(_directory(run / "workspace"), ready / "files", symlinks=True)
        write_json(ready / "state.json", state)
        _publish(ready, snapshot)


def _engine_session(run: Path) -> tuple[str, Path]:
    """在首次启用 C++ 时为已有的 v0、v1 会话分配持久 ID。"""
    directory = run / "engine"
    if not os.path.lexists(directory):
        with TemporaryDirectory(dir=run, prefix=".worldline-") as staging:
            ready = Path(staging) / "engine"
            ready.mkdir(mode=0o700)
            write_json(ready / "session.json", {"session_id": uuid4().hex})
            try:
                _publish(ready, directory)
            except OSError as error:
                if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
    info = _record(_directory(directory) / "session.json")
    return _identifier(info.get("session_id"), "会话 ID"), directory / f"{uuid4().hex}.jsonl"


def run_branch(
    run: Path, name: str, execute: Callable[..., None], *,
    checkpoint_id: str | None = None, engine: Path | None = None, isolated: bool = False,
) -> None:
    if isolated and (engine is None or checkpoint_id is None):
        raise ValueError("Linux 隔离需要 C++ 引擎和 v1 检查点")
    name = _identifier(name, "分支名")
    run = _resolved(run)
    info = _session_info(run)
    branches = run / "branches"
    expected_entries = None
    if info is None:
        if checkpoint_id is not None:
            raise ValueError("指定检查点 ID 需要 v1 会话")
        snapshot = _legacy_checkpoint_dir(run)
        branches.mkdir(exist_ok=True)
        _directory(branches)
    else:
        if checkpoint_id is None:
            raise ValueError("v1 分支必须指定检查点 ID")
        snapshot, expected_entries = _read_checkpoint(run, checkpoint_id, info)
    destination = branches / name
    _require_unused(destination)
    state = _record(snapshot / "state.json")
    if info is not None:
        _state(state)
    with TemporaryDirectory(dir=run, prefix=".worldline-") as staging:
        branch = Path(staging) / name
        branch.mkdir()
        if expected_entries is None:
            shutil.copytree(snapshot / "files", branch / "files", symlinks=True)
        else:
            restored = snapshots.capture_tree(snapshot / "files", branch / "files")
            if restored != expected_entries:
                changed = restored.keys() ^ expected_entries.keys()
                if not changed:
                    changed = {key for key in restored if restored[key] != expected_entries[key]}
                raise ValueError(f"检查点文件与清单不符：{min(changed)}")
        files = branch / "files"
        environment = None
        if engine is None:
            execute(files, state)
        else:
            session_id, log = _engine_session(run)
            with engine_client.connect(engine, files, session_id, name, log, isolated=isolated) as client:
                if isolated:
                    environment = client.capabilities
                execute(files, state, engine=client)
        if info is not None:
            _state(state)
        write_json(branch / "state.json", state)
        if info is not None:
            metadata = {
                "name": name,
                "checkpoint_id": checkpoint_id,
                "root_checkpoint_id": info["root_checkpoint_id"],
            }
            if environment is not None:
                metadata["environment"] = environment
            write_json(branch / "branch.json", metadata)
        _publish(branch, destination)


def branch_names(run: Path) -> list[str]:
    info = _session_info(run)
    branches = run / "branches"
    if info is None:
        _legacy_checkpoint_dir(run)
        if not branches.exists():
            return []
    marker = "state.json" if info is None else "branch.json"
    return sorted(
        path.name for path in _directory(branches).iterdir()
        if not path.is_symlink() and path.is_dir() and (path / marker).is_file()
    )


def branch_state(run: Path, name: str) -> dict:
    info = _session_info(run)
    path, _ = _branch_record(run, name, info)
    data = _record(path / "state.json")
    return data if info is None else _state(data)


def review_paths(run: Path, name: str) -> tuple[Path, Path, Path, Path]:
    """返回比较基线、原始基线、候选目录、原工作区。"""
    run = _resolved(run)
    info = _session_info(run)
    branch, metadata = _branch_record(run, name, info)
    if info is None:
        files = run / "checkpoint/files"
        return files, files, branch / "files", run / "workspace"
    parent, _ = _read_checkpoint(run, metadata["checkpoint_id"], info)
    root = parent
    if metadata["checkpoint_id"] != info["root_checkpoint_id"]:
        root, _ = _read_checkpoint(run, info["root_checkpoint_id"], info)
    return parent / "files", root / "files", branch / "files", Path(info["workspace"])


def _entry(path: Path) -> tuple[int, bytes]:
    """读取用于比较的单个条目。链接的内容是目标名称。"""
    try:
        kind = stat.S_IFMT(path.lstat().st_mode)
    except FileNotFoundError:
        return 0, b""
    if kind == stat.S_IFLNK:
        return kind, os.fsencode(os.readlink(path))
    if kind != stat.S_IFREG:
        return kind, b""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"读取时文件类型发生变化：{path}")
        return kind, stream.read()


def _check_filename(filename: str) -> None:
    if filename in ("", ".", "..") or Path(filename).name != filename:
        raise ValueError(f"需要工作区顶层的文件名：{filename!r}")


def file_diff(run: Path, name: str, filename: str, *, for_apply: bool = False) -> str:
    _check_filename(filename)
    parent, root, branch, _ = review_paths(run, name)
    before = _entry((root if for_apply else parent) / filename)
    after = _entry(branch / filename)
    if before == after:
        return ""
    if before[0] != stat.S_IFREG or after[0] != stat.S_IFREG:
        return f"{filename} 的类型或存在状态不同，本版仅写回既有普通文件。\n"
    try:
        old_text = before[1].decode("utf-8")
        new_text = after[1].decode("utf-8")
    except UnicodeDecodeError:
        return f"{filename} 的二进制内容不同（{len(before[1])} → {len(after[1])} 字节）。\n"
    lines = unified_diff(
        old_text.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=f"checkpoint/{filename}",
        tofile=f"{name}/{filename}",
    )
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)


def verify_original(target: Path, baseline_stat: os.stat_result, baseline_bytes: bytes) -> None:
    conflict = ConflictError(f"写回冲突：{target} 与检查点不同")
    try:
        if os.path.realpath(target.parent, strict=True) != os.path.abspath(target.parent):
            raise conflict
        if not stat.S_ISDIR(target.parent.lstat().st_mode):
            raise conflict
        current = target.lstat()
        if (
            current.st_mode != baseline_stat.st_mode
            or current.st_mtime_ns != baseline_stat.st_mtime_ns
            or _entry(target) != (stat.S_IFREG, baseline_bytes)
        ):
            raise conflict
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise conflict from error
        raise


def apply_file(run: Path, name: str, filename: str) -> bool:
    _check_filename(filename)
    _, root, branch, workspace = review_paths(run, name)
    baseline = root / filename
    target = workspace / filename
    before = _entry(baseline)
    after = _entry(branch / filename)
    if before == after:
        return False
    if before[0] != stat.S_IFREG or after[0] != stat.S_IFREG:
        raise ValueError(f"本版只支持写回既有普通文件：{filename}")
    expected_stat = baseline.lstat()
    expected_bytes = before[1]
    verify_original(target, expected_stat, expected_bytes)

    # 先关闭完整的临时文件，再在同一文件系统内原子替换目标。
    staging = NamedTemporaryFile(dir=target.parent, prefix=".worldline-", delete=False)
    try:
        with staging:
            staging.write(after[1])
        os.chmod(staging.name, stat.S_IMODE(expected_stat.st_mode))
        verify_original(target, expected_stat, expected_bytes)
        os.replace(staging.name, target)
    finally:
        Path(staging.name).unlink(missing_ok=True)
    return True
