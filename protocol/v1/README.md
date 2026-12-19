# Worldline JSONL v1

[M2 引擎](../../engine/) 每个进程只服务一个分支。Python 宿主从检查点还原出临时副本，把该副本设为当前目录，再启动 `worldline-engine SESSION_ID BRANCH_ID`。会话和分支 ID 由宿主指定，工具不能更换工作目录。进程仍具有当前用户的权限，只适用于内置可信动作。

## 请求和应答

标准输入和标准输出使用 UTF-8，每行一个 JSON 对象，换行符为 LF。单行上限为 65,536 字节，不计 LF。标准错误留给诊断。宿主按顺序发送请求，每次等待一条应答。可对照 [请求样例](requests.jsonl) 和 [逐行对应的应答](responses.jsonl)。样例假定分支 `B` 的目录里只有一份 `policy.json`，其中 `max_attempts` 为 1。

| 字段 | 约定 |
| --- | --- |
| `version` | 整数 1 |
| `request_id` | 宿主为一次请求分配的唯一 ID |
| `session_id`、`branch_id` | 必须与启动参数完全一致 |
| `op` | `capabilities` 查询内置工具，`run_tool` 还须带 `tool` 字符串和 `args` 对象 |

三个 ID 均为 1 至 255 字节的 UTF-8 字符串，禁止 ASCII 控制字符。字段不能重复或扩展。应答携带版本及相同的三个 ID。成功时 `status` 为 `completed` 并附带 `result` 对象。失败时 `status` 为 `error` 并附带包含 `code` 和 `message` 的 `error` 对象。无法解析或标识无效时，应答可能缺少相应的 ID。宿主拒绝接收无法关联的应答。

| 工具 | 参数 | 结果 |
| --- | --- | --- |
| `list_entries` | `{}` | `entries` 为按名称排序的顶层条目。遇到非 UTF-8 文件名或超长结果会报错 |
| `set_max_attempts` | `{"limit":2}` 或 `{"limit":3}` | 仅替换 `policy.json` 顶层唯一的 `max_attempts` 整数，返回 `before` 和 `after` |
| `replay_request` | `{"responses":["timeout","timeout","ok"]}` | 重新读取分支配置，在首次成功、达到上限或用完响应时停止，返回 `observed` |

配置文件须是单个硬链接的普通文件，最大 1 MiB，JSON 嵌套上限为 128 层，目标值须为有符号 64 位整数。重放只接受 `timeout` 和 `ok`，不会发起网络请求。测试结论由 Python 根据已观察到的响应生成，测试失败也可以是完整的执行结果。

## 重发和中断

- 在同一进程中，已通过校验的同一请求再次到达时，引擎返回缓存的应答。改变操作、工具或参数后复用同一 ID 会被拒绝。每个进程最多接受 32 个不同的有效请求，包含能力查询。达到上限后仍保留旧应答。
- 宿主为每次请求的发送和接收合计留出 5 秒。完成后关闭标准输入，最多再等 5 秒确认引擎正常退出。引擎丢弃没有 LF 结尾的末行。中断、异常退出或协议错误都会阻止发布当前分支。
- 宿主在 `RUN/engine/*.jsonl` 记录请求的 `started` 以及 `completed`、`error` 或 `unknown`，并记录耗时 `elapsed_us`。启动或收尾失败另记 `start_engine` 或 `stop_engine` 事件。日志省略参数和工具输出，完整的成功调用保存在分支的 `state.json`。
- 进程退出后缓存失效。若一次请求仅有 `started` 或终态为 `unknown`，请将其视为效果待核实。宿主不会重发。可以从已发布的检查点重新 `fork`，新进程取得新的请求 ID。

## 错误处理

| 错误码 | 含义 |
| --- | --- |
| `invalid_request`、`unsupported_version`、`frame_too_large` | 请求格式、版本或帧长不符合协议 |
| `wrong_binding` | 会话或分支与当前进程不符 |
| `unknown_op`、`unknown_tool`、`invalid_arguments` | 未登记的操作、工具或不支持的参数 |
| `request_conflict`、`request_limit` | 请求 ID 冲突或进程的请求数达到上限 |
| `tool_error` | 读取、校验或写入分支文件失败，或工具结果无法放入应答 |
| `engine_unavailable`、`engine_exited` | 宿主无法启动引擎，或引擎提前退出、以非零状态结束 |
| `timeout`、`interrupted`、`protocol_error` | 宿主等待超时、收到中断，或收到格式及归属不符的应答 |
