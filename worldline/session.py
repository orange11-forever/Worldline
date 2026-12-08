"""本地目录后端。检查点、分支和原工作区各自拥有独立的文件。"""

import json
import os
import shutil
import stat
from collections.abc import Callable
from difflib import unified_diff
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory


class ConflictError(Exception):
    """原工作区的目标文件已偏离检查点。"""


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def checkpoint(run: Path, state: dict) -> None:
    snapshot = run / "checkpoint"
    shutil.copytree(run / "workspace", snapshot / "files")
    write_json(snapshot / "state.json", state)


def run_branch(run: Path, name: str, execute: Callable[[Path, dict], None]) -> None:
    branches = run / "branches"
    branches.mkdir(exist_ok=True)
    snapshot = run / "checkpoint"
    with TemporaryDirectory(dir=branches) as staging:
        branch = Path(staging) / name
        shutil.copytree(snapshot / "files", branch / "files")
        state = read_json(snapshot / "state.json")
        execute(branch / "files", state)
        write_json(branch / "state.json", state)
        branch.rename(branches / name)


def file_diff(run: Path, name: str, filename: str) -> str:
    baseline = run / "checkpoint" / "files" / filename
    candidate = run / "branches" / name / "files" / filename
    lines = unified_diff(
        baseline.read_text(encoding="utf-8").splitlines(keepends=True),
        candidate.read_text(encoding="utf-8").splitlines(keepends=True),
        fromfile=f"checkpoint/{filename}",
        tofile=f"{name}/{filename}",
    )
    return "".join(lines)


def verify_original(target: Path, baseline_stat: os.stat_result, baseline_bytes: bytes) -> None:
    conflict = ConflictError(f"写回冲突：{target} 与检查点不同")
    try:
        if not stat.S_ISDIR(target.parent.lstat().st_mode):
            raise conflict
        current = target.lstat()
        if (
            current.st_mode != baseline_stat.st_mode
            or current.st_mtime_ns != baseline_stat.st_mtime_ns
            or target.read_bytes() != baseline_bytes
        ):
            raise conflict
    except (FileNotFoundError, NotADirectoryError) as error:
        raise conflict from error


def apply_file(run: Path, name: str, filename: str) -> None:
    baseline = run / "checkpoint" / "files" / filename
    target = run / "workspace" / filename
    candidate = run / "branches" / name / "files" / filename
    expected_stat = baseline.stat()
    expected_bytes = baseline.read_bytes()
    proposed_bytes = candidate.read_bytes()
    verify_original(target, expected_stat, expected_bytes)
    if proposed_bytes == expected_bytes:
        return

    # 先关闭完整的临时文件，再在同一文件系统内原子替换目标。
    staging = NamedTemporaryFile(dir=target.parent, prefix=".worldline-", delete=False)
    try:
        with staging:
            staging.write(proposed_bytes)
        os.chmod(staging.name, stat.S_IMODE(expected_stat.st_mode))
        verify_original(target, expected_stat, expected_bytes)
        os.replace(staging.name, target)
    finally:
        Path(staging.name).unlink(missing_ok=True)
