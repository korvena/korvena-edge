"""Derived readings: voting over redundant sensors, expressions, averages and rates."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.derived import Derived, DerivedError, check_config, vote  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


class Boiler:
    def __init__(self):
        self.st = {"temp_a": 80.0, "temp_b": 80.6, "temp_c3": 79.9, "voltage": 230, "current": 4.0}
        self.calls = []

    def call(self, name, args):
        if name == "status":
            return dict(self.st)
        self.calls.append(name)
        return "ok"


class LLM:
    model = "none"


class DerivedTest(unittest.TestCase):
    def test_vote(self):
        self.assertEqual(vote([80.0, 80.6, 79.9], 2, 2), (80.0, []))
        self.assertEqual(vote([80.0, 140.0, 79.9], 2, 2), (79.95, [1]))  # one sensor broken: 2 of 3 still agree
        self.assertEqual(vote([80.0, None, 79.0], 2, 2), (79.5, [1]))
        self.assertEqual(vote([80.0, None, 120.0], 2, 2)[0], None)        # cannot tell which is right
        self.assertEqual(vote([80.0, 95.0], 2, 2)[0], None)
        self.assertEqual(vote([80.0, True, "x"], 2, 2)[0], None)          # only finite numbers count

    def test_expr_ewma_rate(self):
        clock = Clock()
        d = Derived({"power_w": {"expr": "voltage * current"}, "bad": {"expr": "voltage / 0"},
                     "avg": {"ewma": "flow", "tau_s": 10}, "rise": {"rate": "level"},
                     "watts_k": {"expr": "power_w / 1000"}}, clock)
        a = d.apply({"voltage": 230, "current": 2, "flow": 10, "level": 100})
        self.assertEqual((a["power_w"], a["watts_k"], a["bad"], a["avg"], a["rise"]), (460, 0.46, None, 10.0, None))
        clock.t = 10
        b = d.apply({"voltage": 230, "current": 2, "flow": 20, "level": 105})
        self.assertAlmostEqual(b["avg"], 10 + 10 * (1 - 2.718281828 ** -1), places=4)
        self.assertEqual(b["rise"], 0.5)

    def test_config_errors(self):
        for bad in ({"x": {}}, {"x": {"vote": ["a"], "max_spread": 1}}, {"x": {"vote": ["a", "b"]}},
                    {"x": {"expr": "import os"}}, {"x": {"ewma": "a"}}, {"x": {"expr": "a", "rate": "b"}}):
            with self.assertRaises(DerivedError):
                check_config(bad)

    def test_rules_see_voted_value_and_block_when_sensors_disagree(self):
        spec = {"name": "boiler", "model": "x", "status_function": "status",
                "derived": {"temp_c": {"vote": ["temp_a", "temp_b", "temp_c3"], "max_spread": 2}},
                "functions": [{"name": "status", "safety": "read"},
                              {"name": "open_valve", "safety": "act", "requires": [{"rule": "temp_c < 95"}]}],
                "adapter": {"type": "python", "module": "none.py"}}
        dev = Device(spec, HERE)
        from korvena_edge.derived import DerivedAdapter
        boiler = Boiler()
        rt = Runtime(dev, DerivedAdapter(dev, boiler), LLM())
        self.assertEqual(rt.execute("open_valve", {})[1], "ok")
        boiler.st["temp_b"] = 20.0           # one sensor drifts: still a 2-of-3 majority
        self.assertEqual(rt.execute("open_valve", {})[1], "ok")
        self.assertEqual(rt.status()["derived_faults"], {"temp_c": ["temp_b"]})
        boiler.st["temp_a"] = 140.0          # no majority: the value is null and the rule blocks
        self.assertEqual(rt.execute("open_valve", {})[1], "blocked")
        with self.assertRaisesRegex(DeviceError, "derived"):
            Device({**spec, "derived": {"t": {"vote": ["a"]}}}, HERE)


if __name__ == "__main__":
    unittest.main()
