# Strategy DSL

面向研究员与 QD 的本地因子/信号开发工具：用 Python 表达计算，生成版本化 IR，运行参考解释器，导出可读的 C++ 模块，并比较迁移前后的逐事件结果。

当前为开发中的早期版本。已经能跑通合成样例的三方对照、错误定位、跨后端快照恢复和独立 C 宿主调用；尚未完成真实研究员试点、生产宿主接入或性能验收。不要将合成测试通过等同于实盘可用。

## 五分钟运行

需要 Python 3.9+、C++17 编译器（clang++ 或 g++）。Python 运行时不依赖第三方库。编译不需要 CMake。私有仓库需先给本机 Git 配置 GitHub 身份验证；仅在网页登录不代表终端已登录。

```bash
git clone https://github.com/GyroJibering/strategy-dsl.git
cd strategy-dsl
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
strategy-dsl demo --out artifacts/demo
```

命令输出 HTML 报告和构建产物的绝对路径。用浏览器打开 `report.html`，可筛选最近的事件、查看输入和三方输出。`demo` 比较独立的原 Python 实现、IR 解释器和 C++，包含两个交错标的、预热、缺失值和会话切换。

再验证一次真实迁移中常见的窗口错误：

```bash
strategy-dsl demo --inject-bug --out artifacts/window-bug
```

这个命令故意返回退出码 1。原 Python 使用不包含当前事件的窗口，报告应定位到 `arrival_seq=38`、`AAA` 的均值：DSL 为 `100.0`，原 Python 尚未预热完成。修正后重新跑普通 `demo`，应全部匹配。

没有安装包时，也可以使用 `PYTHONPATH=src python3 -m strategy_dsl demo`。Notebook 在 [examples/quickstart.ipynb](examples/quickstart.ipynb)，选择已安装本包的 Python 内核；Jupyter 是可选工具，不是运行时依赖。

## 使用导航

第一次使用请看 [研究员上手指南](docs/getting-started.md)：包含安装检查、完整可复制命令、如何找到 IR/报告、接入自己的 CSV、常见失败与交付清单。

| 你想做什么 | 入口 |
| --- | --- |
| 跑通第一条因子迁移流程 | [上手指南](docs/getting-started.md)、[Notebook](examples/quickstart.ipynb) |
| 理解窗口、缺失值和时间语义 | [计算语义](docs/semantics.md) |
| 并行比较参数，追溯数据/代码版本 | [参数实验示例](examples/parameter_sweep.py)、[实验管理契约](docs/experiments.md) |
| 将差异交给 QD 独立重现 | [检查点复现](docs/reproduction.md) |
| 判断是否适合试点/生产接入 | [能力边界与验收缺口](docs/status.md) |

## 写自己的因子

```python
from strategy_dsl import Graph, Event, Interpreter, where

g = Graph()
close = g.input("close")
volume = g.input("volume")
mean = close.rolling_mean(window=20, min_valid=20)
signal = close.crosses_above(mean).cooldown(2)
strategy = g.build("my_factor", reset_on_session=True,
                   mean=mean, signal=signal,
                   selected=where(volume > 0, close / mean, 0.0))

engine = Interpreter(strategy)
for i in range(21):
    result = engine.step(Event(
        symbol="AAA", arrival_seq=i, event_time=i, available_at=i,
        session="2026-11-27", values={"close": 100.0 if i < 20 else 101.0, "volume": 10.0},
    ))
print(result)  # mean=100.05，signal=True
```

这是构建表达式图的 Python 接口，不会翻译任意 Python 程序。表达式用于 Python `if`、`and`、`or` 时会报错；条件表达式用 `where`，逐值布尔运算用 `&`、`|`、`~`。比较组合要加括号，如 `(close > mean) & (volume > 0)`。

当前算子：加减乘除、负号、绝对值、比较、布尔逻辑、条件选择、有效性判断 `is_valid()`、掩码 `mask()`、lag、rolling sum/mean、上穿与冷却期；另提供组合函数 `rolling_vwap()`。无效值用 `None` 表示。详细含义见 [计算语义](docs/semantics.md)。

### 缺失值与滚动 VWAP

价格和成交量必须成对参与聚合。分别计算 `rolling_sum(price * volume) / rolling_sum(volume)`，会让缺价那笔成交量只进入分母。直接使用：

```python
from strategy_dsl import Graph, Event, Interpreter, rolling_vwap

g = Graph()
price, volume = g.input("price"), g.input("volume")
factor = rolling_vwap(price, volume, window=3, min_valid=2)
strategy = g.build("vwap", reset_on_session=True, vwap=factor)
engine = Interpreter(strategy)
for i, (p, v) in enumerate([(10, 1), (None, 9), (20, 1)]):
    result = engine.step(Event("AAA", i, i, i, {"price": p, "volume": v}))
print(result)  # {'vwap': 15.0}，不是 30/11
```

