import argparse
from pathlib import Path
import sys

from . import demo, session


def compare(run: Path) -> None:
    for name in demo.PLANS:
        state = session.read_json(run / "branches" / name / "state.json")
        result = state["result"]
        print(f"分支 {name}")
        print(session.file_diff(run, name, demo.POLICY), end="")
        status = "通过" if result["passed"] else "失败"
        print(f"测试：{result['test']} · {status}")
        if result["reason"]:
            print(f"失败原因：{result['reason']}")
        print()


def run_demo(run: Path) -> None:
    try:
        run.mkdir(parents=True)
    except FileExistsError as error:
        raise ValueError(f"演示目录已存在，请指定新路径：{run}") from error
    state = demo.seed_workspace(run / "workspace")
    session.checkpoint(run, state)
    for name, execute in demo.PLANS.items():
        session.run_branch(run, name, execute)
    print(f"原工作区：{run / 'workspace'}")
    print(f"检查点：{run / 'checkpoint'}\n")
    compare(run)
    print("原工作区仍保留初始值。要写回，请用 apply 指定 A 或 B。")


def main() -> int:
    parser = argparse.ArgumentParser(prog="worldline", description="Worldline 分叉式沙箱演示")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("demo", "在新目录创建检查点并运行两条演示分支"),
        ("compare", "查看已运行分支的文件差异和测试结果"),
        ("apply", "将指定分支的文件改动写回原工作区"),
    ):
        command = commands.add_parser(name, help=help_text, description=help_text)
        command.add_argument("run", type=Path, help="演示目录")
        if name == "apply":
            command.add_argument("branch", choices=demo.PLANS, help="要写回的分支")
    args = parser.parse_args()
    try:
        if args.command == "demo":
            run_demo(args.run)
        elif args.command == "compare":
            compare(args.run)
        else:
            session.apply_file(args.run, args.branch, demo.POLICY)
            print(f"已写回分支 {args.branch} 的 {demo.POLICY}")
    except (session.ConflictError, OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
