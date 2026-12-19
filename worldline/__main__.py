import argparse
import json
import math
import signal
import sys
from decimal import Decimal
from pathlib import Path

from . import demo, engine_client, review, session


def _print_result(result) -> None:
    if not isinstance(result, dict):
        return
    if result.get("summary"):
        print(result["summary"])
    if result.get("test") and isinstance(result.get("passed"), bool):
        status = "通过" if result["passed"] else "失败"
        print(f"测试：{result['test']} · {status}")
        if not result["passed"] and result.get("reason"):
            print(f"失败原因：{result['reason']}")


def compare(run: Path, branch: str | None = None) -> None:
    names = session.branch_names(run) if branch is None else [branch]
    if not names:
        print("尚无可比较的分支。")
    for name in names:
        candidate = session.review_branch(run, name)
        state = candidate.state
        difference = candidate.changes()
        writeback = candidate.changes(for_apply=True)
        print(f"分支 {name}（相对于父检查点）")
        print(f"结果 ID {candidate.result_id}")
        if candidate.legacy:
            print("旧版未封存结果，仅处理 policy.json")
        if not difference:
            print("无改动")
        for change in difference:
            print(review.format_change(candidate, change), end="")
        if writeback != difference:
            print("写回预览（相对于导入时的工作区）")
            if not writeback:
                print("无改动")
            for change in writeback:
                print(review.format_change(candidate, change, for_apply=True), end="")
        for call in state.get("tool_calls", []):
            if isinstance(call, dict) and isinstance(call.get("tool"), str):
                description = review.display(call["tool"])
                if isinstance(call.get("result"), dict) and type(call["result"].get("exit_code")) is int:
                    description += f"（退出码 {call['result']['exit_code']}）"
                print(f"工具 {description}")
        _print_result(state.get("result"))
        print()


def run_demo(run: Path, *, engine: Path | None = None) -> None:
    try:
        run.mkdir(parents=True)
    except FileExistsError as error:
        raise ValueError(f"演示目录已存在，请指定新路径：{run}") from error
    state = demo.seed_workspace(run / "workspace")
    session.checkpoint(run, state)
    for name, execute in demo.PLANS.items():
        session.run_branch(run, name, execute, engine=engine)
    print(f"原工作区：{run / 'workspace'}")
    print(f"检查点：{run / 'checkpoint'}\n")
    compare(run)
    print("原工作区仍保留初始值。要写回，请用 apply 指定 A 或 B。")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="worldline", description="创建检查点、恢复分支并审阅工作区改动")
    commands = parser.add_subparsers(dest="command", required=True)

    def add_command(name, help_text):
        command = commands.add_parser(name, help=help_text, description=help_text)
        command.add_argument("run", type=Path, metavar="RUN", help="会话目录")
        return command

    demo_cmd = add_command("demo", "在新目录创建检查点并运行两条演示分支")
    checkpoint = add_command("checkpoint", "导入已有工作区或从已完成的分支保存检查点")
    source = checkpoint.add_mutually_exclusive_group(required=True)
    source.add_argument("--workspace", type=Path, metavar="DIR", help="要导入的工作区")
    source.add_argument("--from-branch", metavar="NAME", help="作为检查点来源的已完成分支")
    checkpoint.add_argument("--id", metavar="ID", help="检查点 ID，省略时自动生成")
    checkpoint.add_argument("--state", type=Path, metavar="FILE", help="导入工作区时使用的 JSON 状态文件")

    fork = add_command("fork", "从指定检查点恢复并运行新分支")
    fork.add_argument("checkpoint", metavar="CHECKPOINT", help="起始检查点 ID")
    fork.add_argument("branch", metavar="BRANCH", help="新分支名")
    plan = fork.add_mutually_exclusive_group()
    plan.add_argument("--plan", choices=demo.ACTIONS, help="可信目录演示方案（默认 inspect）")
    plan.add_argument("--actions", type=Path, metavar="FILE", help="Linux 隔离动作 JSON 数组")
    demo_cmd.add_argument("--engine", choices=("python", "cpp"), default="python", help="可信演示引擎")
    fork.add_argument(
        "--engine", choices=("python", "cpp", "linux"), default="python",
        help="默认 python。cpp 运行可信演示，linux 使用隔离后端，默认运行 python-unittest",
    )

    compare_cmd = add_command("compare", "查看已完成分支的文件差异和运行结果")
    compare_cmd.add_argument("branch", metavar="BRANCH", nargs="?", help="只查看这个分支，省略时列出全部")
    apply_cmd = add_command("apply", "将指定分支的文件改动写回原工作区")
    apply_cmd.add_argument("branch", metavar="BRANCH", help="要写回的分支")
    apply_cmd.add_argument("--result-id", metavar="ID", help="只允许使用已审阅的结果 ID")
    recovery = apply_cmd.add_mutually_exclusive_group()
    recovery.add_argument("--resume", action="store_true", help="继续同一分支未完成的写回")
    recovery.add_argument("--rollback", action="store_true", help="撤销未完成的写回，保留用户新编辑")
    return parser.parse_args()


