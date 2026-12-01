"""Readable C++ code generation, reproducible build metadata and a ctypes host.

The native callback owns its state; the caller owns input and output buffers.
This baseline deliberately uses transactional state copies per event. Performance
optimization must preserve the same contract and pass differential tests.
"""
import ctypes as ct
import hashlib
import json
from pathlib import Path
import platform
import shutil
import subprocess
import struct
import sys
import tempfile
import time

from .ir import StrategyError
from .runtime import EventGate, Interpreter


HEADER = r'''#ifndef STRATEGY_DSL_H
#define STRATEGY_DSL_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
/* ABI 1: double value plus a 0/1 validity flag. Invalid payload is ignored.
 * Field order and node/output mappings are defined by manifest.json.
 * Symbols and sessions are caller-assigned stable uint64 IDs.
 * Time units must be consistent; timestamps are nonnegative int64.
 * A handle must not be used concurrently. Different handles are independent.
 * Caller retains all buffers. step copies input; output valid until overwritten.
 * Return 0 = success, 1 = validation/runtime failure. Failed step does not commit.
 * error() returns handle-owned text, valid until next operation or destroy.
 */
typedef struct { double value; uint8_t valid; } sd_value;
void* sd_create(void);
void sd_destroy(void* handle);
const char* sd_fingerprint(void);
uint32_t sd_abi_version(void);
const char* sd_error(void* handle);
int sd_step(void* handle, uint64_t symbol, uint64_t session,
            int64_t seq, int64_t event_time, int64_t available_at,
            const sd_value* inputs, size_t input_count,
            sd_value* trace, size_t trace_count);
/* Snapshot transport is versioned ASCII; float64 payloads are decimal uint64
 * IEEE-754 bit patterns (including signed zero and subnormals). Query
 * required bytes with buffer=NULL, capacity=0. No terminator is included.
 * Restore validates fingerprint/layout/values and atomically replaces state.
 * Numeric symbol/session IDs must retain their meaning in the host registry.
 */
int sd_snapshot(void* handle, char* buffer, size_t capacity, size_t* required);
int sd_restore(void* handle, const char* buffer, size_t size);
#ifdef __cplusplus
}
#endif
#endif
'''


