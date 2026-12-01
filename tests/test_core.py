import copy
import ctypes as ct
import json
import math
from pathlib import Path
import random
import tempfile
import unittest

from strategy_dsl import Event, Graph, Interpreter, Strategy, StrategyError, where
from strategy_dsl.native import Native, Value, build


def event(i, close=100.0, symbol="A", session="day1", **values):
    return Event(symbol, i, i * 1000, i * 1000 + 1, dict(close=close, **values), session)


def crossing_strategy(reset=False):
    g = Graph()
    close = g.input("close")
    mean = close.rolling_mean(20)
    return g.build("crossing", reset_on_session=reset, mean=mean, signal=close.crosses_above(mean))


class ReferenceTests(unittest.TestCase):
    def test_hand_computed_crossing(self):
        engine = Interpreter(crossing_strategy())
        outputs = list(engine.run([event(i) for i in range(20)] + [event(20, 101)]))
        self.assertEqual(outputs[18], dict(mean=None, signal=None))
        self.assertEqual(outputs[19], dict(mean=100.0, signal=None))
        self.assertEqual(outputs[20], dict(mean=100.05, signal=True))

    def test_missing_previous_prevents_signal(self):
        engine = Interpreter(crossing_strategy())
        list(engine.run(event(i) for i in range(19)))
        self.assertEqual(engine.step(event(19, None)), dict(mean=None, signal=None))
        self.assertEqual(engine.step(event(20, 101)), dict(mean=None, signal=None))

    def test_boolean_python_control_flow_rejected(self):
        g = Graph()
        with self.assertRaisesRegex(StrategyError, "Python if"):
            bool(g.input("close") > 0)

    def test_bad_graphs_rejected(self):
        g, h = Graph(), Graph()
        with self.assertRaises(StrategyError):
            g.input("x") + h.input("x")
        for expression in [lambda x: x & True, lambda x: x.rolling_mean(0),
                           lambda x: x.rolling_mean(3, 4), lambda x: x.lag(True),
                           lambda x: where(x > 0, x, False), lambda x: x + float("inf"),
                           lambda x: x + 10**1000]:
            g = Graph()
            with self.assertRaises(StrategyError):
                g.build("bad", output=expression(g.input("x")))

    def test_ir_roundtrip_and_source_independence(self):
        strategy = crossing_strategy()
        data = json.loads(json.dumps(strategy.to_dict()))
        data["nodes"][0]["source"] = "moved.py:12"
        self.assertEqual(Strategy.from_dict(data).fingerprint, strategy.fingerprint)
        data["nodes"][1]["args"] = [1]
        with self.assertRaises(StrategyError):
            Strategy.from_dict(data)

    def test_output_order_is_part_of_abi_identity(self):
        g = Graph()
        x = g.input("x")
        a = g.build("order", a=x, b=x + 1)
        b = Strategy(a.name, a.nodes, tuple(reversed(a.outputs)))
        # The trace ABI addresses outputs by node ID, so output display order may differ.
        self.assertEqual(a.fingerprint, b.fingerprint)

    def test_validation_does_not_advance_state(self):
        engine = Interpreter(crossing_strategy())
        engine.step(event(0))
        before = engine.snapshot()
        invalid = [event(0), Event("A", 1, 0, 0, {"close": 1}),
                   Event("A", 1, 10, 9, {"close": 1}),
                   Event("A", 1, 10, 10, {}), event(1, True), event(1, 10**1000),
                   Event("", 1, 10, 10, {"close": 1}), Event("A", 1, 10, 10, None)]
        for item in invalid:
            with self.subTest(item=item):
                with self.assertRaises(StrategyError):
                    engine.step(item)
                self.assertEqual(engine.snapshot(), before)

    def test_windows_invalid_and_cooldown(self):
        g = Graph()
        x, flag = g.input("close"), g.input("flag", "bool")
        engine = Interpreter(g.build("state", mean=x.rolling_mean(3, 2), lag=x.lag(2), fire=flag.cooldown(2)))
        output = list(engine.run(event(i, value, flag=True) for i, value in enumerate([1, 2, None, 4, 5])))
        self.assertEqual([o["mean"] for o in output], [None, 1.5, 1.5, 3.0, 4.5])
        self.assertEqual([o["lag"] for o in output], [None, None, 1.0, 2.0, None])
        self.assertEqual([o["fire"] for o in output], [True, False, False, True, False])

    def test_symbol_isolation_and_session_reset(self):
        g = Graph()
        x = g.input("close")
        engine = Interpreter(g.build("session", reset_on_session=True, lag=x.lag()))
        self.assertEqual(engine.step(event(0, 10))["lag"], None)
        self.assertEqual(engine.step(event(1, 20, symbol="B"))["lag"], None)
        self.assertEqual(engine.step(event(2, 30))["lag"], 10)
        self.assertEqual(engine.step(event(3, 40, session="day2"))["lag"], None)
        self.assertEqual(engine.step(event(4, 50, symbol="B"))["lag"], 20)

    def test_snapshot_roundtrip(self):
        g = Graph()
        x = g.input("close")
        strategy = g.build("snapshot", mean=x.rolling_mean(3, 1), old=x.lag(2),
                           fire=x.crosses_above(100).cooldown(3))
        original, restored = Interpreter(strategy), Interpreter(strategy)
        for i in range(12):
            original.step(event(i, None if i % 5 == 0 else 99 + i % 3, symbol="AB"[i % 2]))
        restored.restore(json.loads(json.dumps(original.snapshot())))
        self.assertEqual(restored.snapshot(), original.snapshot())
        for i in range(12, 100):
            e = event(i, 99 + i % 3, symbol="AB"[i % 2])
            self.assertEqual(restored.step(e), original.step(e))
        empty = Interpreter(strategy)
        empty.restore(empty.snapshot())

    def test_forged_snapshots_rejected_atomically(self):
        engine = Interpreter(crossing_strategy())
        engine.step(event(0))
        before = engine.snapshot()
        mutations = [lambda d: d.update(version=True), lambda d: d.update(strategy="bad"),
                     lambda d: d["gate"].update(last_seq="0"),
                     lambda d: d["gate"]["times"].update(A=100),
                     lambda d: d["symbols"]["A"].update(session=0),
                     lambda d: d["symbols"]["A"]["histories"].clear(),
                     lambda d: d["symbols"]["A"]["histories"].update({"-1": []}),
                     lambda d: d["symbols"]["A"]["histories"].update({"1": [float("nan")]}),
                     lambda d: d["symbols"]["A"]["cooldowns"].update({"0": -1})]
        for change in mutations:
            bad = copy.deepcopy(before)
            change(bad)
            with self.assertRaises(StrategyError):
                engine.restore(bad)
            self.assertEqual(engine.snapshot(), before)


class NativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        g = Graph()
        x, y, flag = g.input("close"), g.input("other"), g.input("flag", "bool")
        cls.strategy = g.build("all_ops", reset_on_session=True,
            add=x + y, sub=x - y, mul=x * y, div=x / y, neg=-x, abs=abs(x),
            gt=x > y, ge=x >= y, lt=x < y, le=x <= y, eq=x.equals(y),
            both=flag & (x > y), either=flag | (x > y), inverse=~flag,
            valid=x.is_valid(), valid_bool=flag.is_valid(),
            masked=x.mask(flag), masked_bool=flag.mask(x > y),
            branch=where(flag, x, y), branch_bool=where(flag, True, x > y),
            lag=x.lag(3), lag_bool=flag.lag(), mean=x.rolling_mean(5, 3),
            total=x.rolling_sum(3, 1), crossing=x.crosses_above(y), fire=flag.cooldown(3))
        cls.artifact = build(cls.strategy, cls.temp.name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_randomized_all_nodes_and_session_changes(self):
        rng = random.Random(20261129)
        candidates = [None, math.nan, math.inf, -math.inf, 0.0, -0.0, 1.0, -1.0,
                      math.nextafter(1.0, 0.0), math.nextafter(1.0, 2.0), 1e308, -1e308, 1e-300]
        reference = Interpreter(self.strategy)
        with Native(self.strategy, self.artifact) as native:
            for i in range(1500):
                e = event(i, rng.choice(candidates), other=rng.choice(candidates),
                          flag=rng.choice([True, False, None]), symbol=rng.choice(["A", "B", "C"]),
                          session="day%d" % (i // 400))
                self.assertEqual(native.step(e), reference.step(e), "event %d" % i)
                self.assertEqual(native.last_trace, reference.last_trace, "trace %d" % i)

    def test_direct_c_abi_rejects_bad_input_without_advancing(self):
        with Native(self.strategy, self.artifact) as native:
            inputs = (Value * len(self.strategy.fields))()
            trace = (Value * len(self.strategy.nodes))()
            lib = native.library
            def raw(seq=0, count=len(inputs)):
                return lib.sd_step(native._handle, 0, 0, seq, 0, 0, inputs, count, trace, len(trace))
            self.assertEqual(raw(count=0), 1)
            inputs[0] = Value(1, 2)
            self.assertEqual(raw(), 1)
            inputs[0] = Value(1, 1)
            bool_index = self.strategy.fields.index("flag")
            inputs[bool_index] = Value(2, 1)
            self.assertEqual(raw(), 1)
            inputs[bool_index] = Value(1, 1)
            self.assertEqual(raw(), 0)
            before = bytes(trace)
            self.assertEqual(raw(), 1)
            self.assertEqual(bytes(trace), before)
            self.assertEqual(raw(seq=1), 0)

    def test_rejected_event_then_valid_event(self):
        with Native(self.strategy, self.artifact) as native:
            e = event(0, other=2, flag=True)
            native.step(e)
            with self.assertRaises(StrategyError):
                native.step(e)
            native.step(event(1, other=None, flag=False))
            native.close()
            with self.assertRaises(StrategyError):
                native.step(event(2, other=0, flag=True))

    def test_independent_handles(self):
        with Native(self.strategy, self.artifact) as a, Native(self.strategy, self.artifact) as b:
            for i in range(6):
                self.assertEqual(a.step(event(i, other=1, flag=True)), b.step(event(i, other=1, flag=True)))

    def test_snapshots_portable_in_both_directions(self):
        reference = Interpreter(self.strategy)
        with Native(self.strategy, self.artifact) as a, Native(self.strategy, self.artifact) as b:
            self.assertEqual(a.snapshot(), reference.snapshot())
            a.restore(reference.snapshot())
            for i in range(37):
                e = event(i, math.nextafter(0.0, 1.0) if i % 4 else None,
                          other=-0.0, flag=i % 3 == 0, symbol="AB"[i % 2])
                reference.step(e)
                a.step(e)
            self.assertEqual(a.snapshot(), reference.snapshot())
            b.restore(json.loads(json.dumps(reference.snapshot())))
            restored_reference = Interpreter(self.strategy)
            restored_reference.restore(json.loads(json.dumps(a.snapshot())))
            # Restore replaces an already-populated engine, including its event gate.
            a.restore(b.snapshot())
            for i in range(37, 100):
                e = event(i, 99 + i % 3, other=100.0, flag=i % 3 == 0,
                          symbol="AB"[i % 2], session="day1" if i < 50 else "day2")
                expected = reference.step(e)
                self.assertEqual(a.step(e), expected)
                self.assertEqual(b.step(e), expected)
                self.assertEqual(restored_reference.step(e), expected)
            self.assertEqual(a.snapshot(), reference.snapshot())

    def test_bad_native_restore_is_transactional(self):
        with Native(self.strategy, self.artifact) as native:
            native.step(event(0, other=100, flag=True))
            before = native.snapshot()
            bad = copy.deepcopy(before)
            bad["symbols"]["A"]["cooldowns"].clear()
            with self.assertRaises(StrategyError):
                native.restore(bad)
            self.assertEqual(native.snapshot(), before)
            for raw in [b"", b"SDSTATE2 wrong -1 -1 0", b"SDSTATE2 " + self.strategy.fingerprint.encode() + b" 0 0 -1"]:
                self.assertEqual(native.library.sd_restore(native._handle, raw, len(raw)), 1)
                self.assertEqual(native.snapshot(), before)

    def test_identity_mismatch(self):
        with self.assertRaises(StrategyError):
            Native(crossing_strategy(), self.artifact)

    def test_constant_only_and_hostile_debug_string(self):
        g = Graph()
        strategy = g.build('"bad\\name', out=g.constant(1.25))
        data = strategy.to_dict()
        data["nodes"][0]["source"] = '*/\n#error injected\\'
        strategy = Strategy.from_dict(data)
        artifact = build(strategy, self.temp.name)
        with Native(strategy, artifact) as native:
            self.assertEqual(native.step(Event("A", 0, 0, 0, {})), {"out": 1.25})


if __name__ == "__main__":
    unittest.main()
