import json
import contextlib
import io
import multiprocessing
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from strategy_dsl import Graph, Interpreter, StrategyError
from strategy_dsl.data import CsvSchema, ingest_csv, sha256_file
from strategy_dsl.examples import moving_average_strategy
from strategy_dsl.experiments import ExperimentStore, _execute
from strategy_dsl.io import load_json
from strategy_dsl.cli import main


ROOT = Path(__file__).resolve().parents[1]


def crash_after_claim(directory):
    store = ExperimentStore(directory)
    store._claim("dead-worker")
    os._exit(9)


def drain_store(directory):
    ExperimentStore(directory).run(workers=2)


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.strategy = moving_average_strategy()
        schema = CsvSchema(load_json(ROOT / "examples/market.schema.json"))
        bundle = ingest_csv(ROOT / "examples/market.csv", schema, self.strategy, self.folder / "data")
        self.dataset = Path(bundle["directory"])
        self.store = ExperimentStore(self.folder / "experiments")

    def tearDown(self):
        self.temp.cleanup()

    def execute_one(self, token="test-worker"):
        attempt = self.store._claim(token)
        self.assertIsNotNone(attempt)
        _execute(self.store, attempt, token)
        return self.store.get(attempt["id"])

    def test_persistent_success_and_verified_output(self):
        attempt_id = self.store.submit(self.strategy, self.dataset, {"window": 20})
        self.assertEqual(ExperimentStore(self.store.directory).get(attempt_id)["status"], "queued")
        row = self.execute_one()
        self.assertEqual(row["status"], "succeeded", row["error"])
        self.assertFalse(self.store.cancel(attempt_id))
        result = self.store.result(attempt_id)
        self.assertEqual(result["summary"]["events"], 44)
        self.assertEqual(result["summary"]["outputs"]["signal"]["true"], 1)
        self.assertEqual(result["summary"]["outputs"]["mean"]["valid"], 4)
        path = self.store.directory / "runs" / attempt_id / "outputs.jsonl"
        records = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(records[40]["outputs"]["mean"], 100.05)
        path.write_text("corrupt", encoding="utf-8")
        with self.assertRaisesRegex(StrategyError, "checksum"):
            self.store.result(attempt_id)

    def test_parallel_equals_serial_and_no_duplicate_claims(self):
        grid = {"window": [2, 3, 20], "cooldown": [1, 2]}
        attempts = self.store.submit_grid(moving_average_strategy, grid, self.dataset)
        rows = self.store.run(workers=3)
        self.assertEqual(len(rows), 6)
        self.assertEqual({r["status"] for r in rows}, {"succeeded"}, rows)
        self.assertTrue(all(r["attempt_no"] == 1 for r in rows))
        other = ExperimentStore(self.folder / "serial")
        serial = other.submit_grid(moving_average_strategy, grid, self.dataset)
        other.run(workers=1)
        for left, right in zip(attempts, serial):
            self.assertEqual(self.store.result(left)["files"]["outputs.jsonl"],
                             other.result(right)["files"]["outputs.jsonl"])
        self.assertEqual(len(list((self.store.directory / "runs").iterdir())), 6)

    def test_two_runners_share_queue_without_cross_ownership(self):
        ids = self.store.submit_grid(moving_average_strategy, {"window": list(range(2, 14))}, self.dataset)
        context = multiprocessing.get_context("spawn")
        processes = [context.Process(target=drain_store, args=(str(self.store.directory),)) for _ in range(2)]
        try:
            for process in processes:
                process.start()
            for process in processes:
                process.join(timeout=30)
                self.assertEqual(process.exitcode, 0)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)
        self.assertEqual({self.store.get(attempt)["status"] for attempt in ids}, {"succeeded"})
        self.assertEqual(len(list((self.store.directory / "runs").iterdir())), 12)
        for attempt in ids:
            self.assertEqual(self.store.result(attempt)["summary"]["events"], 44)

    def test_targeted_run_does_not_claim_unselected_jobs(self):
        first = self.store.submit(self.strategy, self.dataset)
        second = self.store.submit(self.strategy, self.dataset)
        rows = self.store.run(workers=2, attempts=[second])
        self.assertEqual([row["id"] for row in rows], [second])
        self.assertEqual(self.store.get(first)["status"], "queued")

    def test_compiler_change_rejected_before_build(self):
        self.store.submit(self.strategy, self.dataset, backend="native")
        with patch("strategy_dsl.experiments._compiler_identity", return_value={"path": "changed", "version": "changed"}):
            row = self.execute_one()
        self.assertEqual(row["status"], "failed")
        self.assertIn("Compiler changed", row["error"]["message"])

    def test_native_and_reference_trials_match(self):
        a = self.store.submit(self.strategy, self.dataset, backend="reference")
        b = self.store.submit(self.strategy, self.dataset, backend="native")
        self.store.run(workers=2)
        self.assertEqual(self.store.result(a)["files"]["outputs.jsonl"], self.store.result(b)["files"]["outputs.jsonl"])
        self.assertIsNotNone(self.store.result(b)["summary"]["artifact"])

    def test_queued_cancel_and_retry_are_distinct_attempts(self):
        original = self.store.submit(self.strategy, self.dataset)
        self.assertTrue(self.store.cancel(original))
        self.assertFalse(self.store.cancel(original))
        self.assertIsNone(self.store._claim("nobody"))
        retried = self.store.retry(original)
        self.assertNotEqual(original, retried)
        old, new = self.store.get(original), self.store.get(retried)
        self.assertEqual(old["spec"], new["spec"])
        self.assertEqual(new["retry_of"], original)
        self.assertEqual(new["attempt_no"], 2)
        self.execute_one()
        self.assertEqual(self.store.get(original)["status"], "cancelled")
        self.assertEqual(self.store.get(retried)["status"], "succeeded")
        with self.assertRaises(StrategyError):
            self.store.retry(retried)

    def test_running_cancel_cannot_publish_success(self):
        attempt_id = self.store.submit(self.strategy, self.dataset)
        step = Interpreter.step
        def cancel_during_step(engine, event):
            self.store.cancel(attempt_id)
            return step(engine, event)
        with patch.object(Interpreter, "step", cancel_during_step):
            row = self.execute_one()
        self.assertEqual(row["status"], "cancelled")
        self.assertGreater(row["processed"], 0)
        self.assertFalse((self.store.directory / "runs" / attempt_id / "outputs.jsonl").exists())
        with self.assertRaises(StrategyError):
            self.store.result(attempt_id)

    def test_cancel_between_computation_and_publication_wins(self):
        attempt_id = self.store.submit(self.strategy, self.dataset)
        def hashing(path):
            checksum = sha256_file(path)
            if Path(path).name == "outputs.partial.jsonl":
                self.store.cancel(attempt_id)
            return checksum
        with patch("strategy_dsl.experiments.sha256_file", side_effect=hashing):
            row = self.execute_one()
        self.assertEqual(row["status"], "cancelled")
        self.assertFalse((self.store.directory / "runs" / attempt_id / "outputs.jsonl").exists())

    def test_interrupt_stops_owned_work_and_leaves_queue_intact(self):
        foreign = self.store.submit(self.strategy, self.dataset)
        self.store._claim("foreign-runner")
        first = self.store.submit(self.strategy, self.dataset)
        second = self.store.submit(self.strategy, self.dataset)
        store = self.store
        class FakeProcess:
            def __init__(self, target, args):
                self.args, self.exitcode, self.interrupted = args, None, False
            def start(self):
                self.attempt = store._claim(self.args[1])
            def is_alive(self):
                return self.exitcode is None
            def join(self, timeout=None):
                if not self.interrupted:
                    self.interrupted = True
                    raise KeyboardInterrupt()
                _execute(store, self.attempt, self.args[1], self.args[2])
                self.exitcode = 0
        fake = SimpleNamespace(Event=threading.Event, Process=FakeProcess)
        with patch("strategy_dsl.experiments.multiprocessing.get_context", return_value=fake):
            with self.assertRaises(KeyboardInterrupt):
                self.store.run()
        self.assertEqual(self.store.get(first)["status"], "cancelled")
        self.assertEqual(self.store.get(second)["status"], "queued")
        self.assertEqual(self.store.get(foreign)["status"], "running")

    def test_report_snapshot_escapes_metadata_and_marks_corruption(self):
        attempt_id = self.store.submit(self.strategy, self.dataset, {"label": "<script>alert(1)</script>"})
        self.execute_one()
        first = self.store.export_report()
        self.assertEqual(load_json(first / "experiments.json")["attempts"][0]["result_integrity"], "verified")
        markup = (first / "report.html").read_text()
        self.assertNotIn("<script>alert(1)</script>", markup)
        self.assertIn("&lt;script&gt;", markup)
        (self.store.directory / "runs" / attempt_id / "outputs.jsonl").write_text("changed")
        second = self.store.export_report()
        self.assertNotEqual(first, second)
        record = load_json(second / "experiments.json")["attempts"][0]
        self.assertTrue(record["result_integrity"].startswith("error:"))
        self.assertNotIn("输出 JSONL</a>", (second / "report.html").read_text())

    def test_cli_lifecycle_and_historical_failure_not_returned_by_runner(self):
        def call(*args):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                code = main(["experiment", *args])
            self.assertEqual(code, 0)
            return json.loads(stream.getvalue())
        root = str(self.store.directory)
        submitted = call("submit", root, str(self.dataset / "strategy.json"), str(self.dataset), "--parameters", '{"window":20}')
        attempt_id = submitted["attempt"]
        self.assertEqual(call("list", root)[0]["status"], "queued")
        call("cancel", root, attempt_id)
        retry = call("retry", root, attempt_id)["attempt"]
        rows = call("run", root, "--workers", "1")
        self.assertEqual([row["id"] for row in rows], [retry])
        self.assertEqual(call("result", root, retry)["summary"]["events"], 44)
        self.assertTrue(Path(call("report", root)["report"]).exists())
        self.assertEqual(call("run", root), [])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["experiment", "submit", root, str(self.dataset / "strategy.json"),
                                   str(self.dataset), "--parameters", '{"x":1,"x":2}']), 2)

    def test_failure_retains_partial_output_and_error(self):
        attempt_id = self.store.submit(self.strategy, self.dataset)
        step = Interpreter.step
        def fail(engine, event):
            if event.arrival_seq == 3:
                raise RuntimeError("injected failure")
            return step(engine, event)
        with patch.object(Interpreter, "step", fail):
            row = self.execute_one()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["processed"], 3)
        self.assertIn("injected failure", row["error"]["message"])
        target = self.store.directory / "runs" / attempt_id
        self.assertEqual(len((target / "outputs.partial.jsonl").read_text().splitlines()), 3)
        self.assertFalse((target / "outputs.jsonl").exists())
        retry = self.store.retry(attempt_id)
        self.execute_one()
        self.assertEqual(self.store.get(retry)["status"], "succeeded")
        self.assertEqual(len((target / "outputs.partial.jsonl").read_text().splitlines()), 3)

    def test_changed_dataset_rejected_even_if_new_manifest_is_consistent(self):
        attempt_id = self.store.submit(self.strategy, self.dataset)
        events = self.dataset / "events.jsonl"
        events.write_text(events.read_text().replace('"close": 100.0', '"close": 99.0'), encoding="utf-8")
        manifest = load_json(self.dataset / "manifest.json")
        manifest["files"]["events.jsonl"] = sha256_file(events)
        manifest["normalized_prefix_sha256"] = sha256_file(events)
        (self.dataset / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        row = self.execute_one()
        self.assertEqual(row["status"], "failed")
        self.assertIn("version changed", row["error"]["message"])
        self.assertEqual(row["processed"], 0)

    def test_runtime_change_rejected(self):
        self.store.submit(self.strategy, self.dataset)
        with patch("strategy_dsl.experiments.runtime_fingerprint", return_value="changed"):
            row = self.execute_one()
        self.assertEqual(row["status"], "failed")
        self.assertIn("Runtime changed", row["error"]["message"])

    def test_archived_runtime_can_execute_frozen_attempt(self):
        attempt_id = self.store.submit(self.strategy, self.dataset)
        spec = self.store.get(attempt_id)["spec"]
        archived = Path(spec["runtime_directory"])
        self.assertTrue((archived / "strategy_dsl/native_runtime.hpp").exists())
        environment = dict(os.environ, PYTHONPATH=str(archived))
        # Run from the archive root so no editable source checkout shadows it.
        result = subprocess.run([sys.executable, "-m", "strategy_dsl", "experiment", "run",
                                 str(self.store.directory), "--workers", "1", "--attempt", attempt_id],
                                cwd=archived, env=environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.store.get(attempt_id)["status"], "succeeded")
        self.assertEqual(self.store.result(attempt_id)["summary"]["runtime"], spec["runtime"])

    def test_modified_runtime_archive_is_not_silently_overwritten(self):
        attempt_id = self.store.submit(self.strategy, self.dataset)
        source = Path(self.store.get(attempt_id)["spec"]["runtime_directory"]) / "strategy_dsl/runtime.py"
        source.write_text("# user modified archive", encoding="utf-8")
        with self.assertRaisesRegex(StrategyError, "sources were modified"):
            self.store.submit(self.strategy, self.dataset)
        self.assertEqual(source.read_text(), "# user modified archive")

    def test_grid_validation_is_atomic(self):
        with self.assertRaises(StrategyError):
            self.store.submit_grid(moving_average_strategy, {"window": [2, 0]}, self.dataset)
        self.assertEqual(self.store.list(), [])
        def factory(window):
            if window == 2:
                return self.strategy
            g = Graph()
            return g.build("wrong", out=g.input("volume"))
        with self.assertRaises(StrategyError):
            self.store.submit_grid(factory, {"window": [2, 3]}, self.dataset)
        self.assertEqual(self.store.list(), [])
        with self.assertRaises(StrategyError):
            self.store.submit_grid(moving_average_strategy, {"window": list(range(10))}, self.dataset, max_trials=2)

    def test_live_workers_not_recovered_based_on_heartbeat(self):
        attempt_id = self.store.submit(self.strategy, self.dataset)
        self.store._claim("live-worker")
        with self.store._transaction() as db:
            db.execute("UPDATE attempts SET heartbeat=0 WHERE id=?", (attempt_id,))
        self.assertEqual(self.store.recover_orphaned(), [])
        self.assertEqual(self.store.get(attempt_id)["status"], "running")

    def test_confirmed_dead_worker_recovery_and_retry(self):
        attempt_id = self.store.submit(self.strategy, self.dataset)
        process = multiprocessing.get_context("spawn").Process(target=crash_after_claim, args=(str(self.store.directory),))
        process.start()
        process.join(timeout=15)
        self.assertEqual(process.exitcode, 9)
        self.assertEqual(self.store.recover_orphaned(), [attempt_id])
        self.assertEqual(self.store.get(attempt_id)["status"], "failed")
        retried = self.store.retry(attempt_id)
        self.execute_one()
        self.assertEqual(self.store.get(retried)["status"], "succeeded")

    def test_bad_ids_parameters_and_backends(self):
        with self.assertRaises(StrategyError):
            self.store.get("../../etc")
        with self.assertRaises(StrategyError):
            self.store.submit(self.strategy, self.dataset, backend="unknown")
        with self.assertRaises(StrategyError):
            self.store.submit(self.strategy, self.dataset, {"x": float("nan")})
        with self.assertRaises(StrategyError):
            self.store.run(workers=0)


if __name__ == "__main__":
    unittest.main()
