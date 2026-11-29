"""Versioned checkpoint transport and standalone, integrity-checked reproductions."""
import json
import math
from pathlib import Path
import shutil

from .data import sha256_file
from .io import load_json, load_strategy, read_events
from .ir import StrategyError
from .runtime import Interpreter


def json_copy(value):
    try:
        return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise StrategyError("Checkpoints and adapter identities must be finite JSON data") from exc


def original_identity(original):
    method = getattr(original, "replay_identity", None)
    if not callable(method):
        return None
    identity = json_copy(method())
    if not isinstance(identity, dict) or not identity:
        raise StrategyError("replay_identity() must return a nonempty JSON object")
    return identity


def capture_checkpoint(strategy, reference, native, original, ordinal, byte_offset, prefix_hash):
    identity = original_identity(original) if original is not None else None
    can_restore = (identity is not None and callable(getattr(original, "snapshot", None))
                   and callable(getattr(original, "restore", None)))
    reference_state, native_state = reference.snapshot(), native.snapshot()
    if reference_state["gate"] != native_state["gate"]:
        raise StrategyError("Cannot checkpoint backends at different event positions")
    return json_copy(dict(version=1, strategy=strategy.fingerprint, ordinal=ordinal, byte_offset=byte_offset,
                          prefix_sha256=prefix_hash, reference=reference_state, native=native_state,
                          original=original.snapshot() if can_restore else None,
                          original_identity=identity, original_restorable=can_restore))


