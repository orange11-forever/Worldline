# Worldline 开发约定

正式沙箱执行引擎选用 **C++**，首个目标平台是 Linux。当前里程碑是使用 Python 标准库的串行 CLI 原型。演示命令、检查点格式、模块边界和写回规则见 [README.md](README.md)。

- 分支生命周期和写回逻辑属于 `worldline/session.py`。每条分支从已保存的检查点恢复。
- 脚本化 Agent 和可复现的测试场景属于 `worldline/demo.py`。执行器仅运行内置动作，CLI 的 `apply` 是唯一的写回入口。
- 改动后在项目根目录运行 `python3 -m unittest discover -s tests -v`，验证分支隔离、显式选择和冲突保护。
