"""Policy shield: a learned controller's command stream is clamped, slew-limited, rule-checked,
and falls back to a safe call when it goes quiet."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402
from korvena_edge.shield import Shield  # noqa: E402


class Arm:
    def __init__(self):
        self.calls, self.state = [], {"estop": False, "person_near": False, "j1": 0.0}

    def call(self, name, args):
        self.calls.append((name, dict(args)))
        if name == "status":
            return dict(self.state)
        if name == "move_joints":
            self.state["j1"] = args.get("j1", self.state["j1"])
        return "ok"


class LLM:
    model = "none"


SPEC = {
    "name": "arm", "model": "x", "status_function": "status",
    "emergency": {"function": "estop"},
    "functions": [
        {"name": "status", "safety": "read"},
        {"name": "estop", "safety": "act"},
        {"name": "hold", "safety": "act"},
        {"name": "move_joints", "safety": "act",
         "parameters": {"type": "object", "properties": {"j1": {"type": "number", "minimum": -90, "maximum": 90},
                                                         "grip": {"type": "integer", "minimum": 0, "maximum": 100}}},
         "requires": [{"rule": "not estop", "message": "the arm is stopped"},
                      {"rule": "not person_near or abs(args.j1 - j1) < 5", "message": "slow near a person"}]},
    ],
    "policy": {"function": "move_joints", "timeout_s": 0.2, "fallback": {"call": "hold"},
               "max_step": {"j1": 10}, "max_interventions": 3, "per_s": 60},
}


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


def make(policy=None):
    spec = dict(SPEC, policy={**SPEC["policy"], **(policy or {})})
    arm = Arm()
    rt = Runtime(Device(spec, HERE), arm, LLM())
    clock = Clock()
    return rt, arm, Shield(rt, spec["policy"], clock), clock


class ShieldTest(unittest.TestCase):
    def test_pass_clamp_and_slew(self):
        rt, arm, sh, clock = make()
        self.assertEqual(sh.step({"j1": 5, "grip": 40})["action"], "pass")
        r = sh.step({"j1": 80})  # 75 degrees in one command: slewed to +10
        self.assertEqual((r["action"], r["sent"]["j1"]), ("clamped", 15))
        sh.last_sent = {"j1": 85}
        r = sh.step({"j1": 500, "grip": 100.4})
        self.assertEqual((r["sent"]["j1"], r["sent"]["grip"]), (90, 100))
        self.assertTrue(any("above 90" in w for w in r["why"]))

    def test_rule_failure_holds_instead_of_clamping(self):
        rt, arm, sh, clock = make()
        sh.step({"j1": 0})
        arm.state["person_near"] = True
        clock.t += 1
        r = sh.step({"j1": 8})
        self.assertEqual((r["action"], r["sent"]), ("held", None))
        self.assertIn("slow near a person", r["why"][-1])
        self.assertEqual(sum(1 for c in arm.calls if c[0] == "move_joints"), 1)

    def test_too_many_interventions_trip_the_stop(self):
        rt, arm, sh, clock = make()
        arm.state["estop"] = True
        for _ in range(3):
            clock.t += 1
            self.assertEqual(sh.step({"j1": 1})["action"], "held")
        clock.t += 1
        self.assertEqual(sh.step({"j1": 1})["action"], "stopped")
        self.assertIn(("estop", {}), arm.calls)
        arm.state["estop"] = False
        self.assertEqual(sh.step({"j1": 1})["action"], "stopped")  # latched
        sh.reset()
        self.assertEqual(sh.step({"j1": 1})["action"], "pass")

    def test_stop_mode_and_hold_mode(self):
        rt, arm, sh, clock = make({"on_violation": "stop"})
        self.assertEqual(sh.step({"j1": 120})["action"], "stopped")
        rt, arm, sh, clock = make({"on_violation": "hold"})
        self.assertEqual(sh.step({"j1": 120})["action"], "held")
        self.assertNotIn("move_joints", [c[0] for c in arm.calls])

    def test_deadman_fallback_once(self):
        rt, arm, sh, clock = make()
        self.assertFalse(sh.tick())  # nothing streamed yet
        sh.step({"j1": 1})
        clock.t += 0.1
        self.assertFalse(sh.tick())
        clock.t += 0.2
        self.assertTrue(sh.tick())
        self.assertFalse(sh.tick())  # once per silence
        self.assertEqual([c[0] for c in arm.calls].count("hold"), 1)
        self.assertTrue(sh.state()["idle"])

    def test_config_checked(self):
        bad = dict(SPEC, policy={"function": "status"})
        with self.assertRaisesRegex(DeviceError, "act function"):
            Device(bad, HERE)
        bad = dict(SPEC, policy={"function": "move_joints", "max_step": {"nope": 1}})
        with self.assertRaisesRegex(DeviceError, "max_step"):
            Device(bad, HERE)


if __name__ == "__main__":
    unittest.main()
