"""Deterministic reference execution with explicit event validation and snapshots."""
from collections import deque
from dataclasses import dataclass
import copy
import math
from .ir import StrategyError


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


def calculate(op, args):
    if op == "is_valid":
        return args[0] is not None
    if op == "mask":
        return args[0] if args[1] is True else None
    if op == "where":
        return None if args[0] is None else args[1] if args[0] else args[2]
    # Boolean operations deliberately propagate invalid values, without short circuit.
    if any(x is None for x in args):
        return None
    a = args[0]
    b = args[1] if len(args) > 1 else None
    if op == "add": return finite(a + b)
    if op == "sub": return finite(a - b)
    if op == "mul": return finite(a * b)
    if op == "div": return finite(a / b) if b != 0 else None
    if op == "neg": return -a
    if op == "abs": return abs(a)
    if op == "gt": return a > b
    if op == "ge": return a >= b
    if op == "lt": return a < b
    if op == "le": return a <= b
    if op == "eq": return a == b
    if op == "and": return a and b
    if op == "or": return a or b
    if op == "not": return not a
    raise StrategyError("Unimplemented operator " + op)


class Interpreter:
    def __init__(self, strategy):
        self.strategy = strategy
        self.gate = EventGate(strategy)
        self.symbols = {}
        self.last_trace = ()

    def step(self, event):
        inputs = self.gate.prepare(event)
        state = self.symbols.get(event.symbol)
        if state is None or (self.strategy.reset_on_session and state["session"] != event.session):
            state = {"session": event.session, "histories": {}, "cooldowns": {}}
        values = []
        # All inputs have passed validation before any operator changes state.
        for i, node in enumerate(self.strategy.nodes):
            args = [values[a] for a in node.args]
            c, op = node.config, node.op
            if op == "input":
                value = inputs[c["field"]]
            elif op == "constant":
                value = c["value"] if node.dtype == "bool" else float(c["value"])
            elif op in ("lag", "rolling_sum", "rolling_mean", "crosses_above"):
                length = c.get("window", c.get("periods", 1))
                history = state["histories"].setdefault(i, deque(maxlen=length))
                if op == "lag":
                    value = history[0] if len(history) == length else None
                    history.append(args[0])
                elif op == "crosses_above":
                    previous = history[0] if history else (None, None)
                    all_args = (*previous, *args)
                    value = None if any(a is None for a in all_args) else previous[0] <= previous[1] and args[0] > args[1]
                    history.append(tuple(args))
                else:
                    history.append(args[0])
                    valid = [x for x in history if x is not None]
                    # Explicit accumulation order is shared with the native contract.
                    total = 0.0
                    for x in valid:
                        total += x
                    value = None
                    if len(valid) >= c["min_valid"]:
                        value = finite(total / len(valid) if op == "rolling_mean" else total)
            elif op == "cooldown":
                remaining = state["cooldowns"].get(i, 0)
                value = None if args[0] is None else bool(args[0] and remaining == 0)
                state["cooldowns"][i] = c["periods"] if value else max(0, remaining - 1)
            else:
                value = calculate(op, args)
            values.append(value)
        state["session"] = event.session
        self.symbols[event.symbol] = state
        self.gate.commit(event)
        self.last_trace = tuple(values)
        return {name: values[index] for name, index in self.strategy.outputs}

    def run(self, events):
        for event in events:
            yield self.step(event)

    def snapshot(self):
        symbols = {}
        for symbol, state in self.symbols.items():
            symbols[symbol] = dict(session=state["session"],
                                   histories={str(i): list(h) for i, h in state["histories"].items()},
                                   cooldowns={str(i): n for i, n in state["cooldowns"].items()})
        return dict(version=1, strategy=self.strategy.fingerprint, gate=self.gate.snapshot(), symbols=symbols)

    def restore(self, snapshot):
        # Validate by rebuilding a fresh candidate. Failure leaves this instance intact.
        candidate = Interpreter(self.strategy)
        try:
            if (set(snapshot) != {"version", "strategy", "gate", "symbols"}
                    or type(snapshot["version"]) is not int or snapshot["version"] != 1
                    or snapshot["strategy"] != self.strategy.fingerprint):
                raise StrategyError("Snapshot version, fields or strategy fingerprint mismatch")
            gate = snapshot["gate"]
            if set(gate) != {"last_seq", "last_available", "times"}:
                raise StrategyError("Invalid snapshot event gate")
            for key in ("last_seq", "last_available"):
                if type(gate[key]) is not int or not -1 <= gate[key] < 2**63:
                    raise StrategyError("Invalid snapshot event position")
            symbols = snapshot["symbols"]
            if not isinstance(symbols, dict) or not isinstance(gate["times"], dict):
                raise StrategyError("Invalid snapshot symbol mapping")
            if set(symbols) != set(gate["times"]):
                raise StrategyError("Snapshot symbols and event times differ")
            if not symbols:
                if gate["last_seq"] != -1 or gate["last_available"] != -1:
                    raise StrategyError("Empty snapshot must have initial event position")
            elif gate["last_seq"] < 0 or gate["last_available"] < 0:
                raise StrategyError("Nonempty snapshot requires event position")
            history_nodes = {str(i): n for i, n in enumerate(self.strategy.nodes)
                             if n.op in ("lag", "rolling_sum", "rolling_mean", "crosses_above")}
            cooldown_nodes = {str(i): n for i, n in enumerate(self.strategy.nodes) if n.op == "cooldown"}

            def check_value(value, dtype):
                if value is None:
                    return
                if dtype == "bool":
                    if type(value) is not bool:
                        raise StrategyError("Invalid boolean history")
                elif type(value) not in (int, float) or not math.isfinite(value):
                    raise StrategyError("Invalid numeric history")

            candidate.gate.last_seq = gate["last_seq"]
            candidate.gate.last_available = gate["last_available"]
            candidate.gate.times = copy.deepcopy(gate["times"])
            for symbol, state in symbols.items():
                timestamp = gate["times"][symbol]
                if (not isinstance(symbol, str) or not symbol or type(timestamp) is not int
                        or not 0 <= timestamp <= gate["last_available"]):
                    raise StrategyError("Invalid snapshot symbol or timestamp")
                if (set(state) != {"session", "histories", "cooldowns"}
                        or not isinstance(state["session"], str)
                        or not isinstance(state["histories"], dict)
                        or not isinstance(state["cooldowns"], dict)
                        or set(state["histories"]) != set(history_nodes)
                        or set(state["cooldowns"]) != set(cooldown_nodes)):
                    raise StrategyError("Invalid snapshot state layout")
                histories = {}
                for key, entries in state["histories"].items():
                    i = int(key)
                    node = history_nodes[key]
                    c = node.config
                    length = c.get("window", c.get("periods", 1))
                    if not isinstance(entries, (list, tuple)) or not 1 <= len(entries) <= length:
                        raise StrategyError("Invalid history in snapshot")
                    normalized = []
                    for entry in entries:
                        if node.op == "crosses_above":
                            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                                raise StrategyError("Invalid crossing history")
                            for value in entry:
                                check_value(value, "float64")
                            normalized.append(tuple(None if v is None else float(v) for v in entry))
                        else:
                            dtype = self.strategy.nodes[node.args[0]].dtype
                            check_value(entry, dtype)
                            normalized.append(float(entry) if entry is not None and dtype == "float64" else entry)
                    histories[i] = deque(normalized, maxlen=length)
                for key, value in state["cooldowns"].items():
                    if type(value) is not int or not 0 <= value <= cooldown_nodes[key].config["periods"]:
                        raise StrategyError("Invalid snapshot cooldown")
                candidate.symbols[symbol] = dict(session=state["session"], histories=histories,
                                                 cooldowns={int(k): v for k, v in state["cooldowns"].items()})
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError) as exc:
            raise StrategyError("Malformed snapshot: %s" % exc) from exc
        self.gate, self.symbols = candidate.gate, candidate.symbols
        self.last_trace = ()
