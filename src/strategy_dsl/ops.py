"""Operator registry: the single definition of every IR operator.

Each entry declares arity, option schema and type rule, plus how it executes.
Stateless operators carry a Python evaluator and a C++ expression. Stateful
operators name one of a small, fixed set of state kinds that both backends
implement once:

    lag     reads the ring buffer of its source node
    window  reads a statistic of the shared rolling window over its source
    pair    remembers the previous pair of operands (crossings)
    counter cooldown counter
    ewm     exponentially weighted mean state

A new stateless operator, window statistic or crossing predicate is one
register() call. A new state kind needs backend work in runtime.py and
native_runtime.hpp, by design.
"""
from dataclasses import dataclass
import math

from .errors import StrategyError

DTYPES = ("bool", "float64")
MAX_WINDOW = 1_000_000


def finite(value):
    return value if value is not None and math.isfinite(value) else None


# ---------------------------------------------------------------- type rules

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


def declared(types, dtype):
    return dtype


# ------------------------------------------------------------ option checks

def positive(value):
    return type(value) is int and 1 <= value <= MAX_WINDOW


def ddof(value):
    return type(value) is int and value in (0, 1)


def alpha(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 < value <= 1


def flag(value):
    return type(value) is bool


def field(value):
    return isinstance(value, str) and bool(value)


def check_constant(config, dtype):
    value = config["value"]
    try:
        good = type(value) is bool if dtype == "bool" else type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        good = False
    if not good:
        raise StrategyError("invalid constant")


def check_window(config, dtype):
    if config["min_valid"] > config["window"]:
        raise StrategyError("min_valid exceeds window")


@dataclass(frozen=True)
class OpSpec:
    name: str
    arity: int
    type_rule: object
    options: tuple = ()
    check: object = None
    state: str = None            # None for stateless; see module docstring
    evaluate: object = None      # stateless/pair: config -> callable(*values)
    cpp: object = None           # stateless/pair: (config, operand names) -> C++ expression
    feature: str = None          # window: "sum" | "squares" | "low" | "high"
    read: object = None          # window: (window, config) -> value
    cpp_read: object = None      # window: (window expression, config) -> C++ expression
    commutative: bool = False

    def infer(self, types, config, dtype="float64"):
        if len(types) != self.arity:
            raise StrategyError(self.name + ": wrong arity")
        if dtype not in DTYPES or any(t not in DTYPES for t in types):
            raise StrategyError(self.name + ": unsupported dtype")
        if set(config) != {key for key, rule in self.options}:
            raise StrategyError(self.name + ": invalid options")
        for key, rule in self.options:
            if not rule(config[key]):
                raise StrategyError(self.name + ": invalid " + key)
        if self.check:
            self.check(config, dtype)
        return self.type_rule(types, dtype)

    @property
    def foldable(self):
        """Pure and stateless: safe to evaluate at build time on constant operands."""
        return self.state is None and self.evaluate is not None


OPS = {}


def register(name, arity, rule, options=(), **kwargs):
    if name in OPS:
        raise StrategyError("Duplicate operator: " + name)
    OPS[name] = OpSpec(name, arity, rule, options, **kwargs)


def get_op(name):
    try:
        return OPS[name]
    except (KeyError, TypeError) as exc:
        raise StrategyError("Unknown operator: %s" % name) from exc


# ------------------------------------------------------------ stateless ops
# Invalid (None) operands make the result invalid unless an operator says
# otherwise. No short circuit: False & None is None.

def strict(function):
    def evaluate(config):
        def run(*values):
            if any(v is None for v in values):
                return None
            return function(*values)
        return run
    return evaluate


def lowered(valid, expression, result="number"):
    """C++ for an operator that is valid when `valid` holds."""
    def cpp(config, a):
        return "(%s) ? %s(%s) : invalid()" % (valid.format(*a), result, expression.format(*a))
    return cpp


register("input", 0, declared, (("field", field),))
register("constant", 0, declared, (("value", lambda v: True),), check=check_constant)

for name, symbol, function in (("add", "+", lambda a, b: finite(a + b)),
                               ("sub", "-", lambda a, b: finite(a - b)),
                               ("mul", "*", lambda a, b: finite(a * b))):
    register(name, 2, numeric, evaluate=strict(function), commutative=name != "sub",
             cpp=lowered("{0}.valid && {1}.valid", "{0}.value %s {1}.value" % symbol))
register("div", 2, numeric, evaluate=strict(lambda a, b: finite(a / b) if b != 0 else None),
         cpp=lowered("{0}.valid && {1}.valid && {1}.value != 0.0", "{0}.value / {1}.value"))
register("neg", 1, numeric, evaluate=strict(lambda a: -a), cpp=lowered("{0}.valid", "-{0}.value"))
register("abs", 1, numeric, evaluate=strict(abs), cpp=lowered("{0}.valid", "std::abs({0}.value)"))
# sqrt is the only transcendental-looking function IEEE 754 requires to be
# correctly rounded, so it is bitwise portable. log/exp/pow are deliberately
# absent: libm results differ between macOS and glibc in the last bit.
register("sqrt", 1, numeric, evaluate=strict(lambda a: math.sqrt(a) if a >= 0 else None),
         cpp=lowered("{0}.valid && {0}.value >= 0.0", "std::sqrt({0}.value)"))

for name, symbol, function in (("gt", ">", lambda a, b: a > b), ("ge", ">=", lambda a, b: a >= b),
                               ("lt", "<", lambda a, b: a < b), ("le", "<=", lambda a, b: a <= b)):
    register(name, 2, comparison, evaluate=strict(function),
             cpp=lowered("{0}.valid && {1}.valid", "{0}.value %s {1}.value" % symbol, "boolean"))
register("eq", 2, matching, evaluate=strict(lambda a, b: a == b), commutative=True,
         cpp=lowered("{0}.valid && {1}.valid", "{0}.value == {1}.value", "boolean"))
register("and", 2, boolean, evaluate=strict(lambda a, b: a and b), commutative=True,
         cpp=lowered("{0}.valid && {1}.valid", "{0}.value != 0 && {1}.value != 0", "boolean"))
register("or", 2, boolean, evaluate=strict(lambda a, b: a or b), commutative=True,
         cpp=lowered("{0}.valid && {1}.valid", "{0}.value != 0 || {1}.value != 0", "boolean"))
register("not", 1, boolean, evaluate=strict(lambda a: not a),
         cpp=lowered("{0}.valid", "{0}.value == 0", "boolean"))

register("where", 3, selection,
         evaluate=lambda config: lambda c, yes, no: None if c is None else yes if c else no,
         cpp=lambda config, a: "choose(%s, %s, %s)" % tuple(a))
register("is_valid", 1, lambda t, d: "bool", evaluate=lambda config: lambda x: x is not None,
         cpp=lambda config, a: "boolean(%s.valid)" % a[0])
register("mask", 2, masked, evaluate=lambda config: lambda x, c: x if c is True else None,
         cpp=lambda config, a: "(%s.valid && %s.value != 0) ? %s : invalid()" % (a[1], a[1], a[0]))


# ------------------------------------------------------------- stateful ops

register("lag", 1, lambda t, d: t[0], (("periods", positive),), state="lag")
register("cooldown", 1, boolean, (("periods", positive),), state="counter")

# crossings see (previous a, previous b, a, b); all four must be valid.
register("crosses_above", 2, comparison, state="pair",
         evaluate=strict(lambda pa, pb, a, b: pa <= pb and a > b),
         cpp=lowered("{0}.valid && {1}.valid && {2}.valid && {3}.valid",
                     "{0}.value <= {1}.value && {2}.value > {3}.value", "boolean"))
register("crosses_below", 2, comparison, state="pair",
         evaluate=strict(lambda pa, pb, a, b: pa >= pb and a < b),
         cpp=lowered("{0}.valid && {1}.valid && {2}.valid && {3}.valid",
                     "{0}.value >= {1}.value && {2}.value < {3}.value", "boolean"))

WINDOW = (("window", positive), ("min_valid", positive))


def check_variance(config, dtype):
    check_window(config, dtype)
    if config["min_valid"] <= config["ddof"]:
        raise StrategyError("rolling_var needs min_valid > ddof")


def window_op(name, feature, read, cpp_read, extra=(), check=check_window):
    def gated(window, config):
        return read(window, config) if window.count >= config["min_valid"] else None

    def cpp_gated(window, config):
        return "%s.count >= %d ? %s : invalid()" % (window, config["min_valid"], cpp_read(window, config))
    register(name, 1, numeric, WINDOW + extra, check=check, state="window",
             feature=feature, read=gated, cpp_read=cpp_gated)


window_op("rolling_sum", "sum", lambda w, c: w.sum(), lambda w, c: w + ".sum()")
window_op("rolling_mean", "sum", lambda w, c: w.mean(), lambda w, c: w + ".mean()")
window_op("rolling_var", "squares", lambda w, c: w.variance(c["ddof"]),
          lambda w, c: "%s.variance(%d)" % (w, c["ddof"]), (("ddof", ddof),), check_variance)
window_op("rolling_min", "low", lambda w, c: w.minimum(), lambda w, c: w + ".minimum()")
window_op("rolling_max", "high", lambda w, c: w.maximum(), lambda w, c: w + ".maximum()")

register("ewm_mean", 1, numeric, (("alpha", alpha), ("adjust", flag), ("min_valid", positive)), state="ewm")
