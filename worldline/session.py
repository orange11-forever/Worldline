"""本地目录后端。检查点、分支和原工作区各自拥有独立的文件。"""

import errno
import json
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from . import engine_client, review, snapshots
from .workspace import ConflictError, Workspace, locked, prepare_file, sync_directory


FORMAT_VERSION = 1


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
    if "directory_ids" in info:
        identities = info["directory_ids"]
        if (not isinstance(identities, dict) or "." not in identities
                or any(not isinstance(pair, list) or len(pair) != 2
                       or any(type(n) is not int or n < 0 for n in pair) for pair in identities.values())):
            raise ValueError(f"原工作区目录身份无效：{path}")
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
    if info is None and not os.path.lexists(path / "branch.json"):
        return path, None
    metadata = _record(path / "branch.json")
    if metadata.get("name") != name or metadata.get("root_checkpoint_id") != (info and info["root_checkpoint_id"]):
        raise ValueError(f"分支引用与会话不符：{path}")
    if info is not None:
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
    source_result = None
    if from_branch is not None:
        if state is not None:
            raise ValueError("从分支建检查点时必须继承已保存的状态")
        if info is None:
            raise ValueError(f"没有可恢复的 v1 会话：{run}")
        branch, metadata = _branch_record(run, from_branch, info)
        parent_id = metadata["checkpoint_id"]
        environment = metadata.get("environment")
        source = branch / "files"
        source_result = review_branch(run, from_branch)
        state = source_result.state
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
        directory_ids = {} if info is None else None
        entries = snapshots.capture_tree(source, checkpoint / "files", directory_ids=directory_ids)
        if source_result and not source_result.legacy and entries != source_result.entries:
            raise ValueError("创建检查点时分支文件与封存结果不符")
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
                "directory_ids": directory_ids,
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
        metadata = {
            "name": name,
            "checkpoint_id": checkpoint_id,
            "root_checkpoint_id": info and info["root_checkpoint_id"],
        }
        if environment is not None:
            metadata["environment"] = environment
        if expected_entries is None:
            expected_entries = snapshots.capture_tree(snapshot / "files")
        baseline = expected_entries
        if info and checkpoint_id != info["root_checkpoint_id"]:
            _, baseline = _read_checkpoint(run, info["root_checkpoint_id"], info)
        # 工具进程已回收，连同状态和两份基线一次发布。结果 ID 绑定整个封存记录。
        result = {
            "format_version": FORMAT_VERSION, "nonce": uuid4().hex, "branch": metadata.copy(),
            "session_sha256": review.digest(info or {}),
            "entries": snapshots.capture_tree(files), "state_sha256": review.digest(state),
            "parent_sha256": review.digest(expected_entries), "baseline_sha256": review.digest(baseline),
        }
        metadata["result_id"] = review.digest(result)
        write_json(branch / "result.json", result)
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
    return review_branch(run, name).state


def review_paths(run: Path, name: str) -> tuple[Path, Path, Path, Path]:
    """返回比较基线、原始基线、候选目录、原工作区。"""
    run = _resolved(run)
    info = _session_info(run)
    branch, metadata = _branch_record(run, name, info)
    return _sources(run, info, branch, metadata)


def _sources(run: Path, info: dict | None, branch: Path, metadata: dict | None):
    if info is None:
        files = run / "checkpoint/files"
        return files, files, branch / "files", run / "workspace"
    parent, _ = _read_checkpoint(run, metadata["checkpoint_id"], info)
    root = parent
    if metadata["checkpoint_id"] != info["root_checkpoint_id"]:
        root, _ = _read_checkpoint(run, info["root_checkpoint_id"], info)
    return parent / "files", root / "files", branch / "files", Path(info["workspace"])


