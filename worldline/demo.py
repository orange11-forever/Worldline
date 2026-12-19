"""可信演示动作。所有文件名和可执行的方案都由程序固定。"""

import json
import re
from functools import partial
from pathlib import Path

from .engine_client import EngineClient, LINUX_TOOLS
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


def _local_retry(policy: Path, limit: int, responses) -> tuple[dict, dict]:
    if policy.is_symlink() or not policy.is_file():
        raise ValueError(f"重试方案需要分支内的普通文件 {POLICY}")
    before = _set_attempt_limit(policy, limit)
    edit = {
        "tool": "set_max_attempts",
        "args": {"limit": limit},
        "result": {"before": before, "after": limit},
    }

    # 从分支文件重新加载配置，用检查点内的响应重放一次请求。
    attempt_limit = read_json(policy)["max_attempts"]
    observed = []
    for response in responses[:attempt_limit]:
        observed.append(response)
        if response == "ok":
            break
    return edit, {"tool": "replay_request", "result": {"observed": observed}}


def run_retry_plan(
    workspace: Path, state: dict, *, limit: int, engine: EngineClient | None = None,
) -> None:
    responses = state["task"].get("responses", DEFAULT_RESPONSES)
    if not isinstance(responses, (list, tuple)) or any(r not in ("timeout", "ok") for r in responses):
        raise ValueError("重试方案的 task.responses 应为包含 timeout 或 ok 的列表")
    if engine is None:
        edit, replay = _local_retry(workspace / POLICY, limit, responses)
    else:
        edit = engine.run_tool("set_max_attempts", {"limit": limit})
        replay = engine.run_tool("replay_request", {"responses": list(responses)})
    edit["path"] = POLICY
    state["tool_calls"].extend([edit, replay])
    observed = replay["result"]["observed"]
    passed = "ok" in observed
    reason = None
    if not passed:
        reason = f"{len(observed)} 次尝试均超时" if observed else "没有可重放的响应"
    state["result"] = {
        "test": "连续两次超时后恢复",
        "passed": passed,
        "reason": reason,
    }
    state["step"] = "finished"


def inspect_workspace(workspace: Path, state: dict, *, engine: EngineClient | None = None) -> None:
    if engine is None:
        entries = sorted(path.name for path in workspace.iterdir())
        call = {"tool": "list_entries", "result": {"entries": entries}}
    else:
        call = engine.run_tool("list_entries", {})
        entries = call["result"]["entries"]
    state["tool_calls"].append(call)
    state["result"] = {"summary": f"已列出分支工作区的 {len(entries)} 个顶层条目"}
    state["step"] = "finished"


PLANS = {"A": partial(run_retry_plan, limit=3), "B": partial(run_retry_plan, limit=2)}
ACTIONS = {"inspect": inspect_workspace, **PLANS}


def linux_plan(actions: object):
    """只接受工具意图。归属字段、测试命令、工作目录和权限均由宿主绑定。"""
    if not isinstance(actions, list) or not 1 <= len(actions) <= 31:
        raise ValueError("Linux 动作文件需要含 1 至 31 项的 JSON 数组")
    for item in actions:
        if (not isinstance(item, dict) or item.keys() != {"tool", "args"}
                or not isinstance(item["tool"], str) or item["tool"] not in LINUX_TOOLS
                or not isinstance(item["args"], dict)):
            raise ValueError("每项只能含已登记的 tool 字符串和 args 对象")
    return partial(_run_linux, actions=actions)


def _run_linux(workspace: Path, state: dict, *, engine: EngineClient, actions: list) -> None:
    for item in actions:
        call = engine.run_tool(item["tool"], item["args"])
        state["tool_calls"].append(call)
    if call["tool"] == "run_tests":
        code = call["result"]["exit_code"]
        state["result"] = {
            "test": call["args"]["profile"],
            "passed": code == 0,
            "reason": None if code == 0 else f"退出码 {code}，详细输出见分支 state.json 的工具记录",
        }
    else:
        state["result"] = {"summary": f"已完成 {len(actions)} 项隔离动作，详见分支 state.json"}
    state["step"] = "finished"
