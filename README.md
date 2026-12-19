# Worldline

Worldline 的目标是一个完整的 AI Agent 分叉式沙箱。Agent 在任务中保存检查点，从那里恢复多条独立的执行分支。人可以审阅每条分支的行动和结果，选择一条分支，把它的文件改动带回原工作区。

M4 CLI 支持在 Linux 上从检查点恢复独立分支，审阅封存结果，整批预检并写回多文件改动。用 `fork --engine linux` 让 C++ 引擎在隔离环境中读写分支文件、运行登记的 Python 单元测试。默认的 Python 3.10+ 标准库模式和 `--engine cpp` 保留可信目录演示，两者均无操作系统级隔离。

从这份原型到 Linux 单机 v1.0 的交付范围、里程碑和验收标准见 [Worldline 项目计划](docs/superpowers/plans/2026-12-06-worldline-project-plan.md)。

## 最短演示

在项目目录执行下面的命令。演示目录必须是新路径，以免覆盖已有实验。

```sh
python3 -m worldline demo ./worldline-demo
python3 -m worldline compare ./worldline-demo
```

`demo` 在 `worldline-demo/workspace/` 建立一个样例工作区，创建检查点，依次运行 A、B，再打印比较。两条分支都修改 `policy.json` 的 `max_attempts`，并重放相同的响应序列（超时、超时、成功）。初始值是 1。A 设为 3，第三次尝试成功。B 设为 2，两次尝试用尽时仍然超时。`compare` 可在新进程中重复查看统一差异、测试结果和失败原因。

此时打开 `worldline-demo/workspace/policy.json`，仍能看到 1。决定采用 A 时，再单独执行下面的命令。

```sh
python3 -m worldline apply ./worldline-demo A
```

也可以显式选择 B。测试结果供人判断。要观察冲突，换一个新目录运行 `demo`，手动编辑其中的 `workspace/policy.json` 再执行 `apply`。命令会报出冲突路径，以非零状态退出，保留编辑后的文件。

## 用 C++ 引擎运行

在 Linux 上准备支持 C++17 的编译器、CMake 和 RapidJSON 1.1 头文件。构建 Linux 隔离后端还需 libseccomp 开发包。Ubuntu 可安装 `g++ cmake rapidjson-dev libseccomp-dev python3`。在项目根目录构建并运行下面的演示。

```sh
cmake -S engine -B build/engine -DCMAKE_BUILD_TYPE=Release
cmake --build build/engine --parallel 2
ctest --test-dir build/engine --output-on-failure

run_dir=$(mktemp -d)/session
python3 -B -m worldline demo "$run_dir" --engine cpp
python3 -B -m worldline compare "$run_dir"
```

如果头文件在自定义目录，在第一行加上 `-DRAPIDJSON_INCLUDE_DIR=/path/to/include`，该目录下应有 `rapidjson/document.h`。CLI 只启动本项目的 `build/engine/worldline-engine`。显式选择 C++ 后，如果引擎不可用，CLI 会报错退出。

查看 `$run_dir/branches/A/state.json` 可看到分叉前的 `read_policy`，以及带会话、分支和请求 ID 的 `set_max_attempts`、`replay_request`。B 的两次尝试均超时，仍会产生完整的可选结果。只有 `apply` 能把选中分支的修改带回原工作区。

每个引擎进程的诊断记录保存在 `$run_dir/engine/*.jsonl`。如果进程中断、应答超时或归属不符，宿主会放弃暂存分支，保留日志。遇到 `unknown` 或只有 `started` 的请求，应从已知检查点重新分叉。宿主不会自动重发。协议示例、错误码和限制见 [JSONL v1](protocol/v1/README.md)。

## 在 Linux 沙箱中修改文件并运行测试

首个后端面向允许非特权用户命名空间的 x86-64 Linux，使用 Debian / Ubuntu 布局的系统 Python。按上一节构建引擎后，以普通用户在项目根目录执行以下命令。缺少隔离能力时会报 `sandbox_unavailable`，不会切换到目录演示。详细条件、资源上限与未覆盖的风险见 [Linux 隔离说明](docs/linux-sandbox.md)。

```sh
base=$(mktemp -d)
mkdir -p "$base/project/tests"
printf '%s\n' '{"max_attempts":1}' > "$base/project/policy.json"
cat > "$base/project/tests/test_policy.py" <<'PY'
import json
from pathlib import Path
import unittest

class Retry(unittest.TestCase):
    def test_budget(self):
        policy = json.loads(Path("policy.json").read_bytes())
        self.assertGreaterEqual(policy["max_attempts"], 3)
PY

python3 -B -m worldline checkpoint "$base/run" --workspace "$base/project" --id start
python3 -B -m worldline fork "$base/run" start A --engine linux --actions examples/linux-actions.json
python3 -B -m worldline fork "$base/run" start B --engine linux
python3 -B -m worldline compare "$base/run"
cat "$base/project/policy.json"
```

