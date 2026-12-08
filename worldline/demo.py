"""可信演示动作。所有文件名和可执行的方案都由程序固定。"""

from functools import partial
from pathlib import Path

from .session import read_json, write_json


POLICY = "policy.json"


def seed_workspace(workspace: Path) -> dict:
    workspace.mkdir()
    policy = workspace / POLICY
    write_json(policy, {"max_attempts": 1})
    return {
        "task": {
            "goal": "让请求在连续两次超时后仍有机会成功",
            "responses": ["timeout", "timeout", "ok"],
        },
        "step": "choose_plan",
        "tool_calls": [{"tool": "read_policy", "path": POLICY, "result": read_json(policy)}],
    }


def run_retry_plan(workspace: Path, state: dict, *, limit: int) -> None:
    policy = workspace / POLICY
    before = read_json(policy)["max_attempts"]
    write_json(policy, {"max_attempts": limit})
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
    for response in state["task"]["responses"][:attempt_limit]:
        observed.append(response)
        if response == "ok":
            break
    passed = "ok" in observed
    state["tool_calls"].append({"tool": "replay_request", "result": {"observed": observed}})
    state["result"] = {
        "test": "连续两次超时后恢复",
        "passed": passed,
        "reason": None if passed else f"{len(observed)} 次尝试均超时，未等到第三次成功响应",
    }
    state["step"] = "finished"


PLANS = {"A": partial(run_retry_plan, limit=3), "B": partial(run_retry_plan, limit=2)}
