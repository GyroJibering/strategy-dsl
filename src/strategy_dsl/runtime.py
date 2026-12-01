"""Deterministic reference execution with explicit event validation and snapshots."""
from dataclasses import dataclass
import math

from .errors import StrategyError
from .kernels import Ring, Window, ewm_step
from .ops import OPS


@dataclass(frozen=True)
class Event:
    symbol: str
    arrival_seq: int
    event_time: int
    available_at: int
    values: dict
    session: str = "default"

    def to_dict(self):
        return dict(symbol=self.symbol, arrival_seq=self.arrival_seq, event_time=self.event_time,
                    available_at=self.available_at, values=self.values, session=self.session)


def finite(value):
    return value if value is not None and math.isfinite(value) else None


class EventGate:
    def __init__(self, strategy):
        self.strategy = strategy
        self.last_seq = -1
        self.last_available = -1
        self.times = {}
        self.types = {n.config["field"]: n.dtype for n in strategy.nodes if n.op == "input"}

    def prepare(self, event):
        if not isinstance(event, Event):
            raise StrategyError("Expected an Event")
        if not isinstance(event.symbol, str) or not event.symbol or not isinstance(event.session, str):
            raise StrategyError("Event symbol must be nonempty and session must be a string")
        if not isinstance(event.values, dict):
            raise StrategyError("Event values must be a field mapping")
        for name in ("arrival_seq", "event_time", "available_at"):
            value = getattr(event, name)
            if type(value) is not int or not 0 <= value < 2**63:
                raise StrategyError(name + " must be a nonnegative int64")
        if event.arrival_seq <= self.last_seq:
            raise StrategyError("Duplicate or decreasing arrival_seq at %d" % event.arrival_seq)
        if event.available_at < self.last_available or event.event_time > event.available_at:
            raise StrategyError("Invalid availability order or future event_time")
        if event.event_time < self.times.get(event.symbol, -1):
            raise StrategyError("Late event_time for symbol %s" % event.symbol)
        result = {}
        for name, dtype in self.types.items():
            if name not in event.values:
                raise StrategyError("Missing input column %r at event %d" % (name, event.arrival_seq))
            value = event.values[name]
            if value is not None:
                if dtype == "bool" and type(value) is not bool:
                    raise StrategyError("Input %s requires bool or None" % name)
                if dtype == "float64":
                    if type(value) not in (int, float):
                        raise StrategyError("Input %s requires number or None" % name)
                    try:
                        value = finite(float(value))
                    except OverflowError as exc:
                        raise StrategyError("Input %s exceeds float64 range" % name) from exc
            result[name] = value
        return result

    def commit(self, event):
        self.last_seq = event.arrival_seq
        self.last_available = event.available_at
        self.times[event.symbol] = event.event_time

    def snapshot(self):
        return dict(last_seq=self.last_seq, last_available=self.last_available, times=dict(self.times))


class SymbolState:
    """All state of one symbol. Built from the strategy layout; no per-node dicts."""
    __slots__ = ("session", "rings", "windows", "pairs", "counters", "ewms")

    def __init__(self, layout, session):
        self.session = session
        self.rings = {source: Ring(capacity) for source, capacity, _ in layout.rings}
        self.windows = [Window(length, features) for _, length, features in layout.windows]
        self.pairs = {i: (None, None) for i in layout.pairs}
        self.counters = {i: 0 for i in layout.counters}
        self.ewms = {i: [0, 0.0, 0.0] for i in layout.ewms}