A 按[动作文件](examples/linux-actions.json)读取配置、把重试次数写成 3，再运行测试。B 从同一个检查点恢复，省略 `--actions` 时只运行测试。A 通过，B 失败，原文件仍为 1。测试正常退出时，即使退出码非零，仍可在 `branches/B/state.json` 查看标准输出、标准错误和退出码。按 Ctrl+C 取消当前分支会回收工具进程并丢弃暂存副本。

决定选 A 时再执行 `python3 -B -m worldline apply "$base/run" A`。写回范围包含分支测试产生的普通文件改动。请先审阅清单。另见[三个文件的冲突和写回演示](docs/writeback.md#演练最后一个文件发生冲突)。

## 给真实工作区建立检查点

下面的命令以当前项目为工作区，将会话放在项目外。默认的 `inspect` 动作会把分支顶层的条目名记入该分支的工具历史。每条命令都可以在新进程中执行。

```sh
run_dir=$(mktemp -d)/session
python3 -B -m worldline checkpoint "$run_dir" --workspace . --id start
python3 -B -m worldline fork "$run_dir" start A
python3 -B -m worldline checkpoint "$run_dir" --from-branch A --id after-A
python3 -B -m worldline fork "$run_dir" start B
python3 -B -m worldline fork "$run_dir" after-A child
python3 -B -m worldline compare "$run_dir"
```

A 和 B 都从 `start` 恢复。即使在 A 结束后编辑原工作区，B 读到的仍是建点时的版本。`child` 从 `after-A` 恢复，会继承 A 的工具记录。省略 `--id` 时程序生成检查点 ID，成功后将 ID 写到标准输出。对同一会话和工作区再次使用 `--workspace` 可以保存另一份现场，原始写回基线仍取首次导入时的版本。

导入工作区时可用 `--state FILE` 传入 UTF-8 JSON，例如 `{"task":{"goal":"审阅草稿"},"step":"choose_plan","tool_calls":[]}`。状态对象的字段名应唯一。需要保留超出浮点精度的小数时，可传字符串。遇到会在读写中丢失信息的输入，CLI 会在发布前报告错误。从分支建点时，文件和状态都取自该分支。

若工作区已有普通文件 `policy.json` 且含唯一的顶层整数 `max_attempts`，可在 `fork` 时指定 `--plan A` 或 `--plan B` 运行重试演示。方案只替换这个整数，保留其他字段和文件格式。每次 `fork` 都可以独立选择引擎。例如，构建 C++ 引擎后，可接着从上面的 `start` 检查点运行目录查看。

```sh
python3 -B -m worldline fork "$run_dir" start review --engine cpp
python3 -B -m worldline compare "$run_dir" review
```

## 多文件审阅与写回

`compare RUN BRANCH` 展示结果 ID、相对父检查点的增改删清单、文本差异或二进制摘要，以及工具记录和测试结论。写回基线始终取首次导入的工作区。两份差异不同时，另列完整的写回预览，包含继承的改动。

| 操作 | 命令 |
| --- | --- |
| 审阅所有候选或单个候选 | `python3 -m worldline compare RUN [BRANCH]` |
| 选择分支，整批预检后写回 | `python3 -m worldline apply RUN BRANCH` |
| 仅允许已核对的结果 ID | `python3 -m worldline apply RUN BRANCH --result-id ID` |
| 中断后从日志继续 | `python3 -m worldline apply RUN BRANCH --resume` |
| 撤销未完成的写回，保留用户新编辑 | `python3 -m worldline apply RUN BRANCH --rollback` |

预检发现任一冲突时列出路径，原工作区写入数为零。预检通过后逐路径提交。中途停止可能已有部分文件写入，同一会话必须先恢复或回滚。普通目录允许外部编辑器绕过锁，整批改动无法一次原子提交。适用文件系统、支持的变更类型和恢复流程见[写回说明](docs/writeback.md)。

### 磁盘格式

| 相对会话目录的路径 | 内容 |
| --- | --- |
| `session.json` | 格式版本、原工作区绝对路径、导入目录身份和原始检查点 ID。新会话目录默认仅当前用户可访问 |
| `checkpoints/<id>/` | `checkpoint.json` 记录来源，`state.json` 保存任务状态和调用历史，`files/` 保存文件，`manifest.json` 记录文件清单 |
| `branches/<name>/` | `branch.json` 关联检查点及结果 ID，`result.json` 封存清单和状态摘要，`files/` 与 `state.json` 保存分支文件和执行记录 |
| `writebacks/<id>/` | `plan.json` 保存路径和前后清单，`journal.json` 保存选择、进度和冲突，另有用于恢复的文件内容 |
| `engine/` | 首次使用 C++ 时创建。独立的 `session.json` 保存会话 ID，每次引擎调用的事件写入一份 `.jsonl`，v0 和 v1 共用此布局 |

清单使用相对路径，包含隐藏文件、未提交的修改和空目录，跳过 Git 的 `.git` 元数据。普通文件记录权限、修改时间及 SHA-256 摘要。符号链接按链接保存。导入时会核对复制前后的条目，恢复时再对照清单。只有完整的检查点或分支才可见，强制终止进程后可能留下私有暂存目录。[M1 会话格式样例](examples/session-v1.json)展示旧格式。缺少封存记录的旧分支仍仅允许修改顶层已有的普通文件 `policy.json`。

## 简短设计

| 部分 | 职责 |
| --- | --- |
| `worldline/session.py` | 发布检查点和分支，恢复状态，区分父检查点与写回基线，执行冲突检查和写回。 |
| `worldline/snapshots.py` | 复制真实工作区并生成清单，核对导入期间观察到的变化。 |
| `worldline/review.py` | 计算普通文件、目录和不支持的变更，生成差异及摘要。 |
| `worldline/workspace.py` | 锁定目标目录，检查祖先与文件，按目录描述符进行单路径提交。 |
| `worldline/demo.py` | 编排可信演示和隔离动作序列，向引擎请求已登记的工具。 |
| `worldline/engine_client.py` | 启动并回收引擎，核对应答，处理截止时间和诊断记录。 |
| `engine/` | 用 C++ 校验协议、识别重复请求，区分可信目录演示和 Linux 隔离后端。 |
| `worldline/__main__.py` | 提供演示、检查点、分叉、比较和显式写回命令。 |

为兼容旧会话，`demo` 使用下列 v0 布局。`compare` 与 `apply` 可直接读取它。程序只在初始化样例和显式写回时写原工作区。

```text
worldline-demo/
  workspace/policy.json           原工作区
  checkpoint/state.json           任务上下文、分叉处的步骤、此前的工具调用及返回值
  checkpoint/files/               分叉时工作区普通文件的完整副本
  branches/A/{files/,state.json}  A 独有的工作目录、继承及新增的调用记录、步骤和结果
  branches/B/{files/,state.json}  B 从同一检查点独立恢复
```

每条分支都复制基线文件并从 JSON 恢复程序状态。文件改动和结果都保存成功后，该分支才出现在可选目录中。

Git worktree 通常从某个提交检出文件，各工作目录共享 Git 对象库。Worldline 直接复制分叉时工作区的内容，包括未提交的文件，并为每条分支保存任务步骤、工具调用和测试结果。它在普通目录里也能工作。

新创建的演示分支也会在发布前写入 `branch.json` 和 `result.json`，沿用相同的封存校验和写回日志。

分支目录只用于分开保存数据。可信演示不会执行工作区脚本。显式选择 Linux 模式后，只有登记的测试配置可以启动项目代码，工具参数中没有 Shell 或命令行入口。

## 通向完整沙箱

### 目标架构

正式版的 Agent 与任务编排器使用 **Python**，沙箱执行引擎使用 **C++**，首个目标平台是 Linux。

```mermaid
flowchart TB
    U["用户 / CLI"]
    M["模型 API"]
    subgraph H["Python 宿主"]
        A["Agent · 根据上下文提出动作"]
        O["编排器 · 检查点、分叉、调度"]
        W["工作区管理 · 导入、比较、写回"]
    end
    D[("检查点与分支存储<br/>文件快照、任务状态、调用记录、结果")]
    F[("原工作区")]
    E["宿主 C++ 沙箱引擎<br/>创建环境、检查工具权限、管理进程"]
    subgraph S["Linux 隔离后端"]
        BA["分支 A · 独立可写文件层和工具进程"]
        BB["分支 B · 独立可写文件层和工具进程"]
    end
    U -->|运行任务| O
    U -->|查看差异、选定分支| W
    A <--> M
    O <-->|分支上下文、工具请求| A
    O <-->|状态、调用记录| D
    O <-->|本地 IPC| E
    E <-->|文件快照、候选改动| D
    E <--> BA
    E <--> BB
    W <-->|基线、结果、候选改动| D
    W <-->|采集基线、检查后写回| F
```

M2 已通过标准输入输出收发逐行 JSON。Python 先从检查点恢复临时副本，再把副本设为 C++ 进程的当前工作目录。进程启动时绑定会话和分支，每个请求都要与该绑定匹配。工具参数里没有宿主路径、命令行或写回操作。

在工具调用结束、结果已记录的步骤边界，编排器将任务状态与对应的文件快照一起发布为检查点。分叉时，A、B 各取一份上下文，共享只读文件基线，分别写入各自的工作区。

Linux 隔离后端限制工具进程可访问的文件、网络和计算资源。只有宿主的工作区管理模块持有原工作区的写回权限，用户选定分支并通过基线检查后才执行写回。

每次隔离工具调用都有独立的 Linux 命名空间和进程树，文件通过分支副本在调用之间保留。所有工具结束后宿主封存结果，只有 `apply` 可以执行写回或恢复。

## 验证

```sh
python3 -m unittest discover -s tests -v
```

测试涵盖 v0 兼容性、真实工作区快照、子分支、显式选择、冲突保护及客户端故障处理。构建 C++ 引擎后，上述命令还会运行真实二进制的协议和 CLI 集成测试。未构建时，这组测试会明确显示跳过。CI 在每个 Python 版本上先构建引擎并运行 CTest。

缺少 Linux 隔离能力时，常规测试会报告哪些探针未验证。验收 M3 时使用 `WORLDLINE_REQUIRE_LINUX=1 python3 -m unittest discover -s tests -v`，要求真实后端可用。CI 在 Python 3.10 的任务中启用此要求。
