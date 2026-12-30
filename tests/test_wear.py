"""Failure estimates: hours until a slowly moving reading reaches its limit.
python3 -m unittest discover -s tests
"""
import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from korvena_edge.baseline import Baseline, BaselineError  # noqa: E402
from korvena_edge.wear import fit  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_700_000_000.0

    def __call__(self):
        return self.t


def run(b, clock, hours, value_at, every_s=600):
    events = []
    for i in range(int(hours * 3600 / every_s)):
        clock.t += every_s
        events += b.observe({"state": "running", "filter_dp_bar": value_at(clock.t), "coolant_l": 5.0})
    return events


class WearTest(unittest.TestCase):
    def test_fit(self):
        slope, b, r2 = fit([(h * 3600, 2 + 0.5 * h) for h in range(10)])
        self.assertAlmostEqual(slope, 0.5)
        self.assertAlmostEqual(r2, 1.0)

    def test_clogging_filter_is_forecast(self):
        clock, rnd = Clock(), random.Random(3)
        path = os.path.join(tempfile.mkdtemp(), "baseline.json")
        cfg = {"limits": {"filter_dp_bar": {"max": 1.5}, "coolant_l": {"min": 2}}, "warn_h": 168}
        b = Baseline(cfg, path, clock)
        t0 = clock.t
        dp = lambda t: 0.3 + 0.004 * (t - t0) / 3600 + rnd.gauss(0, 0.01)   # +0.096 bar a day, limit in ~12 days
        events = run(b, clock, 24, dp)
        self.assertFalse([e for e in events if e["kind"] == "wear"])          # 12 days away: no warning yet
        e = b.wear.estimate("filter_dp_bar")
        self.assertAlmostEqual(e["slope_per_h"], 0.004, delta=0.001)
        self.assertAlmostEqual(e["eta_h"], (1.5 - 0.396) / 0.004, delta=40)
        self.assertIsNone(b.wear.estimate("coolant_l"))                       # flat: no estimate
        events = run(b, clock, 24 * 6, dp)                                      # a week on: under 7 days left
        wear = [e for e in events if e["kind"] == "wear"]
        self.assertEqual(len(wear), 1)
        self.assertIn("filter_dp_bar is heading for its max of 1.5", wear[0]["message"])
        env = b.rule_env()
        self.assertLess(env["eta_h"]["filter_dp_bar"], 168)
        self.assertIsNone(env["eta_h"]["coolant_l"])
        self.assertEqual(env["soonest_eta_h"], env["eta_h"]["filter_dp_bar"])
        self.assertIn("heading for their limits", b.note_for_model())
        self.assertIn("filter_dp_bar", b.state()["forecasts"])
        b.save()
        b2 = Baseline(cfg, path, clock)                                        # survives a restart
        self.assertEqual(b2.wear.estimate("filter_dp_bar")["eta_h"], b.wear.estimate("filter_dp_bar")["eta_h"])
        # filter changed: pressure drop back down, the warning clears
        events = run(b, clock, 80, lambda t: 0.3 + rnd.gauss(0, 0.01))
        self.assertTrue([e for e in events if e["kind"] == "normal_again" and e["name"] == "filter_dp_bar"])

    def test_bad_limits(self):
        for cfg in ({"limits": {"x": {}}}, {"limits": [1]}, {"limits": {"x": {"max": 1}}, "warn_h": 0}):
            with self.assertRaises(BaselineError):
                Baseline(cfg, None, Clock())


if __name__ == "__main__":
    unittest.main()
