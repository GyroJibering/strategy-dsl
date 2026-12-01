"""Operator validation shared by graph construction and IR loading.

Reference execution, lowering and snapshot codecs still use the v1 paths.
"""
from dataclasses import dataclass
import math
from .errors import StrategyError


def numeric(types, dtype):
    if any(t != "float64" for t in types):
        raise StrategyError("numeric operands required")
    return "float64"


def boolean(types, dtype):
    if any(t != "bool" for t in types):
        raise StrategyError("boolean operands required")
    return "bool"


def comparison(types, dtype):
    numeric(types, dtype)
    return "bool"


def matching(types, dtype):
    if types[0] != types[1]:
        raise StrategyError("equality requires matching types")
    return "bool"


def selection(types, dtype):
    if types[0] != "bool" or types[1] != types[2]:
        raise StrategyError("where needs boolean condition and matching branches")
    return types[1]


def masked(types, dtype):
    if types[1] != "bool":
        raise StrategyError("mask requires a boolean condition")
    return types[0]


def positive(value):
    return type(value) is int and 1 <= value <= 1_000_000


def constant(config, dtype):
    value = config["value"]
    try:
        good = type(value) is bool if dtype == "bool" else type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        good = False
    if not good:
        raise StrategyError("invalid constant")


def window(config, dtype):
    if config["min_valid"] > config["window"]:
        raise StrategyError("min_valid exceeds window")


@dataclass(frozen=True)
class OpSpec:
    name: str
    arity: int
    type_rule: object
    options: tuple = ()
    check: object = None

    def infer(self, types, config, dtype="float64"):
        if len(types) != self.arity:
            raise StrategyError(self.name + ": wrong arity")
        if dtype not in ("bool", "float64") or any(t not in ("bool", "float64") for t in types):
            raise StrategyError(self.name + ": unsupported dtype")
        if set(config) != {key for key, rule in self.options}:
            raise StrategyError(self.name + ": invalid options")
        for key, rule in self.options:
            if not rule(config[key]):
                raise StrategyError(self.name + ": invalid " + key)
        if self.check:
            self.check(config, dtype)
        return self.type_rule(types, dtype)


OPS = {}


def register(name, arity, rule, options=(), check=None):
    if name in OPS:
        raise StrategyError("Duplicate operator: " + name)
    OPS[name] = OpSpec(name, arity, rule, options, check)


register("input", 0, lambda t, d: d,
         (("field", lambda v: isinstance(v, str) and bool(v)),))
register("constant", 0, lambda t, d: d, (("value", lambda v: True),), constant)
for name in ("add", "sub", "mul", "div"):
    register(name, 2, numeric)
for name in ("neg", "abs"):
    register(name, 1, numeric)
for name in ("gt", "ge", "lt", "le", "crosses_above"):
    register(name, 2, comparison)
register("eq", 2, matching)
for name in ("and", "or"):
    register(name, 2, boolean)
register("not", 1, boolean)
register("where", 3, selection)
register("mask", 2, masked)
register("is_valid", 1, lambda t, d: "bool")
register("lag", 1, lambda t, d: t[0], (("periods", positive),))
register("cooldown", 1, boolean, (("periods", positive),))
for name in ("rolling_sum", "rolling_mean"):
    register(name, 1, numeric, (("window", positive), ("min_valid", positive)), window)


def get_op(name):
    try:
        return OPS[name]
    except (KeyError, TypeError) as exc:
        raise StrategyError("Unknown operator: %s" % name) from exc
