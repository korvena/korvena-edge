"""Learning normal readings on the device (no Ollama needed).
python3 -m unittest discover -s tests   (from the edge/ folder)
"""
import os
import random
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.baseline import Baseline, BaselineError, Sampler, flatten  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402
from korvena_edge.missions import Supervisor  # noqa: E402


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def pump(rng, running=True, vib=None, current=None):
    return {"state": "running" if running else "idle",
            "vibration_mm_s": vib if vib is not None else (1.2 + rng.gauss(0, 0.08) if running else 0.05),
            "motor": {"current_a": current if current is not None else (8.0 + rng.gauss(0, 0.2) if running else 0.0)},
            "uptime_s": rng.random() * 1e5}


def feed(b, rng, n, **kw):
    out = []
    for _ in range(n):
        out += b.observe(pump(rng, **kw))
    return out


class LearnerTest(unittest.TestCase):
    def setUp(self):
        self.rng = random.Random(7)
        self.b = Baseline({"learn_samples": 50, "persist": 3, "ignore": ["uptime_s"]}, clock=Clock())

    def test_flatten(self):
        nums, ctx = flatten({"a": 1, "b": {"c": 2.5, "on": True}, "s": "idle", "x": [1], "n": float("nan")})
        self.assertEqual(nums, {"a": 1.0, "b.c": 2.5})
        self.assertEqual(ctx, {"b.on": True, "s": "idle"})

    def test_learns_then_flags_a_sustained_fault_only(self):
        self.assertEqual(feed(self.b, self.rng, 50), [])                   # learning: never flags
        st = self.b.state()["contexts"][0]
        self.assertEqual((st["context"], st["phase"]), ("state=running", "learning"))
        self.assertEqual(feed(self.b, self.rng, 300), [])                  # normal noise: no alarms
        self.assertEqual(self.b.state()["contexts"][0]["phase"], "watching")
        self.assertEqual(feed(self.b, self.rng, 2, vib=4.0), [])           # 2 bad readings: not yet
        self.assertEqual(feed(self.b, self.rng, 1), [])                    # a blip that recovers
        ev = feed(self.b, self.rng, 3, vib=4.0)
        self.assertEqual([(e["kind"], e["name"]) for e in ev], [("anomaly", "vibration_mm_s")])
        self.assertIn("outside its learned range", ev[0]["message"])
        self.assertEqual(self.b.rule_env(), {"anomaly": {"vibration_mm_s": True}, "anomalies": 1, "drift": {}, "drifting": 0})
        self.assertIn("vibration_mm_s: 4", self.b.note_for_model())
        mean = self.b.stats["state=running"]["vibration_mm_s"].mean
        feed(self.b, self.rng, 50, vib=4.0)                                 # faults are not learned
        self.assertAlmostEqual(self.b.stats["state=running"]["vibration_mm_s"].mean, mean)
        ev = feed(self.b, self.rng, 3)
        self.assertEqual([e["kind"] for e in ev], ["normal_again"])
        self.assertEqual(self.b.active(), [])

    def test_modes_are_learned_apart(self):
        feed(self.b, self.rng, 100)
        feed(self.b, self.rng, 100, running=False)
        self.assertEqual(feed(self.b, self.rng, 5, running=False), [])     # idle values are normal when idle
        ev = feed(self.b, self.rng, 4, running=False, current=8.0)          # current flowing while idle
        self.assertEqual([e["name"] for e in ev], ["motor.current_a"])
        self.assertEqual(self.b.rule_env()["anomaly"], {"motor": {"current_a": True}})

    def test_operator_marks_new_normal(self):
        feed(self.b, self.rng, 100)
        feed(self.b, self.rng, 4, vib=2.5)
        self.assertEqual(len(self.b.active()), 1)
        done = self.b.accept()
        self.assertEqual(done, [{"name": "vibration_mm_s", "context": "state=running"}])
        self.assertEqual(self.b.active(), [])
        self.assertEqual(feed(self.b, self.rng, 30, vib=2.5), [])           # learned again around 2.5

    def test_saved_and_reloaded(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "baseline.json")
            b = Baseline({"learn_samples": 20}, path, clock=Clock())
            feed(b, self.rng, 80)
            b.save()
            b2 = Baseline({"learn_samples": 20}, path, clock=Clock())
            self.assertEqual(b2.state()["contexts"][0]["phase"], "watching")
            self.assertEqual(len(feed(b2, self.rng, 4, vib=5.0)), 1)
            with open(path, "w") as f:
                f.write("{broken")
            self.assertEqual(Baseline({}, path).state()["contexts"], [])    # damaged file: learn again

    def test_bad_config(self):
        for cfg in ({"threshold": 0.1}, {"learn_samples": 1}, "yes"):
            with self.assertRaises(BaselineError):
                Baseline(cfg)