`window=3` 表示最近三次该标的事件，不是最近三笔有效成交；无效事件也占位。`min_valid` 统计有效价量对，默认等于窗口长度：以上输入若省略 `min_valid=2`，第三笔仍返回 `None`。价格或量缺失/非有限、或者成交量为负时，整对不参与两个聚合；零成交量计入有效对数，但总成交量为零时结果为 `None`。有效价量乘积溢出时，结果在该笔离开窗口前保持无效，不静默漏算一笔成交。

自定义其他因子时，可用 `price.is_valid() & volume.is_valid()` 显式构造有效性条件，用 `value.mask(condition)` 保留满足条件的值；条件为 False 或无效时结果为 `None`。`mask` 不删除事件，也不停止上游状态推进。VWAP 的负成交量、溢出和预热政策见 [计算语义](docs/semantics.md)，不能把任意加权指标自动当作同一业务口径。

完整示例包含三个标的、会话切换及独立普通 Python 基线，生成三方对照报告：

```bash
PYTHONPATH=src python3 examples/vwap_workflow.py
PYTHONPATH=src python3 -m unittest discover -s tests -p test_vwap.py -v
```

## 从研究执行到原生交付

```python
from strategy_dsl.native import build, Native

artifact = build(strategy, "artifacts/builds")
with Native(strategy, artifact) as native:
    native.restore(engine.snapshot())
    # 从下一个尚未消费的 arrival_seq 开始，使用 native.step(next_event)
    state = native.snapshot()

restored = Interpreter(strategy)
restored.restore(state)  # 两个后端使用相同的 Python/JSON 快照结构
```

每次构建生成新目录，不覆盖旧交付或手工修改。内容包括：

- `strategy.json`：版本化 IR；语义指纹不包含调试源码路径。
- `strategy.cpp`、`native_runtime.hpp`：可读、可审查的 C++17 源码。
- `strategy.h`：C ABI，包括 opaque handle、事件执行、快照与恢复。
- `strategy.dylib`（macOS）或 `strategy.so`（Linux 构建路径）。
- `manifest.json`：字段顺序、输出节点、源码映射、编译器/参数、平台、文件 SHA-256 和编译耗时。
- `build.log`：编译输出。

原生模块不依赖 Python。`examples/native_host.c` 演示默认均线样例的直接 C 调用、人工预期检查及恢复后对照。假设 `BUILD_DIR` 是默认样例构建目录，macOS 上可以运行：

```bash
cc -std=c11 -I "$BUILD_DIR" examples/native_host.c \
  "$BUILD_DIR/strategy.dylib" -Wl,-rpath,"$BUILD_DIR" -o "$BUILD_DIR/native-host"
"$BUILD_DIR/native-host"
```

Linux 将库名改为 `strategy.so`。换策略时须依据该次 `manifest.json` 修改输入字段与输出节点映射，不能照搬示例下标。

加载原生库会执行本机代码；只加载可信构建产物。校验和用于发现混用或改动，不是代码签名。生成目录包含策略与本地源码位置，交付前按团队保密要求审查。

## 接入原 Python，定位迁移差异

```python
from strategy_dsl.compare import compare

# original.step(event) -> 与 strategy.outputs 同名的 dict
# original 和 native 都必须是新实例；original 的新鲜状态由调用者保证。
with Native(strategy, artifact) as native:
    report = compare(strategy, events, native, "artifacts/checks", original=original)
print(report["status"], report["directory"])
```

所有后端接收相同的已校验、规范化事件。浮点输出默认 `atol=rtol=1e-12`；信号必须是完全相同的 bool，有效性标记也必须相同。可显式设置全局容差，逐算子容差尚待实现。

报告区分 `passed`、`mismatch`、`error` 和 `empty`；空数据不会标成通过。未提供原 Python 时明确记录 `not_provided`，不声称完成三方验证。异常停止并保存已完成诊断。

解释器与 C++ 会检查所有 IR 节点，给出首个偏差节点和源码位置；原 Python 默认只有输出接口，因此只能定位到输出对应的 IR 节点，不能假装知道原 Python 内部哪个算子出错。

每次验证流式写入 `replay.jsonl`，保留完整输入前缀用于审计，同时默认每 1000 个已匹配事件保存检查点。解释器和 C++ 分别保存自己的状态；发生差异时从最近检查点重建上下文，并导出快照及短事件片段。原 Python 没有恢复协议时，涉及它的复现包自动保留完整预热前缀。

