"""Independent parameter trials; no implied PnL or trading recommendation."""
import argparse
from pathlib import Path
import tempfile

from strategy_dsl.data import CsvSchema, ingest_csv
from strategy_dsl.examples import moving_average_strategy
from strategy_dsl.experiments import ExperimentStore
from strategy_dsl.io import load_json


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--native", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    parent = root / "artifacts/parameter-sweep"
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="experiment-", dir=parent))
    strategy = moving_average_strategy()
    schema = CsvSchema(load_json(root / "examples/market.schema.json"))
    data = ingest_csv(root / "examples/market.csv", schema, strategy, directory / "datasets")
    store = ExperimentStore(directory / "store")
    attempts = store.submit_grid(moving_average_strategy, {"window": [2, 5, 20], "cooldown": [1, 2]},
                                 data["directory"], backend="native" if args.native else "reference")
    store.run(workers=2)
    for attempt in attempts:
        result = store.result(attempt)["summary"]
        mean = result["outputs"]["mean"]
        print(result["parameters"], "events=", result["events"], "mean_valid=", mean["valid"],
              "mean_range=", (mean["min"], mean["max"]), "signals=", result["outputs"]["signal"]["true"])
    print("实验存储:", store.directory)
    print("实验报告:", store.export_report() / "report.html")


if __name__ == "__main__":
    main()
