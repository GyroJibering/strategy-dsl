"""Declared CSV ingestion, fail-fast quality checks and immutable dataset bundles."""
from dataclasses import replace
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile

from .ir import StrategyError
from .runtime import Event, EventGate
from .io import load_json, load_strategy, read_events


class DataError(StrategyError):
    def __init__(self, code, message, line=None, column=None):
        self.detail = dict(code=code, message=message, line=line, column=column)
        super().__init__("line %s, column %s: %s" % (line, column, message))


class CsvSchema:
    """Explicit physical columns and integer timestamp units; never infer causality."""
    def __init__(self, data):
        required = {"version", "time_unit", "columns", "fields", "null_values"}
        if not isinstance(data, dict) or set(data) != required:
            raise StrategyError("CSV schema requires version, time_unit, columns, fields, null_values")
        if type(data["version"]) is not int or data["version"] != 1:
            raise StrategyError("Unsupported CSV schema version")
        if data["time_unit"] not in ("s", "ms", "us", "ns"):
            raise StrategyError("Declare integer timestamp unit: s, ms, us or ns")
        columns, fields, nulls = data["columns"], data["fields"], data["null_values"]
        base = {"symbol", "arrival_seq", "event_time", "available_at"}
        if (not isinstance(columns, dict) or not base <= set(columns)
                or set(columns) - base - {"session"}
                or any(not isinstance(v, str) or not v for v in columns.values())):
            raise StrategyError("Invalid event column mapping")
        if not isinstance(fields, dict):
            raise StrategyError("fields must map each strategy field to column and dtype")
        for name, spec in fields.items():
            if (not isinstance(name, str) or not name or not isinstance(spec, dict)
                    or set(spec) != {"column", "dtype"}
                    or not isinstance(spec["column"], str) or not spec["column"]
                    or spec["dtype"] not in ("float64", "bool")):
                raise StrategyError("Invalid field mapping: %r" % name)
        if (not isinstance(nulls, list) or any(not isinstance(v, str) or v != v.strip() for v in nulls)
                or len(set(nulls)) != len(nulls)):
            raise StrategyError("null_values must be unique, whitespace-trimmed strings")
        self._data = json.loads(json.dumps(data))

    def to_dict(self):
        return json.loads(json.dumps(self._data))

    @property
    def fingerprint(self):
        return hashlib.sha256(json.dumps(self._data, sort_keys=True).encode()).hexdigest()

    def validate_strategy(self, strategy):
        types = {n.config["field"]: n.dtype for n in strategy.nodes if n.op == "input"}
        if types != {name: spec["dtype"] for name, spec in self._data["fields"].items()}:
            raise StrategyError("CSV field names and types must match the strategy exactly")


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _integer(text, line, column):
    if not re.fullmatch(r"[0-9]+", text) or len(text) > 19 or int(text) >= 2**63:
        raise DataError("invalid_integer", "Expected nonnegative int64, without decimal or date inference", line, column)
    return int(text)


