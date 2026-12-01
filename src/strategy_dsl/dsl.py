"""Python graph construction. Expressions must never become Python booleans."""
import sys
from .ops import get_op
from .ir import Node, Strategy, StrategyError


class Expr:
    def __init__(self, graph, index):
        self.graph, self.index = graph, index

    @property
    def dtype(self):
        return self.graph.nodes[self.index].dtype

    def __bool__(self):
        raise StrategyError("DSL expressions cannot drive Python if/and/or; use where(), &, |, ~")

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

    def equals(self, other):
        return self._binary("eq", other)

    def is_valid(self):
        """Return a non-missing bool, including for missing numeric/bool values."""
        return self.graph.operation("is_valid", self)

    def mask(self, condition):
        """Keep this value only when condition is valid and True.

        This is not a row filter: upstream state still advances on every event.
        """
        return self.graph.operation("mask", self, condition)

    def lag(self, periods=1):
        return self.graph.operation("lag", self, periods=periods)

    def rolling_mean(self, window, min_valid=None):
        return self.graph.operation("rolling_mean", self, window=window,
                                    min_valid=window if min_valid is None else min_valid)

    def rolling_sum(self, window, min_valid=None):
        return self.graph.operation("rolling_sum", self, window=window,
                                    min_valid=window if min_valid is None else min_valid)

    def crosses_above(self, other):
        return self._binary("crosses_above", other)

    def cooldown(self, periods):
        return self.graph.operation("cooldown", self, periods=periods)


class Graph:
    def __init__(self):
        self.nodes = []

    def _node(self, op, args, dtype, options):
        get_op(op).infer([self.nodes[a].dtype for a in args], options, dtype)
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
        return self._node("input", (), dtype, {"field": name})

    def constant(self, value):
        if type(value) not in (bool, int, float):
            raise StrategyError("Constants must be boolean or numeric")
        return self._node("constant", (), "bool" if type(value) is bool else "float64", {"value": value})

    def operation(self, op, *values, **options):
        operands = []
        for value in values:
            expr = value if isinstance(value, Expr) else self.constant(value)
            if expr.graph is not self:
                raise StrategyError("Cannot mix expressions from different graphs")
            operands.append(expr)
        dtype = get_op(op).infer([e.dtype for e in operands], options)
        return self._node(op, [e.index for e in operands], dtype, options)

    def build(self, name, *, reset_on_session=False, **outputs):
        if any(not isinstance(e, Expr) or e.graph is not self for e in outputs.values()):
            raise StrategyError("Outputs must be expressions of this graph")
        # Keep only reachable nodes, preserving stable topological order.
        reachable = set()
        pending = [e.index for e in outputs.values()]
        while pending:
            index = pending.pop()
            if index not in reachable:
                reachable.add(index)
                pending.extend(self.nodes[index].args)
        mapping = {old: new for new, old in enumerate(sorted(reachable))}
        nodes = tuple(Node(self.nodes[i].op, tuple(mapping[a] for a in self.nodes[i].args),
                           self.nodes[i].dtype, self.nodes[i].options, self.nodes[i].source)
                      for i in sorted(reachable))
        return Strategy(name, nodes, tuple((k, mapping[v.index]) for k, v in outputs.items()), reset_on_session)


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
