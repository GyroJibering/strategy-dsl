# 研究员上手指南

本工具解决的第一件事，是让研究员定义的因子计算与 QD 交付的 C++ 模块有一份共同语义，并且能逐事件检查差异。它不是完整的交易系统，也不是把任意 Python 自动变成高性能 C++ 的编译器。

研究员负责数据可见性、因子定义和预期结果；QD 负责迁移对照、构建审查、宿主接入与目标环境验收。当前支持本地试用，尚未完成真实团队试点或实盘验收。

## 1. 安装并检查环境

需要 Python 3.9+，以及支持 C++17 的 `clang++` 或 `g++`。目前本地验证环境是 macOS arm64；仓库包含 Linux/macOS CI 配置，但配置本身不代表已完成跨平台验收。

```bash
git clone https://github.com/GyroJibering/strategy-dsl.git
cd strategy-dsl
python3 --version
c++ --version
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
strategy-dsl --help
```

以下命令均在仓库根目录执行，每次打开新终端先激活 `.venv`。Python 运行时只用标准库，安装需要 setuptools；无需 CMake 或数据库服务器。macOS 缺少编译器时可安装 Apple Command Line Tools，Linux 需要系统 C++ 开发工具链。

私有仓库需要本机 Git 的 GitHub 认证。网页登录与终端认证独立；也可以从仓库页面的 Code → Download ZIP 下载源码，解压后从创建虚拟环境这一步开始。不要把访问令牌写进命令示例、源码或提交记录。

## 2. 先跑通三方对照

```bash
strategy-dsl demo --out artifacts/demo
```

预期输出 JSON 包含 `status: "passed"`、`events: 240`，以及 `artifact`、`report` 两个绝对路径。复制 `report` 路径到本机浏览器打开；macOS 也可使用 `open "完整的 report.html 路径"`。

这一步将独立原 Python、IR 解释器和生成的 C++ 对齐；输入是合成数据，不是实盘数据。输出中的 `artifact` 是本次构建目录，其 `strategy.json` 就是后续 CLI 所需的 IR 文件。每次运行都生成新目录，不要凭目录排序猜测本次结果，以命令输出为准。

再检查一个故意植入的迁移错误：

```bash
strategy-dsl demo --inject-bug --out artifacts/window-bug
```

预期 `status: "mismatch"`，退出码 **1**，首个差异位于 `arrival_seq=38`。这是原 Python 故意使用前一窗口的样例，不是安装失败；普通 demo 应仍然通过。

## 3. 从 CSV 到固化数据集

```bash
python examples/csv_workflow.py
```

脚本使用仓库内 44 行合成行情，完成列映射、质量检查、数据固化、解释器运行与三方验证。预期最后打印 `CSV ingestion, frozen replay and three-way comparison passed`，并给出数据集目录和报告路径。样例同时验证第 40 号事件的人工预期信号。

接入自己的 CSV 时：

