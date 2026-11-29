import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from strategy_dsl import Graph, Interpreter, StrategyError
from strategy_dsl.cli import main
from strategy_dsl.data import CsvSchema, DataError, Dataset, ingest_csv, preflight_csv, read_csv_events, sha256_file
from strategy_dsl.examples import moving_average_strategy
from strategy_dsl.io import load_json, read_events


ROOT = Path(__file__).resolve().parents[1]


class DataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.strategy = moving_average_strategy()
        self.schema = CsvSchema(load_json(ROOT / "examples/market.schema.json"))
        self.header = "ticker,sequence,exchange_ns,receive_ns,trading_session,close_px\n"

    def tearDown(self):
        self.temp.cleanup()

    def csv(self, rows, header=None):
        path = self.folder / "input.csv"
        path.write_text((self.header if header is None else header) + rows, encoding="utf-8")
        return path

    def test_public_fixture_quality_and_hand_computed_signal(self):
        path = ROOT / "examples/market.csv"
        report = preflight_csv(path, self.schema, self.strategy)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["accepted_rows"], 44)
        self.assertEqual(report["fields"]["close"], dict(null_tokens=1, nonfinite=1, valid=42))
        self.assertEqual(report["symbols"]["AAA"]["events"], 22)
        output = list(Interpreter(self.strategy).run(read_csv_events(path, self.schema, self.strategy)))
        self.assertEqual(output[38]["mean"], 100.0)
        self.assertEqual(output[40], dict(mean=100.05, crossed=True, signal=True))
        self.assertIsNone(output[41]["mean"])

    def test_ingest_freezes_source_and_hashes_normalized_data(self):
        path = self.csv("AAA,0,0,1,s,100\nAAA,1,1,2,s,101\n")
        report = ingest_csv(path, self.schema, self.strategy, self.folder / "datasets")
        target = Path(report["directory"])
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["normalized_prefix_sha256"], sha256_file(target / "events.jsonl"))
        self.assertFalse((target / "events.partial.jsonl").exists())
        self.assertEqual(len(list(read_events(target / "events.jsonl"))), 2)
        path.write_text("changed", encoding="utf-8")
        for name, expected in report["files"].items():
            self.assertEqual(sha256_file(target / name), expected)

    def test_bad_row_never_publishes_complete_dataset(self):
        path = self.csv("AAA,0,0,1,s,100\nAAA,0,1,2,s,101\nAAA,2,2,3,s,102\n")
        report = ingest_csv(path, self.schema, self.strategy, self.folder / "datasets")
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["accepted_rows"], 1)
        self.assertEqual(report["error"]["line"], 3)
        self.assertEqual(report["inspected_scope"], "accepted_prefix")
        target = Path(report["directory"])
        self.assertFalse((target / "events.jsonl").exists())
        self.assertTrue((target / "events.partial.jsonl").exists())

    def test_time_values_and_order_are_never_guessed_or_repaired(self):
        rows = ["AAA,0,2,1,s,100\n", "AAA,0,1.1,2,s,100\n", "AAA,0,2026-01-01,2,s,100\n",
                "AAA,-1,0,1,s,100\n", "AAA,9223372036854775808,0,1,s,100\n",
                "AAA,0,3,4,s,100\nAAA,1,2,5,s,101\n", "AAA,0,0,2,s,100\nBBB,1,1,1,s,101\n"]
        for text in rows:
            with self.subTest(text=text):
                path = self.csv(text)
                self.assertEqual(preflight_csv(path, self.schema, self.strategy)["status"], "error")
                with self.assertRaises(DataError):
                    list(read_csv_events(path, self.schema, self.strategy))

    def test_bad_headers_width_and_encoding(self):
        cases = [(self.header.replace("close_px", "ticker"), ""),
                 (self.header.replace("close_px", "wrong"), "AAA,0,0,1,s,100\n"),
                 (self.header, "AAA,0,0,1,s\n"), (self.header, "\n"),
                 (self.header, 'AAA,0,0,1,s,"unterminated\n')]
        for header, row in cases:
            with self.subTest(row=row):
                self.assertEqual(preflight_csv(self.csv(row, header), self.schema, self.strategy)["status"], "error")
        path = self.folder / "invalid.csv"
        path.write_bytes(self.header.encode() + b"\xff\xfe")
        self.assertEqual(preflight_csv(path, self.schema, self.strategy)["error"]["code"], "csv_encoding_or_syntax")

    def test_bom_multiline_and_physical_line_number(self):
        path = self.csv('"A\nA",0,0,1,s,100\n"A\nA",0,1,2,s,101\n', "\ufeff" + self.header)
        report = preflight_csv(path, self.schema, self.strategy)
        self.assertEqual(report["accepted_rows"], 1)
        self.assertEqual(report["error"]["line"], 5)

    def test_empty_data_is_not_passed(self):
        self.assertEqual(preflight_csv(self.csv(""), self.schema, self.strategy)["status"], "empty")
        self.assertEqual(preflight_csv(self.csv("", ""), self.schema, self.strategy)["status"], "error")

    def test_boolean_conversion_is_explicit(self):
        g = Graph()
        strategy = g.build("bool", value=g.input("flag", "bool").lag())
        config = self.schema.to_dict()
        config["fields"] = {"flag": {"column": "close_px", "dtype": "bool"}}
        schema = CsvSchema(config)
        path = self.csv("AAA,0,0,1,s,true\nAAA,1,1,2,s,0\nAAA,2,2,3,s,NA\n")
        self.assertEqual([e.values["flag"] for e in read_csv_events(path, schema, strategy)], [True, False, None])
        path = self.csv("AAA,0,0,1,s,0.0\n")
        self.assertEqual(preflight_csv(path, schema, strategy)["error"]["code"], "invalid_bool")

    def test_schema_validation_and_defensive_copy(self):
        for mutation in [lambda c: c.update(version=True), lambda c: c.update(time_unit="guess"),
                         lambda c: c["columns"].pop("available_at"), lambda c: c.update(null_values=["", ""]),
                         lambda c: c["fields"]["close"].update(dtype="int64")]:
            config = self.schema.to_dict()
            mutation(config)
            with self.assertRaises(StrategyError):
                CsvSchema(config)
        config = self.schema.to_dict()
        second = CsvSchema(config)
        config["columns"]["symbol"] = "changed"
        self.assertEqual(self.schema.fingerprint, second.fingerprint)
        g = Graph()
        with self.assertRaises(StrategyError):
            self.schema.validate_strategy(g.build("wrong", out=g.input("other")))

    def test_decimal_and_nonfinite_quality(self):
        for token in ("1_000", "0x10", "true", "1,000"):
            report = preflight_csv(self.csv('AAA,0,0,1,s,"%s"\n' % token), self.schema, self.strategy)
            self.assertEqual(report["status"], "error")
        path = self.csv("AAA,0,0,1,s,Infinity\nAAA,1,1,2,s,-1e999\nAAA,2,2,3,s,.5\n")
        report = preflight_csv(path, self.schema, self.strategy)
        self.assertEqual(report["fields"]["close"]["nonfinite"], 2)

    def test_json_duplicate_keys_rejected(self):
        path = self.folder / "duplicate.json"
        path.write_text('{"x":1,"x":2}', encoding="utf-8")
        with self.assertRaisesRegex(StrategyError, "Duplicate JSON key"):
            load_json(path)
        with self.assertRaisesRegex(StrategyError, "Duplicate JSON key"):
            list(read_events(path))

    def test_cli_preflight_ingest_and_csv_run(self):
        strategy_path = self.folder / "strategy.json"
        strategy_path.write_text(json.dumps(self.strategy.to_dict()), encoding="utf-8")
        base = [str(strategy_path), str(ROOT / "examples/market.csv")]
        schema = str(ROOT / "examples/market.schema.json")
        for args in (["preflight", *base, schema], ["ingest", *base, schema, "--out", str(self.folder / "bundles")]):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(args), 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "passed")
        bundle_path = json.loads(output.getvalue())["directory"]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["run", *base, "--csv-schema", schema]), 0)
        self.assertEqual(len(output.getvalue().splitlines()), 44)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["run", str(strategy_path), bundle_path, "--dataset"]), 0)
        self.assertEqual(len(output.getvalue().splitlines()), 44)

    def test_dataset_reusable_for_new_parameters_but_not_new_schema(self):
        report = ingest_csv(ROOT / "examples/market.csv", self.schema, self.strategy, self.folder)
        dataset = Dataset(report["directory"], moving_average_strategy(window=3))
        self.assertEqual(len(list(dataset.events())), 44)
        self.assertEqual(dataset.fingerprint, Dataset(report["directory"], self.strategy).fingerprint)
        g = Graph()
        with self.assertRaises(StrategyError):
            Dataset(report["directory"], g.build("other", value=g.input("volume")))

    def test_dataset_hashes_and_count_verified(self):
        report = ingest_csv(ROOT / "examples/market.csv", self.schema, self.strategy, self.folder)
        target = Path(report["directory"])
        manifest = load_json(target / "manifest.json")
        dataset = Dataset(target, self.strategy)
        # Corruption after opening must also fail, even if rows remain valid JSONL.
        with (target / "events.jsonl").open("a") as stream:
            stream.write("\n")
        with self.assertRaisesRegex(StrategyError, "checksum"):
            list(dataset.events())
        with self.assertRaisesRegex(StrategyError, "checksum"):
            Dataset(target, self.strategy)
        manifest["files"]["events.jsonl"] = sha256_file(target / "events.jsonl")
        manifest["normalized_prefix_sha256"] = manifest["files"]["events.jsonl"]
        manifest["accepted_rows"] += 1
        (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(StrategyError, "count"):
            list(Dataset(target, self.strategy).events())

    def test_incomplete_dataset_rejected(self):
        report = ingest_csv(self.csv(""), self.schema, self.strategy, self.folder)
        with self.assertRaises(StrategyError):
            Dataset(report["directory"], self.strategy)


if __name__ == "__main__":
    unittest.main()