def write_checkpoint(path, checkpoint):
    path = Path(path)
    partial = path.with_suffix(".pending.json")
    partial.write_text(json.dumps(checkpoint, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    partial.replace(path)


def mismatch_signature(mismatch):
    from .compare import _json_safe
    keys = ("stage", "node", "op", "output", "localization", "event", "reference", "actual")
    return _json_safe({key: mismatch[key] for key in keys if key in mismatch})


def export_reproduction(target, strategy, checkpoint, mismatch, consumed, native, original, atol, rtol):
    """A checkpoint-bounded suffix, or full warmup when original cannot restore."""
    target = Path(target)
    destination = target / "reproduction"
    destination.mkdir()
    original_required = mismatch["stage"] == "original_vs_interpreter"
    compact = checkpoint is not None and (not original_required or checkpoint["original_restorable"])
    if compact:
        state = checkpoint
        mode = "checkpoint_suffix"
    else:
        state = dict(version=1, strategy=strategy.fingerprint, ordinal=0, byte_offset=0,
                     prefix_sha256=None, reference=None, native=None, original=None,
                     original_identity=original_identity(original) if original is not None else None,
                     original_restorable=False)
        mode = "full_prefix"
    with (target / "replay.jsonl").open("rb") as source, (destination / "events.jsonl").open("wb") as output:
        source.seek(state["byte_offset"])
        shutil.copyfileobj(source, output)
    (destination / "strategy.json").write_text(json.dumps(strategy.to_dict(), ensure_ascii=False), encoding="utf-8")
    write_checkpoint(destination / "checkpoint.json", state)
    files = ["strategy.json", "checkpoint.json", "events.jsonl"]
    native_identity = json_copy(getattr(native, "artifact_identity", None))
    artifact = getattr(native, "artifact", None)
    if artifact is not None and native_identity is not None:
        names = _native_files(native_identity)
        (destination / "native").mkdir()
        for name in names | {"manifest.json"}:
            shutil.copyfile(Path(artifact) / name, destination / "native" / name)
            files.append("native/" + name)
            if name in names and sha256_file(destination / "native" / name) != native_identity["files"][name]:
                raise StrategyError("Native build files changed during reproduction export")
    manifest = dict(version=1, strategy=strategy.fingerprint, mode=mode,
                    start_ordinal=state["ordinal"], event_count=consumed - state["ordinal"],
                    original_required=original_required, original_identity=state["original_identity"],
                    native_artifact="native" if artifact is not None and native_identity is not None else None,
                    native_identity=native_identity,
                    atol=atol, rtol=rtol, expected=mismatch_signature(mismatch),
                    files={name: sha256_file(destination / name) for name in files})
    (destination / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return dict(directory=str(destination), mode=mode, start_ordinal=state["ordinal"],
                event_count=manifest["event_count"], original_required=original_required,
                validation="exported_not_yet_replayed")


def _native_files(identity):
    base = {"strategy.json", "strategy.cpp", "strategy.h", "native_runtime.hpp"}
    try:
        names = set(identity["files"])
        if names not in (base | {"strategy.so"}, base | {"strategy.dylib"}):
            raise StrategyError("Invalid native reproduction file layout")
    except (TypeError, KeyError) as exc:
        raise StrategyError("Malformed native reproduction identity") from exc
    return names


def replay_reproduction(directory, native_factory=None, original_factory=None):
    """Replay trusted local adapters. Never imports user code from a manifest.

    native_factory(strategy) and original_factory() must return new engines.
    Without native_factory, load the copied trusted native artifact. Original
    adapters are always explicitly supplied by the caller, never deserialized.
    """
    from .compare import _find_mismatch
    from .native import Native
    directory = Path(directory)
    manifest = load_json(directory / "manifest.json")
    expected_files = {"strategy.json", "checkpoint.json", "events.jsonl"}
    try:
        if manifest["native_artifact"] == "native":
            expected_files |= {"native/" + name for name in _native_files(manifest["native_identity"])}
            expected_files.add("native/manifest.json")
        elif manifest["native_artifact"] is not None:
            raise StrategyError("Native artifact path must be the embedded native directory")
        if (type(manifest["version"]) is not int or manifest["version"] != 1
                or set(manifest["files"]) != expected_files
                or manifest["mode"] not in ("checkpoint_suffix", "full_prefix")
                or type(manifest["event_count"]) is not int or manifest["event_count"] < 1
                or type(manifest["start_ordinal"]) is not int or manifest["start_ordinal"] < 0
                or type(manifest["original_required"]) is not bool):
            raise StrategyError("Invalid reproduction manifest")
        for name in expected_files:
            if sha256_file(directory / name) != manifest["files"][name]:
                raise StrategyError("Reproduction checksum mismatch: " + name)
        strategy = load_strategy(directory / "strategy.json")
        checkpoint = load_json(directory / "checkpoint.json")
        if (strategy.fingerprint != manifest["strategy"] or checkpoint["strategy"] != strategy.fingerprint
                or type(checkpoint["version"]) is not int or checkpoint["version"] != 1
                or checkpoint["ordinal"] != manifest["start_ordinal"]):
            raise StrategyError("Reproduction strategy or checkpoint identity mismatch")
        for value in (manifest["atol"], manifest["rtol"]):
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise StrategyError("Invalid reproduction tolerance")
        if (type(checkpoint["ordinal"]) is not int or type(checkpoint["byte_offset"]) is not int
                or checkpoint["byte_offset"] < 0 or checkpoint["original_identity"] != manifest["original_identity"]
                or type(checkpoint["original_restorable"]) is not bool
                or not isinstance(manifest["expected"], dict)):
            raise StrategyError("Invalid reproduction checkpoint metadata")
        if manifest["original_required"] and original_factory is None:
            raise StrategyError("This reproduction requires an explicit original_factory")
        if native_factory is None and not manifest["native_artifact"]:
            raise StrategyError("Native artifact unavailable; supply native_factory")
    except (KeyError, TypeError, AttributeError) as exc:
        raise StrategyError("Malformed reproduction bundle") from exc
    reference = Interpreter(strategy)
    native = native_factory(strategy) if native_factory else Native(strategy, directory / "native")
    original = None
    try:
        if native.strategy.fingerprint != strategy.fingerprint or native.gate.last_seq != -1:
            raise StrategyError("Reproduction requires a fresh matching native engine")
        if (manifest["native_identity"] is not None
                and json_copy(getattr(native, "artifact_identity", None)) != manifest["native_identity"]):
            raise StrategyError("Native artifact differs from the recorded failure")
        if manifest["original_required"]:
            original = original_factory()
            if manifest["original_identity"] is not None and original_identity(original) != manifest["original_identity"]:
                raise StrategyError("Original adapter identity differs from the recorded failure")
        if manifest["mode"] == "checkpoint_suffix":
            reference.restore(checkpoint["reference"])
            native.restore(checkpoint["native"])
            if reference.gate.snapshot() != native.gate.snapshot():
                raise StrategyError("Checkpoint backends refer to different event positions")
            if original is not None:
                if not checkpoint["original_restorable"] or not callable(getattr(original, "restore", None)):
                    raise StrategyError("Original adapter cannot restore this checkpoint")
                original.restore(checkpoint["original"])
        elif checkpoint["ordinal"] != 0 or checkpoint["reference"] is not None or checkpoint["native"] is not None:
            raise StrategyError("Full-prefix reproduction must start from initial state")
        observed, count, processed, state_before = None, 0, 0, None
        for event in read_events(directory / "events.jsonl", manifest["files"]["events.jsonl"]):
            count += 1
            if observed is not None:
                continue  # Still consume through EOF to validate the complete exported bytes.
            normalized = reference.gate.prepare(event)
            if normalized != event.values:
                raise StrategyError("Reproduction events must already be normalized")
            before = None
            if event.arrival_seq == manifest["expected"]["event"]["arrival_seq"]:
                before = json_copy(dict(reference=reference.snapshot(), native=native.snapshot(),
                                        original=original.snapshot() if callable(getattr(original, "snapshot", None)) else None))
            expected = reference.step(event)
            actual = native.step(event)
            original_output = original.step(event) if original is not None else None
            processed += 1
            mismatch = _find_mismatch(strategy, reference, native, expected, actual, original_output,
                                      original is not None, manifest["atol"], manifest["rtol"])
            if mismatch:
                mismatch["event"] = event.to_dict()
                observed = mismatch_signature(mismatch)
                state_before = before
        if count != manifest["event_count"]:
            raise StrategyError("Reproduction event count mismatch")
        reproduced = (observed is not None and json.dumps(observed, sort_keys=True, allow_nan=False)
                      == json.dumps(manifest["expected"], sort_keys=True, allow_nan=False))
        return dict(version=1, status="reproduced" if reproduced else "different_mismatch" if observed else "not_reproduced",
                    start_ordinal=manifest["start_ordinal"], events_read=count, events_executed=processed,
                    expected=manifest["expected"], observed=observed, state_before=state_before)
    finally:
        native.close()
        close = getattr(original, "close", None)
        if callable(close):
            close()
