"""Versioned, validated graph shared by the reference and native backends."""
from dataclasses import dataclass
import hashlib
import json
from typing import Tuple


from .errors import StrategyError
from .ops import OPS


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
            if n.op not in OPS or len(n.args) != OPS[n.op].arity:
                raise StrategyError(prefix + ": unknown operator or wrong arity")
            if any(type(a) is not int or a < 0 or a >= i for a in n.args):
                raise StrategyError(prefix + ": operands must reference earlier nodes")
            if n.dtype not in ("float64", "bool"):
                raise StrategyError(prefix + ": unsupported dtype")
            c = n.config
            types = [self.nodes[a].dtype for a in n.args]
            try:
                expected = OPS[n.op].infer(types, c, n.dtype)
            except StrategyError as exc:
                raise StrategyError("%s: %s" % (prefix, exc)) from None
            if n.dtype != expected or len(n.options) != len(c):
                raise StrategyError(prefix + ": incorrect result type or duplicate options")
            if n.op == "input":
                field = c["field"]
                if field in inputs and inputs[field] != n.dtype:
                    raise StrategyError(prefix + ": conflicting input types")
                inputs[field] = n.dtype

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
