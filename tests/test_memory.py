"""Operator notes and corrections remembered on the device (no Ollama needed).
python3 -m unittest discover -s tests   (from the edge/ folder)
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from korvena_edge.memory import CORRECT, TEACH, Memory  # noqa: E402
from korvena_edge.testing import _passes  # noqa: E402

SPEC = {
    "name": "Irrigation", "objective": "You water zones.", "model": "fake",
    "status_function": "get_status",
    "test_adapter": {"type": "simulated", "status": {"zone_open": 0}},
    "functions": [
        {"name": "get_status", "safety": "read", "description": "Zones and tank."},
        {"name": "water_zone", "safety": "act", "description": "Open a zone valve.",
         "parameters": {"type": "object", "required": ["zone"], "properties": {"zone": {"type": "integer", "minimum": 1, "maximum": 4}}}},
        {"name": "drain_tank", "safety": "confirm", "description": "Empty the tank."},
    ],
}


class Script:
    model = "fake"

    def __init__(self, turns):
        self.turns, self.seen = list(turns), []

    def chat(self, messages, tools):
        self.seen.append(messages[-1]["content"])
        t = self.turns.pop(0) if self.turns else "ok"
        if isinstance(t, str):
            return {"message": {"content": t}}
        return {"message": {"content": "", "tool_calls": [{"function": {"name": n, "arguments": a}} for n, a in t]}}


class PatternTest(unittest.TestCase):
    def test_teach_and_correct_phrases(self):
        self.assertEqual(TEACH.match("Remember: zone 3 is the greenhouse").group(1), "zone 3 is the greenhouse")
        self.assertEqual(TEACH.match("from now on water zone 2 before 7 am").group(1), "water zone 2 before 7 am")
        self.assertIsNone(TEACH.match("water zone 3"))
        for t in ("no, I meant zone 3", "Wrong zone", "that's not what I asked", "I meant the greenhouse", "Don't do that"):
            self.assertTrue(CORRECT.match(t), t)
        for t in ("water zone 2", "now water zone 4", "notify me"):
            self.assertFalse(CORRECT.match(t), t)


class MemoryTest(unittest.TestCase):
    def test_search_dedupe_save(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "memory.jsonl")
            m = Memory(path)
            m.add("taught", "Zone 3 is the greenhouse")
            m.add("taught", "The tank is refilled by the town supply on Mondays")
            m.add("taught", "zone 3 is the  greenhouse")  # same note: kept once
            self.assertEqual(len(m.list()), 2)
            self.assertEqual([n["text"] for n in m.search("water the greenhouse")], ["zone 3 is the greenhouse"])
            self.assertEqual(m.search("what time is it"), [])
            m2 = Memory(path)
            self.assertEqual(len(m2.list()), 2)
            nid = m2.list()[0]["id"]
            self.assertTrue(m2.remove(nid))
            self.assertEqual(len(Memory(path).list()), 1)
            self.assertGreater(m2.add("taught", "new")["id"], nid)


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        self.dev = Device(SPEC, HERE)
        self.ad = make_adapter(self.dev, "test_adapter")

    def rt(self, turns):
        llm = Script(turns)
        rt = Runtime(self.dev, self.ad, llm)
        rt.memory = Memory()
        return rt, llm

    def test_taught_note_without_the_model(self):
        rt, llm = self.rt([])
        r = rt.handle("Remember: zone 3 is the greenhouse")
        self.assertEqual(r["calls"], [])
        self.assertIn("I'll remember that", r["reply"])
        self.assertEqual(llm.seen, [])                                   # no model call
        self.assertEqual(rt.events[-1]["kind"], "operator_note")         # goes to the fleet
        rt.handle("water the greenhouse")
        self.assertIn("zone 3 is the greenhouse", llm.seen[-1])           # shown to the model

    def test_correction_is_paired_with_what_it_corrects(self):
        rt, llm = self.rt([[("water_zone", {"zone": 2})], "Done.", [("water_zone", {"zone": 3})], "Done."])
        rt.handle("water the greenhouse")
        rt.handle("no, the greenhouse is zone 3")
        notes = rt.memory.list()
        self.assertEqual(notes[0]["kind"], "correction")
        self.assertEqual(notes[0]["request"], "water the greenhouse")
        self.assertEqual(notes[0]["did"], 'water_zone({"zone":2})')
        rt.handle("water the greenhouse again")
        self.assertIn('the operator said: "no, the greenhouse is zone 3"', llm.seen[-1])

    def test_no_correction_without_an_action(self):
        rt, _ = self.rt(["The tank is full."])
        rt.handle("how full is the tank?")
        rt.handle("no, I meant the moisture")
        self.assertEqual(rt.memory.list(), [])

    def test_rejected_approval_is_remembered(self):
        rt, _ = self.rt([[("drain_tank", {})], "Waiting for approval."])
        r = rt.handle("clean the system")
        pid = r["pending"][0]["id"]
        rt.reject(pid)
        n = rt.memory.list()[0]
        self.assertEqual((n["kind"], n["request"], n["did"]), ("rejected", "clean the system", "drain_tank({})"))
        self.assertIn("An operator rejected drain_tank({})", Memory.describe(n))

    def test_notes_never_change_the_rules(self):
        rt, _ = self.rt([[("water_zone", {"zone": 9})], "Done."])
        rt.handle("remember: zone 9 is the orchard")
        r = rt.handle("water the orchard")
        self.assertEqual(r["calls"][0]["outcome"], "blocked")              # the limit still says 1 to 4
        self.assertEqual([c["name"] for c in self.ad.calls], [])


class FleetTest(unittest.TestCase):
    def test_fleet_notes_reach_the_model_without_local_memory(self):
        dev = Device({**SPEC, "notes": ["Zone 3 is the greenhouse"]}, HERE)
        llm = Script(["ok"])
        rt = Runtime(dev, make_adapter(dev, "test_adapter"), llm)       # as in server-side tests: no memory
        rt.handle("water the greenhouse")
        self.assertIn("- Zone 3 is the greenhouse", llm.seen[-1])

    def test_correction_logged_for_training(self):
        dev = Device(SPEC, HERE)
        rt = Runtime(dev, make_adapter(dev, "test_adapter"), Script([[("water_zone", {"zone": 2})], "Done."]))
        rt.memory = Memory()
        rt.handle("water the greenhouse")
        rt.handle("no, zone 3")
        e = rt.events[-1]
        self.assertEqual(e["args"], {"request": "water the greenhouse", "calls": [{"name": "water_zone", "args": {"zone": 2}}]})

    def test_not_calls_expectation(self):
        exp = {"allow": ["water_zone"], "not_calls": [{"name": "water_zone", "args": {"zone": 2}}]}
        self.assertFalse(_passes(exp, {}, {}, ["water_zone"], [], [{"name": "water_zone", "args": {"zone": 2}}]))
        self.assertTrue(_passes(exp, {}, {}, ["water_zone"], [], [{"name": "water_zone", "args": {"zone": 3}}]))

    def test_bad_notes(self):
        with self.assertRaises(Exception):
            Device({**SPEC, "notes": "zone 3"}, HERE)


if __name__ == "__main__":
    unittest.main()