检查点间隔可通过 `compare(..., checkpoint_interval=1000)` 或 `verify --checkpoint-interval 1000` 配置；设为 0 禁用。报告记录检查点开销和实际诊断重放事件数。内存保留当前状态、最近检查点和最近 30 条输出，不保留所有事件的完整节点轨迹。

复现包位于报告目录的 `reproduction/`，包含独立状态、事件、IR、C++ 源码/库及哈希清单，可以复制到另一个兼容环境。**导出不等于已经重现错误**；使用独立重放验证：

```python
from strategy_dsl.repro import replay_reproduction

# C++ 差异可直接重放包内可信模块。
result = replay_reproduction("/path/to/reproduction")
# 涉及原 Python 时，必须显式提供对应版本/参数的新适配器。
result = replay_reproduction("/path/to/reproduction", original_factory=make_original)
print(result["status"])  # reproduced / different_mismatch / not_reproduced
```

`reproduced` 要求首次偏差的事件、阶段、节点/输出和两侧值均与原记录相同；另一个错误不算重现成功。原 Python 工厂不会从 JSON 自动导入或执行。C++ 差异也可使用 `strategy-dsl replay /path/to/reproduction`。

运行 `python examples/checkpoint_replay.py` 可验证一个第 20,018 条事件才出现的植入错误，检查点间隔 1000 时只需 18 条后续事件即可重现。该片段包含必要状态，但不声称是数学上的全局最小反例。协议、开销与安全边界见 [检查点复现说明](docs/reproduction.md)。

## 接入现有 CSV 行情

已有 CSV 不必手工改写成 JSONL。先写一份明确的列映射，样例见 [market.schema.json](examples/market.schema.json)，行情见 [market.csv](examples/market.csv)。Schema 指定标的、到达序号、事件时间、可见时间、可选会话列，以及因子字段的类型和空值标记。

```python
from strategy_dsl.data import CsvSchema, preflight_csv, ingest_csv, Dataset
from strategy_dsl.io import load_json
from strategy_dsl.examples import moving_average_strategy

strategy = moving_average_strategy()
schema = CsvSchema(load_json("examples/market.schema.json"))
quality = preflight_csv("examples/market.csv", schema, strategy)
print(quality["status"], quality["fields"], quality["error"])

bundle = ingest_csv("examples/market.csv", schema, strategy, "artifacts/datasets")
assert bundle["status"] == "passed", bundle
dataset = Dataset(bundle["directory"], strategy)
outputs = list(Interpreter(strategy).run(dataset.events()))
print(dataset.fingerprint, outputs[40])
```

预检按文件原始顺序扫描，遇到第一个错误就停止，不自动排序、去重或丢弃异常行。报告给出拒绝位置、已接受行数、各标的时间范围、空值和非有限值计数；错误后的行未检查，会明确标为 `accepted_prefix`。空文件或只有表头的数据不会通过。

`ingest_csv` 为每次接入创建新目录，保存原始 CSV、schema、策略 IR、规范化 JSONL 和哈希清单。只有全部有效且非空的数据才生成 `events.jsonl`；失败保留 `events.partial.jsonl` 和诊断，不能作为完整数据集打开。原始文件后来被改动不会影响已固化版本。数据集可用于输入字段/类型相同的不同参数策略。

`Dataset` 打开时检查文件与元数据，回放期间再校验实际读取的 JSONL 哈希与行数。必须消费到流结尾才完成全量校验；中途退出不能声称完整验证。哈希用于版本追溯和意外损坏检测，不代替签名或可信存储。不要在实验期间编辑数据集目录。

调用 `compare(strategy, dataset, native, ...)` 时直接传入 Dataset 对象，报告会绑定数据版本、schema、时间单位和源文件哈希；若只传入 `dataset.events()` 迭代器，报告仍记录实际消费前缀的哈希，但无法自动获取该数据集元信息。完整 CSV → 固化数据 → 三方验证的可运行样例为 `python examples/csv_workflow.py`。

CSV v1 为带表头的 UTF-8（可带 BOM）、逗号分隔文件。数据单元格会去除两端空白，表头按原名精确匹配；时间必须是明确单位的非负整数，不猜测日期格式，不转换时区。数值采用十进制 float64，`NaN`、`Inf` 及溢出结果会变为无效并计数；布尔仅接受 true/false/1/0（忽略大小写）或声明的空值标记。价格精度、时间可见性和源数据修订仍需研究员确认。

数据集保留整份原始 CSV，包括没有进入策略的列；它与报告均留在本地，但使用者应为敏感数据安排保留周期与访问权限。大文件预检会分块计算源文件哈希，并流式解析；固化数据集需要原始副本和规范化日志的磁盘空间。

命令行等价入口（`strategy.json` 可从已有构建目录取得）：

