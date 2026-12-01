"""Versioned, validated graph shared by the reference and native backends.

IR v2 differs from v1 in one numeric rule: rolling sums are exact and rounded
once (v1 accumulated sequentially). v1 files are rejected rather than silently
reinterpreted; rebuild them from Python.
"""
from dataclasses import dataclass, replace
from functools import cached_property
import hashlib
import json
from typing import Tuple

from .errors import StrategyError
from .ops import OPS

VERSION = 2
NODE_FIELDS = {"op", "args", "dtype", "options", "source", "name"}


@dataclass(frozen=True)
class Node:
    op: str
    args: Tuple[int, ...]
    dtype: str
    options: tuple = ()
    source: str = ""
    name: str = ""      # debug label; like source, not part of the fingerprint

    @property
    def config(self):
        return dict(self.options)

    @property
    def label(self):
        return self.name or self.op

    def to_dict(self):
        return dict(op=self.op, args=list(self.args), dtype=self.dtype,
                    options=self.config, source=self.source, name=self.name)


@dataclass(frozen=True)
class Layout:
    """Per-symbol state, derived from the graph and shared by every backend.

    rings    (source, capacity, dtype): recent values of a node read by lag/window ops.
             Rings are pushed when the event commits, so during a step they hold
             only earlier events: lag(k) reads back(k-1).
    windows  (source, length, features): one exact accumulator per (source, length);
             rolling_sum/mean/var/min/max nodes over the same window share it
    pairs    crossing nodes, holding the previous (a, b)
    counters cooldown nodes
    ewms     ewm_mean nodes
    """
    rings: tuple
    windows: tuple
    window_of: dict
    pairs: tuple
    counters: tuple
    ewms: tuple

    @property
    def windows_by_source(self):
        result = {}
        for index, (source, length, features) in enumerate(self.windows):
            result.setdefault(source, []).append(index)
        return result

    def describe(self):
        return dict(rings=[dict(node=s, capacity=c) for s, c, _ in self.rings],
                    windows=[dict(node=s, length=n, features=sorted(f)) for s, n, f in self.windows],
                    pairs=list(self.pairs), counters=list(self.counters), ewms=list(self.ewms))