def generate_cpp(strategy):
    strategy.validate()
    lines = []
    binary = {"add": "+", "sub": "-", "mul": "*", "div": "/",
              "gt": ">", "ge": ">=", "lt": "<", "le": "<=", "eq": "==",
              "and": "&&", "or": "||"}
    fields = {name: i for i, name in enumerate(strategy.fields)}
    field_types = {n.config["field"]: n.dtype for n in strategy.nodes if n.op == "input"}
    checks = []
    for name, i in fields.items():
        checks.append('if (inputs[%d].valid > 1) throw std::invalid_argument("Invalid validity flag");' % i)
        if field_types[name] == "bool":
            checks.append('if (inputs[%d].valid && inputs[%d].value != 0.0 && inputs[%d].value != 1.0) '
                          'throw std::invalid_argument("Boolean input requires 0 or 1");' % (i, i, i))
    for i, node in enumerate(strategy.nodes):
        op, c = node.op, node.config
        args = ["v%d" % j for j in node.args]
        if op == "input":
            k = fields[c["field"]]
            expr = "inputs[%d].valid ? number(inputs[%d].value) : invalid()" % (k, k)
        elif op == "constant":
            expr = "boolean(%s)" % str(c["value"]).lower() if node.dtype == "bool" else "number(%s)" % float(c["value"]).hex()
        elif op in binary:
            a, b = args
            valid = "%s.valid && %s.valid" % (a, b)
            if op == "div":
                valid += " && %s.value != 0.0" % b
            expr = "%s ? %s(%s.value %s %s.value) : invalid()" % (
                valid, "boolean" if node.dtype == "bool" else "number", a, binary[op], b)
        elif op in ("neg", "abs", "not"):
            a = args[0]
            calculation = {"neg": "-%s.value", "abs": "std::abs(%s.value)", "not": "!%s.value"}[op] % a
            expr = "%s.valid ? %s(%s) : invalid()" % (a, "boolean" if op == "not" else "number", calculation)
        elif op == "is_valid":
            expr = "boolean(%s.valid)" % args[0]
        elif op == "mask":
            value, condition = args
            expr = "%s.valid && %s.value != 0 ? %s : invalid()" % (condition, condition, value)
        elif op == "where":
            expr = "choose(%s)" % ", ".join(args)
        elif op == "lag":
            expr = "lag(state.histories[%d], %s, %d)" % (i, args[0], c["periods"])
        elif op in ("rolling_sum", "rolling_mean"):
            expr = "rolling(state.histories[%d], %s, %d, %d, %s)" % (
                i, args[0], c["window"], c["min_valid"], "true" if op == "rolling_mean" else "false")
        elif op == "crosses_above":
            expr = "crossing(state.histories[%d], %s, %s)" % (i, *args)
        elif op == "cooldown":
            expr = "cooldown(state.cooldowns[%d], %s, %d)" % (i, args[0], c["periods"])
        else:
            raise StrategyError("No native lowering for " + op)
        # JSON escaping keeps user-controlled paths/fields on one comment line.
        lines.append("        // node %d: %s %s" % (i, op, json.dumps(node.source, ensure_ascii=True)))
        lines.append("        const V v%d = %s;" % (i, expr))
    commits = "\n".join("        trace[%d] = v%d;" % (i, i) for i in range(len(strategy.nodes)))
    source = '''#include "native_runtime.hpp"
#include <exception>
#include <utility>
using namespace sd;
extern "C" {
void* sd_create() { try { return new Engine(); } catch (...) { return nullptr; } }
void sd_destroy(void* p) { delete static_cast<Engine*>(p); }
const char* sd_fingerprint() { return "%s"; }
uint32_t sd_abi_version() { return 1; }
const char* sd_error(void* p) { return p ? static_cast<Engine*>(p)->error.c_str() : "Null handle"; }
int sd_step(void* p, uint64_t symbol, uint64_t session, int64_t seq,
            int64_t event_time, int64_t available_at, const sd_value* inputs,
            size_t input_count, sd_value* trace, size_t trace_count) {
    if (!p) return 1;
    auto& engine = *static_cast<Engine*>(p);
    try {
        if (input_count != %d || trace_count != %d || (input_count && !inputs) || !trace)
            throw std::invalid_argument("Invalid buffer size or null buffer");
        if (seq < 0 || seq <= engine.seq || event_time < 0 || available_at < 0 ||
            available_at < engine.available || event_time > available_at)
            throw std::invalid_argument("Invalid sequence or availability order");
        auto previous = engine.symbols.find(symbol);
        if (previous != engine.symbols.end() && event_time < previous->second.time)
            throw std::invalid_argument("Late symbol event_time");
        %s
        State state;
        if (previous != engine.symbols.end() && (!%s || previous->second.session == session))
            state = previous->second;
%s
        state.session = session;
        state.time = event_time;
        // All calculations succeed before state and output become visible.
        if (previous == engine.symbols.end()) engine.symbols.emplace(symbol, std::move(state));
        else previous->second = std::move(state);
        engine.seq = seq;
        engine.available = available_at;
%s
        engine.error.clear();
        return 0;
    } catch (const std::exception& ex) {
        try { engine.error = ex.what(); } catch (...) {}
        return 1;
    } catch (...) { return 1; }
}
}
''' % (strategy.fingerprint, len(fields), len(strategy.nodes), "\n        ".join(checks),
       "true" if strategy.reset_on_session else "false", "\n".join(lines), commits)
    return source + _snapshot_cpp(strategy)


