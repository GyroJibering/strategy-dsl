import unittest
from strategy_dsl import Graph, StrategyError
from strategy_dsl.ops import OPS


class RegistryTests(unittest.TestCase):
    def test_construction_rejects_without_build(self):
        g = Graph()
        x = g.input('x')
        for make in (lambda: x & x, lambda: x.lag(True),
                     lambda: x.rolling_mean(2, 3),
                     lambda: g.operation('add', x),
                     lambda: g.operation('unknown', x),
                     lambda: g.operation('add', x, x, extra=1),
                     lambda: g.input('', 'float64'),
                     lambda: g.constant(float('inf'))):
            before = len(g.nodes)
            with self.assertRaises(StrategyError):
                make()
            self.assertEqual(len(g.nodes), before)

    def test_bool_lag_and_mask_keep_type(self):
        g = Graph()
        flag = g.input('flag', 'bool')
        self.assertEqual(flag.lag().dtype, 'bool')
        self.assertEqual(flag.mask(flag).dtype, 'bool')

    def test_source_is_user_frame(self):
        g = Graph()
        x = g.input('x') + 1
        self.assertIn('test_ops.py:', g.nodes[x.index].source)

    def test_registry_has_rules(self):
        for spec in OPS.values():
            self.assertTrue(callable(spec.type_rule))
            self.assertGreaterEqual(spec.arity, 0)