def review_branch(run: Path, name: str) -> review.Candidate:
    """重新核对封存记录。旧版会话仍只授权审阅和写回 policy.json。"""
    run = _resolved(run)
    info = _session_info(run)
    branch, metadata = _branch_record(run, name, info)
    parent, root, files, workspace = _sources(run, info, branch, metadata)
    metadata = metadata or {}
    state = _record(branch / "state.json")
    result_id = metadata.pop("result_id", None)
    legacy = result_id is None and not os.path.lexists(branch / "result.json")
    if not legacy:
        result = _versioned_record(branch / "result.json")
        if (review.digest(result) != result_id or result.get("branch") != metadata
                or result.get("session_sha256") != review.digest(info or {})
                or result.get("state_sha256") != review.digest(state)):
            raise ValueError(f"分支 {name} 的状态或引用与封存结果不符")
    if metadata.get("checkpoint_id") is not None:
        _state(state)
    entries = snapshots.capture_tree(files)
    previous = snapshots.capture_tree(parent)
    baseline = previous if parent == root else snapshots.capture_tree(root)
    if legacy:
        def policy_only(items):
            return {key: item for key, item in items.items() if key == "policy.json"}
        entries, previous, baseline = map(policy_only, (entries, previous, baseline))
        result_id = review.digest({"name": name, "entries": entries, "baseline": baseline, "state": state})
    elif (result.get("entries") != entries or result.get("parent_sha256") != review.digest(previous)
          or result.get("baseline_sha256") != review.digest(baseline)):
        raise ValueError(f"分支 {name} 的文件或基线与封存结果不符")
    return review.Candidate(name, result_id, state, parent, root, files, workspace,
                            previous, baseline, entries, legacy)


def file_diff(run: Path, name: str, filename: str, *, for_apply: bool = False) -> str:
    """保留单路径审阅接口。批量 CLI 仅加载一次完整候选。"""
    review.relative_path(filename)
    candidate = review_branch(run, name)
    for change in candidate.changes(for_apply=for_apply):
        if change["path"] == filename:
            return review.format_change(candidate, change, for_apply=for_apply)
    return ""


def _save_journal(directory: Path, record: dict) -> None:
    """先同步文件，再替换日志并同步目录。每次修改目标的前后都记录进度。"""
    record["written"] = record["progress"].count("written")
    # 路径和前后清单只写一次。逐条提交时只重写进度及其校验值。
    data = {key: value for key, value in record.items() if key not in ("parents", "changes")}
    data["checksum"] = review.digest(data)
    temporary = NamedTemporaryFile(mode="w", dir=directory, prefix=".journal-", delete=False)
    try:
        with temporary:
            json.dump(data, temporary, sort_keys=True)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary.name, directory / "journal.json")
        sync_directory(directory)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def _pending(directory: Path) -> tuple[Path, dict] | None:
    active = None
    for path in directory.iterdir():
        if path.name.startswith(".worldline-"):
            continue  # 准备期间退出，尚未获得改动工作区的权限。
        record = _versioned_record(_directory(path) / "journal.json")
        checksum = record.pop("checksum", None)
        if checksum != review.digest(record) or record.get("transaction_id") != path.name:
            raise ValueError(f"写回日志校验失败：{path}")
        if record["status"] in ("applying", "rolling_back"):
            if active:
                raise ValueError("会话中存在多个未完成写回，请检查日志")
            plan = _versioned_record(path / "plan.json")
            if (review.digest(plan) != record["plan_sha256"]
                    or len(plan["changes"]) != len(record["progress"])):
                raise ValueError(f"写回计划校验失败：{path}")
            record.update(changes=plan["changes"], parents=plan["parents"])
            active = path, record
    return active


def _conflicts(work: Workspace, record: dict) -> list[str]:
    """只读预检所有路径。尚未创建的父目录本身也须通过不存在检查。"""
    missing = set()
    conflicts = []
    for item, phase in zip(record["changes"], record["progress"]):
        path = review.relative_path(item["path"])
        expected = item["after"] if phase == "written" else item["before"]
        if expected is None and item["op"] == "mkdir":
            missing.add(path)
        if expected is None and any(parent in missing for parent in path.parents):
            continue
        if phase not in ("pending", "written") or not work.matches(
            item["path"], expected, record["parents"], writable=phase == "pending"
        ):
            conflicts.append(item["path"])
    return conflicts


