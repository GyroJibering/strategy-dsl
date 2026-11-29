"""Run from the project directory: python examples/csv_workflow.py"""
from pathlib import Path

from strategy_dsl import Interpreter
from strategy_dsl.compare import compare
from strategy_dsl.data import CsvSchema, Dataset, ingest_csv
from strategy_dsl.examples import PythonMovingAverage, moving_average_strategy
from strategy_dsl.io import load_json
from strategy_dsl.native import Native, build


def main():
    root = Path(__file__).resolve().parents[1]
    strategy = moving_average_strategy()
    schema = CsvSchema(load_json(root / "examples/market.schema.json"))
    bundle = ingest_csv(root / "examples/market.csv", schema, strategy, root / "artifacts/csv-workflow")
    if bundle["status"] != "passed":
        raise RuntimeError(bundle["error"])
    dataset = Dataset(bundle["directory"], strategy)
    print("数据版本:", dataset.fingerprint)
    print("数据集:", dataset.directory)
    print("质量统计:", bundle["fields"])
    outputs = list(Interpreter(strategy).run(dataset.events()))
    assert outputs[40] == dict(mean=100.05, crossed=True, signal=True)
    artifact = build(strategy, root / "artifacts/csv-workflow/builds")
    with Native(strategy, artifact) as native:
        report = compare(strategy, dataset, native, root / "artifacts/csv-workflow",
                         original=PythonMovingAverage())
    assert report["status"] == "passed", report
    print("三方一致性报告:", Path(report["directory"]) / "report.html")
    print("CSV ingestion, frozen replay and three-way comparison passed")


if __name__ == "__main__":
    main()