def _read_json(path: Path):
    # 状态要经过 JSON → Python → JSON。不能无损表示的输入在发布前报告。
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"重复字段 {key!r}")
            result[key] = value
        return result

    def exact_float(token):
        number = float(token)
        if not math.isfinite(number) or Decimal(str(number)) != Decimal(token):
            raise ValueError(f"无法无损保存数值 {token}，可用字符串传入高精度数值")
        return number

    try:
        return json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys,
            parse_float=exact_float, parse_constant=exact_float,
        )
    except ValueError as error:
        raise ValueError(f"JSON 文件 {path} 无法解析：{error}") from error


def _read_state(path: Path) -> dict:
    state = _read_json(path)
    if not isinstance(state, dict):
        raise ValueError(f"状态文件 {path} 应为 JSON 对象")
    return state


def main() -> int:
    args = _parse_args()
    try:
        engine = None
        isolated = getattr(args, "engine", None) == "linux"
        if isolated or getattr(args, "engine", None) == "cpp":
            engine = engine_client.BINARY
            if not engine.is_file():
                raise ValueError(f"engine_unavailable：请先按 README 构建 C++ 引擎 {engine}")
        if args.command == "demo":
            run_demo(args.run, engine=engine)
        elif args.command == "checkpoint":
            state = _read_state(args.state) if args.state is not None else None
            checkpoint_id = session.create_checkpoint(
                args.run,
                workspace=args.workspace,
                from_branch=args.from_branch,
                checkpoint_id=args.id,
                state=state,
            )
            print(checkpoint_id)
        elif args.command == "fork":
            if isolated:
                if args.plan is not None:
                    raise ValueError("--plan 仅适用于可信演示，Linux 模式请使用 --actions")
                actions = (_read_json(args.actions) if args.actions is not None else
                           [{"tool": "run_tests", "args": {"profile": "python-unittest"}}])
                execute = demo.linux_plan(actions)
                signal.signal(signal.SIGTERM, signal.default_int_handler)
            else:
                if args.actions is not None:
                    raise ValueError("--actions 需要显式指定 --engine linux")
                execute = demo.ACTIONS[args.plan or "inspect"]
            session.run_branch(
                args.run, args.branch, execute,
                checkpoint_id=args.checkpoint, engine=engine, isolated=isolated,
            )
            print(f"已从检查点 {args.checkpoint} 运行分支 {args.branch}。")
        elif args.command == "compare":
            compare(args.run, args.branch)
        elif args.command == "apply":
            record = session.apply_branch(
                args.run, args.branch, result_id=args.result_id, resume=args.resume, rollback=args.rollback,
            )
            if args.rollback:
                print(f"已回滚分支 {args.branch} 的未完成写回。")
            elif record["written"]:
                print(f"已写回分支 {args.branch} 的 {record['written']} 项改动。")
            else:
                print(f"分支 {args.branch} 无改动。")
            print(f"结果 ID {record['result_id']}，写回记录 {record['transaction_id']}")
    except KeyboardInterrupt:
        print("操作已中断。", file=sys.stderr)
        return 130
    except (session.ConflictError, OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
