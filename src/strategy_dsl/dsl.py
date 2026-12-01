"""Python graph construction. Expressions must never become Python booleans."""
from dataclasses import replace
import math
import sys

from .ir import Node, Strategy, StrategyError, optimize
from .ops import get_op


class Expr:
    __hash__ = None  # == builds a graph node, so expressions cannot be dict keys

    def __init__(self, graph, index):
        self.graph, self.index = graph, index

    @property
    def dtype(self):
        return self.graph.nodes[self.index].dtype

    def __bool__(self):
        raise StrategyError("DSL expressions cannot drive Python if/and/or; use where(), &, |, ~")

    def __repr__(self):
        node = self.graph.nodes[self.index]
        return "<Expr %s %s %s>" % (node.label, node.dtype, node.source)

    def _binary(self, op, other):
        return self.graph.operation(op, self, other)

    def __add__(self, x): return self._binary("add", x)
    def __radd__(self, x): return self.graph.operation("add", x, self)
    def __sub__(self, x): return self._binary("sub", x)
    def __rsub__(self, x): return self.graph.operation("sub", x, self)
    def __mul__(self, x): return self._binary("mul", x)
    def __rmul__(self, x): return self.graph.operation("mul", x, self)
    def __truediv__(self, x): return self._binary("div", x)
    def __rtruediv__(self, x): return self.graph.operation("div", x, self)
    def __gt__(self, x): return self._binary("gt", x)
    def __ge__(self, x): return self._binary("ge", x)
    def __lt__(self, x): return self._binary("lt", x)
    def __le__(self, x): return self._binary("le", x)
    def __eq__(self, x): return self._binary("eq", x)
    def __ne__(self, x): return ~self._binary("eq", x)
    def __and__(self, x): return self._binary("and", x)
    def __rand__(self, x): return self.graph.operation("and", x, self)
    def __or__(self, x): return self._binary("or", x)
    def __ror__(self, x): return self.graph.operation("or", x, self)
    def __invert__(self): return self.graph.operation("not", self)
    def __neg__(self): return self.graph.operation("neg", self)
    def __abs__(self): return self.graph.operation("abs", self)

    def named(self, name):
        """Label this node in errors, traces and reports. Does not change the fingerprint."""
        if not isinstance(name, str) or not name:
            raise StrategyError("Node name must be a nonempty string")
        self.graph.nodes[self.index] = replace(self.graph.nodes[self.index], name=name)
        return self

    def equals(self, other):
        return self._binary("eq", other)

    def is_valid(self):
        """A valid bool: False for missing values, True otherwise (0 and False are valid)."""
        return self.graph.operation("is_valid", self)

    def mask(self, condition):
        """Keep this value only when condition is valid and True.

        This is not a row filter: upstream state still advances on every event.
        """
        return self.graph.operation("mask", self, condition)

    def sqrt(self):
        return self.graph.operation("sqrt", self)

    # ---- event-count history. Invalid events occupy a slot.
    def lag(self, periods=1):
        return self.graph.operation("lag", self, periods=periods)

    def diff(self, periods=1):
        return self - self.lag(periods)

    def pct_change(self, periods=1):
        """x / x.lag(periods) - 1; invalid when the old value is zero."""
        return self / self.lag(periods) - 1.0

    def rolling_sum(self, window, min_valid=None):
        return self._rolling("rolling_sum", window, min_valid)

    def rolling_mean(self, window, min_valid=None):
        return self._rolling("rolling_mean", window, min_valid)

    def rolling_var(self, window, min_valid=None, ddof=1):
        """Exact variance of valid values. ddof=1 (sample) needs at least 2 values."""
        return self._rolling("rolling_var", window, min_valid, ddof=ddof)

    def rolling_std(self, window, min_valid=None, ddof=1):
        return self.rolling_var(window, min_valid, ddof).sqrt()

    def rolling_min(self, window, min_valid=None):
        return self._rolling("rolling_min", window, min_valid)

    def rolling_max(self, window, min_valid=None):
        return self._rolling("rolling_max", window, min_valid)

    def rolling_zscore(self, window, min_valid=None, ddof=1):
        """(x - mean) / std over the window that includes x; invalid when std is 0."""
        return (self - self.rolling_mean(window, min_valid)) / self.rolling_std(window, min_valid, ddof)

    def _rolling(self, op, window, min_valid, **options):
        minimum = window if min_valid is None else min_valid
        return self.graph.operation(op, self, window=window, min_valid=minimum, **options)

    def ewm_mean(self, alpha=None, *, span=None, halflife=None, adjust=False, min_valid=1):
        """Exponentially weighted mean over valid values (pandas ignore_na=True).

        Give exactly one of alpha, span (alpha = 2/(span+1)) or halflife
        (alpha = 1 - 0.5**(1/halflife)). adjust=False is the recursive form
        m = (1-alpha)*m + alpha*x; adjust=True matches pandas adjust=True.
        Invalid inputs do not move the mean; min_valid counts valid inputs.
        """
        given = [v is not None for v in (alpha, span, halflife)]
        if sum(given) != 1:
            raise StrategyError("ewm_mean needs exactly one of alpha, span, halflife")
        if span is not None:
            if type(span) not in (int, float) or not span >= 1:
                raise StrategyError("span must be >= 1")
            alpha = 2.0 / (span + 1.0)
        elif halflife is not None:
            if type(halflife) not in (int, float) or not 0 < halflife < math.inf:
                raise StrategyError("halflife must be positive")
            alpha = 1.0 - 0.5 ** (1.0 / halflife)
        return self.graph.operation("ewm_mean", self, alpha=alpha, adjust=adjust, min_valid=min_valid)

    def crosses_above(self, other):
        return self._binary("crosses_above", other)

    def crosses_below(self, other):
        return self._binary("crosses_below", other)

    def cooldown(self, periods):
        return self.graph.operation("cooldown", self, periods=periods)


