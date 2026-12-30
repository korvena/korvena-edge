import unittest

from korvena_edge.rules import RuleError, compile_rule, evaluate


class RuleLimits(unittest.TestCase):
    def run_rule(self, expr, env=None):
        return evaluate(compile_rule(expr), env or {})

    def test_big_repeats_are_refused(self):
        for expr in ["len('a' * 100000000)", "len([0] * 20000000)", "len(20000000 * [0])"]:
            with self.assertRaises(RuleError):
                self.run_rule(expr)

    def test_growing_values_are_capped(self):
        env = {"s": "x" * 6000}
        with self.assertRaises(RuleError):
            self.run_rule("s + s", env)

    def test_deep_nesting_is_refused_at_load(self):
        with self.assertRaises(RuleError):
            compile_rule("not " * 3000 + "True")
        with self.assertRaises(RuleError):
            compile_rule("-" * 200 + "1")

    def test_normal_rules_still_work(self):
        self.assertEqual(self.run_rule("'ab' * 3"), "ababab")
        self.assertTrue(self.run_rule("x > 2 and len(items) == 2", {"x": 3, "items": [1, 2]}))


class SimWaitBudget(unittest.TestCase):
    def test_sequence_waits_are_capped_per_step(self):
        from korvena_edge.device import Device
        from korvena_edge.sim import SimAdapter
        from korvena_edge.agent import Runtime
        spec = {"name": "t", "status_function": "status", "functions": [
            {"name": "status", "safety": "read", "description": "s"},
            {"name": "noop", "safety": "act", "description": "n"},
            {"name": "long", "safety": "act", "description": "l",
             "sequence": [{"wait_s": 600}] * 50},
        ], "sim": {"state": {"x": 0}, "functions": {"noop": {"set": {"x": "x + 1"}}}}}
        dev = Device(spec)
        ad = SimAdapter(dev, spec["sim"])
        ad.limit_waits(300)
        rt = Runtime(dev, ad, None)
        text, _ = rt.execute("long", {}, source="test")
        self.assertLessEqual(ad.sim.t, 300.5)
        self.assertIn("at most 300 s", text)


if __name__ == "__main__":
    unittest.main()
