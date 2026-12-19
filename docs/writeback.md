# M4 多文件审阅与写回

Worldline 按分支封存候选。只有宿主 CLI 的 `apply` 可以把改动带回原工作区。普通测试失败的分支也可以选，超时或中断导致未发布的分支不能选。

## 演练最后一个文件发生冲突

先按 [README](../README.md#用-c-引擎运行) 构建 Linux 隔离后端。以下命令在仓库根目录运行，所有实验数据都在新的临时目录中。分支 A 修改 `policy.json`，测试在分支副本里生成二进制文件 `report.bin` 并删除 `z.tmp`。

```sh
base=$(mktemp -d)
work="$base/project"
run="$base/session"
mkdir -p "$work/tests"
printf '%s\n' '{"max_attempts":1}' > "$work/policy.json"
printf '%s\n' 'old' > "$work/z.tmp"
cat > "$work/tests/test_output.py" <<'PY'
import json
from pathlib import Path
import unittest

class Output(unittest.TestCase):
    def test_budget(self):
        self.assertEqual(json.loads(Path("policy.json").read_bytes())["max_attempts"], 3)
        Path("report.bin").write_bytes(bytes([0, 255]))
        Path("z.tmp").unlink()
PY
python3 -B -m worldline checkpoint "$run" --workspace "$work" --id start
python3 -B -m worldline fork "$run" start A --engine linux --actions examples/linux-actions.json
python3 -B -m worldline compare "$run" A
```

预览应有一项修改、一项新增和一项删除。请核对测试结论与结果 ID。先保留最后一个文件的原件，再模拟外部编辑。

```sh
mv "$work/z.tmp" "$base/saved"
printf '%s\n' 'new' > "$work/z.tmp"
if python3 -B -m worldline apply "$run" A; then
    echo "意外写回成功" >&2
    exit 1
fi
cat "$work/policy.json" "$work/z.tmp"
test ! -e "$work/report.bin"
```

预检应报 `z.tmp` 冲突。重试次数仍为 1，用户的 `new` 仍在。下面把这次编辑另存，恢复原件及其修改时间，再选择已审阅的 A。

```sh
mv "$work/z.tmp" "$base/user-edit"
mv "$base/saved" "$work/z.tmp"
python3 -B -m worldline apply "$run" A
cat "$work/policy.json"
od -An -tx1 "$work/report.bin"
test ! -e "$work/z.tmp"
```

最终重试次数为 3，二进制内容为 `00 ff`，用户编辑仍在 `$base/user-edit`。两次选择在 `$run/writebacks/` 下分别保存冲突和成功记录。

## 审阅和选择

- 每个新结果的 ID 取自封存记录的摘要。记录绑定分支、检查点、首次导入基线、运行状态、文件清单和一次性随机值。审阅、写回及从分支创建后续检查点都会重新核对。发布后直接修改分支文件会使校验失败。要尝试新方案，请从检查点创建新的分支。
- `compare` 首先比较父检查点与候选。若实际写回内容不同，再显示相对于首次导入基线的完整预览。子分支继承的改动也算在内。工具历史和测试摘要随结果一起保留。完整参数和输出见分支的 `state.json`。
- 自动化流程可固定已审阅的 ID，执行 `python3 -m worldline apply RUN BRANCH --result-id ID`。分支名和 ID 必须同时匹配。省略 ID 时仍须显式指定分支，宿主将该分支的结果 ID 记入日志。
- 新版 v1 会话记录原目录设备号和 inode。旧版会话缺少该信息时仍逐级检查路径类型和权限。没有封存记录的旧分支只保留对原有 `policy.json` 的单文件修改能力。

## 支持的改动

| 类型 | 处理 |
| --- | --- |
| 普通文件 | 支持嵌套路径的新增、内容或权限修改和删除。按摘要和权限判定差异，只有修改时间变化时不生成写回操作 |
| 文本 | 可打印 UTF-8 文本默认展示统一差异，包括缺少末尾换行的标记 |
| 二进制及大文件 | 包含 NUL、不可打印字符、非 UTF-8 字节或超过 1 MiB 时显示长度和 SHA-256 摘要前缀。写回仍使用完整字节和完整摘要 |
| 目录 | 允许创建所有者有读写和搜索权限的普通目录。回滚以逆序移除本次新增且仍为空的目录 |
| 不支持 | 变更符号链接、特殊文件、替换条目类型、删除目录、更改既有目录权限或涉及特殊权限位的文件会在预览中标注并拒绝整批写回 |

`.git` 元数据不参与快照和写回。文件按路径独立替换，保留普通权限位和修改时间。硬链接关系、所有者、ACL 和扩展属性不在恢复范围内。

## 预检与中断恢复

宿主锁定原工作区的目录描述符，检查变更路径的每一层父目录，禁止跟随链接。新增目标必须不存在。修改或删除的文件必须与首次导入时的类型、内容、权限和纳秒修改时间一致。预检冲突列出路径，原工作区写入数为零，未改动路径上的用户编辑不影响选择。

预检通过后，宿主将原件与候选内容准备到会话目录，在开始修改工作区前发布带校验的写回记录。每次单路径提交前后同步进度。新增文件排他创建，修改文件在目标目录准备完整内容后原子替换。Linux 文件系统需要支持目录锁、目录同步、匿名临时文件 `O_TMPFILE` 和通过 `/proc/self/fd` 链接文件。

每次写回的目录为 `RUN/writebacks/<事务 ID>/`。其中 `plan.json` 保存变更路径、父目录权限和前后摘要，`journal.json` 保存选择的结果 ID、进度、已写入数及冲突路径。编号为 `N.before` 和 `N.after` 的文件为恢复副本。会话存储需要保持私有可信，同步保存工作区数据和日志，勿单独删除恢复副本。

| 日志状态 | 处理 |
| --- | --- |
| `conflict`、`unsupported` | 预检未通过，工作区未写入。核对冲突或重新生成候选后再选择 |
| `applying` | 可用 `apply RUN BRANCH --resume` 继续，或用 `apply RUN BRANCH --rollback` 撤销本次未完成的写回 |
| `rolling_back` | 回滚中断，再次使用 `--rollback` |
| `applied`、`rolled_back` | 写回或回滚已结束。恢复选项只用于未完成的事务 |
| `rollback_conflict` | 已撤销可安全还原的条目，保留并报告无法安全还原的路径。请审阅这些文件 |

恢复时以已保存的内容和当前目标为准，不重跑测试。若中断发生在文件系统操作和进度落盘之间，宿主核对目标的前后状态，跳过已完成的动作。发现用户新编辑时，继续写回会停止。回滚保留这些编辑，尽可能撤销其他路径并报告冲突。

**并发边界**　锁只协调正在对同一目录写入的 Worldline 进程。中断后先回到原会话恢复。外部编辑器可以绕过锁，在最后一次检查与文件系统操作之间仍可能发生竞争。普通目录的多次更改无法作为一个整体同时生效。写回和恢复期间请暂停其他写入。

## 验证

```sh
python3 -m unittest -v tests.test_writeback
WORLDLINE_REQUIRE_LINUX=1 python3 -m unittest discover -s tests -v
```

[故障注入测试](../tests/test_writeback.py)在实际新增、替换及删除的系统调用两侧终止进程，再从新进程检查恢复和用户编辑保护。[Linux 集成测试](../tests/test_linux.py)覆盖测试代码在分支内产生的改动。