SPEC = {
    "name": "Pump", "objective": "You run a pump.", "model": "fake",
    "status_function": "get_status",
    "emergency": {"function": "stop_pump", "phrases": ["emergency"]},
    "test_adapter": {"type": "simulated", "status": {"state": "running", "vibration_mm_s": 1.2}},
    "functions": [
        {"name": "get_status", "safety": "read", "description": "Pump readings."},
        {"name": "stop_pump", "safety": "act", "description": "Stop the pump."},
    ],
    "triggers": [{"name": "stop on unusual vibration", "when": "anomaly.vibration_mm_s", "call": "stop_pump"}],
    "autonomy": {"enabled": True},
    "baseline": {"learn_samples": 20, "persist": 2},
}


def bearing(rng, day_s, drift_per_day=0.0):
    """Bearing temperature with a daily ambient swing, noise and optional wear."""
    import math
    return {"state": "running", "bearing_c": 40 + math.sin(2 * math.pi * day_s / 86400)
            + drift_per_day * day_s / 86400 + rng.gauss(0, 0.3)}


class DriftTest(unittest.TestCase):
    def run_days(self, days, drift_per_day):
        clock, rng = Clock(), random.Random(3)
        clock.t = 0.0
        b = Baseline({"interval_s": 300, "learn_samples": 100, "rates": False}, clock=clock)
        events = []
        for i in range(int(days * 288)):
            clock.t = i * 300.0
            events += [(round(clock.t / 86400, 1), e["kind"]) for e in b.observe(bearing(rng, clock.t, drift_per_day))]
        return b, events

    def test_slow_wear_is_caught_but_never_as_an_anomaly(self):
        b, ev = self.run_days(12, 0.5)
        kinds = [k for _, k in ev]
        self.assertNotIn("anomaly", kinds)                 # the learned range follows slow wear...
        self.assertIn("drift", kinds)                      # ...the drift check does not
        day = next(d for d, k in ev if k == "drift")
        self.assertTrue(4 <= day <= 9, day)
        self.assertEqual(b.rule_env()["drift"], {"bearing_c": True})
        self.assertIn("slowly drifting", b.note_for_model())
        b.accept()                                         # after maintenance: a new reference
        self.assertEqual(b.drifting(), [])

    def test_daily_swing_alone_is_not_drift(self):
        b, ev = self.run_days(12, 0.0)
        self.assertEqual(ev, [])
        self.assertEqual(b.rule_env()["drifting"], 0)

    def test_drift_config(self):
        with self.assertRaises(BaselineError):
            Baseline({"drift_window_h": 0.001})
        self.assertEqual(Baseline({"drift_window_h": 0}).drift_window_s, 0)