def _prepare(directory: Path, work: Workspace, candidate: review.Candidate) -> tuple[Path, dict]:
    changes = candidate.changes(for_apply=True)
    parents = {}
    for item in changes:
        for parent in review.relative_path(item["path"]).parents:
            entry = candidate.root_entries.get(str(parent)) or candidate.entries.get(str(parent))
            if entry and entry["type"] == "directory":
                parents[str(parent)] = entry["mode"]
    transaction = directory / uuid4().hex
    plan = {"format_version": FORMAT_VERSION, "changes": changes, "parents": parents}
    record = {
        "format_version": FORMAT_VERSION, "transaction_id": transaction.name,
        "branch": candidate.name, "result_id": candidate.result_id, "workspace": str(work.path),
        "changes": changes, "parents": parents, "progress": ["pending"] * len(changes),
        "status": "applying", "conflicts": [], "plan_sha256": review.digest(plan),
    }
    unsupported = [item["path"] for item in changes if item["op"] == "unsupported"]
    conflicts = unsupported or _conflicts(work, record)
    if conflicts:
        record.update(status="unsupported" if unsupported else "conflict", conflicts=conflicts)
    with TemporaryDirectory(dir=directory, prefix=".worldline-") as staging:
        staged = Path(staging)
        write_json(staged / "plan.json", plan)
        with (staged / "plan.json").open("rb") as stream:
            os.fsync(stream.fileno())
        if not conflicts:
            # 复制双向所需内容，恢复时无需依赖分支目录、原检查点或重新执行工具。
            for index, item in enumerate(changes):
                for side, source in (("before", candidate.root), ("after", candidate.files)):
                    entry = item[side]
                    if entry and entry["type"] == "file":
                        prepare_file(source, item["path"], entry, staged / f"{index}.{side}")
        _save_journal(staged, record)
        _publish(staged, transaction)
        sync_directory(directory)
    if conflicts:
        paths = "、".join(map(review.display, conflicts))
        if unsupported:
            raise ValueError(f"不支持这些变更，写入 0 项：{paths}")
        raise ConflictError(f"写回冲突，写入 0 项：{paths}")
    return transaction, record


def _temporary(record: dict, index: int) -> str:
    return f".worldline-{record['transaction_id']}-{index}"


def _reconcile(work: Workspace, record: dict, rollback: bool) -> None:
    # 进程可能在文件系统调用前或刚完成后退出，日志中的方向不能证明调用已生效。
    for index, phase in enumerate(record["progress"]):
        if phase not in ("writing", "undoing"):
            continue
        item = record["changes"][index]
        path = item["path"]
        if item["op"] == "modify":
            staged = item["before" if phase == "undoing" else "after"]
            try:
                work.discard_stage(path, record["parents"], _temporary(record, index), staged)
            except ConflictError:
                if not rollback:
                    raise
                record["progress"][index] = "preserved"
                continue
        if work.matches(path, item["before"], record["parents"]):
            record["progress"][index] = "pending" if phase == "writing" else "undone"
        elif work.matches(path, item["after"], record["parents"]):
            record["progress"][index] = "written"
        elif rollback:
            record["progress"][index] = "preserved"


def _check_payloads(directory: Path, record: dict, rollback: bool) -> None:
    """恢复之前核对整批所需内容，避免写到最后才发现暂存损坏。"""
    with snapshots.open_directory(directory) as parent:
        for index, (item, phase) in enumerate(zip(record["changes"], record["progress"])):
            for side in ("before", "after"):
                entry = item[side]
                if not entry or entry["type"] != "file":
                    continue
                if rollback and (phase != "written" or side != "before"):
                    continue
                if side == "after" and phase == "written":
                    continue
                path = Path(f"{index}.{side}")
                info = os.stat(path, dir_fd=parent, follow_symlinks=False)
                if (not stat.S_ISREG(info.st_mode)
                        or snapshots.file_digest(parent, path, info) != entry["sha256"]):
                    raise ValueError(f"写回暂存文件摘要不符：{item['path']}")


def _step(work: Workspace, directory: Path, record: dict, index: int, rollback: bool) -> None:
    item = record["changes"][index]
    old, new = ("after", "before") if rollback else ("before", "after")
    record["progress"][index] = "undoing" if rollback else "writing"
    _save_journal(directory, record)
    try:
        work.install(item["path"], record["parents"], item[old], item[new],
                     directory / f"{index}.{new}", _temporary(record, index))
    except ConflictError:
        record["conflicts"] = [item["path"]]
        _save_journal(directory, record)
        raise
    record["progress"][index] = "undone" if rollback else "written"
    _save_journal(directory, record)


