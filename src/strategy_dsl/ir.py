"""Versioned, validated graph shared by the reference and native backends."""
from dataclasses import dataclass
import hashlib
import json
import math
from typing import Tuple


class StrategyError(ValueError):
    pass


OPS = {
    "input": 0, "constant": 0, "add": 2, "sub": 2, "mul": 2,
    "div": 2, "neg": 1, "abs": 1, "gt": 2, "ge": 2, "lt": 2,
    "le": 2, "eq": 2, "and": 2, "or": 2, "not": 1, "where": 3,
    "lag": 1, "rolling_sum": 1, "rolling_mean": 1, "crosses_above": 2,
    "cooldown": 1, "is_valid": 1, "mask": 2,
}


@dataclass(frozen=True)
class Node:
    op: str
    args: Tuple[int, ...]
    dtype: str
    options: tuple = ()
    source: str = ""

    @property
    def config(self):
        return dict(self.options)

    def to_dict(self):
        return dict(op=self.op, args=list(self.args), dtype=self.dtype,
                    options=self.config, source=self.source)


@dataclass(frozen=True)
class Strategy:
    name: str
    nodes: Tuple[Node, ...]
    outputs: Tuple[Tuple[str, int], ...]
    reset_on_session: bool = False
    version: int = 1

    def __post_init__(self):
        self.validate()

    def validate(self):
        if type(self.version) is not int or self.version != 1:
            raise StrategyError("Unsupported IR version")
        if not isinstance(self.name, str) or not self.name:
            raise StrategyError("Strategy name must be nonempty")
        if type(self.reset_on_session) is not bool:
            raise StrategyError("reset_on_session must be boolean")
        if not self.nodes or not self.outputs:
            raise StrategyError("Strategy requires nodes and outputs")
        inputs = {}
        for i, n in enumerate(self.nodes):
            if (not isinstance(n, Node) or not isinstance(n.op, str) or not isinstance(n.dtype, str)
                    or not isinstance(n.source, str) or not isinstance(n.args, tuple)
                    or not isinstance(n.options, tuple)
                    or any(not isinstance(p, tuple) or len(p) != 2 or not isinstance(p[0], str) for p in n.options)):
                raise StrategyError("Malformed IR node %d" % i)
            prefix = "node %d (%s, %s)" % (i, n.op, n.source)
            if n.op not in OPS or len(n.args) != OPS[n.op]:
                raise StrategyError(prefix + ": unknown operator or wrong arity")
            if any(type(a) is not int or a < 0 or a >= i for a in n.args):
                raise StrategyError(prefix + ": operands must reference earlier nodes")
            if n.dtype not in ("float64", "bool"):
                raise StrategyError(prefix + ": unsupported dtype")
            c = n.config
            types = [self.nodes[a].dtype for a in n.args]
            expected_options = set()
            if n.op == "input":
                expected_options = {"field"}
                field = c.get("field")
                if not isinstance(field, str) or not field:
                    raise StrategyError(prefix + ": missing input field")
                if field in inputs and inputs[field] != n.dtype:
                    raise StrategyError(prefix + ": conflicting input types")
                inputs[field] = n.dtype
                expected = n.dtype
            elif n.op == "constant":
                expected_options = {"value"}
                value = c.get("value")
                if n.dtype == "bool":
                    good = type(value) is bool
                else:
                    try:
                        good = type(value) in (float, int) and math.isfinite(value)
                    except OverflowError:
                        good = False
                if not good:
                    raise StrategyError(prefix + ": invalid constant")
                expected = n.dtype
            elif n.op == "is_valid":
                expected = "bool"
            elif n.op == "mask":
                if types[1] != "bool":
                    raise StrategyError(prefix + ": mask requires a boolean condition")
                expected = types[0]
            elif n.op in ("and", "or", "not", "cooldown"):
                if any(t != "bool" for t in types):
                    raise StrategyError(prefix + ": boolean operands required")
                expected = "bool"
            elif n.op == "where":
                if types[0] != "bool" or types[1] != types[2]:
                    raise StrategyError(prefix + ": where needs boolean condition and matching branches")
                expected = types[1]
            elif n.op == "lag":
                expected = types[0]
            elif n.op == "eq":
                if types[0] != types[1]:
                    raise StrategyError(prefix + ": equality requires matching types")
                expected = "bool"
            else:
                if any(t != "float64" for t in types):
                    raise StrategyError(prefix + ": numeric operands required")
                expected = "bool" if n.op in ("gt", "ge", "lt", "le", "eq", "crosses_above") else "float64"
            if n.dtype != expected:
                raise StrategyError(prefix + ": incorrect result type")
            if n.op in ("lag", "rolling_sum", "rolling_mean", "cooldown"):
                expected_options = {"periods"} if n.op in ("lag", "cooldown") else {"window", "min_valid"}
                if any(type(c.get(k)) is not int or c[k] < 1 for k in expected_options):
                    raise StrategyError(prefix + ": positive integer window/periods required")
                if "window" in c and c["min_valid"] > c["window"]:
                    raise StrategyError(prefix + ": min_valid exceeds window")
                if max(c.values()) > 1_000_000:
                    raise StrategyError(prefix + ": state window exceeds supported limit")
            if set(c) != expected_options or len(n.options) != len(c):
                raise StrategyError(prefix + ": invalid options")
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

    def to_dict(self):
        return dict(version=self.version, name=self.name, reset_on_session=self.reset_on_session,
                    nodes=[n.to_dict() for n in self.nodes], outputs=dict(self.outputs))

    @classmethod
    def from_dict(cls, data):
        required = {"version", "name", "reset_on_session", "nodes", "outputs"}
        if not isinstance(data, dict) or set(data) != required:
            raise StrategyError("Invalid IR envelope fields")
        try:
            if not isinstance(data["nodes"], list) or not isinstance(data["outputs"], dict):
                raise StrategyError("Invalid IR nodes or outputs")
            nodes = []
            for n in data["nodes"]:
                if set(n) != {"op", "args", "dtype", "options", "source"}:
                    raise StrategyError("Invalid node fields")
                nodes.append(Node(n["op"], tuple(n["args"]), n["dtype"],
                                  tuple(sorted(n["options"].items())), n["source"]))
            return cls(data["name"], tuple(nodes), tuple(data["outputs"].items()),
                       data["reset_on_session"], data["version"])
        except (KeyError, TypeError, AttributeError) as exc:
            raise StrategyError("Malformed strategy IR: %s" % exc) from exc

    @property
    def fingerprint(self):
        data = self.to_dict()
        # Debug locations do not change the strategy's semantics.
        for node in data["nodes"]:
            node.pop("source")
        return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()
