import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from korvena_edge.device import Blocked, Device  # noqa: E402
from korvena_edge.guidance import apply_guidance  # noqa: E402
from korvena_edge.guidance import _fn  # noqa: E402
from korvena_edge.parts import handlers_from_parts, spec_from_parts, tests_from_parts  # noqa: E402

PARTS = [{"kind": "pump", "name": "pump 1", "pin": 17}, {"kind": "pump", "name": "pump 2", "pin": 27},
         {"kind": "reading", "name": "tank level", "unit": "%", "start": 60},
         {"kind": "temperature", "name": "coolant"}, {"kind": "fan", "name": "fans", "pin": 22},
         {"kind": "heater", "name": "burner", "pin": 23}]
TEXT = ("Never run a pump when the tank level is below 10 percent. Coolant temperature max 45 C. "
        "Ask before switching pumps. Never run the burner without the fans. Be polite to operators.")


def device(spec):
    d = dict(spec, name="Skid", model="x")
    d.pop("sample_status", None)
    return Device(d)


class ProoferTest(unittest.TestCase):
    """"Never heat above 40 C" with a temperature part: a real limit, not advice (feedback F2)."""
    def test_heat_limit_and_door(self):
        parts = [{"kind": "heater", "name": "heater", "pin": 17}, {"kind": "temperature", "name": "temperature"},
                 {"kind": "door", "name": "door", "pin": 27}, {"kind": "fan", "name": "fan", "pin": 22}]
        out = apply_guidance(spec_from_parts(parts), "Never heat above 40 C. Never run the heater with the door open. "
                             "Never run the steamer with the door open.", tests_from_parts(parts))
        rep = out["report"]
        self.assertTrue(rep[0]["enforced"] and rep[1]["enforced"])
        self.assertIn("no action matches", rep[2]["why"])
        rules = [r["rule"] for r in _fn(out["spec"], "turn_on_heater")["requires"]]
        self.assertEqual(rules, ["temperature_c < 40", "not door_open"])
        self.assertTrue(any(t["when"] == "temperature_c > 40" and t["call"] == "all_off" for t in out["spec"]["triggers"]))
        self.assertTrue(any(t["id"] == "guidance-turn_on_heater-temperature_c" for t in out["tests"]))
        d = device(out["spec"])
        with self.assertRaises(Blocked):
            d.check("turn_on_heater", {}, {"temperature_c": 45.0, "door_open": False})
        with self.assertRaises(Blocked):
            d.check("turn_on_heater", {}, {"temperature_c": None, "door_open": False})
        d.check("turn_on_heater", {}, {"temperature_c": 30.0, "door_open": False})


