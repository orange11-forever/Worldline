"""串行 JSONL 客户端。一个进程只处理一个分支，通信中断后不重发。"""

import json
import os
import re
import selectors
import subprocess
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, monotonic_ns
from uuid import uuid4


BINARY = Path(__file__).resolve().parents[1] / "build/engine/worldline-engine"
MAX_FRAME = 65536
TOOLS = {"list_entries", "set_max_attempts", "replay_request"}
LINUX_TOOLS = {"read_file", "edit_file", "run_tests"}


class EngineError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}：{message}")


def _exchange(process, frame: bytes, timeout: float) -> bytes:
    # 对整次收发设截止时间。单独等待可读再用 readline 会卡在不完整的行上。
    deadline = monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        def wait():
            remaining = deadline - monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise EngineError("timeout", "等待引擎应答超时")

        selector.register(process.stdin, selectors.EVENT_WRITE)
        pending = memoryview(frame)
        while pending:
            wait()
            pending = pending[os.write(process.stdin.fileno(), pending):]
        selector.unregister(process.stdin)
        selector.register(process.stdout, selectors.EVENT_READ)
        data = bytearray()
        while True:
            wait()
            chunk = os.read(process.stdout.fileno(), MAX_FRAME + 1)
            if not chunk:
                raise EngineError("engine_exited", "引擎未返回完整应答")
            data.extend(chunk)
            if len(data) > MAX_FRAME + 1 or (len(data) > MAX_FRAME and not data.endswith(b"\n")):
                raise EngineError("protocol_error", "引擎应答超过长度限制")
            if b"\n" in chunk:
                if data.find(b"\n") != len(data) - 1:
                    raise EngineError("protocol_error", "引擎返回多余数据")
                return bytes(data[:-1])


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("应答字段重复")
    return obj


def _valid_result(result: dict, request: dict, isolated: bool) -> bool:
    tool = request.get("tool")
    if tool is None:
        items = result.get("tools")
        if not isinstance(items, list) or not all(isinstance(t, str) for t in items):
            return False
        if isolated:
            return (result.keys() == {"backend", "tools", "test_profiles", "policy_version", "runtime"}
                    and result["backend"] == "linux" and sorted(items) == sorted(LINUX_TOOLS)
                    and type(result["policy_version"]) is int and result["policy_version"] == 1
                    and isinstance(result["runtime"], str)
                    and re.fullmatch(r"python-3\.[0-9]+\.[0-9]+", result["runtime"]) is not None
                    and result["test_profiles"] == ["python-unittest"])
        return result.keys() == {"tools"} and TOOLS.issubset(items)
    if tool == "read_file":
        return (result.keys() == {"content"} and isinstance(result["content"], str)
                and "\0" not in result["content"] and len(result["content"].encode()) <= 8192)
    if tool == "edit_file":
        content = request["args"].get("content")
        return (result.keys() == {"bytes_written"} and type(result["bytes_written"]) is int
                and isinstance(content, str) and result["bytes_written"] == len(content.encode()))
    if tool == "run_tests":
        return (result.keys() == {"exit_code", "stdout", "stderr", "truncated"}
                and type(result["exit_code"]) is int and 0 <= result["exit_code"] <= 255
                and isinstance(result["truncated"], bool)
                and all(isinstance(result[k], str) and len(result[k]) <= 4096 for k in ("stdout", "stderr")))
    if tool == "list_entries":
        names = result.get("entries")
        return (result.keys() == {"entries"} and isinstance(names, list)
                and all(isinstance(name, str) for name in names))
    if tool == "set_max_attempts":
        return (result.keys() == {"before", "after"}
                and type(result["before"]) is int and type(result["after"]) is int
                and result["after"] == request["args"]["limit"])
    observed = result.get("observed")
    return (result.keys() == {"observed"} and isinstance(observed, list)
            and observed == request["args"]["responses"][:len(observed)]
            and "ok" not in observed[:-1])


def _decode(data: bytes, request: dict, isolated: bool) -> dict:
    try:
        reply = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as error:
        raise EngineError("protocol_error", "引擎返回了无效 JSON") from error
    identity = {"version", "request_id", "session_id", "branch_id"}
    if (not isinstance(reply, dict) or type(reply.get("version")) is not int
            or any(reply.get(key) != request[key] for key in identity)):
        raise EngineError("protocol_error", "应答与请求的版本或 ID 不符")
    if reply.get("status") == "completed" and reply.keys() == identity | {"status", "result"}:
        result = reply.get("result")
        if isinstance(result, dict) and _valid_result(result, request, isolated):
            return reply
    if reply.get("status") == "error" and reply.keys() == identity | {"status", "error"}:
        info = reply.get("error")
        if (isinstance(info, dict) and info.keys() == {"code", "message"}
                and all(isinstance(v, str) and v for v in info.values())):
            return reply
    raise EngineError("protocol_error", "引擎应答的状态或结果无效")


