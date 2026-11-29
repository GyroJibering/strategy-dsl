import json
from pathlib import Path
import tempfile
import unittest
import shutil
import subprocess
import sys

from strategy_dsl import Event, Graph, Interpreter, StrategyError
from strategy_dsl.compare import compare, render_report, same_value
from strategy_dsl.examples import PythonMovingAverage, moving_average_strategy, synthetic_events
from strategy_dsl.io import read_events
from strategy_dsl.io import load_json
from strategy_dsl.data import CsvSchema, Dataset, ingest_csv
from strategy_dsl.native import Native, build


class ComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.strategy = moving_average_strategy()
        cls.artifact = build(cls.strategy, cls.temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def check(self, original=None, events=None):
        with Native(self.strategy, self.artifact) as native:
            return compare(self.strategy, synthetic_events() if events is None else events,
                           native, self.temp.name, original)

    def test_three_way_match(self):
        report = self.check(PythonMovingAverage())
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["matched_events"], 240)
        self.assertEqual(len(report["recent"]), 30)
        folder = Path(report["directory"])
        self.assertTrue((folder / "report.html").exists())
        self.assertEqual(len(list(read_events(folder / "replay.jsonl"))), 240)

    def test_frozen_dataset_identity_attached_to_report(self):
        root = Path(__file__).resolve().parents[1]
        schema = CsvSchema(load_json(root / "examples/market.schema.json"))
        bundle = ingest_csv(root / "examples/market.csv", schema, self.strategy, self.temp.name)
        dataset = Dataset(bundle["directory"], self.strategy)
        with Native(self.strategy, self.artifact) as native:
            report = compare(self.strategy, dataset, native, self.temp.name, PythonMovingAverage())
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["input_identity"]["dataset"], dataset.fingerprint)
        self.assertEqual(report["input_identity"]["time_unit"], "ns")
        self.assertEqual(report["data_prefix_sha256"], bundle["normalized_prefix_sha256"])

    def test_standalone_c_host(self):
        compiler = shutil.which("cc")
        self.assertIsNotNone(compiler)
        source = Path(__file__).resolve().parents[1] / "examples" / "native_host.c"
        library = self.artifact / ("strategy.dylib" if sys.platform == "darwin" else "strategy.so")
        binary = Path(self.temp.name) / "standalone-host"
        compiled = subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror",
                                   "-I", str(self.artifact), str(source), str(library),
                                   "-Wl,-rpath," + str(self.artifact), "-o", str(binary)],
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(compiled.returncode, 0, compiled.stderr)
        result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("snapshot replay passed", result.stdout)

    def test_injected_window_bug_is_reproducible(self):
        report = self.check(PythonMovingAverage(previous_window=True))
        self.assertEqual(report["status"], "mismatch")
        self.assertEqual(report["matched_events"], 38)
        mismatch = report["mismatch"]
        self.assertEqual(mismatch["stage"], "original_vs_interpreter")
        self.assertEqual(mismatch["event"]["arrival_seq"], 38)
        self.assertEqual(mismatch["reference"], 100.0)
        self.assertEqual(mismatch["actual"], None)
        replay = list(read_events(Path(report["directory"]) / "replay.jsonl"))
        repeated = self.check(PythonMovingAverage(previous_window=True), replay)
        self.assertEqual(repeated["mismatch"], mismatch)
        restored = Interpreter(self.strategy)
        restored.restore(mismatch["state_before"])
        self.assertEqual(restored.step(replay[-1])["mean"], 100.0)

    def test_missing_original_not_claimed_checked(self):
        self.assertEqual(self.check()["original_python"], "not_provided")

    def test_empty_does_not_pass(self):
        self.assertEqual(self.check(events=[])["status"], "empty")

    def test_errors_do_not_pass(self):
        class BadOriginal:
            def step(self, event):
                raise RuntimeError("adapter failed")
        report = self.check(BadOriginal())
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["error"]["message"], "adapter failed")
        self.assertEqual(report["matched_events"], 0)
        report = self.check(events=[Event("A", 0, 0, 0, {})])
        self.assertEqual(report["status"], "error")

    def test_signal_exactness_and_invalid_values(self):
        self.assertFalse(same_value(True, 1, "bool", 100, 100))
        self.assertFalse(same_value(False, True, "bool", 100, 100))
        self.assertFalse(same_value(None, float("nan"), "float64", 0, 0))
        self.assertFalse(same_value(float("inf"), float("inf"), "float64", 0, 0))
        self.assertTrue(same_value(1.0, 1 + 1e-13, "float64", 1e-12, 0))

    def test_native_internal_node_localization(self):
        with Native(self.strategy, self.artifact) as native:
            original_step = native.step
            def bad_step(event):
                output = original_step(event)
                native.last_trace = (999.0, *native.last_trace[1:])
                return output
            native.step = bad_step
            report = compare(self.strategy, synthetic_events(), native, self.temp.name)
            self.assertEqual(report["mismatch"]["node"], 0)
            self.assertEqual(report["mismatch"]["localization"], "first_divergent_ir_node")

    def test_report_escapes_user_content(self):
        report = self.check(events=[])
        report["strategy_name"] = '<script>alert("test")</script>'
        report["error"] = "</pre><img src=x onerror=alert(1)>"
        markup = render_report(report)
        self.assertNotIn('<script>alert("test")</script>', markup)
        self.assertNotIn("<img src=x", markup)
        self.assertIn("&lt;img", markup)

    def test_python_equality_builds_expression(self):
        g = Graph()
        x = g.input("close")
        strategy = g.build("eq", eq=x == 1, ne=x != 1)
        self.assertEqual(Interpreter(strategy).step(Event("A", 0, 0, 0, {"close": 1})),
                         dict(eq=True, ne=False))


if __name__ == "__main__":
    unittest.main()