1. 参考 [market.schema.json](../examples/market.schema.json) 建立列映射，明确时间单位、字段类型和空值标记。
2. 按 [README 的因子示例](../README.md#写自己的因子) 构建所需输入字段和计算图，用 `build(strategy, "artifacts/builds")` 导出 IR 和 C++；不要拿均线样例 IR 验证字段不相同的策略。
3. 先执行 `preflight`；通过后执行 `ingest`，再基于固化数据版本运行和验证。工具不自动排序、去重或修补时间。

以下可直接使用 demo 输出中的 `artifact` 路径测试仓库样例。仅将第一行路径替换成你刚刚取得的实际路径；不要复制尖括号占位符：

```bash
BUILD_DIR="/完整路径/本次构建目录"
strategy-dsl preflight "$BUILD_DIR/strategy.json" examples/market.csv examples/market.schema.json
strategy-dsl ingest "$BUILD_DIR/strategy.json" examples/market.csv examples/market.schema.json --out artifacts/datasets
strategy-dsl run "$BUILD_DIR/strategy.json" examples/market.csv --csv-schema examples/market.schema.json
```

`ingest` 的 JSON 输出给出 `directory`，将它用于后续固定版本验证：

```bash
DATASET_DIR="/完整路径/ingest返回的directory"
strategy-dsl verify "$BUILD_DIR/strategy.json" "$DATASET_DIR" --dataset --out artifacts/my-checks
```

这条 CLI 只比较解释器与 C++。要确认从现有 Python 迁移后的结果没有变化，需要像 [csv_workflow.py](../examples/csv_workflow.py) 一样通过 `compare(..., original=...)` 传入原实现。原适配器要实现 `step(event)`，返回与策略输出同名的字典，且从全新状态开始。

无效值以 `None` 表示，滚动窗口预热、会话边界、事件顺序规则见 [计算语义](semantics.md)。读完整个事件流后才算完成输入校验；中途出错的结果前缀不能当作成功输出。

## 4. 运行参数实验

```bash
python examples/parameter_sweep.py
python examples/parameter_sweep.py --native
```

每次运行将 `[2, 5, 20]` 三种窗口与 `[1, 2]` 两种冷却期组成 6 个独立实验，使用 2 个进程。预期打印 6 组统计及实验存储/报告路径。第一条用解释器；第二条为每个参数组编译 C++。它们报告因子有效值范围和信号次数，**不计算收益、交易成本或风险调整绩效**。

将打印的实验存储路径代入以下命令即可查看队列和结果：

```bash
STORE_DIR="/完整路径/实验存储目录"
strategy-dsl experiment list "$STORE_DIR"
strategy-dsl experiment report "$STORE_DIR"
```

自定义参数网格、取消和失败重试见 [实验管理契约](experiments.md)。脚本中的提交与运行必须放在 `if __name__ == "__main__":` 入口内，避免多进程重复执行。并行单位是独立参数组，不会把单条策略的有状态事件打乱并行。

## 5. 将差异交给 QD 重现

```bash
python examples/checkpoint_replay.py
```

样例故意在第 20,018 条事件引入原 Python 输出错误，然后独立验证复现包；预期打印 `复现状态: reproduced`。默认设置下，包内只需从独立后端检查点重放 18 条事件，而不是重新执行全部前缀。

报告目录含 `reproduction/`、差异前状态和原生模块。CLI 的 `strategy-dsl replay ...` 适用于 C++ 差异；涉及原 Python 的差异必须通过 Python API 显式传入对应适配器工厂，完整例子见脚本及 [复现协议](reproduction.md)。`reproduced` 只表示同一个差异得到重现，不表示策略已经修复。

## 6. QD 交付与安全边界

交付前至少审查：

- `strategy.json` 的计算逻辑、输入 schema、时间可见性和窗口语义。
- 原 Python、解释器和 C++ 的一致性报告，以及真实样本人工预期。
- 构建目录中的 C++ 源码、C ABI 头文件、动态库、构建日志和 manifest。
- 目标机器架构、编译器、依赖与宿主字段映射；动态库不能直接跨操作系统/架构搬用。
- 若人工改了生成的 C++，作为一个新的候选实现重新构建、记录版本并验证，不能继续引用原 manifest/原一致性结论。

只有可信的本地模块才可以加载。IR 与哈希清单不是代码签名。报告、固化数据、运行源码归档、检查点可能包含策略逻辑、原始行情和本机路径；不要随意上传到 GitHub 或交给外部模型。

仓库仅包含源码、文档、测试和合成样例。默认 `.gitignore` 排除 `artifacts/`、虚拟环境、常见密钥和本地数据目录，但忽略规则不能代替提交前人工审查。

## 常见问题

| 现象 | 检查方法 |
| --- | --- |
| `strategy-dsl: command not found` | 激活当前仓库的 `.venv` 并重新执行 `python -m pip install -e .`；也可用 `python -m strategy_dsl --help` |
| 找不到 C++ 编译器 | 确认 `clang++ --version` 或 `g++ --version` 可用，查看命令报错及构建目录的 `build.log` |
| CSV 预检失败 | 查看首个错误位置与字段映射；错误后的行尚未检查，不要把接受前缀当成完整数据 |
| `verify` 只有两方 | CLI 不自动加载任意 Python 策略脚本；三方验证使用 Python API 的 `original` 参数 |
| 含 `None` 的输出 | 先检查窗口是否完成预热、输入缺失值和会话切换，不要直接补零 |
| 复现包无法跨机器运行 | 检查平台/架构及模块可信性；当前包不是跨平台二进制分发格式 |
| 想查看收益曲线/直接下单 | 当前未实现撮合、账户、成本模型、下单或风控，需要独立系统集成 |

普通 CLI 的退出码：0 成功，1 验证未通过，2 输入/参数/构建错误。故意植入错误的 demo 返回 1 是预期行为。验证安装可运行 `python -m unittest discover -s tests -v`；真实用户试点、性能预算和生产验收缺口见 [开发状态](status.md)。