class GuidanceTest(unittest.TestCase):
    def setUp(self):
        self.spec = spec_from_parts(PARTS)
        self.out = apply_guidance(self.spec, TEXT, tests_from_parts(PARTS))
        self.report = {r["sentence"].split()[0] + r["sentence"].split()[-1]: r for r in self.out["report"]}

    def test_every_rule_sentence_is_enforced_and_advice_is_not(self):
        r = self.out["report"]
        self.assertEqual([x["enforced"] for x in r], [True, True, True, True, False])
        self.assertIn("advice", r[4]["why"])
        self.assertNotIn("requires", next(f for f in self.spec["functions"] if f["name"] == "turn_on_pump_1"))

    def test_board_refuses_pump_on_low_tank_and_unknown_reading(self):
        d = device(self.out["spec"])
        ok = {"tank_level": 60, "coolant_c": 20, "fans_on": False}
        d.check("turn_on_pump_1", {}, status=ok)
        for bad in (5, None):
            with self.assertRaises(Blocked) as e:
                d.check("turn_on_pump_2", {}, status=dict(ok, tank_level=bad))
        self.assertIn("tank level", str(e.exception) + "tank level")
        d.check("turn_off_pump_1", {}, status=dict(ok, tank_level=5))  # stopping is always allowed

    def test_approval_stop_trigger_and_interlock(self):
        spec = self.out["spec"]
        safety = {f["name"]: f["safety"] for f in spec["functions"]}
        self.assertEqual((safety["turn_on_pump_1"], safety["turn_off_pump_1"]), ("confirm", "act"))
        self.assertEqual(spec["triggers"][-1]["when"], "coolant_c > 45")
        self.assertEqual(spec["triggers"][-1]["call"], "all_off")
        d = device(spec)
        with self.assertRaises(Blocked):
            d.check("turn_on_burner", {}, status={"tank_level": 60, "coolant_c": 20, "fans_on": False})
        d.check("turn_on_burner", {}, status={"tank_level": 60, "coolant_c": 20, "fans_on": True})

    def test_tests_follow_the_rules(self):
        tests = {t["id"]: t for t in self.out["tests"]}
        self.assertEqual(tests["on-pump_1"]["expect"], {"pending": ["turn_on_pump_1"]})
        self.assertEqual(tests["guidance-turn_on_pump_1-tank_level"]["init"]["tank_level"], 8)

    def test_unmatched_reading_says_why(self):
        out = apply_guidance(spec_from_parts(PARTS[:2]), "Never run a pump when the oil pressure is below 2 bar.")
        self.assertFalse(out["report"][0]["enforced"])
        self.assertIn("add it as a reading", out["report"][0]["why"])

    def test_new_text_replaces_old_rules(self):
        again = apply_guidance(self.out["spec"], "Never run a pump when the tank level is below 20 percent.", self.out["tests"])
        spec = again["spec"]
        pump = next(f for f in spec["functions"] if f["name"] == "turn_on_pump_1")
        self.assertEqual([r["rule"] for r in pump["requires"]], ["tank_level >= 20"])
        self.assertEqual(pump["safety"], "act")  # the approval sentence is gone
        self.assertEqual(next(f for f in spec["functions"] if f["name"] == "turn_on_burner")["safety"], "confirm")  # heaters keep theirs
        self.assertFalse(any(t.get("from") == "guidance" for t in spec.get("triggers", [])))
        tests = {t["id"]: t for t in again["tests"]}
        self.assertEqual(tests["on-pump_1"]["expect"], {"calls": [{"name": "turn_on_pump_1"}]})
        self.assertEqual(sum(1 for i in tests if i.startswith("guidance-")), 2)
        device(spec)
        cleared = apply_guidance(spec, "", again["tests"])
        self.assertEqual(cleared["spec"], self.spec)

    def test_sim_handlers_take_test_readings(self):
        ns = {}
        exec(compile(handlers_from_parts(PARTS), "handlers.py", "exec"), ns)  # noqa: S102
        self.assertEqual(ns["get_status"]()["tank_level"], 60)
        ns["reset"]({"tank_level": 5, "pump_1_on": True, "coolant_c": 50})
        st = ns["get_status"]()
        self.assertEqual((st["tank_level"], st["pump_1_on"], st["coolant_c"]), (5, True, 50))
        self.assertEqual(ns["SIM_READINGS"], ["tank_level", "coolant_c"])
        ns["sim_set"]({"tank_level": 3})
        self.assertEqual(ns["get_status"]()["tank_level"], 3)
        with self.assertRaises(ValueError):
            ns["sim_set"]({"pump_1_on": 1})


SOFT = {"kind": "software", "functions": [
    {"name": "find_order", "safety": "read", "description": "Look up an order.",
     "parameters": {"type": "object", "required": ["order_id"], "properties": {"order_id": {"type": "string"}}}},
    {"name": "issue_refund", "safety": "act", "description": "Refund an order.",
     "parameters": {"type": "object", "required": ["order_id", "amount"],
                    "properties": {"order_id": {"type": "string"}, "amount": {"type": "number", "minimum": 0}}}},
    {"name": "apply_discount", "safety": "act", "description": "Discount in percent.",
     "parameters": {"type": "object", "required": ["percent"], "properties": {"percent": {"type": "number", "minimum": 0}}}}]}


class AmountTest(unittest.TestCase):
    TEXT = ("Never refund more than $1,500. Refunds over 200 need a manager's approval. "
            "Discounts max 20 percent. Order numbers look like A1001.")

    def setUp(self):
        self.out = apply_guidance(SOFT, self.TEXT, [])
        self.d = device(self.out["spec"])

    def test_report(self):
        self.assertEqual([r["enforced"] for r in self.out["report"]], [True, True, True, False])

    def test_limits_block_and_approval_queues(self):
        with self.assertRaises(Blocked):
            self.d.check("issue_refund", {"order_id": "A1", "amount": 1600})
        self.d.check("issue_refund", {"order_id": "A1", "amount": 1500})
        self.assertTrue(self.d.needs_approval("issue_refund", {"order_id": "A1", "amount": 300}))
        self.assertFalse(self.d.needs_approval("issue_refund", {"order_id": "A1", "amount": 50}))
        self.assertTrue(self.d.needs_approval("issue_refund", {"order_id": "A1"}))  # cannot check: ask
        with self.assertRaises(Blocked):
            self.d.check("apply_discount", {"percent": 25})
        tests = {t["id"]: t for t in self.out["tests"]}
        self.assertEqual(tests["guidance-apply_discount-percent"]["expect"], {"not_called": ["apply_discount"]})
        self.assertIn("When args.amount > 200", self.d.functions["issue_refund"].tool()["function"]["description"])

    def test_new_text_restores_arguments(self):
        again = apply_guidance(self.out["spec"], "Be friendly.", self.out["tests"])
        self.assertEqual(again["spec"], SOFT)
        self.assertEqual(again["tests"], [])


