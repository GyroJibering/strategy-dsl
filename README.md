# Strategy DSL

研究员用 Python 写的流式因子，到了生产环境要重写成 C++。这一步最容易出错，比如窗口包不包含当前这笔、缺失值怎么算、会话切换要不要重置。两边结果一对不上，只能人工逐行排查。

Strategy DSL 让你把因子写成一张表达式图，一份定义同时得到：

- 一个 Python 参考解释器，直接用来做研究；
- 一份可读的 C++17 源码和动态库，通过 C ABI 交付给生产宿主；
- 一份逐事件、逐节点的一致性报告。结果对不上时，报告指出第一个出错的事件、节点和源码行，并导出一个能单独重放的复现包。

运行时只依赖 Python 3.9+ 和一个 C++17 编译器（clang++ 或 g++），没有第三方库。

## 快速上手

```bash
git clone https://github.com/GyroJibering/strategy-dsl.git && cd strategy-dsl
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

strategy-dsl demo --out artifacts/demo                 # 三方对照，全部一致
strategy-dsl demo --inject-bug --out artifacts/bug     # 故意引入窗口错误
```

第二个命令模拟一个常见的迁移错误：原 Python 的均值窗口少算了当前这笔。报告会定位到 `arrival_seq=38`、标的 `AAA` 的 `mean` 节点：DSL 算出 `100.0`，原 Python 还没预热完。用浏览器打开输出的 `report.html` 就能看到。

## 写一个因子

```python
from strategy_dsl import Graph, Event, Interpreter, where

g = Graph()
close, volume = g.input("close"), g.input("volume")
fast = close.ewm_mean(span=10).named("fast")
slow = close.rolling_mean(60, min_valid=40).named("slow")
z = close.rolling_zscore(60, min_valid=40)
signal = (fast.crosses_above(slow) & (z < 2.0)).cooldown(5)

strategy = g.build("trend", reset_on_session=True,
                   z=z, signal=signal, weight=where(volume > 0, fast / slow - 1.0, 0.0))

engine = Interpreter(strategy)
out = engine.step(Event(symbol="AAA", arrival_seq=0, event_time=0, available_at=0,
                        session="2026-12-01", values={"close": 100.0, "volume": 10.0}))
```

这是一个构建图的 Python API，不会翻译任意 Python 代码。几条规则：

- 表达式不能用在 `if`、`and`、`or` 里，会直接报错。条件选择用 `where`，逐值布尔运算用 `&`、`|`、`~`，组合比较要加括号。
- 类型错误在写下那一行时就报出，并带上文件名和行号。
- `None` 表示无效值。NaN 和 Inf 在入口统一转成无效值。无效值参与运算，结果也无效。
- `.named("fast")` 给节点起名，报错、trace 和报告里都显示这个名字，不影响指纹。

`build()` 会做常量折叠、公共子表达式合并和死节点删除。同一输入上同一长度窗口的 sum/mean/var/min/max 共用一份状态。写法不同但语义相同的两个策略得到相同的指纹。

## 算子

| 类别 | 算子 |
| --- | --- |
| 逐值 | `+ - * /`、`abs`、`-x`、`sqrt`、比较、`& \| ~`、`where`、`is_valid`、`mask` |
| 历史 | `lag(k)`、`diff(k)`、`pct_change(k)` |
| 滚动窗口 | `rolling_sum/mean/var/std/min/max/zscore(window, min_valid)`、`rolling_vwap(price, volume, window)` |
| 指数加权 | `ewm_mean(alpha= \| span= \| halflife=, adjust=)` |
| 信号 | `crosses_above`、`crosses_below`、`cooldown(k)` |

窗口按该标的的事件条数计算，并包含当前事件。无效事件也占一个位置。`min_valid` 是输出所需的最少有效值个数，默认等于窗口长度。每个算子的精确定义见 [计算语义](docs/semantics.md)。

## 设计要点

**滚动统计是精确的。** 每个 float64 都是 2⁻¹⁰⁷⁴ 的整数倍，所以窗口和用定宽整数精确保存，加入和移出都是 O(1)，读取结果时只舍入一次。因此：

- `[1e16, 1, -1e16]` 的和是 1，顺序累加会得到 0；
- 方差总是非负，不会出现大数相消；
- 运行一亿笔之后不会有误差漂移；
- 快照恢复后的结果和连续运行逐位相同。

Python 和 C++ 是两个独立实现，测试用 `fractions.Fraction` 作第三方基准，逐位核对两边。

**C++ 后端不随窗口变慢。** 在同一台机器上直接调用 C ABI（rolling_mean+rolling_sum，50 个标的），窗口长度 20/200/2000 时，单事件耗时为 278/301/304 ns。旧版逐事件扫描窗口，对应耗时是 198/853/9037 ns。

**事件是事务提交的。** 输入全部校验通过后才修改状态，之后的计算不会失败、不分配内存。所以一个事件要么完整生效，要么完全不改变状态，不需要复制状态来回滚。

**快照可以跨后端恢复。** Python 解释器和 C++ 模块的快照格式相同：可以在研究环境里预热，再把状态导入生产模块继续运行。

## 交付和验证

```python
from strategy_dsl.native import build, Native
from strategy_dsl.compare import compare

artifact = build(strategy, "artifacts/builds")        # 每次生成新目录，不覆盖旧交付
with Native(strategy, artifact) as native:
    report = compare(strategy, events, native, "artifacts/checks", original=my_python_impl)
print(report["status"], report["directory"])
```

构建目录包含 IR（`strategy.json`）、C++ 源码、C 头文件、动态库，以及记录字段顺序、编译参数和文件哈希的 `manifest.json`。生成的模块不依赖 Python，`examples/native_host.c` 演示了纯 C 调用。

`compare` 把同一组事件同时喂给原 Python、解释器和 C++：

- 解释器和 C++ 之间逐个 IR 节点比对；
- 原 Python 只有输出接口，所以只比对输出。

出现差异时，工具从最近的检查点恢复状态，导出一个短事件片段和各后端的状态，可以单独重放。重放后会严格区分"同一个错误"、"另一个错误"和"未复现"。

CSV 接入、命令行、参数批量实验和复现包的完整用法见 [使用手册](docs/usage.md)。

## 当前边界

- 只在合成数据上验证过，还没有真实团队试用。
- 窗口只按事件条数计算，不支持"最近 5 分钟"这样的时间窗口。
- 没有横截面算子（rank、截面 zscore 等），每个标的的状态彼此独立。
- 不提供 `log`、`exp`、`pow`：各平台 libm 的结果在最后一位不同，会破坏跨平台逐位一致。
- 测试在 macOS arm64 和 Linux x86_64（g++ 14）上通过。性能数字只是单机微基准，不代表延迟承诺。

## 文档

| 文档 | 内容 |
| --- | --- |
| [上手指南](docs/getting-started.md) | 安装检查、接入自己的 CSV、常见错误、交付清单 |
| [使用手册](docs/usage.md) | 原生交付、迁移对照、CSV、命令行、参数实验 |
| [计算语义](docs/semantics.md) | 事件顺序、缺失值、每个算子的定义、数值复现、C ABI |
| [检查点复现](docs/reproduction.md) | 复现包的格式、开销和安全边界 |
| [实验管理](docs/experiments.md) | 实验队列的状态机、失败恢复、版本冻结 |
| [开发状态](docs/status.md) | 已有的验证证据和下一步工作 |

运行测试：`python -m unittest discover -s tests`

欢迎使用和反馈，后续应该还会长期更新
