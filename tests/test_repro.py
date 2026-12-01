import copy
import contextlib
import io
import json
import shutil
from pathlib import Path
from dataclasses import replace
import tempfile
import unittest

from strategy_dsl import StrategyError
from strategy_dsl.compare import compare
from strategy_dsl.examples import PythonMovingAverage, moving_average_strategy, synthetic_events
from strategy_dsl.io import load_json
from strategy_dsl.native import Native, build
from strategy_dsl.repro import replay_reproduction
from strategy_dsl.cli import main


class ReproductionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.strategy = moving_average_strategy()
        cls.artifact = build(cls.strategy, cls.temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def compare_bug(self, original=None, interval=16):
        with Native(self.strategy, self.artifact) as native:
            return compare(self.strategy, synthetic_events(), native, self.temp.name,
                           PythonMovingAverage(previous_window=True) if original is None else original,
                           checkpoint_interval=interval)

    def test_original_snapshot_suffix_reproduces_same_first_error(self):
        report = self.compare_bug()
        self.assertEqual(report["status"], "mismatch", report["error"])
        self.assertEqual(report["mismatch"]["event"]["arrival_seq"], 38)
        self.assertEqual(report["diagnostic_replay_events"], 6)
        bundle = report["reproduction"]
        self.assertEqual(bundle["start_ordinal"], 32)
        self.assertEqual(bundle["event_count"], 7)
        self.assertEqual(bundle["validation"], "exported_not_yet_replayed")
        result = replay_reproduction(bundle["directory"], original_factory=lambda: PythonMovingAverage(previous_window=True))
        self.assertEqual(result["status"], "reproduced")
        self.assertEqual(result["events_executed"], 7)
        self.assertEqual(result["observed"]["event"]["arrival_seq"], 38)
        self.assertEqual(len(result["state_before"]["reference"]["symbols"]["AAA"]["histories"]["0"]), 19)
        # The bundle includes its native code/library and can be moved away from
        # the original build path without depending on its absolute location.
        with tempfile.TemporaryDirectory() as moved:
            shutil.copytree(bundle["directory"], Path(moved) / "reproduction")
            again = replay_reproduction(Path(moved) / "reproduction", original_factory=lambda: PythonMovingAverage(previous_window=True))
            self.assertEqual(again["status"], "reproduced")

    def test_adapter_without_restore_uses_full_prefix(self):
        class WithoutSnapshots:
            def __init__(self):
                self.inner = PythonMovingAverage(previous_window=True)
            def step(self, event):
                return self.inner.step(event)
        report = self.compare_bug(WithoutSnapshots())
        bundle = report["reproduction"]
        self.assertEqual(bundle["mode"], "full_prefix")
        self.assertEqual(bundle["event_count"], 39)
        self.assertEqual(report["diagnostic_replay_events"], 6)
        result = replay_reproduction(bundle["directory"], original_factory=WithoutSnapshots)
        self.assertEqual(result["status"], "reproduced")
        self.assertEqual(result["events_executed"], 39)

    def test_checkpoint_disabled_preserves_full_replay(self):
        report = self.compare_bug(interval=0)
        self.assertEqual(report["checkpoint_count"], 0)
        self.assertEqual(report["diagnostic_replay_events"], 38)
        self.assertEqual(report["reproduction"]["mode"], "full_prefix")
        result = replay_reproduction(report["reproduction"]["directory"], original_factory=lambda: PythonMovingAverage(previous_window=True))
        self.assertEqual(result["status"], "reproduced")

    def test_wrong_adapter_and_missing_adapter_rejected(self):
        directory = self.compare_bug()["reproduction"]["directory"]
        with self.assertRaisesRegex(StrategyError, "original_factory"):
            replay_reproduction(directory)
        with self.assertRaisesRegex(StrategyError, "identity"):
            replay_reproduction(directory, original_factory=PythonMovingAverage)

    def test_tampered_events_or_checkpoint_rejected(self):
        for filename in ("events.jsonl", "checkpoint.json"):
            directory = Path(self.compare_bug()["reproduction"]["directory"])
            with (directory / filename).open("a", encoding="utf-8") as stream:
                stream.write("\n")
            with self.assertRaisesRegex(StrategyError, "checksum"):
                replay_reproduction(directory, original_factory=lambda: PythonMovingAverage(previous_window=True))

    def faulty_native(self, strategy, failure=177):
        native = Native(strategy, self.artifact)
        step = native.step
        def injected(event):
            result = step(event)
            if event.arrival_seq == failure:
                native.last_trace = (999.0, *native.last_trace[1:])
            return result
        native.step = injected
        return native

    def test_late_native_error_replays_from_checkpoint_not_origin(self):
        with self.faulty_native(self.strategy) as native:
            report = compare(self.strategy, synthetic_events(), native, self.temp.name, checkpoint_interval=32)
        self.assertEqual(report["status"], "mismatch")
        bundle = report["reproduction"]
        self.assertEqual(bundle["start_ordinal"], 160)
        self.assertEqual(bundle["event_count"], 18)
        result = replay_reproduction(bundle["directory"], native_factory=self.faulty_native)
        self.assertEqual(result["status"], "reproduced")
        self.assertEqual(result["events_executed"], 18)
        # Default native host does not reproduce an injected Python-host fault.
        result = replay_reproduction(bundle["directory"])
        self.assertEqual(result["status"], "not_reproduced")

    def test_a_different_failure_is_not_reported_as_reproduced(self):
        with self.faulty_native(self.strategy) as native:
            report = compare(self.strategy, synthetic_events(), native, self.temp.name, checkpoint_interval=32)
        result = replay_reproduction(report["reproduction"]["directory"],
                                     native_factory=lambda s: self.faulty_native(s, failure=171))
        self.assertEqual(result["status"], "different_mismatch")

    def test_native_and_reference_checkpoint_states_remain_independent(self):
        with Native(self.strategy, self.artifact) as native:
            step = native.step
            def corrupt_hidden_state(event):
                outputs = step(event)
                if event.arrival_seq == 31:
                    # Window still warming up: all emitted values remain equal.
                    # Preserve the latent native-only corruption at checkpoint 32.
                    trace = native.last_trace
                    snapshot = native.snapshot()
                    snapshot["symbols"]["AAA"]["histories"]["0"][0] = 50.0
                    native.restore(snapshot)
                    native.last_trace = trace
                return outputs
            native.step = corrupt_hidden_state
            report = compare(self.strategy, synthetic_events(), native, self.temp.name, checkpoint_interval=16)
        self.assertEqual(report["mismatch"]["event"]["arrival_seq"], 38)
        directory = Path(report["reproduction"]["directory"])
        state = load_json(directory / "checkpoint.json")
        self.assertNotEqual(state["reference"]["symbols"], state["native"]["symbols"])
        # No injected host needed: restoring each backend's own captured state
        # must reproduce the latent divergence. Sharing reference state would hide it.
        result = replay_reproduction(directory)
        self.assertEqual(result["status"], "reproduced")
        self.assertNotEqual(result["state_before"]["reference"]["symbols"], result["state_before"]["native"]["symbols"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["replay", str(directory)]), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "reproduced")

    def test_malformed_manifests_rejected_without_path_traversal(self):
        directory = Path(self.compare_bug()["reproduction"]["directory"])
        path = directory / "manifest.json"
        original = load_json(path)
        for mutate in [lambda d: d.update(version=True), lambda d: d.update(event_count=0),
                       lambda d: d.update(native_artifact="../../other"),
                       lambda d: d.update(atol=-1), lambda d: d["files"].update({"../../x": "bad"})]:
            modified = copy.deepcopy(original)
            mutate(modified)
            path.write_text(json.dumps(modified), encoding="utf-8")
            with self.assertRaises(StrategyError):
                replay_reproduction(directory, original_factory=lambda: PythonMovingAverage(previous_window=True))
        path.write_text(json.dumps(original), encoding="utf-8")

    def test_checkpoint_boundaries_and_disabled_interval_validation(self):
        # First error is global event 38, i.e. the 39th event. Never capture
        # already-divergent state as the checkpoint for that same event.
        report = self.compare_bug(interval=39)
        self.assertEqual(report["reproduction"]["start_ordinal"], 0)
        self.assertEqual(report["reproduction"]["event_count"], 39)
        report = self.compare_bug(interval=38)
        self.assertEqual(report["reproduction"]["start_ordinal"], 38)
        self.assertEqual(report["reproduction"]["event_count"], 1)
        self.assertEqual(replay_reproduction(report["reproduction"]["directory"],
                         original_factory=lambda: PythonMovingAverage(previous_window=True))["status"], "reproduced")
        for interval in (-1, True, 1.5):
            with self.assertRaises(StrategyError):
                self.compare_bug(interval=interval)

    def test_gapped_sequence_numbers_and_unicode_symbols(self):
        events = [replace(event, arrival_seq=100 + 3 * event.arrival_seq,
                          symbol="标的甲α" if event.symbol == "AAA" else "标的乙") for event in synthetic_events()]
        with Native(self.strategy, self.artifact) as native:
            report = compare(self.strategy, events, native, self.temp.name,
                             PythonMovingAverage(previous_window=True), checkpoint_interval=16)
        self.assertEqual(report["mismatch"]["event"]["arrival_seq"], 214)
        self.assertEqual(report["reproduction"]["start_ordinal"], 32)
        result = replay_reproduction(report["reproduction"]["directory"],
                                     original_factory=lambda: PythonMovingAverage(previous_window=True))
        self.assertEqual(result["status"], "reproduced")
        self.assertEqual(result["events_executed"], 7)

    def test_original_restore_is_atomic_and_matches_suffix(self):
        a, b = PythonMovingAverage(previous_window=True), PythonMovingAverage(previous_window=True)
        events = list(synthetic_events())
        for event in events[:73]:
            a.step(event)
        snapshot = json.loads(json.dumps(a.snapshot()))
        b.restore(snapshot)
        for event in events[73:]:
            self.assertEqual(a.step(event), b.step(event))
        before = a.snapshot()
        bad = copy.deepcopy(before)
        bad["states"]["AAA"]["remaining"] = -1
        with self.assertRaises(StrategyError):
            a.restore(bad)
        self.assertEqual(a.snapshot(), before)

    def test_output_mapping_and_truncated_trace_are_checked(self):
        for kind in ("output", "trace"):
            with Native(self.strategy, self.artifact) as native:
                step = native.step
                def corrupt(event):
                    result = step(event)
                    if kind == "output":
                        result["mean"] = 1.0
                    else:
                        native.last_trace = ()
                    return result
                native.step = corrupt
                report = compare(self.strategy, synthetic_events(), native, self.temp.name)
            if kind == "output":
                self.assertEqual(report["mismatch"]["localization"], "output_mapping")
            else:
                self.assertEqual(report["status"], "error")
                self.assertIn("trace length", report["error"]["message"])


if __name__ == "__main__":
    unittest.main()