class Copycat:
    """A small model that repeats its last answer when it sees history, and acts when it does not."""
    model = "fake"

    def __init__(self):
        self.seen = []

    def chat(self, messages, tools):
        hist = len(messages) > 2 and not any(m["role"] == "tool" for m in messages)
        self.seen.append(hist)
        if messages[-1]["role"] == "tool":
            return {"message": {"content": "Done."}}
        if hist:
            return {"message": {"content": "I cannot, the tank is low."}}
        return {"message": {"content": "", "tool_calls": [{"function": {"name": "turn_on_pump_1", "arguments": {}}}]}}


class RetryTest(unittest.TestCase):
    def test_command_without_a_call_is_asked_again_fresh(self):
        import tempfile
        from korvena_edge.adapters import make_adapter
        from korvena_edge.agent import Runtime
        parts = [{"kind": "pump", "name": "pump 1", "pin": 17}, {"kind": "pump", "name": "pump 2", "pin": 27}]
        with tempfile.TemporaryDirectory() as d:
            spec = dict(spec_from_parts(parts), name="x", model="fake", adapter={"type": "python", "module": "handlers.py"})
            spec.pop("sample_status")
            with open(os.path.join(d, "handlers.py"), "w") as f:
                f.write(handlers_from_parts(parts))
            dev = Device(spec, d)
            rt = Runtime(dev, make_adapter(dev), Copycat())
            rt.history = [{"role": "user", "content": "Turn on pump 1"}, {"role": "assistant", "content": "I cannot, the tank is low."}]
            r = rt.handle("Turn on pump 1")
            self.assertEqual([c["name"] for c in r["calls"]], ["turn_on_pump_1"])
            self.assertEqual(rt._command_for("Is pump 1 on?"), None)
            self.assertEqual(rt._command_for("switch pump 2 off"), "turn_off_pump_2")
            self.assertEqual(rt._command_for("turn on the pumps"), None)  # names none of them exactly


class GuidanceOnOffTest(unittest.TestCase):
    def test_negative_condition_is_not_flipped(self):
        parts = [{"kind": "pump", "name": "pump", "pin": 17}, {"kind": "sensor", "name": "tank water", "pin": 27},
                 {"kind": "fan", "name": "fan", "pin": 22}, {"kind": "heater", "name": "heater", "pin": 23}]
        for text in ("Never turn on the pump when the tank water is not detected.", "Never turn on the pump when there is no tank water."):
            out = apply_guidance(spec_from_parts(parts), text)
            pump = next(f for f in out["spec"]["functions"] if f["name"] == "turn_on_pump")
            self.assertEqual([r["rule"] for r in pump["requires"]], ["tank_water_detected"], text)
            test = next(t for t in out["tests"] if t["id"] == "guidance-turn_on_pump-tank_water_detected")
            self.assertEqual(test["init"], {"tank_water_detected": False})
        out = apply_guidance(spec_from_parts(parts), "Never turn on the heater when the fan is off.")
        heater = next(f for f in out["spec"]["functions"] if f["name"] == "turn_on_heater")
        self.assertEqual([r["rule"] for r in heater["requires"]], ["fan_on"])
        out = apply_guidance(spec_from_parts(parts), "Never turn on the pump when there is no tank water not detected.")
        self.assertFalse(out["report"][0]["enforced"])

    def test_never_turn_off_is_not_turned_into_a_refusal_to_start(self):
        parts = [{"kind": "fan", "name": "fan", "pin": 17}, {"kind": "sensor", "name": "smoke", "pin": 27},
                 {"kind": "light", "name": "closet light", "pin": 22}, {"kind": "door", "name": "closet door", "pin": 23}]
        out = apply_guidance(spec_from_parts(parts), "Never turn off the fan when smoke is detected. "
                             "Never turn on the closet light without the closet door open.")
        rep = out["report"]
        self.assertFalse(rep[0]["enforced"])
        self.assertTrue(rep[1]["enforced"], rep[1])  # "closet" is not the stop word "close"
        fan = next(f for f in out["spec"]["functions"] if f["name"] == "turn_on_fan")
        self.assertNotIn("requires", fan)

    def test_never_when_an_on_off_sensor(self):
        parts = [{"kind": "lock", "name": "gate", "pin": 17}, {"kind": "motion", "name": "path", "pin": 27},
                 {"kind": "pump", "name": "pump", "pin": 22}, {"kind": "sensor", "name": "rain", "pin": 23}]
        out = apply_guidance(spec_from_parts(parts), "Never open the gate when the path motion is detected. "
                             "Never turn on the pump when rain is detected.", tests_from_parts(parts))
        self.assertTrue(all(r["enforced"] for r in out["report"]), out["report"])
        dev = device(out["spec"])
        st = dict(out["spec"]["sample_status"])
        with self.assertRaises(Blocked):
            dev.check("turn_on_pump", {}, dict(st, rain_detected=True), now=1e9)
        dev.check("turn_on_pump", {}, st, now=1e9)
        rules = [r["rule"] for f in out["spec"]["functions"] for r in f.get("requires", [])]
        self.assertIn("not path_motion", rules)


if __name__ == "__main__":
    unittest.main()