def _snapshot_cpp(strategy):
    writes, reads = [], []
    for i, node in enumerate(strategy.nodes):
        c = node.config
        if node.op in ("lag", "rolling_sum", "rolling_mean", "crosses_above"):
            length = c.get("window", c.get("periods", 1))
            pair = node.op == "crosses_above"
            is_bool = strategy.nodes[node.args[0]].dtype == "bool"
            writes.append('''            {
                const auto& history = state.histories.at(%d);
                output << %d << ' ' << history.size() << ' ';
                for (const auto& entry : history) {
                    write_value(output, entry.a);
                    %s
                }
                output << '\\n';
            }''' % (i, i, 'write_value(output, entry.b);' if pair else ''))
            reads.append('''            {
                if (read_integer<size_t>(input) != %d) throw std::invalid_argument("Snapshot node mismatch");
                size_t count = read_integer<size_t>(input);
                if (count < 1 || count > %d || count > size / 4)
                    throw std::invalid_argument("Snapshot history length invalid");
                auto& history = state.histories[%d];
                for (size_t j = 0; j < count; ++j) {
                    V a = read_value(input, %s);
                    V b = %s;
                    history.push_back({a, b});
                }
            }''' % (i, length, i, 'true' if is_bool else 'false',
                    'read_value(input, false)' if pair else 'invalid()'))
        elif node.op == "cooldown":
            writes.append("            output << %d << ' ' << state.cooldowns.at(%d) << '\\n';" % (i, i))
            reads.append('''            {
                if (read_integer<size_t>(input) != %d) throw std::invalid_argument("Snapshot node mismatch");
                uint64_t remaining = read_integer<uint64_t>(input);
                if (remaining > %d) throw std::invalid_argument("Invalid snapshot cooldown");
                state.cooldowns[%d] = remaining;
            }''' % (i, c["periods"], i))
    source = '''
extern "C" {
int sd_snapshot(void* p, char* buffer, size_t capacity, size_t* required) {
    if (!p || !required) return 1;
    auto& engine = *static_cast<Engine*>(p);
    try {
        std::ostringstream output;
        output.imbue(std::locale::classic());
        output << std::setprecision(std::numeric_limits<double>::max_digits10);
        output << "SDSTATE1\\n" << sd_fingerprint() << '\\n';
        output << engine.seq << ' ' << engine.available << ' ' << engine.symbols.size() << '\\n';
        std::vector<uint64_t> ids;
        for (const auto& item : engine.symbols) ids.push_back(item.first);
        std::sort(ids.begin(), ids.end());
        for (auto id : ids) {
            const auto& state = engine.symbols.at(id);
            output << id << ' ' << state.session << ' ' << state.time << '\\n';
%s
        }
        const std::string bytes = output.str();
        *required = bytes.size();
        if (!buffer && capacity == 0) return 0;
        if (!buffer || capacity < bytes.size()) throw std::invalid_argument("Snapshot buffer too small");
        std::copy(bytes.begin(), bytes.end(), buffer);
        engine.error.clear();
        return 0;
    } catch (const std::exception& ex) {
        try { engine.error = ex.what(); } catch (...) {}
        return 1;
    } catch (...) { return 1; }
}
int sd_restore(void* p, const char* buffer, size_t size) {
    if (!p) return 1;
    auto& engine = *static_cast<Engine*>(p);
    try {
        if (!buffer || !size) throw std::invalid_argument("Empty snapshot");
        std::istringstream input(std::string(buffer, size));
        input.imbue(std::locale::classic());
        std::string magic, fingerprint;
        if (!(input >> magic >> fingerprint) || magic != "SDSTATE1" || fingerprint != sd_fingerprint())
            throw std::invalid_argument("Snapshot format or strategy mismatch");
        Engine candidate;
        candidate.seq = read_integer<int64_t>(input);
        candidate.available = read_integer<int64_t>(input);
        size_t symbols = read_integer<size_t>(input);
        if (symbols > size / 6 || (symbols == 0 && (candidate.seq != -1 || candidate.available != -1)) ||
            (symbols > 0 && (candidate.seq < 0 || candidate.available < 0)))
            throw std::invalid_argument("Invalid snapshot position or symbol count");
        for (size_t s = 0; s < symbols; ++s) {
            uint64_t id = read_integer<uint64_t>(input);
            State state;
            state.session = read_integer<uint64_t>(input);
            state.time = read_integer<int64_t>(input);
            if (state.time < 0 || state.time > candidate.available || candidate.symbols.count(id))
                throw std::invalid_argument("Invalid snapshot symbol metadata");
%s
            candidate.symbols.emplace(id, std::move(state));
        }
        std::string extra;
        if (input >> extra) throw std::invalid_argument("Trailing snapshot data");
        engine.symbols.swap(candidate.symbols);
        engine.seq = candidate.seq;
        engine.available = candidate.available;
        engine.error.clear();
        return 0;
    } catch (const std::exception& ex) {
        try { engine.error = ex.what(); } catch (...) {}
        return 1;
    } catch (...) { return 1; }
}
}
''' % ("\n".join(writes), "\n".join(reads))
    # Do not resolve an interposable C symbol from inside a different strategy's
    # module when a host loads multiple libraries with global symbol visibility.
    return source.replace("sd_fingerprint()", json.dumps(strategy.fingerprint))


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def build(strategy, directory, compiler=None):
    """Create a NEW build directory; never overwrite an existing handoff."""
    compiler = compiler or shutil.which("clang++") or shutil.which("g++")
    if not compiler:
        raise StrategyError("C++17 compiler not found; install clang++ or g++")
    if sys.platform not in ("darwin", "linux"):
        raise StrategyError("Native builds currently support macOS and Linux")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = Path(tempfile.mkdtemp(prefix=strategy.fingerprint[:12] + "-", dir=directory)).resolve()
    (target / "strategy.h").write_text(HEADER, encoding="utf-8")
    (target / "strategy.cpp").write_text(generate_cpp(strategy), encoding="utf-8")
    shutil.copyfile(Path(__file__).with_name("native_runtime.hpp"), target / "native_runtime.hpp")
    (target / "strategy.json").write_text(json.dumps(strategy.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    library = "strategy.dylib" if sys.platform == "darwin" else "strategy.so"
    flags = ["-std=c++17", "-O2", "-fPIC", "-fno-fast-math", "-ffp-contract=off",
             "-Wall", "-Wextra", "-Werror", "-dynamiclib" if sys.platform == "darwin" else "-shared"]
    flags.append("-Wl,-install_name,@rpath/" + library if sys.platform == "darwin"
                 else "-Wl,-soname," + library)
    command = [str(compiler), *flags, "strategy.cpp", "-o", library]
    started = time.perf_counter()
    try:
        version = subprocess.run([str(compiler), "--version"], capture_output=True, text=True, check=True, timeout=15).stdout
        result = subprocess.run(command, cwd=target, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StrategyError("Native build failed in %s: %s" % (target, exc)) from exc
    (target / "build.log").write_text(result.stdout + result.stderr, encoding="utf-8")
    if result.returncode:
        raise StrategyError("C++ compilation failed; see %s\n%s" % (target / "build.log", result.stderr))
    files = ["strategy.h", "strategy.cpp", "native_runtime.hpp", "strategy.json", library]
    manifest = dict(abi_version=1, strategy=strategy.fingerprint, library=library,
                    fields=list(strategy.fields), outputs=dict(strategy.outputs),
                    nodes=[dict(id=i, op=n.op, dtype=n.dtype, source=n.source) for i, n in enumerate(strategy.nodes)],
                    compiler=version, command=command, system=platform.system(), machine=platform.machine(),
                    build_seconds=time.perf_counter() - started,
                    files={name: _digest(target / name) for name in files})
    (target / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


class Value(ct.Structure):
    _fields_ = [("value", ct.c_double), ("valid", ct.c_uint8)]


class Native:
    """Local host for a trusted, generated library. Loading native code is NOT sandboxed."""
    def __init__(self, strategy, artifact):
        self._handle = None
        self.strategy = strategy
        artifact = Path(artifact)
        self.artifact = artifact.resolve()
        manifest = json.loads((artifact / "manifest.json").read_text(encoding="utf-8"))
        if manifest["strategy"] != strategy.fingerprint or manifest["abi_version"] != 1:
            raise StrategyError("Native artifact strategy or ABI mismatch")
        # Only load the expected local filename; a manifest is not a path authority.
        library = "strategy.dylib" if sys.platform == "darwin" else "strategy.so"
        required = {"strategy.h", "strategy.cpp", "native_runtime.hpp", "strategy.json", library}
        if manifest["library"] != library or set(manifest["files"]) != required:
            raise StrategyError("Native artifact has invalid file layout")
        for name in required:
            if _digest(artifact / name) != manifest["files"][name]:
                raise StrategyError("Native artifact checksum mismatch: " + name)
        self.artifact_identity = dict(abi_version=manifest["abi_version"], strategy=manifest["strategy"],
                                      files=dict(manifest["files"]))
        self.library = ct.CDLL(str((artifact / library).resolve()))
        lib = self.library
        lib.sd_create.argtypes, lib.sd_create.restype = [], ct.c_void_p
        lib.sd_destroy.argtypes, lib.sd_destroy.restype = [ct.c_void_p], None
        lib.sd_fingerprint.argtypes, lib.sd_fingerprint.restype = [], ct.c_char_p
        lib.sd_abi_version.argtypes, lib.sd_abi_version.restype = [], ct.c_uint32
        lib.sd_error.argtypes, lib.sd_error.restype = [ct.c_void_p], ct.c_char_p
        lib.sd_step.argtypes = [ct.c_void_p, ct.c_uint64, ct.c_uint64, ct.c_int64, ct.c_int64, ct.c_int64,
                               ct.POINTER(Value), ct.c_size_t, ct.POINTER(Value), ct.c_size_t]
        lib.sd_step.restype = ct.c_int
        lib.sd_snapshot.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.POINTER(ct.c_size_t)]
        lib.sd_snapshot.restype = ct.c_int
        lib.sd_restore.argtypes = [ct.c_void_p, ct.c_char_p, ct.c_size_t]
        lib.sd_restore.restype = ct.c_int
        if lib.sd_abi_version() != 1 or lib.sd_fingerprint().decode() != strategy.fingerprint:
            raise StrategyError("Loaded module identity mismatch")
        self._handle = lib.sd_create()
        if not self._handle:
            raise StrategyError("Native allocation failed")
        self.gate = EventGate(strategy)
        self.symbol_ids, self.session_ids = {}, {}
        self._inputs = (Value * len(strategy.fields))()
        self._trace = (Value * len(strategy.nodes))()
        self.last_trace = ()

    def step(self, event):
        if not self._handle:
            raise StrategyError("Native engine is closed")
        inputs = self.gate.prepare(event)
        for i, name in enumerate(self.strategy.fields):
            value = inputs[name]
            self._inputs[i] = Value(0.0 if value is None else float(value), int(value is not None))
        symbol = self.symbol_ids.get(event.symbol, len(self.symbol_ids))
        session = self.session_ids.get(event.session, len(self.session_ids))
        code = self.library.sd_step(self._handle, symbol, session, event.arrival_seq, event.event_time,
                                    event.available_at, self._inputs, len(self._inputs), self._trace, len(self._trace))
        if code:
            raise StrategyError(self.library.sd_error(self._handle).decode("utf-8", errors="replace"))
        self.symbol_ids[event.symbol], self.session_ids[event.session] = symbol, session
        self.gate.commit(event)
        self.last_trace = tuple(None if not v.valid else bool(v.value) if n.dtype == "bool" else v.value
                                for n, v in zip(self.strategy.nodes, self._trace))
        return {name: self.last_trace[i] for name, i in self.strategy.outputs}

    def run(self, events):
        for event in events:
            yield self.step(event)

    def close(self):
        if self._handle:
            self.library.sd_destroy(self._handle)
            self._handle = None

    def _checked(self, code):
        if code:
            raise StrategyError(self.library.sd_error(self._handle).decode("utf-8", errors="replace"))

    def snapshot(self):
        if not self._handle:
            raise StrategyError("Native engine is closed")
        size = ct.c_size_t()
        self._checked(self.library.sd_snapshot(self._handle, None, 0, ct.byref(size)))
        buffer = ct.create_string_buffer(size.value)
        self._checked(self.library.sd_snapshot(self._handle, buffer, size.value, ct.byref(size)))
        tokens = iter(buffer.raw.decode("ascii").split())
        if next(tokens) != "SDSTATE1" or next(tokens) != self.strategy.fingerprint:
            raise StrategyError("Native snapshot identity mismatch")
        seq, available, count = int(next(tokens)), int(next(tokens)), int(next(tokens))
        symbols, times = {}, {}
        names = {v: k for k, v in self.symbol_ids.items()}
        sessions = {v: k for k, v in self.session_ids.items()}

        def value(dtype):
            valid, bits = int(next(tokens)), int(next(tokens))
            number = struct.unpack("<d", struct.pack("<Q", bits))[0]
            return None if not valid else bool(number) if dtype == "bool" else number

        for _ in range(count):
            symbol = names[int(next(tokens))]
            session, timestamp = sessions[int(next(tokens))], int(next(tokens))
            histories, cooldowns = {}, {}
            for i, node in enumerate(self.strategy.nodes):
                if node.op in ("lag", "rolling_sum", "rolling_mean", "crosses_above"):
                    if int(next(tokens)) != i:
                        raise StrategyError("Native snapshot layout mismatch")
                    entries = []
                    for _ in range(int(next(tokens))):
                        a = value(self.strategy.nodes[node.args[0]].dtype)
                        entries.append((a, value("float64")) if node.op == "crosses_above" else a)
                    histories[str(i)] = entries
                elif node.op == "cooldown":
                    if int(next(tokens)) != i:
                        raise StrategyError("Native snapshot layout mismatch")
                    cooldowns[str(i)] = int(next(tokens))
            symbols[symbol] = dict(session=session, histories=histories, cooldowns=cooldowns)
            times[symbol] = timestamp
        gate = dict(last_seq=seq, last_available=available, times=times)
        if gate != self.gate.snapshot():
            raise StrategyError("Native state and Python event gate diverged")
        return dict(version=1, strategy=self.strategy.fingerprint, gate=gate, symbols=symbols)

    def restore(self, snapshot):
        """Portable with Interpreter.snapshot(); malformed restore changes no state."""
        if not self._handle:
            raise StrategyError("Native engine is closed")
        validated = Interpreter(self.strategy)
        validated.restore(snapshot)
        snapshot = validated.snapshot()
        gate, states = snapshot["gate"], snapshot["symbols"]
        symbol_ids = {symbol: i for i, symbol in enumerate(states)}
        session_ids = {session: i for i, session in enumerate(dict.fromkeys(s["session"] for s in states.values()))}
        tokens = ["SDSTATE1", self.strategy.fingerprint, str(gate["last_seq"]),
                  str(gate["last_available"]), str(len(states))]

        def append_value(value):
            bits = 0 if value is None else struct.unpack("<Q", struct.pack("<d", float(value)))[0]
            tokens.extend([str(int(value is not None)), str(bits)])

        for symbol, state in states.items():
            tokens.extend([str(symbol_ids[symbol]), str(session_ids[state["session"]]), str(gate["times"][symbol])])
            for i, node in enumerate(self.strategy.nodes):
                if str(i) in state["histories"]:
                    entries = state["histories"][str(i)]
                    tokens.extend([str(i), str(len(entries))])
                    for entry in entries:
                        if node.op == "crosses_above":
                            for v in entry:
                                append_value(v)
                        else:
                            append_value(entry)
                elif str(i) in state["cooldowns"]:
                    tokens.extend([str(i), str(state["cooldowns"][str(i)])])
        data = " ".join(tokens).encode("ascii")
        self._checked(self.library.sd_restore(self._handle, data, len(data)))
        self.gate = validated.gate
        self.symbol_ids, self.session_ids = symbol_ids, session_ids
        self.last_trace = ()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def __del__(self):
        self.close()
