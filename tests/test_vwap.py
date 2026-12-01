import copy
import itertools
import json
import math
import random
import tempfile
import unittest

from strategy_dsl import Event, Graph, Interpreter, Strategy, StrategyError, rolling_vwap
from strategy_dsl.compare import compare
from strategy_dsl.examples import PythonRollingVWAP, vwap_events, vwap_strategy
from strategy_dsl.native import Native, build


def events(pairs):
    return [Event("A", i, i, i, {"price": p, "volume": v})
            for i, (p, v) in enumerate(pairs)]


class ValidityTests(unittest.TestCase):
    def test_numeric_and_boolean_validity_and_mask_truth_tables(self):
        g = Graph()
        x, flag, condition = g.input("x"), g.input("flag", "bool"), g.input("condition", "bool")
        strategy = g.build("validity", valid=x.is_valid(), flag_valid=flag.is_valid(),
                           selected=x.mask(condition), selected_flag=flag.mask(condition))
        reference = Interpreter(strategy)
        with tempfile.TemporaryDirectory() as directory:
            with Native(strategy, build(strategy, directory)) as native:
                cases = itertools.product([None, math.nan, math.inf, -math.inf, 0.0, -2.0],
                                          [None, False, True], [None, False, True])
                for i, (value, flag, condition) in enumerate(cases):
                    valid = value is not None and math.isfinite(value)
                    expected = dict(valid=valid, flag_valid=flag is not None,
                                    selected=value if valid and condition is True else None,
                                    selected_flag=flag if condition is True else None)
                    e = Event("A", i, i, i, dict(x=value, flag=flag, condition=condition))
                    self.assertEqual(reference.step(e), expected)
                    self.assertEqual(native.step(e), expected)
                    self.assertEqual(native.last_trace, reference.last_trace)

    def test_mask_is_not_a_row_filter(self):
        g = Graph()
        x, flag = g.input("x"), g.input("flag", "bool")
        strategy = g.build("mask_state", before=x.mask(flag).lag(), after=x.lag().mask(flag))
        with tempfile.TemporaryDirectory() as directory:
            with Native(strategy, build(strategy, directory)) as native:
                reference = Interpreter(strategy)
                expected = [dict(before=None, after=None), dict(before=10.0, after=None),
                            dict(before=None, after=20.0)]
                for i, (value, flag) in enumerate([(10, True), (20, False), (30, True)]):
                    e = Event("A", i, i, i, dict(x=value, flag=flag))
                    self.assertEqual(reference.step(e), expected[i])
                    self.assertEqual(native.step(e), expected[i])

    def test_invalid_types_and_parameters_rejected(self):
        g, other = Graph(), Graph()
        x, flag = g.input("x"), g.input("flag", "bool")
        with self.assertRaisesRegex(StrategyError, "boolean condition"):
            g.build("bad_mask", out=x.mask(1))
        with self.assertRaises(StrategyError):
            x.mask(other.input("flag", "bool"))
        for price, volume in [(flag, x), (x, flag), (x, other.input("x")), (1, x), (x, 1)]:
            with self.assertRaises(StrategyError):
                rolling_vwap(price, volume, 3)
        for window, minimum in [(0, 1), (True, 1), (3, 0), (3, 4), (3, True), (3, 1.5)]:
            with self.assertRaises(StrategyError):
                g.build("bad_vwap", out=rolling_vwap(x, x, window, minimum))

    def test_ir_roundtrip_and_forged_new_operators(self):
        g = Graph()
        x = g.input("x")
        strategy = g.build("roundtrip", out=x.mask(x.is_valid()))
        data = json.loads(json.dumps(strategy.to_dict()))
        self.assertEqual(Strategy.from_dict(data).fingerprint, strategy.fingerprint)
        mutations = [lambda d: d["nodes"][1].update(dtype="float64"),
                     lambda d: d["nodes"][1].update(args=[]),
                     lambda d: d["nodes"][1].update(options={"extra": 1}),
                     lambda d: d["nodes"][2].update(args=[0, 0]),
                     lambda d: d["nodes"][2].update(dtype="bool")]
        for mutate in mutations:
            bad = copy.deepcopy(data)
            mutate(bad)
            with self.assertRaises(StrategyError):
                Strategy.from_dict(bad)


class VWAPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        g = Graph()
        p, v = g.input("price"), g.input("volume")
        cls.strategy = g.build("vwap_contract", reset_on_session=True,
                              partial=rolling_vwap(p, v, 3, 1),
                              two=rolling_vwap(p, v, 3, 2),
                              full=rolling_vwap(p, v, 3))
        cls.artifact = build(cls.strategy, cls.temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def check_sequence(self, pairs, expected):
        self.assertEqual(len(pairs), len(expected))
        reference = Interpreter(self.strategy)
        with Native(self.strategy, self.artifact) as native:
            for e, want in zip(events(pairs), expected):
                self.assertEqual(reference.step(e), want, e)
                self.assertEqual(native.step(e), want, e)
                self.assertEqual(native.last_trace, reference.last_trace)

    def test_review_case_and_default_warmup(self):
        self.check_sequence([(10, 1), (None, 9), (20, 1)], [
            dict(partial=10.0, two=None, full=None),
            dict(partial=10.0, two=None, full=None),
            dict(partial=15.0, two=15.0, full=None)])

    def test_missing_volume_and_invalid_slots_evict_old_pairs(self):
        self.check_sequence([(10, 1), (99, None), (None, 9), (None, None), (20, 1)], [
            dict(partial=10.0, two=None, full=None),
            dict(partial=10.0, two=None, full=None),
            dict(partial=10.0, two=None, full=None),
            dict(partial=None, two=None, full=None),
            dict(partial=20.0, two=None, full=None)])

    def test_zero_negative_volume_and_zero_price(self):
        self.check_sequence([(10, 0), (20, -0.0), (30, -1), (0, 2), (10, 2)], [
            dict(partial=None, two=None, full=None),
            dict(partial=None, two=None, full=None),
            dict(partial=None, two=None, full=None),
            dict(partial=0.0, two=0.0, full=None),
            dict(partial=5.0, two=5.0, full=None)])

    def test_product_overflow_invalidates_window_then_recovers(self):
        self.check_sequence([(1e308, 2), (10, 1), (20, 1), (30, 1)], [
            dict(partial=None, two=None, full=None),
            dict(partial=None, two=None, full=None),
            dict(partial=None, two=None, full=None),
            dict(partial=20.0, two=20.0, full=20.0)])

    def test_aggregate_overflow_then_recovers(self):
        for pairs in [[(1e308, 1), (1e308, 1), (10, 1), (20, 1), (30, 1)],
                      [(0, 1e308), (0, 1e308), (10, 1), (20, 1), (30, 1)]]:
            with Native(self.strategy, self.artifact) as native:
                reference = Interpreter(self.strategy)
                results = []
                for e in events(pairs):
                    want = reference.step(e)
                    self.assertEqual(native.step(e), want)
                    results.append(want)
                self.assertEqual(results[1], dict(partial=None, two=None, full=None))
                self.assertEqual(results[-1], dict(partial=20.0, two=20.0, full=20.0))

    def test_nonfinite_inputs_and_randomized_independent_baseline(self):
        rng = random.Random(20261129)
        prices = [None, math.nan, math.inf, -math.inf, 0, 10, -10, 20, 1e308, 1e-300]
        volumes = [None, math.nan, math.inf, -math.inf, 0, -0.0, -1, 1, 2, 9, 1e308]
        originals = {"partial": PythonRollingVWAP(3, 1), "two": PythonRollingVWAP(3, 2),
                     "full": PythonRollingVWAP(3, None)}
        reference = Interpreter(self.strategy)
        with Native(self.strategy, self.artifact) as native:
            for i in range(600):
                e = Event(rng.choice("ABC"), i, i, i,
                          dict(price=rng.choice(prices), volume=rng.choice(volumes)),
                          "day%d" % (i // 100))
                expected = {name: adapter.step(e)["vwap"] for name, adapter in originals.items()}
                self.assertEqual(reference.step(e), expected, e)
                self.assertEqual(native.step(e), expected, e)
                self.assertEqual(native.last_trace, reference.last_trace)

    def test_cross_backend_snapshots_and_session_reset(self):
        reference = Interpreter(self.strategy)
        sequence = list(vwap_events())
        with Native(self.strategy, self.artifact) as native:
            for e in sequence[:8]:
                reference.step(e)
            native.restore(json.loads(json.dumps(reference.snapshot())))
            restored = Interpreter(self.strategy)
            restored.restore(json.loads(json.dumps(native.snapshot())))
            for e in sequence[8:]:
                want = reference.step(e)
                self.assertEqual(native.step(e), want)
                self.assertEqual(restored.step(e), want)
                if e.arrival_seq in range(90, 96):
                    self.assertIsNone(want["two"])
            self.assertEqual(native.snapshot(), reference.snapshot())

    def test_three_way_vwap_report(self):
        strategy = vwap_strategy()
        with Native(strategy, build(strategy, self.temp.name)) as native:
            report = compare(strategy, vwap_events(), native, self.temp.name, PythonRollingVWAP())
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["matched_events"], 180)
        self.assertEqual(report["original_compared_events"], 180)


if __name__ == "__main__":
    unittest.main()
