"""可信演示动作。所有文件名和可执行的方案都由程序固定。"""

import json
import re
from functools import partial
from pathlib import Path

from .session import read_json, write_json


POLICY = "policy.json"
DEFAULT_RESPONSES = ("timeout", "timeout", "ok")
_WHITESPACE = re.compile(r"[ \t\r\n]*")


def seed_workspace(workspace: Path) -> dict:
    workspace.mkdir()
    policy = workspace / POLICY
    write_json(policy, {"max_attempts": 1})
    return {
        "task": {
            "goal": "让请求在连续两次超时后仍有机会成功",
            "responses": list(DEFAULT_RESPONSES),
        },
        "step": "choose_plan",
        "tool_calls": [{"tool": "read_policy", "path": POLICY, "result": read_json(policy)}],
    }


def _set_attempt_limit(policy: Path, limit: int) -> int:
    text = policy.read_bytes().decode("utf-8")
    settings = json.loads(text)
    if not isinstance(settings, dict) or type(settings.get("max_attempts")) is not int:
        raise ValueError(f"{POLICY} 需要整数字段 max_attempts")

    # JSON 已通过语法检查。只替换顶层目标值的字符，保留其他数值的精度和文件的原始格式。
    decoder = json.JSONDecoder()
    cursor = text.index("{") + 1
    span = None
    while True:
        key, end_key = decoder.raw_decode(text, _WHITESPACE.match(text, cursor).end())
        start = _WHITESPACE.match(text, text.index(":", end_key) + 1).end()
        _, end = decoder.raw_decode(text, start)
        if key == "max_attempts":
            if span is not None:
                raise ValueError(f"{POLICY} 含有重复的 max_attempts")
            span = start, end
        separator = _WHITESPACE.match(text, end).end()
        if text[separator] == "}":
            break
        cursor = separator + 1
    start, end = span
    policy.write_bytes((text[:start] + str(limit) + text[end:]).encode("utf-8"))
    return settings["max_attempts"]


def run_retry_plan(workspace: Path, state: dict, *, limit: int) -> None:
    policy = workspace / POLICY
    if policy.is_symlink() or not policy.is_file():
        raise ValueError(f"重试方案需要分支内的普通文件 {POLICY}")
    responses = state["task"].get("responses", DEFAULT_RESPONSES)
    if not isinstance(responses, (list, tuple)) or any(r not in ("timeout", "ok") for r in responses):
        raise ValueError("重试方案的 task.responses 应为包含 timeout 或 ok 的列表")

    before = _set_attempt_limit(policy, limit)
    state["tool_calls"].append(
        {
            "tool": "set_max_attempts",
            "path": POLICY,
            "args": {"limit": limit},
            "result": {"before": before, "after": limit},
        }
    )

    # 从分支文件重新加载配置，用检查点内的响应重放一次请求。
    attempt_limit = read_json(policy)["max_attempts"]
    observed = []
    for response in responses[:attempt_limit]:
        observed.append(response)
        if response == "ok":
            break
    passed = "ok" in observed
    reason = None
    if not passed:
        reason = f"{len(observed)} 次尝试均超时" if observed else "没有可重放的响应"
    state["tool_calls"].append({"tool": "replay_request", "result": {"observed": observed}})
    state["result"] = {
        "test": "连续两次超时后恢复",
        "passed": passed,
        "reason": reason,
    }
    state["step"] = "finished"


def inspect_workspace(workspace: Path, state: dict) -> None:
    entries = sorted(path.name for path in workspace.iterdir())
    state["tool_calls"].append({"tool": "list_entries", "result": {"entries": entries}})
    state["result"] = {"summary": f"已列出分支工作区的 {len(entries)} 个顶层条目"}
    state["step"] = "finished"


PLANS = {"A": partial(run_retry_plan, limit=3), "B": partial(run_retry_plan, limit=2)}
ACTIONS = {"inspect": inspect_workspace, **PLANS}
