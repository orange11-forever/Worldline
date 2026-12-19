"""从封存的文件清单计算变更。分支审阅和整批写回共用同一份分类。"""

from dataclasses import dataclass
from difflib import unified_diff
import hashlib
import json
import os
from pathlib import Path
import stat

from . import snapshots


def digest(record: dict) -> str:
    data = json.dumps(record, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def relative_path(name: str) -> Path:
    if (not isinstance(name, str) or "\0" in name
            or any(part in ("", ".", "..", ".git") for part in name.split("/"))):
        raise ValueError(f"无效的工作区相对路径：{name!r}")
    return Path(name)


def display(name: str) -> str:
    return name if name.isprintable() else repr(name)


def _operation(before: dict | None, after: dict | None) -> str | None:
    # 仅 mtime 的变化不产生改动。写回时仍然核对目标的原始 mtime。
    if before and after and before["type"] == after["type"]:
        if before["type"] == "file":
            if before["mode"] == after["mode"] and before["sha256"] == after["sha256"]:
                return None
        elif before["type"] == "directory" and before["mode"] == after["mode"]:
            return None
        elif before["type"] == "symlink" and before["target"] == after["target"]:
            return None
    if any(item and item["mode"] & 0o7000 for item in (before, after)):
        return "unsupported"
    if before is None and after["type"] == "directory" and after["mode"] & 0o700 == 0o700:
        return "mkdir"
    if any(item and item["type"] != "file" for item in (before, after)):
        return "unsupported"
    if before is None:
        return "add"
    return "delete" if after is None else "modify"


def changes(before: dict, after: dict) -> list[dict]:
    result = []
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        op = _operation(old, new)
        if op:
            result.append({"path": path, "op": op, "before": old, "after": new})
    return result


@dataclass(frozen=True)
class Candidate:
    name: str
    result_id: str
    state: dict
    parent: Path
    root: Path
    files: Path
    workspace: Path
    parent_entries: dict
    root_entries: dict
    entries: dict
    legacy: bool

    def changes(self, *, for_apply=False) -> list[dict]:
        items = changes(self.root_entries if for_apply else self.parent_entries, self.entries)
        if self.legacy:
            for item in items:
                if item["op"] != "modify" or item["before"]["mode"] != item["after"]["mode"]:
                    item["op"] = "unsupported"
        return items


def _text(root: Path, path: Path, item: dict | None) -> tuple[str | None, str]:
    if not item:
        return "", "不存在"
    with snapshots.open_directory(root / path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"审阅时文件已变化：{path}")
            summary = f"{info.st_size} 字节，SHA-256 {item['sha256'][:12]}"
            # 避免让大文件的逐行比较耗尽宿主内存。
            if info.st_size > 1024 * 1024:
                return None, summary
            data = source.read(1024 * 1024 + 1)
    if hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise ValueError(f"审阅时文件已变化：{path}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, summary
    if any(not c.isprintable() and c not in "\t\n\r" for c in text):
        return None, summary
    return text, summary


_LABELS = {"modify": "修改", "delete": "删除", "add": "新增", "mkdir": "新增目录", "unsupported": "不支持"}


def format_change(candidate: Candidate, change: dict, *, for_apply=False) -> str:
    path = relative_path(change["path"])
    name = display(change["path"])
    op, old, new = change["op"], change["before"], change["after"]
    title = f"{_LABELS[op]} {name}"
    if op == "unsupported":
        kinds = [item["type"] if item else "不存在" for item in (old, new)]
        return f"{title}（{kinds[0]} → {kinds[1]}，类型或权限变更无法写回）\n"
    if op == "mkdir":
        return f"{title}（{new['mode']:04o}）\n"
    if old and new and old["mode"] != new["mode"]:
        title += f"（权限 {old['mode']:04o} → {new['mode']:04o}）"
    elif not old:
        title += f"（权限 {new['mode']:04o}）"
    base = candidate.root if for_apply else candidate.parent
    before, left = _text(base, path, old)
    after, right = _text(candidate.files, path, new)
    if before is None or after is None:
        return f"{title}（二进制或大文件，{left} → {right}）\n"
    lines = unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"checkpoint/{name}" if old else "/dev/null",
        tofile=f"{candidate.name}/{name}" if new else "/dev/null",
    )
    return title + "\n" + "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines
    )
