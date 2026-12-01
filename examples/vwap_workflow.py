"""Run: PYTHONPATH=src python3 examples/vwap_workflow.py"""
from pathlib import Path

from strategy_dsl import Interpreter
from strategy_dsl.compare import compare
from strategy_dsl.examples import PythonRollingVWAP, vwap_events, vwap_strategy
from strategy_dsl.native import Native, build


def main():
    directory = Path(__file__).resolve().parents[1] / "artifacts/vwap-workflow"
    strategy = vwap_strategy(window=3, min_valid=2)
    events = list(vwap_events())
    outputs = list(Interpreter(strategy).run(events))
    # Third event of each symbol: (10,1), (None,9), (20,1).
    assert outputs[6:9] == [{"vwap": 15.0}] * 3
    assert outputs[90:96] == [{"vwap": None}] * 6  # Reset and warmup.
    artifact = build(strategy, directory / "builds")
    with Native(strategy, artifact) as native:
        report = compare(strategy, events, native, directory, original=PythonRollingVWAP())
    assert report["status"] == "passed", report
    assert report["matched_events"] == 180
    print("VWAP = 15.0; 180 synthetic events passed Python / interpreter / C++ comparison")
    print("Report:", Path(report["directory"]) / "report.html")


if __name__ == "__main__":
    main()
