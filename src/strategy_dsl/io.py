"""Explicit JSONL interchange. Timestamps use one caller-declared integer unit."""
import json
import hashlib
from .ir import Strategy, StrategyError
from .runtime import Event


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise StrategyError("Duplicate JSON key: %s" % key)
        result[key] = value
    return result


def load_json(path):
    with open(path, encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=_unique_object)


def parse_json(text):
    return json.loads(text, object_pairs_hook=_unique_object)


def load_strategy(path):
    return Strategy.from_dict(load_json(path))


def read_events(path, expected_sha256=None):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for line_number, line in enumerate(stream, 1):
            digest.update(line)
            if not line.strip():
                continue
            try:
                record = parse_json(line)
                yield Event(**record)
            except (ValueError, TypeError, UnicodeError) as exc:
                raise StrategyError("%s:%d: invalid event: %s" % (path, line_number, exc)) from exc
    if expected_sha256 is not None and digest.hexdigest() != expected_sha256:
        raise StrategyError("Event data changed or checksum mismatched during replay")
