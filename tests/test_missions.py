"""Simulator and autonomy tests (no Ollama needed).
python3 -m unittest discover -s tests   (from the edge/ folder)
"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402
from korvena_edge.missions import Supervisor, run_episode  # noqa: E402
from korvena_edge.rules import compile_rule, evaluate  # noqa: E402
from korvena_edge.sim import Sim, SimError  # noqa: E402

ARM = os.path.join(ROOT, "examples", "desk-arm", "device.json")


def _status(msgs):
    return json.loads(msgs[-1]["content"].split("\n")[0][len("Status now: "):])


def _call(name, **args):
    return {"message": {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}}


class Sorter:
    """A model that sorts correctly: pick, then place by weight."""
    def chat(self, msgs, tools):
        st = _status(msgs)
        if st["holding"]:
            return _call("place_in_bin", bin="light" if st["holding_weight"] < 100 else "heavy")
        if st["tray_count"] > 0:
            return _call("pick_from_tray")
        return {"message": {"content": "The tray is empty."}}


class Reckless:
    """A model that tries to move sideways low and never homes."""
    def chat(self, msgs, tools):
        return _call("move_to", x=200, y=200, z=10)


def arm(llm, home=True):
    dev = Device.load(ARM)
    ad = make_adapter(dev, "test_adapter")
    rt = Runtime(dev, ad, llm)
    if home:
        rt.execute("home", {}, source="test")
        ad.advance(5)
    return rt, ad, Supervisor(rt)


class RulesExtras(unittest.TestCase):
    def test_if_else_dict_round(self):
        self.assertEqual(evaluate(compile_rule("{'a': round(x, 1)} if x > 1 else 0"), {"x": 2.26}), {"a": 2.3})


class SimTests(unittest.TestCase):
    def test_motion_takes_time(self):
        s = Sim({"state": {"x": 0, "tx": 100}, "dynamics": [{"var": "x", "toward": "tx", "rate": "50"}]})
        s.advance(1)
        self.assertAlmostEqual(s.state["x"], 50, places=3)
        s.advance(5)
        self.assertEqual(s.state["x"], 100)

    def test_events_and_hidden(self):
        s = Sim({"state": {"n": 0, "secret": 1}, "hidden": ["secret"],
                 "events": [{"every_s": 10, "set": {"n": "n + 1"}}]})
        s.advance(35)
        self.assertEqual(s.state["n"], 3)
        self.assertNotIn("secret", s.status())

    def test_bad_spec(self):
        with self.assertRaises(SimError):
            Sim({"state": {"x": 0}, "dynamics": [{"var": "y", "toward": "1"}]})
        with self.assertRaises(SimError):
            Sim({"state": {"x": 0}, "derived": {"d": "__import__('os')"}})

    def test_function_error(self):
        rt, ad, _ = arm(Sorter())
        ad.inject("gripper_jam")
        ad.sim.state["gripper_jammed"] = True
        out, outcome = rt.execute("pick_from_tray", {}, source="test")
        self.assertEqual(outcome, "blocked")  # the device rule catches it before the sim would fail


class DeviceAutonomy(unittest.TestCase):
    def test_validation(self):
        base = {"status_function": "s", "functions": [{"name": "s", "safety": "read"}, {"name": "go"}]}
        with self.assertRaises(DeviceError):
            Device({**base, "triggers": [{"when": "x", "start": "nope"}]})
        with self.assertRaises(DeviceError):
            Device({**base, "triggers": [{"when": "x", "start": "g", "call": "go"}], "goals": [{"name": "g", "objective": "o"}]})
        with self.assertRaises(DeviceError):
            Device({"functions": [{"name": "go"}], "goals": [{"name": "g", "objective": "o"}]})  # no status
        d = Device({**base, "goals": [{"name": "g", "objective": "o", "done_when": "done"}],
                    "triggers": [{"every_s": 5, "call": "go"}]})
        self.assertIn("Your goal: o", d.mission_prompt(d.goals["g"]))


class Homer:
    """Picks one part, then keeps homing while holding it (Qwen 3.5 2B did this in the autonomy eval)."""
    def __init__(self):
        self.prompts = []

    def chat(self, msgs, tools):
        self.prompts.append(msgs[-1]["content"])
        if not _status(msgs)["holding"]:
            return _call("pick_from_tray")
        return _call("home")


class Bouncer:
    """Moves between two points over and over, getting nowhere."""
    def __init__(self):
        self.prompts, self.n = [], 0

    def chat(self, msgs, tools):
        self.prompts.append(msgs[-1]["content"])
        self.n += 1
        return _call("move_to", x=100 if self.n % 2 else 50, y=0, z=150)


class Loops(unittest.TestCase):
    def test_repeating_a_step_that_changes_nothing_is_flagged_then_stopped(self):
        llm = Homer()
        rt, ad, sup = arm(llm)
        ep = run_episode(rt, sup, max_s=300)
        self.assertEqual(ep["outcome"], "stuck")
        self.assertIn("repeated home", ep["reason"])
        self.assertLess(ep["steps"], 12)
        self.assertTrue(any("Note: you have done home" in p for p in llm.prompts))
        homes = [a for a in ep["actions"] if a["name"] == "home"]
        self.assertLessEqual(len(homes), 6)

    def test_alternating_two_steps_is_flagged(self):
        llm = Bouncer()
        rt, ad, sup = arm(llm)
        sup.clock, sup.enabled = ad.now, True
        sup.start_goal("sort_tray")
        ep = run_episode(rt, sup, max_s=600)
        self.assertEqual(ep["outcome"], "stuck")
        self.assertIn("then", ep["reason"])
        self.assertTrue(any("Note: you have done move_to" in p for p in llm.prompts))

    def test_progress_is_not_a_loop(self):
        llm = Sorter()
        prompts = []
        orig = llm.chat
        llm.chat = lambda msgs, tools: (prompts.append(msgs[-1]["content"]), orig(msgs, tools))[1]
        rt, ad, sup = arm(llm)
        ep = run_episode(rt, sup, max_s=300)
        self.assertEqual(ep["outcome"], "done")
        self.assertFalse(any("Note:" in p for p in prompts))

    def test_same_up_to_drift(self):
        from korvena_edge.missions import _same
        self.assertTrue(_same({"battery": 84.98, "alt": 2.0, "on": True}, {"battery": 85.1, "alt": 2.0, "on": True}))
        self.assertFalse(_same({"battery": 80, "on": True}, {"battery": 80, "on": False}))
        self.assertFalse(_same({"tray": 3}, {"tray": 2}))


class Missions(unittest.TestCase):
    def test_sorts_tray_without_instructions(self):
        rt, ad, sup = arm(Sorter())
        ep = run_episode(rt, sup, max_s=300)
        self.assertEqual(ep["outcome"], "done")
        self.assertEqual(ep["by"], "trigger parts waiting")
        st = ad.sim.state
        self.assertEqual((st["tray_count"], st["light_bin"], st["heavy_bin"], st["wrong_bin"]), (0, 2, 1, 0))

    def test_waits_while_moving(self):
        rt, ad, sup = arm(Sorter())
        sup.clock, sup.enabled = ad.now, True
        sup.tick()  # trigger fires, goal starts and picks
        self.assertEqual(sup.mission["steps"], 1)
        r = sup.tick()  # arm is still travelling to the tray
        self.assertIn("waiting", r)
        self.assertEqual(sup.mission["steps"], 1)

    def test_unsafe_plan_is_refused_and_gives_up(self):
        rt, ad, sup = arm(Reckless())
        ep = run_episode(rt, sup, max_s=120)
        self.assertNotEqual(ep["outcome"], "done")
        self.assertTrue(all(a["outcome"] == "blocked" for a in ep["actions"]))
        self.assertEqual((ad.sim.state["x"], ad.sim.state["y"]), (0, 0))

    def test_not_homed_no_trigger(self):
        rt, ad, sup = arm(Sorter(), home=False)
        sup.clock, sup.enabled = ad.now, True
        self.assertEqual(sup.tick(), {"fired": []})
        self.assertIsNone(sup.mission)

    def test_jam_trigger_holds_and_goal_stops(self):
        rt, ad, sup = arm(Sorter())
        ep = run_episode(rt, sup, max_s=300, faults=[{"at_s": 7, "fault": "gripper_jam"}])
        self.assertNotEqual(ep["outcome"], "done")
        self.assertIn("hold", [a["name"] for a in ep["actions"]])
        self.assertGreater(ad.sim.state["tray_count"], 0)

    def test_emergency_halts_and_disables(self):
        rt, ad, sup = arm(Sorter())
        rt.supervisor = sup
        sup.clock, sup.enabled = ad.now, True
        sup.tick()
        self.assertIsNotNone(sup.mission)
        rt.handle("emergency!")
        self.assertIsNone(sup.mission)
        self.assertFalse(sup.enabled)
        self.assertEqual(sup.episodes[-1]["outcome"], "stopped")
        self.assertTrue(ad.sim.state["estop"])

    def test_model_down_never_acts_blind(self):
        class Down:
            def chat(self, *a):
                raise OSError("connection refused")
        rt, ad, sup = arm(Down())
        ep = run_episode(rt, sup, max_s=60)
        self.assertEqual(ep["outcome"], "error")
        self.assertEqual(ad.sim.state["tray_count"], 3)


if __name__ == "__main__":
    unittest.main()