def _plan(strategy):
    """One closure per node: (state, values, inputs) -> value. Built once per strategy."""
    layout, steps = strategy.layout, []
    for i, node in enumerate(strategy.nodes):
        spec, c, args = OPS[node.op], node.config, node.args
        if node.op == "input":
            steps.append(lambda s, v, inputs, f=c["field"]: inputs[f])
        elif node.op == "constant":
            value = c["value"] if node.dtype == "bool" else float(c["value"])
            steps.append(lambda s, v, inputs, x=value: x)
        elif spec.state is None:
            run = spec.evaluate(c)
            if len(args) == 1:
                steps.append(lambda s, v, inputs, run=run, a=args[0]: run(v[a]))
            elif len(args) == 2:
                steps.append(lambda s, v, inputs, run=run, a=args[0], b=args[1]: run(v[a], v[b]))
            else:
                steps.append(lambda s, v, inputs, run=run, args=args: run(*[v[a] for a in args]))
        elif spec.state == "lag":
            def lag(s, v, inputs, source=args[0], k=c["periods"]):
                ring = s.rings[source]
                return ring.back(k - 1) if ring.size >= k else None
            steps.append(lag)
        elif spec.state == "window":
            def window(s, v, inputs, w=layout.window_of[i], read=spec.read, c=c):
                return read(s.windows[w], c)
            steps.append(window)
        elif spec.state == "pair":
            def pair(s, v, inputs, i=i, run=spec.evaluate(c), a=args[0], b=args[1]):
                previous = s.pairs[i]
                return run(previous[0], previous[1], v[a], v[b])
            steps.append(pair)
        elif spec.state == "counter":
            def counter(s, v, inputs, i=i, x=args[0], k=c["periods"]):
                value = v[x]
                remaining = s.counters[i]
                fired = None if value is None else bool(value and remaining == 0)
                s.counters[i] = k if fired else max(0, remaining - 1)
                return fired
            steps.append(counter)
        elif spec.state == "ewm":
            def ewm(s, v, inputs, i=i, x=args[0], c=c):
                return ewm_step(s.ewms[i], v[x], c["alpha"], c["adjust"], c["min_valid"])
            steps.append(ewm)
        else:
            raise StrategyError("No reference implementation for " + node.op)
    return steps


class Interpreter:
    """Reference backend. Plain Python, exact window sums, readable over fast."""

    def __init__(self, strategy):
        self.strategy = strategy
        self.layout = strategy.layout
        self.gate = EventGate(strategy)
        self.symbols = {}
        self.last_trace = ()
        self._steps = _plan(strategy)
        self._by_source = self.layout.windows_by_source

    def step(self, event):
        inputs = self.gate.prepare(event)
        state = self.symbols.get(event.symbol)
        if state is None or (self.strategy.reset_on_session and state.session != event.session):
            state = SymbolState(self.layout, event.session)
        # Window statistics include the current event. Update them before any
        # node reads them; the source ring itself is pushed at commit.
        values = []
        windows = state.windows
        for i, run in enumerate(self._steps):
            value = run(state, values, inputs)
            values.append(value)
            for w in self._by_source.get(i, ()):
                window = windows[w]
                window.update(window.leaving(state.rings[i]), value)
        # Commit: nothing after this point can fail.
        for source, ring in state.rings.items():
            ring.push(values[source])
        for i in state.pairs:
            a, b = self.strategy.nodes[i].args
            state.pairs[i] = (values[a], values[b])
        state.session = event.session
        self.symbols[event.symbol] = state
        self.gate.commit(event)
        self.last_trace = tuple(values)
        return {name: values[index] for name, index in self.strategy.outputs}

    def run(self, events):
        for event in events:
            yield self.step(event)

    # ------------------------------------------------------------ snapshots
    # The snapshot holds raw history only. Window accumulators are derived
    # from it on restore, which is exact, so a restored engine is bit-identical.

    def snapshot(self):
        symbols = {}
        for symbol, state in self.symbols.items():
            symbols[symbol] = dict(
                session=state.session,
                histories={str(s): ring.items() for s, ring in state.rings.items()},
                pairs={str(i): list(p) for i, p in state.pairs.items()},
                cooldowns={str(i): n for i, n in state.counters.items()},
                ewms={str(i): list(e) for i, e in state.ewms.items()})
        return dict(version=2, strategy=self.strategy.fingerprint, gate=self.gate.snapshot(), symbols=symbols)

    def restore(self, snapshot):
        # Validate by rebuilding a fresh candidate. Failure leaves this instance intact.
        candidate = Interpreter(self.strategy)
        try:
            candidate.gate, candidate.symbols = _restore(self.strategy, snapshot)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError) as exc:
            if isinstance(exc, StrategyError):
                raise
            raise StrategyError("Malformed snapshot: %s" % exc) from exc
        self.gate, self.symbols = candidate.gate, candidate.symbols
        self.last_trace = ()


def _check_value(value, dtype):
    if value is None:
        return None
    if dtype == "bool":
        if type(value) is not bool:
            raise StrategyError("Invalid boolean history")
        return value
    if type(value) not in (int, float) or not math.isfinite(value):
        raise StrategyError("Invalid numeric history")
    return float(value)


def _keys(mapping, expected, what):
    if not isinstance(mapping, dict) or set(mapping) != {str(i) for i in expected}:
        raise StrategyError("Invalid snapshot %s layout" % what)