def _rollback(work: Workspace, directory: Path, record: dict) -> None:
    record["status"] = "rolling_back"
    _save_journal(directory, record)
    for index in reversed(range(len(record["changes"]))):
        if record["progress"][index] != "written":
            continue
        try:
            _step(work, directory, record, index, True)
        except ConflictError:
            # 新编辑或新目录成员属于用户。继续撤销其他可安全还原的路径。
            record["progress"][index] = "preserved"
            _save_journal(directory, record)
    kept = [item["path"] for item, phase in zip(record["changes"], record["progress"]) if phase == "preserved"]
    record.update(status="rollback_conflict" if kept else "rolled_back", conflicts=kept)
    _save_journal(directory, record)
    if kept:
        raise ConflictError("回滚时保留了用户改动：" + "、".join(map(review.display, kept)))


def _commit(work: Workspace, directory: Path, record: dict) -> None:
    def verify():
        conflicts = _conflicts(work, record)
        if conflicts:
            record["conflicts"] = conflicts
            _save_journal(directory, record)
            raise ConflictError("写回冲突，已停止提交：" + "、".join(map(review.display, conflicts)))

    verify()
    record["conflicts"] = []
    for index, phase in enumerate(record["progress"]):
        if phase == "pending":
            _step(work, directory, record, index, False)
    verify()
    record["status"] = "applied"
    _save_journal(directory, record)


def apply_branch(run: Path, name: str, *, result_id: str | None = None,
                 resume: bool = False, rollback: bool = False) -> dict:
    """显式选择整份结果。中断后只能按原选择继续或回滚。"""
    if resume and rollback:
        raise ValueError("继续写回与回滚不能同时指定")
    name = _identifier(name, "分支名")
    run = _resolved(run)
    info = _session_info(run)
    original = Path(info["workspace"]) if info else run / "workspace"
    with locked(original, (info or {}).get("directory_ids", {})) as work:
        directory = run / "writebacks"
        if not os.path.lexists(directory):
            directory.mkdir(mode=0o700)
            sync_directory(run)
        pending = _pending(_directory(directory))
        if resume or rollback:
            if pending is None:
                raise ValueError("没有未完成的写回")
            transaction, record = pending
            if (record["workspace"] != str(original) or record["branch"] != name
                    or (result_id is not None and result_id != record["result_id"])):
                raise ValueError("未完成的写回与工作区、分支或结果 ID 不符")
            if resume and record["status"] == "rolling_back":
                raise ValueError("回滚已开始，请使用 --rollback 继续")
            _reconcile(work, record, rollback)
            _check_payloads(transaction, record, rollback)
        else:
            if pending:
                raise ValueError(f"分支 {pending[1]['branch']} 的写回未完成，请选择 --resume 或 --rollback")
            candidate = review_branch(run, name)
            if result_id is not None and result_id != candidate.result_id:
                raise ValueError("结果 ID 与所选分支不符")
            transaction, record = _prepare(directory, work, candidate)
        try:
            if rollback:
                _rollback(work, transaction, record)
            else:
                _commit(work, transaction, record)
        except (ConflictError, OSError, ValueError) as error:
            if record["status"] in ("applying", "rolling_back"):
                hint = "--rollback" if rollback else "--resume 或 --rollback"
                raise ConflictError(f"{error}。写回未完成，请使用 apply 的 {hint} 选项") from error
            raise
        return record


def apply_file(run: Path, name: str, filename: str) -> bool:
    """兼容旧版单文件调用，拒绝将多文件选择隐式缩减为部分写回。"""
    review.relative_path(filename)
    candidate = review_branch(run, name)
    changes = candidate.changes(for_apply=True)
    if any(item["path"] != filename for item in changes):
        raise ValueError("多文件变更需要整批写回")
    return bool(apply_branch(run, name, result_id=candidate.result_id)["written"])
