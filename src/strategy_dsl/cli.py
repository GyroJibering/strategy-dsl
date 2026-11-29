import argparse
import json
from pathlib import Path
import sys
import sqlite3

from .compare import compare
from .examples import PythonMovingAverage, moving_average_strategy, synthetic_events
from .io import load_strategy, read_events, load_json, parse_json
from .data import CsvSchema, Dataset, preflight_csv, ingest_csv, read_csv_events
from .ir import StrategyError
from .native import Native, build
from .runtime import Interpreter
from .experiments import ExperimentStore
from .repro import replay_reproduction


def main(argv=None):
    parser = argparse.ArgumentParser(description="本地策略 DSL：执行、C++ 编译与一致性诊断")
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="三方对照合成样例，生成可筛选的 HTML 报告")
    demo.add_argument("--out", default="artifacts/demo")
    demo.add_argument("--inject-bug", action="store_true", help="原 Python 故意使用前一窗口，验证定位能力")
    demo.add_argument("--checkpoint-interval", type=int, default=1000)
    compile_parser = commands.add_parser("compile", help="导出并编译 Strategy IR")
    compile_parser.add_argument("strategy")
    compile_parser.add_argument("--out", default="artifacts/builds")
    run = commands.add_parser("run", help="流式执行 JSONL 行情，输出 JSONL 因子/信号")
    run.add_argument("strategy")
    run.add_argument("events")
    run.add_argument("--native", metavar="BUILD_DIR", help="加载本地可信的 C++ 构建产物")
    run_input = run.add_mutually_exclusive_group()
    run_input.add_argument("--csv-schema", help="将 events 作为 CSV，按该 schema 映射列")
    run_input.add_argument("--dataset", action="store_true", help="将 events 作为已固化的数据集目录，并校验输入版本")
    verify = commands.add_parser("verify", help="解释器与 C++ 的逐节点验证；原 Python 接入使用 Python API")
    verify.add_argument("strategy")
    verify.add_argument("events")
    verify.add_argument("--out", default="artifacts/checks")
    verify.add_argument("--checkpoint-interval", type=int, default=1000, help="检查点事件间隔；0 禁用")
    verify_input = verify.add_mutually_exclusive_group()
    verify_input.add_argument("--csv-schema", help="将 events 作为 CSV，按该 schema 映射列")
    verify_input.add_argument("--dataset", action="store_true", help="将 events 作为已固化的数据集目录，并校验输入版本")
    replay = commands.add_parser("replay", help="验证 C++ 差异复现包；涉及原 Python 时使用 Python factory API")
    replay.add_argument("directory")
    for name, description in (("preflight", "CSV 数据预检，只读源文件，输出质量报告"),
                              ("ingest", "冻结 CSV 与 schema，生成可回放的数据集目录")):
        data_parser = commands.add_parser(name, help=description)
        data_parser.add_argument("strategy")
        data_parser.add_argument("csv")
        data_parser.add_argument("schema")
        if name == "ingest":
            data_parser.add_argument("--out", default="artifacts/datasets")
    experiments = commands.add_parser("experiment", help="持久化实验：提交、并行运行、取消、重试和报告")
    experiment_commands = experiments.add_subparsers(dest="action", required=True)
    for name in ("submit", "run", "list", "show", "cancel", "retry", "result", "recover", "report"):
        command = experiment_commands.add_parser(name)
        command.add_argument("store", help="实验存储目录")
        if name == "submit":
            command.add_argument("strategy")
            command.add_argument("dataset")
            command.add_argument("--parameters", default="{}", help="记录为 JSON 对象；实际执行逻辑以冻结 IR 为准")
            command.add_argument("--backend", choices=["reference", "native"], default="reference")
        elif name == "run":
            command.add_argument("--workers", type=int, default=1)
            command.add_argument("--attempt", action="append", help="只运行指定尝试，可重复传入")
        elif name in ("show", "cancel", "retry", "result"):
            command.add_argument("attempt")
    args = parser.parse_args(argv)
    try:
        if args.command == "replay":
            result = replay_reproduction(args.directory)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "reproduced" else 1
        if args.command == "experiment":
            store = ExperimentStore(args.store)
            code = 0
            if args.action == "submit":
                result = {"attempt": store.submit(load_strategy(args.strategy), args.dataset,
                                                   parse_json(args.parameters), args.backend)}
            elif args.action in ("run", "list"):
                rows = store.run(args.workers, attempts=args.attempt) if args.action == "run" else store.list()
                result = [dict(id=r["id"], status=r["status"], attempt_no=r["attempt_no"],
                               parameters=r["spec"]["parameters"], processed=r["processed"],
                               cancel_requested=r["cancel_requested"], error=r["error"]) for r in rows]
                if args.action == "run" and any(r["status"] != "succeeded" for r in rows):
                    code = 1
            elif args.action == "show":
                result = store.get(args.attempt)
            elif args.action == "cancel":
                result = {"requested": store.cancel(args.attempt), "attempt": store.get(args.attempt)}
            elif args.action == "retry":
                result = {"attempt": store.retry(args.attempt)}
            elif args.action == "result":
                result = store.result(args.attempt)
            elif args.action == "recover":
                result = {"recovered": store.recover_orphaned()}
            else:
                result = {"report": str(store.export_report() / "report.html")}
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return code
        if args.command == "demo":
            strategy = moving_average_strategy()
            artifact = build(strategy, Path(args.out) / "builds")
            with Native(strategy, artifact) as native:
                result = compare(strategy, synthetic_events(), native, args.out,
                                 PythonMovingAverage(previous_window=args.inject_bug),
                                 checkpoint_interval=args.checkpoint_interval)
            print(json.dumps(dict(status=result["status"], events=result["consumed_events"],
                                  artifact=str(artifact), report=str(Path(result["directory"]) / "report.html")),
                             ensure_ascii=False, indent=2))
            return 0 if result["status"] == "passed" else 1
        strategy = load_strategy(args.strategy)
        if args.command in ("preflight", "ingest"):
            schema = CsvSchema(load_json(args.schema))
            result = (preflight_csv(args.csv, schema, strategy) if args.command == "preflight"
                      else ingest_csv(args.csv, schema, strategy, args.out))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "passed" else 1
        if args.command == "compile":
            print(build(strategy, args.out))
            return 0
        if args.dataset:
            events = Dataset(args.events, strategy)
        else:
            events = (read_csv_events(args.events, CsvSchema(load_json(args.csv_schema)), strategy)
                      if args.csv_schema else read_events(args.events))
        if args.command == "verify":
            artifact = build(strategy, Path(args.out) / "builds")
            with Native(strategy, artifact) as native:
                result = compare(strategy, events, native, args.out, checkpoint_interval=args.checkpoint_interval)
            print(json.dumps(dict(status=result["status"], report=result["directory"]), ensure_ascii=False))
            return 0 if result["status"] == "passed" else 1
        engine = Native(strategy, args.native) if args.native else Interpreter(strategy)
        try:
            for event in events:
                print(json.dumps(dict(symbol=event.symbol, arrival_seq=event.arrival_seq,
                                      event_time=event.event_time, available_at=event.available_at,
                                      outputs=engine.step(event)), allow_nan=False))
        finally:
            if isinstance(engine, Native):
                engine.close()
        return 0
    except KeyboardInterrupt:
        print("Interrupted; experiment cancellation recorded where applicable", file=sys.stderr)
        return 130
    except (StrategyError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