def _restore(strategy, snapshot):
    layout, nodes = strategy.layout, strategy.nodes
    if (not isinstance(snapshot, dict) or set(snapshot) != {"version", "strategy", "gate", "symbols"}
            or type(snapshot["version"]) is not int or snapshot["version"] != 2
            or snapshot["strategy"] != strategy.fingerprint):
        raise StrategyError("Snapshot version, fields or strategy fingerprint mismatch")
    raw = snapshot["gate"]
    if not isinstance(raw, dict) or set(raw) != {"last_seq", "last_available", "times"}:
        raise StrategyError("Invalid snapshot event gate")
    for key in ("last_seq", "last_available"):
        if type(raw[key]) is not int or not -1 <= raw[key] < 2**63:
            raise StrategyError("Invalid snapshot event position")
    symbols = snapshot["symbols"]
    if not isinstance(symbols, dict) or not isinstance(raw["times"], dict) or set(symbols) != set(raw["times"]):
        raise StrategyError("Snapshot symbols and event times differ")
    if not symbols:
        if raw["last_seq"] != -1 or raw["last_available"] != -1:
            raise StrategyError("Empty snapshot must have initial event position")
    elif raw["last_seq"] < 0 or raw["last_available"] < 0:
        raise StrategyError("Nonempty snapshot requires event position")
    gate = EventGate(strategy)
    gate.last_seq, gate.last_available = raw["last_seq"], raw["last_available"]
    restored = {}
    for symbol, state in symbols.items():
        timestamp = raw["times"][symbol]
        if (not isinstance(symbol, str) or not symbol or type(timestamp) is not int
                or not 0 <= timestamp <= raw["last_available"]):
            raise StrategyError("Invalid snapshot symbol or timestamp")
        if (not isinstance(state, dict) or set(state) != {"session", "histories", "pairs", "cooldowns", "ewms"}
                or not isinstance(state["session"], str)):
            raise StrategyError("Invalid snapshot state layout")
        _keys(state["histories"], [s for s, _, _ in layout.rings], "history")
        _keys(state["pairs"], layout.pairs, "crossing")
        _keys(state["cooldowns"], layout.counters, "cooldown")
        _keys(state["ewms"], layout.ewms, "ewm")
        target = SymbolState(layout, state["session"])
        # Every ring saw the same events, so each holds min(capacity, N) values.
        sizes = []
        for source, capacity, dtype in layout.rings:
            entries = state["histories"][str(source)]
            if not isinstance(entries, list) or not 1 <= len(entries) <= capacity:
                raise StrategyError("Invalid history in snapshot")
            sizes.append((len(entries), capacity))
            for entry in entries:
                target.rings[source].push(_check_value(entry, dtype))
        partial = min((n for n, cap in sizes if n < cap), default=None)
        if partial is not None and any(n != min(cap, partial) for n, cap in sizes):
            raise StrategyError("Snapshot histories disagree on event count")
        for w, (source, length, _) in enumerate(layout.windows):
            target.windows[w].rebuild(target.rings[source].items())
        for i in layout.pairs:
            pair = state["pairs"][str(i)]
            if not isinstance(pair, list) or len(pair) != 2:
                raise StrategyError("Invalid crossing history")
            target.pairs[i] = tuple(_check_value(v, "float64") for v in pair)
        for i in layout.counters:
            value = state["cooldowns"][str(i)]
            if type(value) is not int or not 0 <= value <= nodes[i].config["periods"]:
                raise StrategyError("Invalid snapshot cooldown")
            target.counters[i] = value
        for i in layout.ewms:
            entry = state["ewms"][str(i)]
            if (not isinstance(entry, list) or len(entry) != 3 or type(entry[0]) is not int or entry[0] < 0
                    or any(type(x) not in (int, float) or not math.isfinite(x) for x in entry[1:])):
                raise StrategyError("Invalid snapshot ewm state")
            count, mean, weight = entry[0], float(entry[1]), float(entry[2])
            if (count == 0) != (mean == 0.0 and math.copysign(1, mean) > 0 and weight == 0.0) or (count and weight < 1):
                raise StrategyError("Invalid snapshot ewm state")
            target.ewms[i] = [count, mean, weight]
        restored[symbol] = target
    gate.times = {symbol: raw["times"][symbol] for symbol in symbols}
    return gate, restored