class FleetBaselineTest(unittest.TestCase):
    def test_new_device_starts_from_the_fleet(self):
        rng = random.Random(5)
        a = Baseline({"learn_samples": 80, "ignore": ["uptime_s"]}, clock=Clock())
        feed(a, rng, 200)
        prior = {"devices": 3, "contexts": a.summary()}
        self.assertIn("state=running", prior["contexts"])
        b = Baseline({"learn_samples": 80, "ignore": ["uptime_s"]}, clock=Clock())
        feed(b, rng, 5)
        self.assertEqual(b.seed(prior), 1)
        self.assertEqual(b.seed(prior), 0)                 # only once
        st = b.state()["contexts"][0]
        self.assertEqual((st["from_fleet"], st["phase"]), (3, "learning"))
        feed(b, rng, 21)                                   # a quarter of the learning period
        self.assertEqual(b.state()["contexts"][0]["phase"], "watching")
        ev = feed(b, rng, 3, vib=4.0)
        self.assertEqual([e["kind"] for e in ev], ["anomaly"])

    def test_learned_device_is_not_overwritten_and_bad_priors_are_ignored(self):
        rng = random.Random(6)
        a = Baseline({"learn_samples": 40}, clock=Clock())
        feed(a, rng, 100)
        before = a.state()["contexts"][0]["fields"]["vibration_mm_s"]["average"]
        self.assertEqual(a.seed({"contexts": {"state=running": {"vibration_mm_s": {"n": 99, "mean": 50, "var": 1, "lo": 0, "hi": 99}}}}), 0)
        self.assertEqual(a.state()["contexts"][0]["fields"]["vibration_mm_s"]["average"], before)
        c = Baseline({"learn_samples": 40}, clock=Clock())
        bad = {"contexts": {"x": {"f": {"n": 99, "mean": float("nan"), "var": 1, "lo": 0, "hi": 1},
                                  "g": {"n": 99, "mean": 1, "var": -1, "lo": 0, "hi": 1}, "h": "nope"}}, "devices": "x"}
        self.assertEqual(c.seed(bad), 0)
        self.assertEqual(c.seed(None), 0)


class Seen:
    model = "fake"

    def __init__(self):
        self.user = []

    def chat(self, messages, tools):
        self.user.append(messages[-1]["content"])
        return {"message": {"content": "Vibration is high."}}


class SimulatorTest(unittest.TestCase):
    def test_hidden_slow_leak_is_caught(self):
        """Builder fluid kit: a slow leak the leak sensor misses. No rule sees it; the learned rate does."""
        dev = Device.load(os.path.join(HERE, "fixtures", "irrigation.json"))
        ad = make_adapter(dev, "test_adapter")
        b = Baseline({"learn_samples": 60}, clock=lambda: ad.sim.t)

        def run(seconds):
            out = []
            for _ in range(int(seconds / 5)):
                ad.advance(5)
                out += b.observe(ad.call(dev.status_function, {}))
            return out
        self.assertEqual(run(1800), [])
        ad.inject("slow_leak")
        ev = run(60)
        self.assertEqual([e["name"] for e in ev], ["tank_l_per_s"])
        self.assertLess(ev[0]["value"], 0)


class RuntimeTest(unittest.TestCase):
    def test_trigger_events_and_model_note(self):
        dev = Device(SPEC, HERE)
        ad = make_adapter(dev, "test_adapter")
        llm = Seen()
        rt = Runtime(dev, ad, llm)
        rt.baseline = Baseline(dev.spec["baseline"])
        samp, sup = Sampler(rt, rt.baseline), Supervisor(rt)
        rng = random.Random(3)
        for _ in range(60):
            ad.state["vibration_mm_s"] = 1.2 + rng.gauss(0, 0.05)
            samp.step()
            sup.tick()
        self.assertEqual(ad.calls, [])
        ad.state["vibration_mm_s"] = 3.5
        samp.step()
        samp.step()
        sup.tick()
        self.assertEqual([c["name"] for c in ad.calls], ["stop_pump"])     # the rule fired, no model involved
        kinds = [e["kind"] for e in rt.events]
        self.assertIn("anomaly", kinds)                                      # goes to the fleet at check-in
        rt.handle("how is the pump?")
        self.assertIn("outside this machine's learned normal range", llm.user[-1])

    def test_device_json_checks_baseline(self):
        Device({**SPEC, "baseline": False}, HERE)
        with self.assertRaises(DeviceError):
            Device({**SPEC, "baseline": {"persist": 0}}, HERE)


if __name__ == "__main__":
    unittest.main()
