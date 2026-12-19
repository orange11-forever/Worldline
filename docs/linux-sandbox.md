# M3 Linux 隔离后端

[运行示例](../README.md#在-linux-沙箱中修改文件并运行测试) · [工具与错误码](../protocol/v1/README.md#linux-模式) · [真实进程验收](../tests/test_linux.py)

## 运行条件

使用普通用户、x86-64 Linux、Debian / Ubuntu 布局的系统 Python 3、C++17、RapidJSON 1.1 和 libseccomp 2.5 系列开发头文件。运行时使用 `/usr/bin/python3` 指向的版本和对应的标准库。宿主编排器可以使用另一个 Python 3.10+ 解释器。

内核和宿主策略需要允许创建用户、挂载、PID、网络、IPC、UTS 命名空间，设置单一用户和组映射，私有挂载 tmpfs、绑定目录和切换根目录，以及使用 seccomp、`pidfd_open`、`close_range` 和 `openat2`。部分容器或发行版的安全策略会限制这些能力。引擎在首次有效请求时启动独立探针，实际切换文件系统、降权、验证进程数限制、安装过滤器并用隔离模式的系统 Python 导入标准库。探针不加载项目。

缺少所需能力时，宿主会收到 `sandbox_unavailable` 和失败位置。应在满足条件的环境中验证。未安装 libseccomp 开发包或构建时指定 `-DWORLDLINE_LINUX_SANDBOX=OFF`，仍可运行原有可信目录演示。显式选择 `--engine linux` 始终要求隔离后端。

## 哪些数据可以访问

宿主、引擎及系统运行时属于可信组件。请求参数、分支文件和测试代码均按不可信输入处理。宿主先从已发布检查点创建独立的完整副本，再把副本设为引擎工作目录。必须通过宿主使用这个接口。手工把引擎启动在原工作区会直接授权它写该目录。

- 每个动作获得独立的命名空间。私有 tmpfs 作为新根，挂载完成后切为只读，通过 [pivot_root](https://man7.org/linux/man-pages/man2/pivot_root.2.html) 分离旧根。只读运行时包含系统 Python 可执行文件、`/usr/lib/python3.X` 和 `/usr/lib/x86_64-linux-gnu`。宿主应专门维护这些系统目录，工作区和会话放在其外。
- `/work` 是唯一可写挂载，指向分支副本，禁用设备、setuid 和直接执行文件。测试通过解释器加载项目源码，能改动本分支文件。跨动作只保留这份副本。文件工具通过 [openat2](https://man7.org/linux/man-pages/man2/openat2.2.html) 禁止越出起点、穿越挂载点和跟随任何一层符号链接，检查普通文件类型和链接数后才截断。
- 不挂载宿主 `/proc`、`/sys`、`/etc`、主目录或管理套接字。测试标准输入为 EOF，标准输出和错误分别收集。测试进程只继承这三个描述符和固定的 `LANG`、`PATH`、`HOME`、`TMPDIR`。该版本不提供系统 Shell、第三方站点包或虚拟环境。
- 通过[用户命名空间](https://man7.org/linux/man-pages/man7/user_namespaces.7.html)将当前用户和组映射到内部 UID/GID 1000。工作进程清空能力、设置 `no_new_privs`，使用 [seccomp](https://man7.org/linux/man-pages/man2/seccomp.2.html) 系统调用白名单。网络命名空间不接入宿主网络，过滤器也禁止创建套接字，包括 Unix 域套接字。仅允许普通进程分叉，禁止新命名空间、线程、挂载及跟踪其他进程。

## 策略版本 1

| 项目 | 上限与处理 |
| --- | --- |
| 单次动作总时长 | 5 秒。宿主为 JSONL 传输及回收预留额外时间，单次收发期限为 8 秒 |
| CPU | 每个工作进程 2 秒 |
| 内存 | 每个工作进程 128 MiB 虚拟地址空间 |
| 进程数 | 在新用户命名空间内设置 `RLIMIT_NPROC=8`，实际可分叉数还受已有进程和外层限制影响 |
| 文件 | 单文件写入上限 8 MiB，描述符上限 64，禁用 core dump |
| 协议 | 每个文件动作最多读出或写入 8192 字节文本。测试标准输出和标准错误各保留前 4096 字节，超出后继续排空管道并标记截断 |

CPU、地址空间、文件大小和描述符使用 [rlimit](https://man7.org/linux/man-pages/man2/getrlimit.2.html) 硬上限。子进程继承限制。整个进程树共用动作总时限。没有提供 cgroup 汇总 CPU 和内存配额、分支磁盘总量或 inode 配额。内存分配、创建进程或文件扩展失败可由测试代码捕获。测试正常退出时保留实际退出码。测试结论来自项目代码，不能单独证明改动可信。

## 取消、发布和日志

引擎为每次动作创建受信任的 [PID 命名空间初始进程](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html)，由它等待工作进程。工作进程结束，初始进程随之退出，内核清理命名空间内其余进程。引擎通过 `waitpid` 确认回收后才应答。Ctrl+C、SIGTERM 和超时都走整棵进程树的清理路径。若引擎被强制终止，初始进程的 [父进程死亡信号](https://man7.org/linux/man-pages/man2/PR_SET_PDEATHSIG.2const.html) 触发清理。

宿主只发布成功收尾的分支。正常退出的失败测试保留为可审阅结果。被拒绝、超时、被信号终止或取消的执行会丢弃暂存副本。强制杀死宿主可能留下未发布的私有暂存目录。重启对账和跨进程取消命令属于 M6。

- `RUN/engine/*.jsonl` 记录关联 ID、工具名、终态、耗时、测试退出码或错误码，省略参数和输出。若中断时宿主没有收到完整应答，终态为 `unknown`。
- `branches/<name>/state.json` 保存已发布的调用、文件内容和测试输出。分支的 `branch.json` 以及从它创建的 `checkpoint.json` 另记 `environment`，包含运行时版本、策略版本、工具和测试配置。重新分叉时再次探测主机能力。
- 工作区内的隐藏文件也会进入检查点。请将密钥和无关敏感数据留在工作区之外，并保护会话目录。当前为单机单用户验证，宿主、引擎、运行时和会话存储需要可信。尚未进行独立安全审计。

## 验收

```sh
ctest --test-dir build/engine --output-on-failure --no-tests=error
WORLDLINE_REQUIRE_LINUX=1 python3 -m unittest discover -s tests -v
```

集成测试在临时目录内创建无害探针，核对宿主及其他分支文件不可见、只读挂载、禁网、资源上限、输出截断、测试失败和显式写回。后台子进程调用 `setsid` 并持有文件锁，分别在正常结束、超时、取消和杀死引擎后核对锁已释放。