@dataclass(frozen=True)
class Strategy:
    name: str
    nodes: Tuple[Node, ...]
    outputs: Tuple[Tuple[str, int], ...]
    reset_on_session: bool = False
    version: int = VERSION

    def __post_init__(self):
        self.validate()

    def validate(self):
        if type(self.version) is not int or self.version != VERSION:
            raise StrategyError("Unsupported IR version %r; expected %d. IR v1 summed rolling windows "
                                "sequentially; rebuild the strategy from Python" % (self.version, VERSION))
        if not isinstance(self.name, str) or not self.name:
            raise StrategyError("Strategy name must be nonempty")
        if type(self.reset_on_session) is not bool:
            raise StrategyError("reset_on_session must be boolean")
        if not self.nodes or not self.outputs:
            raise StrategyError("Strategy requires nodes and outputs")
        inputs = {}
        for i, n in enumerate(self.nodes):
            if (not isinstance(n, Node) or not isinstance(n.op, str) or not isinstance(n.dtype, str)
                    or not isinstance(n.source, str) or not isinstance(n.name, str)
                    or not isinstance(n.args, tuple) or not isinstance(n.options, tuple)
                    or any(not isinstance(p, tuple) or len(p) != 2 or not isinstance(p[0], str) for p in n.options)):
                raise StrategyError("Malformed IR node %d" % i)
            prefix = "node %d (%s, %s)" % (i, n.label, n.source)
            if n.op not in OPS or len(n.args) != OPS[n.op].arity:
                raise StrategyError(prefix + ": unknown operator or wrong arity")
            if any(type(a) is not int or a < 0 or a >= i for a in n.args):
                raise StrategyError(prefix + ": operands must reference earlier nodes")
            c = n.config
            if len(n.options) != len(c):
                raise StrategyError(prefix + ": duplicate options")
            try:
                expected = OPS[n.op].infer([self.nodes[a].dtype for a in n.args], c, n.dtype)
            except StrategyError as exc:
                raise StrategyError("%s: %s" % (prefix, exc)) from None
            if n.dtype != expected:
                raise StrategyError(prefix + ": incorrect result type")
            if n.op == "input":
                if inputs.setdefault(c["field"], n.dtype) != n.dtype:
                    raise StrategyError(prefix + ": conflicting input types")
        names = set()
        for name, index in self.outputs:
            if not isinstance(name, str) or not name or name in names:
                raise StrategyError("Output names must be nonempty and unique")
            if type(index) is not int or not 0 <= index < len(self.nodes):
                raise StrategyError("Invalid output node")
            names.add(name)

    @property
    def fields(self):
        return tuple(dict.fromkeys(n.config["field"] for n in self.nodes if n.op == "input"))

    @cached_property
    def layout(self):
        capacity, windows, window_of = {}, {}, {}
        pairs, counters, ewms = [], [], []
        for i, n in enumerate(self.nodes):
            kind, c = OPS[n.op].state, n.config
            if kind == "lag":
                source = n.args[0]
                capacity[source] = max(capacity.get(source, 0), c["periods"])
            elif kind == "window":
                source = n.args[0]
                capacity[source] = max(capacity.get(source, 0), c["window"])
                key = (source, c["window"])
                windows.setdefault(key, set()).add(OPS[n.op].feature)
                window_of[i] = key
            elif kind == "pair":
                pairs.append(i)
            elif kind == "counter":
                counters.append(i)
            elif kind == "ewm":
                ewms.append(i)
        ordered = sorted(windows)
        position = {key: k for k, key in enumerate(ordered)}
        return Layout(rings=tuple((s, capacity[s], self.nodes[s].dtype) for s in sorted(capacity)),
                      windows=tuple((s, n, frozenset(windows[(s, n)])) for s, n in ordered),
                      window_of={i: position[key] for i, key in window_of.items()},
                      pairs=tuple(pairs), counters=tuple(counters), ewms=tuple(ewms))

    def to_dict(self):
        return dict(version=self.version, name=self.name, reset_on_session=self.reset_on_session,
                    nodes=[n.to_dict() for n in self.nodes], outputs=dict(self.outputs))

    @classmethod
    def from_dict(cls, data):
        required = {"version", "name", "reset_on_session", "nodes", "outputs"}
        if not isinstance(data, dict) or set(data) != required:
            raise StrategyError("Invalid IR envelope fields")
        if data["version"] != VERSION:
            raise StrategyError("Unsupported IR version %r; expected %d. IR v1 summed rolling windows "
                                "sequentially; rebuild the strategy from Python" % (data["version"], VERSION))
        try:
            if not isinstance(data["nodes"], list) or not isinstance(data["outputs"], dict):
                raise StrategyError("Invalid IR nodes or outputs")
            nodes = []
            for n in data["nodes"]:
                if set(n) != NODE_FIELDS:
                    raise StrategyError("Invalid node fields")
                nodes.append(Node(n["op"], tuple(n["args"]), n["dtype"],
                                  tuple(sorted(n["options"].items())), n["source"], n["name"]))
            return cls(data["name"], tuple(nodes), tuple(data["outputs"].items()),
                       data["reset_on_session"], data["version"])
        except (KeyError, TypeError, AttributeError) as exc:
            raise StrategyError("Malformed strategy IR: %s" % exc) from exc

    @cached_property
    def fingerprint(self):
        data = self.to_dict()
        # Debug labels and locations do not change the strategy's semantics.
        for node in data["nodes"]:
            del node["source"], node["name"]
        return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


# ---------------------------------------------------------------- optimizer

def _option_key(node):
    """Options as a hashable key. Float constants compare by bit pattern: 0.0 != -0.0."""
    items = []
    for key, value in node.options:
        if node.op == "constant" and node.dtype == "float64":
            value = float(value).hex()
        elif type(value) is float:
            value = value.hex()
        items.append((key, type(value).__name__, value))
    return tuple(items)


def _constant(node):
    value = node.config["value"]
    return value if node.dtype == "bool" else float(value)


def optimize(nodes, outputs):
    """Constant folding, common-subexpression elimination and dead-node removal.

    Folding only uses stateless, pure operators, evaluated by the same reference
    code that executes them at run time, so it cannot change a result. Merged
    nodes keep the first source location and first non-empty name.
    """
    merged, seen, remap = [], {}, {}
    for i, node in enumerate(nodes):
        spec = OPS[node.op]
        args = tuple(remap[a] for a in node.args)
        if spec.foldable and args and all(merged[a].op == "constant" for a in args):
            value = spec.evaluate(node.config)(*[_constant(merged[a]) for a in args])
            if value is not None:   # an invalid result has no constant form; keep the node
                node, args = Node("constant", (), node.dtype, (("value", value),), node.source, node.name), ()
        if spec.commutative:
            args = tuple(sorted(args))
        key = (node.op, args, node.dtype, _option_key(node))
        if key in seen:
            j = seen[key]
            if node.name and not merged[j].name:
                merged[j] = replace(merged[j], name=node.name)
            remap[i] = j
            continue
        seen[key] = remap[i] = len(merged)
        merged.append(replace(node, args=args))
    outputs = tuple((name, remap[index]) for name, index in outputs)
    reachable, pending = set(), [index for _, index in outputs]
    while pending:
        index = pending.pop()
        if index not in reachable:
            reachable.add(index)
            pending.extend(merged[index].args)
    order = {old: new for new, old in enumerate(sorted(reachable))}
    nodes = tuple(replace(merged[i], args=tuple(order[a] for a in merged[i].args)) for i in sorted(reachable))
    return nodes, tuple((name, order[index]) for name, index in outputs)