class Graph:
    def __init__(self):
        self.nodes = []

    def _node(self, op, args, options):
        dtype = options.pop("dtype", "float64")
        dtype = get_op(op).infer([self.nodes[a].dtype for a in args], options, dtype)
        caller = sys._getframe(1)
        try:
            while caller is not None and caller.f_code.co_filename == __file__:
                caller = caller.f_back
            source = "%s:%d" % (caller.f_code.co_filename, caller.f_lineno) if caller else ""
        finally:
            del caller
        self.nodes.append(Node(op, tuple(args), dtype, tuple(sorted(options.items())), source))
        return Expr(self, len(self.nodes) - 1)

    def input(self, name, dtype="float64"):
        return self._node("input", (), {"field": name, "dtype": dtype})

    def constant(self, value):
        if type(value) not in (bool, int, float):
            raise StrategyError("Constants must be boolean or numeric")
        return self._node("constant", (), {"value": value, "dtype": "bool" if type(value) is bool else "float64"})

    def operation(self, op, *values, **options):
        operands = []
        for value in values:
            expr = value if isinstance(value, Expr) else self.constant(value)
            if expr.graph is not self:
                raise StrategyError("Cannot mix expressions from different graphs")
            operands.append(expr)
        return self._node(op, [e.index for e in operands], options)

    def build(self, name, *, reset_on_session=False, **outputs):
        """Freeze outputs into a Strategy: fold constants, merge duplicates, drop dead nodes."""
        if any(not isinstance(e, Expr) or e.graph is not self for e in outputs.values()):
            raise StrategyError("Outputs must be expressions of this graph")
        nodes, mapped = optimize(self.nodes, tuple((k, v.index) for k, v in outputs.items()))
        return Strategy(name, nodes, mapped, reset_on_session)


def where(condition, yes, no):
    if not isinstance(condition, Expr):
        raise StrategyError("where condition must be a DSL expression")
    return condition.graph.operation("where", condition, yes, no)


def rolling_vwap(price, volume, window, min_valid=None):
    """Event-window VWAP over finite price/volume pairs with volume >= 0.

    Missing/rejected pairs occupy a window slot but contribute to neither sum.
    Zero volume counts as a valid pair; a zero total volume returns None.
    min_valid defaults to window and counts pairs, not elapsed events.
    Product overflow invalidates the result until that pair leaves the window;
    it must not silently remove a valid trade from the numerator alone.
    """
    if (not isinstance(price, Expr) or not isinstance(volume, Expr)
            or price.graph is not volume.graph
            or price.dtype != "float64" or volume.dtype != "float64"):
        raise StrategyError("rolling_vwap requires numeric price/volume expressions from the same graph")
    # where turns a missing volume comparison into an explicit False. Boolean
    # operators deliberately propagate None elsewhere in the DSL.
    paired = price.is_valid() & where(volume.is_valid(), volume >= 0, False)
    product = price * volume
    numerator = product.mask(paired).rolling_sum(window, min_valid)
    denominator = volume.mask(paired).rolling_sum(window, min_valid)
    overflow = where(paired & ~product.is_valid(), 1.0, 0.0).rolling_sum(window, 1)
    return (numerator / denominator).mask(overflow == 0)
