"""Exact rolling statistics, checked bit for bit against Fraction oracles.

The oracles below share no code with the DSL: they recompute each window from
scratch with rational arithmetic and round once. Both backends must match them
exactly, including signed zero, subnormals and values near overflow.
"""
from fractions import Fraction
import math
import random
import tempfile
import unittest

from strategy_dsl import Event, Graph, Interpreter, StrategyError
from strategy_dsl.native import Native, build


def rounded(q):
    """Fraction -> nearest double (ties to even), None if it overflows."""
    try:
        return q.numerator / q.denominator
    except OverflowError:
        return None


def oracle(window, length, minimum, ddof=1):
    values = [x for x in window[-length:] if x is not None]
    n = len(values)
    exact = [Fraction(x) for x in values]
    result = dict(sum=None, mean=None, var=None, min=None, max=None)
    if n >= minimum:
        total = sum(exact, Fraction(0))
        result["sum"] = rounded(total)
        result["mean"] = rounded(total / n)
        if n > ddof:
            result["var"] = rounded((n * sum(x * x for x in exact) - total * total) / (n * (n - ddof)))
        key = lambda x: (x, math.copysign(1, x))
        result["min"], result["max"] = min(values, key=key), max(values, key=key)
        if result["sum"] == 0 and total == 0:
            result["sum"] = 0.0     # exact zero sum is +0.0, regardless of signed-zero inputs
            result["mean"] = 0.0
    return result


def same(a, b):
    """Bitwise equality for doubles, with None for invalid."""
    if a is None or b is None:
        return a is b
    return a == b and math.copysign(1, a) == math.copysign(1, b)


ADVERSARIAL = [None, 0.0, -0.0, 1.0, -1.0, 1e16, -1e16, 1.5, 3.0, 1e-300, -1e-300,
               5e-324, -5e-324, 2.2250738585072014e-308, 1e308, -1e308, 1.7976931348623157e308,
               -1.7976931348623157e308, 0.1, 0.2, 0.3, math.nextafter(1.0, 2.0), 1e8 + 0.1, 123456789.0]


class ExactWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.lengths = (1, 2, 5, 17)
        g = Graph()
        x = g.input("x")
        outputs = {}
        for n in cls.lengths:
            m = 1 if n == 1 else 2
            outputs.update({"sum%d" % n: x.rolling_sum(n, 1), "mean%d" % n: x.rolling_mean(n, 1),
                            "var%d" % n: x.rolling_var(n, m) if n > 1 else x.rolling_var(n, 1, ddof=0),
                            "min%d" % n: x.rolling_min(n, 1), "max%d" % n: x.rolling_max(n, 1)})
        cls.strategy = g.build("exact", **outputs)
        cls.artifact = build(cls.strategy, cls.temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def run_sequence(self, values, symbols="A"):
        reference = Interpreter(self.strategy)
        history = {}
        with Native(self.strategy, self.artifact) as native:
            for i, value in enumerate(values):
                symbol = symbols[i % len(symbols)]
                e = Event(symbol, i, i, i, {"x": value})
                got, fast = reference.step(e), native.step(e)
                history.setdefault(symbol, []).append(value if value is None or math.isfinite(value) else None)
                for n in self.lengths:
                    want = oracle(history[symbol], n, 1 if n == 1 else 1, ddof=0 if n == 1 else 1)
                    if n > 1 and len([v for v in history[symbol][-n:] if v is not None]) < 2:
                        want["var"] = None
                    for stat in ("sum", "mean", "var", "min", "max"):
                        name = "%s%d" % (stat, n)
                        self.assertTrue(same(got[name], want[stat]),
                                        "%s at %d: reference %r, oracle %r" % (name, i, got[name], want[stat]))
                        self.assertTrue(same(fast[name], want[stat]),
                                        "%s at %d: native %r, oracle %r" % (name, i, fast[name], want[stat]))

    def test_catastrophic_cancellation_is_exact(self):
        # Sequential float summation returns 0.0 for the third window; exact sum is 1.0.
        self.run_sequence([1e16, 1.0, -1e16, 1.0, 1e16, -1e16, 3.0])

    def test_window_sum_is_order_independent(self):
        self.run_sequence([0.1, 0.2, 0.3, 0.3, 0.2, 0.1, 0.1, 0.3, 0.2] * 3)

    def test_signed_zero_subnormal_and_overflow(self):
        self.run_sequence([-0.0, -0.0, 5e-324, -5e-324, -0.0, 1e308, 1e308, -1e308, 1e308,
                           -1.7976931348623157e308, -1.7976931348623157e308, 0.0, -0.0] + [1.0] * 20)

    def test_variance_has_no_cancellation(self):
        # E[x^2]-E[x]^2 in floats returns 0 or negative here; exact variance is 1/3 * 1e-16 scale.
        self.run_sequence([1e8 + 0.1, 1e8 + 0.2, 1e8 + 0.3, 1e8 + 0.1, 1e8 + 0.3] * 4)

    def test_randomized_adversarial_streams(self):
        rng = random.Random(20261201)
        pool = ADVERSARIAL + [rng.uniform(-1e6, 1e6) for _ in range(30)]
        values = [rng.choice(pool) if rng.random() < 0.7 else rng.uniform(-1, 1) * 10 ** rng.randint(-320, 307)
                  for _ in range(2500)]
        self.run_sequence(values, symbols="ABC")

    def test_long_window_after_restore_is_bit_identical(self):
        g = Graph()
        x = g.input("x")
        strategy = g.build("long", total=x.rolling_sum(1000, 1), var=x.rolling_var(1000, 2))
        rng = random.Random(7)
        events = [Event("A", i, i, i, {"x": rng.uniform(-1, 1) * 10 ** rng.randint(-5, 15)}) for i in range(5000)]
        with tempfile.TemporaryDirectory() as directory:
            artifact = build(strategy, directory)
            reference, restored = Interpreter(strategy), Interpreter(strategy)
            with Native(strategy, artifact) as native:
                for e in events[:3000]:
                    reference.step(e)
                restored.restore(reference.snapshot())
                native.restore(reference.snapshot())
                for e in events[3000:]:
                    want = reference.step(e)
                    self.assertEqual(restored.step(e), want)
                    self.assertEqual(native.step(e), want)
                window = [Fraction(e.values["x"]) for e in events[-1000:]]
                self.assertEqual(want["total"], rounded(sum(window, Fraction(0))))


class NewOperatorTests(unittest.TestCase):
    def test_lag_diff_pct_change_and_crosses_below(self):
        g = Graph()
        x, y = g.input("x"), g.input("y")
        strategy = g.build("misc", lag=x.lag(2), diff=x.diff(), pct=x.pct_change(),
                           below=x.crosses_below(y), above=x.crosses_above(y))
        rows = [(1.0, 2.0), (3.0, 2.0), (0.0, 2.0), (None, 2.0), (1.0, 2.0), (3.0, 2.0), (1.0, 2.0)]
        expected = [dict(lag=None, diff=None, pct=None, below=None, above=None),
                    dict(lag=None, diff=2.0, pct=2.0, below=False, above=True),
                    dict(lag=1.0, diff=-3.0, pct=-1.0, below=True, above=False),
                    dict(lag=3.0, diff=None, pct=None, below=None, above=None),
                    dict(lag=0.0, diff=None, pct=None, below=None, above=None),
                    dict(lag=None, diff=2.0, pct=2.0, below=False, above=True),
                    dict(lag=1.0, diff=-2.0, pct=1.0 / 3.0 - 1.0, below=True, above=False)]
        with tempfile.TemporaryDirectory() as directory:
            reference = Interpreter(strategy)
            with Native(strategy, build(strategy, directory)) as native:
                for i, ((a, b), want) in enumerate(zip(rows, expected)):
                    e = Event("A", i, i, i, {"x": a, "y": b})
                    self.assertEqual(reference.step(e), want, i)
                    self.assertEqual(native.step(e), want, i)

    def test_zscore_and_std(self):
        g = Graph()
        x = g.input("x")
        strategy = g.build("z", std=x.rolling_std(4, 2), z=x.rolling_zscore(4, 2))
        values = [1.0, 2.0, 3.0, 4.0, 4.0, 4.0, 4.0, 4.0]
        reference = Interpreter(strategy)
        out = [reference.step(Event("A", i, i, i, {"x": v})) for i, v in enumerate(values)]
        self.assertEqual(out[1]["std"], math.sqrt(0.5))
        self.assertEqual(out[3]["z"], 1.5 / math.sqrt(5.0 / 3.0))
        self.assertEqual(out[7], dict(std=0.0, z=None))  # flat window: std 0, z undefined

    def test_ewm_matches_pandas_definitions(self):
        values = [1.0, None, 3.0, 2.0, 10.0, None, -4.0]
        g = Graph()
        x = g.input("x")
        strategy = g.build("ewm", rec=x.ewm_mean(0.3), adj=x.ewm_mean(span=4, adjust=True, min_valid=2),
                           half=x.ewm_mean(halflife=2.0))
        # Independent definitions: recursive form, and pandas adjust=True with ignore_na=True.
        rec, adjusted, valid = None, [], []
        alpha_span = 2.0 / 5.0
        expected = []
        for v in values:
            if v is not None:
                rec = v if rec is None else (1 - 0.3) * rec + 0.3 * v
                valid.append(v)
            weights = [(1 - alpha_span) ** k for k in range(len(valid))][::-1]
            adj = sum(w * x for w, x in zip(weights, valid)) / sum(weights) if len(valid) >= 2 else None
            expected.append((rec, adj))
        with tempfile.TemporaryDirectory() as directory:
            reference = Interpreter(strategy)
            with Native(strategy, build(strategy, directory)) as native:
                for i, v in enumerate(values):
                    e = Event("A", i, i, i, {"x": v})
                    got = reference.step(e)
                    self.assertEqual(native.step(e), got)
                    self.assertAlmostEqual(got["rec"], expected[i][0], places=12)
                    if expected[i][1] is None:
                        self.assertIsNone(got["adj"])
                    else:
                        self.assertAlmostEqual(got["adj"], expected[i][1], places=12)

    def test_parameter_validation(self):
        g = Graph()
        x = g.input("x")
        for make in (lambda: x.rolling_var(3, 1), lambda: x.rolling_var(3, 3, ddof=2),
                     lambda: x.ewm_mean(), lambda: x.ewm_mean(0.5, span=3), lambda: x.ewm_mean(0.0),
                     lambda: x.ewm_mean(1.5), lambda: x.ewm_mean(span=0.5), lambda: x.rolling_min(0)):
            with self.assertRaises(StrategyError):
                make()


class OptimizerTests(unittest.TestCase):
    def test_common_subexpressions_and_shared_windows(self):
        g = Graph()
        a, b = g.input("close"), g.input("close")
        strategy = g.build("cse", m1=a.rolling_mean(5), m2=b.rolling_mean(5), s=(a + b).rolling_sum(5),
                           t=(b + a).rolling_sum(5), std=a.rolling_std(5), lo=a.rolling_min(5))
        ops = [n.op for n in strategy.nodes]
        self.assertEqual(ops.count("input"), 1)
        self.assertEqual(ops.count("rolling_mean"), 1)
        self.assertEqual(ops.count("add"), 1)          # a+b and b+a merge: add is commutative
        self.assertEqual(ops.count("rolling_sum"), 1)
        # mean, var and min over the same window share one accumulator and one ring
        self.assertEqual(len(strategy.layout.windows), 2)
        self.assertEqual(len(strategy.layout.rings), 2)

    def test_constant_folding_keeps_semantics(self):
        g = Graph()
        x = g.input("x")
        strategy = g.build("fold", y=x * (g.constant(2.0) + 3.0), z=x + (g.constant(1.0) / 0.0),
                           sign=x * -0.0, zero=x * 0.0)
        ops = [n.op for n in strategy.nodes]
        self.assertEqual(ops.count("add"), 1)       # x + (1/0): the division is invalid, not folded
        self.assertEqual(ops.count("div"), 1)
        constants = [n.config["value"] for n in strategy.nodes if n.op == "constant"]
        self.assertIn(5.0, constants)
        self.assertEqual(sum(1 for c in constants if c == 0.0), 2)   # -0.0 and 0.0 are distinct
        out = Interpreter(strategy).step(Event("A", 0, 0, 0, {"x": 2.0}))
        self.assertEqual(out["y"], 10.0)
        self.assertIsNone(out["z"])
        self.assertTrue(math.copysign(1, out["sign"]) < 0)

    def test_fingerprint_ignores_names_and_duplicate_spelling(self):
        g = Graph()
        x = g.input("close")
        one = g.build("f", m=x.rolling_mean(3).named("fast"))
        h = Graph()
        y, z = h.input("close"), h.input("close")
        y.rolling_mean(3)                      # dead node, dropped by build
        two = h.build("f", m=z.rolling_mean(3))  # z duplicates y; merged into one input
        self.assertEqual(one.fingerprint, two.fingerprint)
        self.assertEqual(one.nodes[1].name, "fast")
        self.assertIn("fast", repr(x.rolling_mean(3).named("fast")))

    def test_error_message_names_node(self):
        g = Graph()
        x = g.input("x")
        strategy = g.build("bad", out=x.rolling_mean(3).named("slow_ma"))
        data = strategy.to_dict()
        data["nodes"][1]["options"]["min_valid"] = 9
        with self.assertRaisesRegex(StrategyError, r"node 1 \(slow_ma, .*test_exact.py:\d+\): min_valid exceeds"):
            type(strategy).from_dict(data)

    def test_v1_ir_rejected_with_reason(self):
        g = Graph()
        data = g.build("v1", out=g.input("x").rolling_sum(2)).to_dict()
        data["version"] = 1
        with self.assertRaisesRegex(StrategyError, "IR v1 summed rolling windows sequentially"):
            type(g.build("x", out=g.input("x"))).from_dict(data)


if __name__ == "__main__":
    unittest.main()
