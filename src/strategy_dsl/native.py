"""Readable C++ code generation, reproducible build metadata and a ctypes host.

The native callback owns its state; the caller owns input and output buffers.
A step validates all inputs before touching state and cannot fail afterwards, so
it commits atomically without copying state.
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

from .errors import StrategyError
from .ops import OPS
from .runtime import EventGate, Interpreter


HEADER = r'''#ifndef STRATEGY_DSL_H
#define STRATEGY_DSL_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
/* ABI 2: double value plus a 0/1 validity flag. Invalid payload is ignored.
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
    """Readable C++17 for one strategy. All per-symbol state is a generated struct.

    A step validates every input first and only then mutates state, and no
    operation after validation can fail or allocate, so a failed step commits
    nothing without copying state.
    """
    strategy.validate()
    layout, nodes = strategy.layout, strategy.nodes
    fields = {name: i for i, name in enumerate(strategy.fields)}
    by_source = layout.windows_by_source
    members, init = [], []
    for source, capacity, _ in layout.rings:
        members.append("Ring ring%d{%d};" % (source, capacity))
    for w, (source, length, features) in enumerate(layout.windows):
        members.append("Window window%d{%d, %s, %s, %s, %s};" % (
            w, length, *("true" if f in features else "false" for f in ("sum", "squares", "low", "high"))))
    for i in layout.pairs:
        members.append("V pair%d_a = invalid(), pair%d_b = invalid();" % (i, i))
    for i in layout.counters:
        members.append("uint64_t cooldown%d = 0;" % i)
    for i in layout.ewms:
        members.append("Ewm ewm%d;" % i)

    checks = []
    for name, k in fields.items():
        checks.append('if (inputs[%d].valid > 1) throw std::invalid_argument("Invalid validity flag");' % k)
        dtype = next(n.dtype for n in nodes if n.op == "input" and n.config["field"] == name)
        if dtype == "bool":
            checks.append('if (inputs[%d].valid && inputs[%d].value != 0.0 && inputs[%d].value != 1.0) '
                          'throw std::invalid_argument("Boolean input requires 0 or 1");' % (k, k, k))

    body = []
    for i, node in enumerate(nodes):
        spec, c = OPS[node.op], node.config
        a = ["v%d" % j for j in node.args]
        if node.op == "input":
            k = fields[c["field"]]
            expr = "inputs[%d].valid ? number(inputs[%d].value) : invalid()" % (k, k)
        elif node.op == "constant":
            expr = ("boolean(%s)" % str(c["value"]).lower() if node.dtype == "bool"
                    else "number(%s)" % float(c["value"]).hex())
        elif spec.state is None:
            expr = spec.cpp(c, a)
        elif spec.state == "lag":
            k, ring = c["periods"], "s.ring%d" % node.args[0]
            expr = "%s.size >= %d ? %s.back(%d) : invalid()" % (ring, k, ring, k - 1)
        elif spec.state == "window":
            expr = spec.cpp_read("s.window%d" % layout.window_of[i], c)
        elif spec.state == "pair":
            expr = spec.cpp(c, ["s.pair%d_a" % i, "s.pair%d_b" % i, *a])
        elif spec.state == "counter":
            expr = "cooldown(s.cooldown%d, %s, %d)" % (i, a[0], c["periods"])
        elif spec.state == "ewm":
            expr = "s.ewm%d.step(%s, %s, %s, %d)" % (i, a[0], float(c["alpha"]).hex(),
                                                     str(c["adjust"]).lower(), c["min_valid"])
        else:
            raise StrategyError("No native lowering for " + node.op)
        # JSON escaping keeps user-controlled paths/names on one comment line.
        label = node.op if not node.name else "%s %s" % (node.op, node.name)
        body.append("    // node %d: %s %s" % (i, label, json.dumps(node.source, ensure_ascii=True)))
        body.append("    const V v%d = %s;" % (i, expr))
        for w in by_source.get(i, ()):
            ring = "s.ring%d" % i
            body.append("    s.window%d.update(s.window%d.full(%s), s.window%d.leaving(%s), v%d);" % (
                w, w, ring, w, ring, i))
    for source, _, _ in layout.rings:
        body.append("    s.ring%d.push(v%d);" % (source, source))
    for i in layout.pairs:
        x, y = nodes[i].args
        body.append("    s.pair%d_a = v%d; s.pair%d_b = v%d;" % (i, x, i, y))
    body.extend("    trace[%d] = v%d;" % (i, i) for i in range(len(nodes)))

    reset = "\n".join(_reset_lines(layout))
    source = '''#include "native_runtime.hpp"
#include <exception>
#include <utility>
using namespace sd;
namespace {
struct State {
    uint64_t session = 0;
    int64_t time = -1;
    %(members)s
};
void reset(State& s) {
%(reset)s
}
void evaluate(State& s, const sd_value* inputs, sd_value* trace) noexcept {
    (void)s; (void)inputs;
%(body)s
}
struct Engine {
    std::unordered_map<uint64_t, std::unique_ptr<State>> symbols;
    int64_t seq = -1, available = -1;
    std::string error;
};
}  // namespace
extern "C" {
void* sd_create() { try { return new Engine(); } catch (...) { return nullptr; } }
void sd_destroy(void* p) { delete static_cast<Engine*>(p); }
const char* sd_fingerprint() { return "%(fingerprint)s"; }
uint32_t sd_abi_version() { return 2; }
const char* sd_error(void* p) { return p ? static_cast<Engine*>(p)->error.c_str() : "Null handle"; }
int sd_step(void* p, uint64_t symbol, uint64_t session, int64_t seq,
            int64_t event_time, int64_t available_at, const sd_value* inputs,
            size_t input_count, sd_value* trace, size_t trace_count) {
    if (!p) return 1;
    auto& engine = *static_cast<Engine*>(p);
    try {
        // Everything that can fail happens before state changes.
        if (input_count != %(fields)d || trace_count != %(nodes)d || (input_count && !inputs) || !trace)
            throw std::invalid_argument("Invalid buffer size or null buffer");
        if (seq < 0 || seq <= engine.seq || event_time < 0 || available_at < 0 ||
            available_at < engine.available || event_time > available_at)
            throw std::invalid_argument("Invalid sequence or availability order");
        auto found = engine.symbols.find(symbol);
        if (found != engine.symbols.end() && event_time < found->second->time)
            throw std::invalid_argument("Late symbol event_time");
        %(checks)s
        if (found == engine.symbols.end())
            found = engine.symbols.emplace(symbol, std::make_unique<State>()).first;
        State& s = *found->second;
        if (%(reset_on_session)s && s.time >= 0 && s.session != session) reset(s);
        evaluate(s, inputs, trace);
        s.session = session;
        s.time = event_time;
        engine.seq = seq;
        engine.available = available_at;
        engine.error.clear();
        return 0;
    } catch (const std::exception& ex) {
        try { engine.error = ex.what(); } catch (...) {}
        return 1;
    } catch (...) { return 1; }
}
}
''' % dict(members="\n    ".join(members), reset=reset, body="\n".join(body), fingerprint=strategy.fingerprint,
           fields=len(fields), nodes=len(nodes), checks="\n        ".join(checks),
           reset_on_session="true" if strategy.reset_on_session else "false")
    return source + _snapshot_cpp(strategy)


def _reset_lines(layout):
    lines = []
    for source, _, _ in layout.rings:
        lines.append("    s.ring%d.start = s.ring%d.size = 0;" % (source, source))
    for w in range(len(layout.windows)):
        lines.append("    s.window%d.reset();" % w)
    for i in layout.pairs:
        lines.append("    s.pair%d_a = s.pair%d_b = invalid();" % (i, i))
    for i in layout.counters:
        lines.append("    s.cooldown%d = 0;" % i)
    for i in layout.ewms:
        lines.append("    s.ewm%d = Ewm();" % i)
    return lines or ["    (void)s;"]


def _snapshot_cpp(strategy):
    """Snapshot text: rings, crossings, cooldowns and ewms per symbol. Windows are rebuilt."""
    layout, nodes = strategy.layout, strategy.nodes
    writes, reads = [], []
    for source, _, dtype in layout.rings:
        writes.append("            write_ring(output, %d, s.ring%d);" % (source, source))
        reads.append("            read_ring(input, %d, s.ring%d, %s);" % (source, source, str(dtype == "bool").lower()))
    if layout.rings:
        reads.append("            check_rings({%s});" % ", ".join("&s.ring%d" % r for r, _, _ in layout.rings))
    for w in range(len(layout.windows)):
        reads.append("            s.window%d.rebuild(s.ring%d);" % (w, layout.windows[w][0]))
    for i in layout.pairs:
        writes.append("            output << %d << ' '; write_value(output, s.pair%d_a); "
                      "write_value(output, s.pair%d_b); output << '\\n';" % (i, i, i))
        reads.append('''            if (read_integer<size_t>(input) != %d) throw std::invalid_argument("Snapshot node mismatch");
            s.pair%d_a = read_value(input, false);
            s.pair%d_b = read_value(input, false);''' % (i, i, i))
    for i in layout.counters:
        writes.append("            output << %d << ' ' << s.cooldown%d << '\\n';" % (i, i))
        reads.append('''            if (read_integer<size_t>(input) != %d) throw std::invalid_argument("Snapshot node mismatch");
            s.cooldown%d = read_integer<uint64_t>(input);
            if (s.cooldown%d > %d) throw std::invalid_argument("Invalid snapshot cooldown");''' % (
            i, i, i, nodes[i].config["periods"]))
    for i in layout.ewms:
        writes.append("            write_ewm(output, %d, s.ewm%d);" % (i, i))
        reads.append("            read_ewm(input, %d, s.ewm%d);" % (i, i))
    return '''
extern "C" {
int sd_snapshot(void* p, char* buffer, size_t capacity, size_t* required) {
    if (!p || !required) return 1;
    auto& engine = *static_cast<Engine*>(p);
    try {
        std::ostringstream output;
        output.imbue(std::locale::classic());
        output << "SDSTATE2\\n" << sd_fingerprint() << '\\n';
        output << engine.seq << ' ' << engine.available << ' ' << engine.symbols.size() << '\\n';
        std::vector<uint64_t> ids;
        for (const auto& item : engine.symbols) ids.push_back(item.first);
        std::sort(ids.begin(), ids.end());
        for (auto id : ids) {
            const State& s = *engine.symbols.at(id);
            output << id << ' ' << s.session << ' ' << s.time << '\\n';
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
        if (!(input >> magic >> fingerprint) || magic != "SDSTATE2" || fingerprint != sd_fingerprint())
            throw std::invalid_argument("Snapshot format or strategy mismatch");
        Engine candidate;
        candidate.seq = read_integer<int64_t>(input);
        candidate.available = read_integer<int64_t>(input);
        size_t symbols = read_integer<size_t>(input);
        if (symbols > size / 6 || (symbols == 0 && (candidate.seq != -1 || candidate.available != -1)) ||
            (symbols > 0 && (candidate.seq < 0 || candidate.available < 0)))
            throw std::invalid_argument("Invalid snapshot position or symbol count");
        for (size_t n = 0; n < symbols; ++n) {
            uint64_t id = read_integer<uint64_t>(input);
            auto state = std::make_unique<State>();
            State& s = *state;
            s.session = read_integer<uint64_t>(input);
            s.time = read_integer<int64_t>(input);
            if (s.time < 0 || s.time > candidate.available || candidate.symbols.count(id))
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
'''.replace("sd_fingerprint()", json.dumps(strategy.fingerprint)) % ("\n".join(writes), "\n".join(reads))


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
    manifest = dict(abi_version=2, ir_version=strategy.version, layout=strategy.layout.describe(), strategy=strategy.fingerprint, library=library,
                    fields=list(strategy.fields), outputs=dict(strategy.outputs),
                    nodes=[dict(id=i, op=n.op, name=n.name, dtype=n.dtype, source=n.source) for i, n in enumerate(strategy.nodes)],
                    compiler=version, command=command, system=platform.system(), machine=platform.machine(),
                    build_seconds=time.perf_counter() - started,
                    files={name: _digest(target / name) for name in files})
    (target / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def _to_bits(x):
    return struct.unpack("<Q", struct.pack("<d", x))[0]


def _from_bits(bits):
    return struct.unpack("<d", struct.pack("<Q", bits))[0]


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
        if manifest["strategy"] != strategy.fingerprint or manifest["abi_version"] != 2:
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
        if lib.sd_abi_version() != 2 or lib.sd_fingerprint().decode() != strategy.fingerprint:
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
        if next(tokens) != "SDSTATE2" or next(tokens) != self.strategy.fingerprint:
            raise StrategyError("Native snapshot identity mismatch")
        layout, nodes = self.strategy.layout, self.strategy.nodes
        seq, available, count = int(next(tokens)), int(next(tokens)), int(next(tokens))
        names = {v: k for k, v in self.symbol_ids.items()}
        sessions = {v: k for k, v in self.session_ids.items()}

        def value(dtype):
            valid, number = int(next(tokens)), _from_bits(int(next(tokens)))
            return None if not valid else bool(number) if dtype == "bool" else number

        def node(expected):
            if int(next(tokens)) != expected:
                raise StrategyError("Native snapshot layout mismatch")

        symbols, times = {}, {}
        for _ in range(count):
            symbol = names[int(next(tokens))]
            session, timestamp = sessions[int(next(tokens))], int(next(tokens))
            histories, pairs, cooldowns, ewms = {}, {}, {}, {}
            for source, _, dtype in layout.rings:
                node(source)
                histories[str(source)] = [value(dtype) for _ in range(int(next(tokens)))]
            for i in layout.pairs:
                node(i)
                pairs[str(i)] = [value("float64"), value("float64")]
            for i in layout.counters:
                node(i)
                cooldowns[str(i)] = int(next(tokens))
            for i in layout.ewms:
                node(i)
                ewms[str(i)] = [int(next(tokens)), _from_bits(int(next(tokens))), _from_bits(int(next(tokens)))]
            symbols[symbol] = dict(session=session, histories=histories, pairs=pairs,
                                   cooldowns=cooldowns, ewms=ewms)
            times[symbol] = timestamp
        gate = dict(last_seq=seq, last_available=available, times=times)
        if gate != self.gate.snapshot():
            raise StrategyError("Native state and Python event gate diverged")
        return dict(version=2, strategy=self.strategy.fingerprint, gate=gate, symbols=symbols)

    def restore(self, snapshot):
        """Portable with Interpreter.snapshot(); malformed restore changes no state."""
        if not self._handle:
            raise StrategyError("Native engine is closed")
        validated = Interpreter(self.strategy)
        validated.restore(snapshot)
        snapshot = validated.snapshot()
        layout = self.strategy.layout
        gate, states = snapshot["gate"], snapshot["symbols"]
        symbol_ids = {symbol: i for i, symbol in enumerate(states)}
        session_ids = {session: i for i, session in enumerate(dict.fromkeys(s["session"] for s in states.values()))}
        tokens = ["SDSTATE2", self.strategy.fingerprint, str(gate["last_seq"]),
                  str(gate["last_available"]), str(len(states))]

        def append_value(value):
            tokens.extend([str(int(value is not None)), str(0 if value is None else _to_bits(float(value)))])

        for symbol, state in states.items():
            tokens.extend([str(symbol_ids[symbol]), str(session_ids[state["session"]]), str(gate["times"][symbol])])
            for source, _, _ in layout.rings:
                entries = state["histories"][str(source)]
                tokens.extend([str(source), str(len(entries))])
                for entry in entries:
                    append_value(entry)
            for i in layout.pairs:
                tokens.append(str(i))
                for v in state["pairs"][str(i)]:
                    append_value(v)
            for i in layout.counters:
                tokens.extend([str(i), str(state["cooldowns"][str(i)])])
            for i in layout.ewms:
                count, mean, weight = state["ewms"][str(i)]
                tokens.extend([str(i), str(count), str(_to_bits(mean)), str(_to_bits(weight))])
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
