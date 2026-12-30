"""Sequences: functions that run other functions in order, with waits, each checked by the safety layer."""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402
from korvena_edge.sim import SimAdapter  # noqa: E402

SPEC = {
    "name": "test stand",
    "status_function": "read_status",
    "emergency": {"function": "emergency_stop"},
    "functions": [
        {"name": "read_status", "safety": "read"},
        {"name": "igniter_on"},
        {"name": "open_ox", "requires": [{"rule": "igniter and not estop", "message": "arm the igniter first"}]},
        {"name": "open_fuel", "requires": [{"rule": "ox_open", "message": "oxidiser first"}]},
        {"name": "close_ox"},
        {"name": "close_fuel", "requires": [{"rule": "not jammed", "message": "fuel valve jammed"}]},
        {"name": "emergency_stop"},
        {"name": "fire", "sequence": [{"call": "igniter_on"}, {"wait_s": 0.5}, {"call": "open_ox"}, {"wait_s": 0.5}, {"call": "open_fuel"}]},
        {"name": "fire_cold", "sequence": [{"call": "open_ox"}, {"wait_s": 1}, {"call": "open_fuel"}]},
        {"name": "abort", "continue_on_fail": True, "sequence": [{"call": "close_fuel"}, {"wait_s": 0.5}, {"call": "close_ox"}]},
    ],
    "sim": {
        "state": {"igniter": False, "ox_open": False, "fuel_open": False, "estop": False, "jammed": False},
        "functions": {
            "igniter_on": {"set": {"igniter": "True"}},
            "open_ox": {"set": {"ox_open": "True"}},
            "open_fuel": {"set": {"fuel_open": "True"}},
            "close_ox": {"set": {"ox_open": "False"}},
            "close_fuel": {"set": {"fuel_open": "False"}},
            "emergency_stop": {"set": {"estop": "True"}},
        },
    },
}


def make(spec=SPEC):
    dev = Device(copy.deepcopy(spec))
    ad = SimAdapter(dev)
    return dev, ad, Runtime(dev, ad, None)


class SequenceTests(unittest.TestCase):
    def test_runs_steps_in_order_with_waits(self):
        _, ad, rt = make()
        text, outcome = rt.execute("fire", {}, source="operator")
        self.assertEqual(outcome, "ok", text)
        self.assertEqual([c["name"] for c in ad.calls], ["igniter_on", "open_ox", "open_fuel"])
        self.assertEqual([c["t"] for c in ad.calls], [0.0, 0.5, 1.0])
        self.assertTrue(ad.sim.state["fuel_open"])

    def test_refused_step_stops_a_normal_sequence(self):
        _, ad, rt = make()
        text, outcome = rt.execute("fire_cold", {}, source="operator")
        self.assertEqual(outcome, "blocked")
        self.assertIn("arm the igniter first", text)
        self.assertEqual(ad.calls, [])  # open_fuel never ran

    def test_abort_keeps_going_after_a_failed_step(self):
        _, ad, rt = make()
        rt.execute("fire", {}, source="operator")
        ad.sim.state["jammed"] = True
        text, outcome = rt.execute("abort", {}, source="trigger")
        self.assertEqual(outcome, "blocked")
        self.assertIn("ran every step", text)
        self.assertFalse(ad.sim.state["ox_open"])  # the next step still closed the oxidiser

    def test_emergency_stop_interrupts_a_running_sequence(self):
        _, ad, rt = make()
        orig = ad.wait

        def wait(s):
            rt.emergency(source="test")
            orig(s)
        ad.wait = wait
        text, outcome = rt.execute("fire", {}, source="operator")
        self.assertEqual(outcome, "blocked")
        self.assertIn("emergency stop", text)
        self.assertEqual([c["name"] for c in ad.calls], ["igniter_on", "emergency_stop"])

    def test_bad_sequences_are_refused(self):
        for fns, msg in [
            ([{"name": "a", "sequence": [{"call": "nope"}]}], "not a function"),
            ([{"name": "b"}, {"name": "s1", "sequence": [{"call": "b"}]}, {"name": "s2", "sequence": [{"call": "s1"}]}], "cannot call sequences"),
            ([{"name": "a", "sequence": [{"wait_s": 0}]}], "wait_s"),
            ([{"name": "a", "sequence": []}], "1 to 50"),
            ([{"name": "c", "safety": "confirm"}, {"name": "s", "sequence": [{"call": "c"}]}], "must have safety 'confirm'"),
        ]:
            with self.assertRaises(DeviceError) as e:
                Device({"functions": fns})
            self.assertIn(msg, str(e.exception))
        spec = copy.deepcopy(SPEC)
        spec["emergency"] = {"function": "abort"}
        with self.assertRaises(DeviceError):
            Device(spec)


if __name__ == "__main__":
    unittest.main()