class EngineClient:
    def __init__(self, process, session_id: str, branch_id: str, log, timeout: float, isolated: bool):
        self._process = process
        self._binding = {"version": 1, "session_id": session_id, "branch_id": branch_id}
        self._log = log
        self._timeout = timeout
        self._isolated = isolated
        self.capabilities = self._request("capabilities")["result"]

    def _request(self, op: str, **payload) -> dict:
        event = {**self._binding, "request_id": uuid4().hex, "op": op}
        request = {**event, **payload}
        frame = json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if len(frame) > MAX_FRAME:
            raise EngineError("frame_too_large", "引擎请求超过长度限制")

        # 只记录关联字段和终止原因。参数和返回值留在成功发布的分支状态里。
        if "tool" in payload:
            event["tool"] = payload["tool"]
        if self._isolated:
            event["backend"] = "linux"
        started = monotonic_ns()
        print(json.dumps({**event, "status": "started"}), file=self._log, flush=True)
        try:
            data = _exchange(self._process, frame + b"\n", self._timeout)
            reply = _decode(data, request, self._isolated)
        except OSError as error:
            event.update(status="unknown", code="engine_exited")
            raise EngineError("engine_exited", "引擎通信中断") from error
        except EngineError as error:
            event.update(status="unknown", code=error.code)
            raise
        except KeyboardInterrupt:
            event.update(status="unknown", code="cancelled" if self._isolated else "interrupted")
            raise
        else:
            event["status"] = reply["status"]
            if reply["status"] == "error":
                info = reply["error"]
                event["code"] = info["code"]
                raise EngineError(info["code"], info["message"])
            if payload.get("tool") == "run_tests":
                event["exit_code"] = reply["result"]["exit_code"]
                event["truncated"] = reply["result"]["truncated"]
            return reply
        finally:
            event["elapsed_us"] = (monotonic_ns() - started) // 1000
            print(json.dumps(event), file=self._log, flush=True)

    def run_tool(self, tool: str, args: dict) -> dict:
        if tool not in (LINUX_TOOLS if self._isolated else TOOLS):
            raise EngineError("unknown_tool", "未登记的内置工具")
        reply = self._request("run_tool", tool=tool, args=args)
        return {**reply, "tool": tool, "args": args}


def _finish(process, timeout: float) -> None:
    process.stdin.close()
    try:
        status = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise EngineError("timeout", "引擎未按时退出") from error
    if status:
        raise EngineError("engine_exited", f"引擎异常退出，退出码 {status}")
    if os.read(process.stdout.fileno(), 1):
        raise EngineError("protocol_error", "引擎退出时返回多余数据")


@contextmanager
def connect(binary: Path, workspace: Path, session_id: str, branch_id: str, log: Path, *,
            timeout: float | None = None, isolated: bool = False):
    """直接启动宿主指定的引擎。返回前必须确认进程正常退出。"""
    # 给引擎的 5 秒执行期限留出终止整个 PID 命名空间和回传应答的时间。
    if timeout is None:
        timeout = 8.0 if isolated else 5.0
    command = [binary.absolute(), session_id, branch_id]
    if isolated:
        command.append("--linux")
    with log.open("x", encoding="utf-8") as events:
        def lifecycle_error(op, code):
            print(json.dumps({
                "version": 1, "session_id": session_id, "branch_id": branch_id,
                "op": op, "status": "error", "code": code,
            }), file=events, flush=True)

        try:
            process = subprocess.Popen(
                command, cwd=workspace, env={}, start_new_session=isolated,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
            )
        except OSError as error:
            lifecycle_error("start_engine", "engine_unavailable")
            raise EngineError("engine_unavailable", f"无法启动引擎 {binary}：{error}") from error
        with process:
            try:
                os.set_blocking(process.stdin.fileno(), False)
                os.set_blocking(process.stdout.fileno(), False)
                client = EngineClient(process, session_id, branch_id, events, timeout, isolated)
                yield client
                try:
                    _finish(process, timeout)
                except EngineError as error:
                    lifecycle_error("stop_engine", error.code)
                    raise
            finally:
                if process.poll() is None:
                    if isolated:
                        process.terminate()
                        # 等引擎确认工具树退出，再允许宿主清理分支暂存目录。
                        try:
                            process.communicate(timeout=1)
                        except subprocess.TimeoutExpired:
                            process.kill()
                    else:
                        process.kill()
