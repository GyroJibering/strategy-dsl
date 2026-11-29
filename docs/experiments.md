# 本地参数实验契约 v1

## 产品边界

这是对固定数据上的因子/信号计算进行实验管理，不是交易回测引擎。输出统计只包括有效/无效数量、数值范围和布尔触发数；不计算收益、手续费、滑点或成交。收益评估应通过后续宿主适配器接入，并单独固定成本与撮合假设。

独立参数组在不同进程中运行，一个进程内逐事件保持原到达顺序。两种执行后端为 reference 和 native；native 当前也采用逐事件 Python 宿主调用，实验吞吐不能当作纯 C++ 热路径的性能结论。

## 提交、版本和参数含义

`submit_grid(factory, grid, dataset_directory)` 使用显式参数调用本地 Python 工厂，冻结返回的 Strategy IR。工厂必须返回 Strategy；网格非空维度只能使用有限列表，默认最多 1024 个组合。所有工厂、schema、参数检查通过后，一次事务提交整个网格，避免一半入队后才发现另一半无法构建。

`submit(strategy, dataset_directory, parameters={...})` 和 CLI `experiment submit` 则接收已经构建的 IR。此时 parameters 只是记录标签，**不会自动替换 IR 中的常量**。请优先使用工厂网格来绑定参数与构图；不能把 `--parameters '{"window":5}'` 当成修改已有 20 期窗口策略的命令。

同一个试验身份由策略语义指纹、数据/schema 版本、参数标签、后端、运行代码指纹、Python/平台和编译器信息决定。相同身份再次提交仍是新的 attempt，编号递增。源码调试位置不进入策略语义指纹，但每次 spec 保留源码位置。

任务提交时保存：

- 完整 IR 和参数标签；后续执行不依赖原工厂仍存在。
- 数据集目录及其内容身份；执行前复查，消费结束再验证事件哈希/行数。
- 运行包所有 `.py`/`.hpp` 源码的内容寻址归档。
- Python 版本、系统和架构。native 还保存编译器路径及 `--version`；构建清单记录实际参数、库和源码校验和。

原始用户工厂函数的整份源文件不会自动复制，以免扩大敏感信息保留范围；当前恢复依赖完整可执行 IR。源数据、Python 解释器、系统工具链和操作系统并未打包成容器，用户仍需保留兼容环境。这不是跨任意机器 bitwise 复现承诺。

## 生命周期

```text
queued ──领取──> running ──完整校验/提交──> succeeded
   │                ├──异常/确认进程退出──> failed
   └──取消─────────> cancelled <──确认取消──┘

failed / cancelled ──retry──> 新的 queued attempt（旧记录不变）
```

SQLite 是生命周期的权威记录。进程在事务中领取任务；同一任务不能被两个 runner 同时领取。运行中记录 worker token、PID、主机、心跳和已处理事件数。进程崩溃时，processed 只是最近一次已报告进度，完整诊断还需查看 partial 文件。

每个尝试的输出目录如下：

```text
store/
  experiments.sqlite          # 保留所有尝试及父子重试关系
  runtimes/<content-hash>/    # 历史运行代码，可审查与显式重放
  runs/<attempt-id>/
    spec.json
    outputs.partial.jsonl    # 运行中或失败前缀
    outputs.jsonl            # 完整运行发布后才出现
    summary.json
    builds/                  # native 构建产物
  reports/snapshot-*/        # 每次导出的状态快照，不覆盖旧报告
```

文件存在本身不代表成功。结果仅在整份数据被消费且哈希/计数校验通过后发布，并在数据库提交 succeeded。`result(id)` 要求该状态成立，随后验证输出和 summary 文件的校验和。实验报告也会再次校验完成结果；文件被改动时展示完整性错误，不继续提供“已验证”的输出链接。

进程在文件发布和数据库提交之间崩溃时，可能留下最终文件但没有 succeeded 记录。这仍按未完成处理，不能凭文件名补写成功。

## 取消、重试和恢复

排队取消立即转为 cancelled。运行取消先记录 cancel_requested，再由 worker 在检查点确认。事件回放每 128 条或约 0.25 秒检查一次，此外在运行前、编译后和提交前检查；一次长时间算子、完整文件校验、源码/库构建或结果哈希期间不会强制抢占。编译器本身仍使用构建层的超时限制。

取消与成功提交由同一数据库写事务串行化：取消先提交，则不发布成功；成功先提交，则 cancel 返回 False。Ctrl-C 只作用于当前 runner 的活跃任务；不取消其他 runner 或整个队列。返回的退出码为 130。

`retry(id)` 只允许 failed/cancelled，复用原 spec，并生成新的尝试 ID 和输出目录。旧 partial、错误和数据身份保留。succeeded 不需要 retry；想再次运行时显式提交相同策略即可。

前台 runner 持有实际子进程句柄，确认 worker 退出后会把其未结束任务标为失败/取消。若 runner 本身崩溃，可调用：

```bash
strategy-dsl experiment recover STORE
```

恢复只检查同一主机的 worker PID，并且仅在操作系统明确报告 PID 不存在时处理。心跳陈旧、读取超时、权限不足、其他主机或 PID 仍存在都不能证明 worker 已停止，不会据此自动重试或同时启动第二份执行。PID 重用等不明确情况暂不自动恢复。

## 代码更新后的旧实验

新代码不会静默执行旧 spec。若当前包源码、Python/平台或编译器版本不匹配，尝试失败并留下原因。查看 spec 中的 `runtime_directory`，审查归档后，可使用当时兼容的 Python 显式运行该代码：

```bash
PYTHONPATH=/absolute/store/runtimes/HASH \
  /path/to/matching/python -m strategy_dsl experiment run /absolute/store \
  --attempt NEW_RETRY_ID --workers 1
```

在没有同名源包遮蔽的目录执行，并核对实际 import 路径。指定 `--attempt` 可避免旧 runtime 去领取其他版本的队列。工具不会自动切换或执行归档代码；归档和所有运行代码都应视为可信本地代码，未经审查的第三方归档不是安全沙箱。

归档已做独立子进程运行验证。修改过的归档不会被后续提交静默覆盖。哈希是损坏/混用检测，不是对攻击者修改数据库、源码与清单的防护；必要时由团队添加签名和存储权限。

## 本地调度限制

使用本地 SQLite WAL 和本机 spawn 进程；不支持多主机队列或网络文件系统上的并发调度。默认前台运行，没有常驻后台服务。单次 runner 支持 1–32 个 worker，CPU/磁盘/编译并发预算由调用方选择。

`run()` 返回本次 runner 领取的尝试，不把历史失败混入本次运行结果。`list()` 可查看全部历史；`run(attempts=[...])` 可限定领取范围。当前没有自动重试、定时重试、强制终止或批量删除操作，避免悄悄改变实验身份或删去失败证据。

HTML 为导出时的离线状态快照，可按参数/状态筛选，不是实时监控。大型实验的 JSONL 和原生构建会占用磁盘，应在后续加入明确的数据保留策略与用户授权清理。