def _csv_records(path, schema):
    config = schema.to_dict()
    columns, fields, nulls = config["columns"], config["fields"], set(config["null_values"])
    with open(path, encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        try:
            header = next(reader, None)
            if header is None:
                raise DataError("missing_header", "CSV requires a header", 1)
            if len(header) != len(set(header)) or any(not name for name in header):
                raise DataError("duplicate_header", "CSV headers must be nonempty and unique", reader.line_num)
            required = set(columns.values()) | {f["column"] for f in fields.values()}
            missing = sorted(required - set(header))
            if missing:
                raise DataError("missing_column", "Missing mapped columns: " + ", ".join(missing), reader.line_num)
            indices = {name: i for i, name in enumerate(header)}
            for row in reader:
                line = reader.line_num  # ending physical line, including quoted multiline cells
                if len(row) != len(header):
                    raise DataError("row_width", "Row width differs from header; blank records are not silently skipped", line)
                def cell(column):
                    return row[indices[column]].strip()
                meta = {name: cell(column) for name, column in columns.items()}
                for name in ("arrival_seq", "event_time", "available_at"):
                    meta[name] = _integer(meta[name], line, columns[name])
                values, null_fields, nonfinite_fields = {}, [], []
                for name, spec in fields.items():
                    text = cell(spec["column"])
                    if text in nulls:
                        values[name] = None
                        null_fields.append(name)
                    elif spec["dtype"] == "bool":
                        if text.lower() not in ("true", "false", "1", "0"):
                            raise DataError("invalid_bool", "Expected true/false/1/0 or a declared null token", line, spec["column"])
                        values[name] = text.lower() in ("true", "1")
                    else:
                        # CSV is an explicit decimal interchange, not Python syntax.
                        if not re.fullmatch(r"[+-]?(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|inf(?:inity)?|nan)", text, re.I):
                            raise DataError("invalid_float", "Expected decimal float64 or a declared null token", line, spec["column"])
                        value = float(text)
                        if not math.isfinite(value):
                            nonfinite_fields.append(name)
                            value = None
                        values[name] = value
                yield Event(values=values, **meta), line, null_fields, nonfinite_fields
        except (csv.Error, UnicodeError) as exc:
            raise DataError("csv_encoding_or_syntax", str(exc), reader.line_num) from exc


def read_csv_events(path, schema, strategy):
    """Validated events in physical file order. Never sorts, skips, or deduplicates."""
    schema.validate_strategy(strategy)
    gate = EventGate(strategy)
    for event, line, _, _ in _csv_records(path, schema):
        try:
            values = gate.prepare(event)
        except StrategyError as exc:
            raise DataError("event_contract", str(exc), line) from exc
        gate.commit(event)
        yield replace(event, values=values)


def preflight_csv(path, schema, strategy, normalized_sink=None):
    """Inspect the accepted prefix; stop at first invalid row, without repairing it.

    A provided text sink receives normalized JSONL; callers must not publish the
    prefix as a complete dataset when status is anything other than 'passed'.
    """
    schema.validate_strategy(strategy)
    original_hash = sha256_file(path)
    gate = EventGate(strategy)
    normalized_hash = hashlib.sha256()
    report = dict(version=1, status="running", strategy=strategy.fingerprint,
                  schema=schema.fingerprint, time_unit=schema.to_dict()["time_unit"],
                  source_sha256=original_hash, accepted_rows=0, last_accepted_line=None,
                  inspected_scope="accepted_prefix", symbols={},
                  fields={name: dict(null_tokens=0, nonfinite=0, valid=0) for name in strategy.fields},
                  error=None, warnings=[])
    try:
        for event, line, nulls, nonfinite in _csv_records(path, schema):
            try:
                values = gate.prepare(event)
            except StrategyError as exc:
                raise DataError("event_contract", str(exc), line) from exc
            normalized = replace(event, values=values)
            serialized = json.dumps(normalized.to_dict(), sort_keys=True, allow_nan=False) + "\n"
            if normalized_sink is not None:
                normalized_sink.write(serialized)
            normalized_hash.update(serialized.encode())
            gate.commit(event)
            report["accepted_rows"] += 1
            report["last_accepted_line"] = line
            stat = report["symbols"].setdefault(event.symbol, dict(events=0, first_event_time=event.event_time,
                                                                   last_event_time=event.event_time))
            stat["events"] += 1
            stat["last_event_time"] = event.event_time
            for name in strategy.fields:
                field = report["fields"][name]
                field["null_tokens"] += int(name in nulls)
                field["nonfinite"] += int(name in nonfinite)
                field["valid"] += int(values[name] is not None)
        report["status"] = "passed" if report["accepted_rows"] else "empty"
        report["inspected_scope"] = "entire_file"
    except DataError as exc:
        report["status"], report["error"] = "error", exc.detail
    if sha256_file(path) != original_hash:
        report["status"] = "error"
        report["error"] = dict(code="source_changed", message="Source changed during preflight; retry with a stable snapshot",
                               line=None, column=None)
    report["normalized_prefix_sha256"] = normalized_hash.hexdigest()
    report["last_position"] = gate.snapshot()
    for name, counts in report["fields"].items():
        if counts["nonfinite"]:
            report["warnings"].append("%s: %d nonfinite values normalized to invalid" % (name, counts["nonfinite"]))
        if report["accepted_rows"] and not counts["valid"]:
            report["warnings"].append("%s: no valid values in accepted prefix" % name)
    return report


def ingest_csv(path, schema, strategy, directory):
    """Create a new dataset bundle; only fully validated events become events.jsonl."""
    schema.validate_strategy(strategy)
    parent = Path(directory)
    parent.mkdir(parents=True, exist_ok=True)
    target = Path(tempfile.mkdtemp(prefix="dataset-", dir=parent)).resolve()
    source = Path(path)
    # Validation and later replay always refer to these same copied bytes.
    shutil.copyfile(source, target / "source.csv")
    (target / "schema.json").write_text(json.dumps(schema.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    (target / "strategy.json").write_text(json.dumps(strategy.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    partial = target / "events.partial.jsonl"
    with partial.open("w", encoding="utf-8") as stream:
        report = preflight_csv(target / "source.csv", schema, strategy, stream)
    if report["status"] == "passed":
        partial.rename(target / "events.jsonl")
    report.update(directory=str(target), source_path=str(source.resolve()),
                  files={name: sha256_file(target / name) for name in
                         ("source.csv", "schema.json", "strategy.json",
                          "events.jsonl" if report["status"] == "passed" else "events.partial.jsonl")})
    (target / "manifest.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


class Dataset:
    """Verified local input bundle, reusable for graphs with the same input schema.

    Hashes detect accidental corruption, not an adversary rewriting a manifest.
    Events are hashed again while replaying; only consuming through EOF verifies
    the full replay. Partial consumption must not be recorded as a completed run.
    """
    def __init__(self, directory, strategy):
        self.directory = Path(directory).resolve()
        manifest = load_json(self.directory / "manifest.json")
        required_files = {"source.csv", "schema.json", "strategy.json", "events.jsonl"}
        try:
            if (manifest["version"] != 1 or type(manifest["version"]) is not int
                    or manifest["status"] != "passed" or set(manifest["files"]) != required_files
                    or type(manifest["accepted_rows"]) is not int or manifest["accepted_rows"] < 1):
                raise StrategyError("Dataset is not a complete, validated bundle")
            for name in required_files:
                if sha256_file(self.directory / name) != manifest["files"][name]:
                    raise StrategyError("Dataset checksum mismatch: " + name)
            schema = CsvSchema(load_json(self.directory / "schema.json"))
            source_strategy = load_strategy(self.directory / "strategy.json")
            schema.validate_strategy(source_strategy)
            schema.validate_strategy(strategy)
            if (schema.fingerprint != manifest["schema"] or source_strategy.fingerprint != manifest["strategy"]
                    or manifest["source_sha256"] != manifest["files"]["source.csv"]
                    or manifest["normalized_prefix_sha256"] != manifest["files"]["events.jsonl"]
                    or manifest["time_unit"] != schema.to_dict()["time_unit"]):
                raise StrategyError("Dataset metadata does not match its frozen files")
        except (KeyError, TypeError, AttributeError) as exc:
            raise StrategyError("Malformed dataset manifest") from exc
        self.manifest = manifest
        self.strategy = strategy

    @property
    def fingerprint(self):
        payload = dict(schema=self.manifest["schema"], events=self.manifest["files"]["events.jsonl"])
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    @property
    def identity(self):
        return dict(kind="frozen_csv_dataset", dataset=self.fingerprint,
                    schema=self.manifest["schema"], time_unit=self.manifest["time_unit"],
                    source_sha256=self.manifest["source_sha256"],
                    events_sha256=self.manifest["files"]["events.jsonl"],
                    expected_events=self.manifest["accepted_rows"], directory=str(self.directory))

    def __iter__(self):
        return self.events()

    def events(self):
        gate = EventGate(self.strategy)
        count = 0
        for event in read_events(self.directory / "events.jsonl", self.manifest["files"]["events.jsonl"]):
            values = gate.prepare(event)
            gate.commit(event)
            count += 1
            yield replace(event, values=values)
        if count != self.manifest["accepted_rows"]:
            raise StrategyError("Dataset event count does not match its manifest")
