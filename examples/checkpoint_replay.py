"""A late, intentionally injected original-Python output error and exact replay."""
import argparse
import hashlib
import json
from pathlib import Path

from strategy_dsl import StrategyError
from strategy_dsl.compare import compare
from strategy_dsl.examples import PythonMovingAverage, moving_average_strategy, synthetic_events
from strategy_dsl.native import Native, build
from strategy_dsl.repro import replay_reproduction


class DelayedOutputBug:
    def __init__(self, failure_at=20017):
        self.inner = PythonMovingAverage()
        self.failure_at = failure_at
        self.source_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    def step(self, event):
        outputs = self.inner.step(event)
        if event.arrival_seq == self.failure_at and outputs["mean"] is not None:
            outputs["mean"] += 0.125  # Intentional migration error, not an actual engine bug.
        return outputs

    def replay_identity(self):
        return dict(adapter="DelayedOutputBug", version=1, failure_at=self.failure_at,
                    source_sha256=self.source_hash, inner=self.inner.replay_identity())

    def snapshot(self):
        return dict(identity=self.replay_identity(), inner=self.inner.snapshot())

    def restore(self, state):
        if set(state) != {"identity", "inner"} or state["identity"] != self.replay_identity():
            raise StrategyError("DelayedOutputBug identity mismatch")
        self.inner.restore(state["inner"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--failure-at", type=int, default=20017)
    args = parser.parse_args()
    if args.failure_at < 200:
        parser.error("--failure-at must be at least 200, after session warmup")
    root = Path(__file__).resolve().parents[1]
    directory = root / "artifacts/checkpoint-replay"
    strategy = moving_average_strategy()
    artifact = build(strategy, directory / "builds")
    with Native(strategy, artifact) as native:
        report = compare(strategy, synthetic_events(args.failure_at + 1), native, directory,
                         original=DelayedOutputBug(args.failure_at), checkpoint_interval=1000)
    assert report["status"] == "mismatch", report
    assert report["mismatch"]["event"]["arrival_seq"] == args.failure_at
    bundle = report["reproduction"]
    result = replay_reproduction(bundle["directory"], original_factory=lambda: DelayedOutputBug(args.failure_at))
    assert result["status"] == "reproduced", result
    result_path = Path(report["directory"]) / "reproduction-result.json"
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("完整输入前缀事件数:", report["consumed_events"])
    print("复现片段事件数:", result["events_executed"])
    print("用于重建差异前状态的事件数:", report["diagnostic_replay_events"])
    print("复现状态:", result["status"])
    print("差异报告:", Path(report["directory"]) / "report.html")
    print("独立复现包:", bundle["directory"])
    print("复现验证结果:", result_path)


if __name__ == "__main__":
    main()