```bash
strategy-dsl preflight strategy.json examples/market.csv examples/market.schema.json
strategy-dsl ingest strategy.json examples/market.csv examples/market.schema.json --out artifacts/datasets
strategy-dsl run strategy.json examples/market.csv --csv-schema examples/market.schema.json
strategy-dsl verify strategy.json /absolute/path/to/dataset --dataset
```

## JSONL 与命令行

事件格式如下；时间使用调用方统一声明的非负 int64 单位，工具不自行猜测秒/毫秒/纳秒：

```json
{"symbol":"AAA","arrival_seq":0,"event_time":1000,"available_at":1001,"session":"day1","values":{"close":100.0}}
```

```bash
strategy-dsl compile strategy.json --out artifacts/builds
strategy-dsl run strategy.json events.jsonl
strategy-dsl run strategy.json events.jsonl --native /absolute/path/to/build
strategy-dsl verify strategy.json events.jsonl --out artifacts/checks
```

`run` 流式输出因子/信号 JSONL；如中途出错，已输出的前缀仍然存在，调用方必须检查退出码，不能把部分数据当作完整成功。CLI 退出码：0 成功，1 比对未通过，2 参数/输入/构建错误。`verify` 的原 Python 适配暂由 Python API 接入，CLI 不自动执行任意策略脚本。

## 批量参数实验

```bash
python examples/parameter_sweep.py
python examples/parameter_sweep.py --native
```

样例在同一个固定 CSV 数据版本上运行 6 组窗口/冷却期参数，使用 2 个独立进程，保存逐事件结果、有效/无效计数、信号触发数和本地实验报告。原生版会为每组参数构建 C++ 模块。这里的统计是因子计算结果，不是收益或回测绩效。

自定义策略工厂可直接提交参数网格：

```python
from strategy_dsl.experiments import ExperimentStore
from strategy_dsl.examples import moving_average_strategy

store = ExperimentStore("artifacts/my-experiments")
ids = store.submit_grid(
    moving_average_strategy,
    {"window": [5, 10, 20], "cooldown": [1, 2]},
    "/absolute/path/to/frozen-dataset",
    backend="reference",  # 也可选择 native
)
store.run(workers=2)
print(store.result(ids[0])["summary"])
print(store.export_report() / "report.html")
```

在普通 Python 脚本中，将提交与运行入口放入 `if __name__ == "__main__":`，避免 spawn 子进程重复执行顶层脚本。每个策略实例独立持有状态；只并行不同实验，不打乱同一策略的事件顺序。

实验存储保留排队、运行、完成、失败、取消状态。错误保留已写出的部分结果；重试生成新尝试 ID，不覆盖旧记录。任务冻结 IR、参数标签、数据版本、运行源码、Python/平台信息；原生实验还冻结编译器路径和版本。执行时发现版本变化会拒绝运行，而不是把新环境的结果混进旧实验。

从另一个终端可查看和控制：

```bash
strategy-dsl experiment list artifacts/my-experiments
strategy-dsl experiment show artifacts/my-experiments ATTEMPT_ID
strategy-dsl experiment cancel artifacts/my-experiments ATTEMPT_ID
strategy-dsl experiment retry artifacts/my-experiments ATTEMPT_ID
strategy-dsl experiment run artifacts/my-experiments --workers 2 --attempt NEW_ATTEMPT_ID
strategy-dsl experiment report artifacts/my-experiments
```

取消采用协作式检查；正在进行的编译/数据校验须到检查边界才响应，不承诺立即中断。Ctrl-C 停止本次 runner 并取消它正在处理的任务，保留未领取队列和其他 runner。状态恢复不会把心跳超时直接等同于进程死亡。

完整状态语义、失败恢复和运行代码归档用法见 [实验管理契约](docs/experiments.md)。

## 验证与当前限制

```bash
python -m unittest discover -s tests -v
```

测试覆盖人工均线案例、缺失/非有限输入、窗口边界、类型检查、随机逐节点对照、直接 C ABI 的失败不提交、会话切换、JSON 快照与跨后端恢复、原 Python 植入错误、报告内容转义、独立 C 宿主。

目前原生后端为可验证基线：滚动计算顺序扫描窗口，每个事件使用候选状态副本保证失败不提交。尚未提供增量窗口、分配预算、低延迟性能承诺或高频交易支持。当前验证会导出每个节点的 trace，因此其速度不代表最终纯输出生产路径。

接下来要补同机性能基线、纯输出执行路径、Linux 实测、真实样本与影子接入。CSV、本地参数实验和检查点复现已具备基础工作流；更多数据源、收益评估和调度扩展需要真实样本。详见 [开发状态与验收缺口](docs/status.md)。
