"""Fault injection: what the runtime does when the machine, the model, the disk or the clock misbehave.
python3 -m unittest tests.test_faults   (from the edge/ folder)
"""
import json
import math
import os
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault("KORVENA_EDGE_STATE", tempfile.mkdtemp(prefix="korvena-edge-test-state-"))

from korvena_edge import agent as agent_mod  # noqa: E402
from korvena_edge.adapters import DeviceCallError, SimulatedAdapter  # noqa: E402
from korvena_edge.agent import OpenAICompat, Runtime  # noqa: E402
from korvena_edge.device import Blocked, Device, Invalid  # noqa: E402
from korvena_edge.memory import Memory  # noqa: E402
from korvena_edge.missions import Supervisor  # noqa: E402
from korvena_edge.rules import RuleError, compile_rule, evaluate  # noqa: E402

SPEC = {
    "name": "Pump", "objective": "You run a pump.", "model": "fake",
    "status_function": "get_status",
    "emergency": {"function": "stop_pump", "phrases": ["emergency"]},
    "test_adapter": {"type": "simulated", "status": {"state": "running", "pressure": 2.0, "door_open": False, "mode": "auto"}},
    "functions": [
        {"name": "get_status", "safety": "read", "description": "Pump readings."},
        {"name": "stop_pump", "safety": "act", "description": "Stop the pump."},
        {"name": "start_pump", "safety": "act", "description": "Start the pump.",
         "requires": [{"rule": "not door_open", "message": "close the door"},
                      {"rule": "mode != 'service'", "message": "the pump is in service mode"}]},
        {"name": "set_speed", "safety": "act", "description": "Set the speed.",
         "parameters": {"type": "object", "properties": {"rpm": {"type": "number", "minimum": 0, "maximum": 100}},
                        "required": ["rpm"]}},
        {"name": "vent", "safety": "never", "description": "Open the vent."},
    ],
    "triggers": [{"name": "overpressure", "when": "pressure > 5", "call": "stop_pump"},
                 {"name": "ready", "when": "pressure < 1", "call": "set_speed", "args": {"rpm": 10}}],
    "autonomy": {"enabled": True, "tick_s": 0.2},
}


def _call(name, **args):
    return {"message": {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}}


class Scripted:
    """A model whose answer is produced by a function; `hook` runs while it 'thinks'."""
    model = "fake"

    def __init__(self, answer, hook=None):
        self.answer, self.hook, self.asked = answer, hook, 0

    def chat(self, msgs, tools):
        self.asked += 1
        if self.hook:
            self.hook()
        return self.answer() if callable(self.answer) else self.answer


def pump(llm=None, init=None, spec=None):
    dev = Device(spec or SPEC, HERE)
    ad = SimulatedAdapter(dev, (spec or SPEC)["test_adapter"]["status"])
    ad.reset(init or {})
    return Runtime(dev, ad, llm or Scripted({"message": {"content": "ok"}})), ad


def names(ad):
    return [c["name"] for c in ad.calls]


class StopDuringThinking(unittest.TestCase):
    def test_chat_reply_after_a_stop_is_not_run(self):
        holder = {}
        llm = Scripted(_call("start_pump"), hook=lambda: holder["rt"].emergency("button"))
        rt, ad = pump(llm)
        holder["rt"] = rt
        reply = rt.handle("start the pump")
        self.assertEqual(names(ad), ["stop_pump"])          # the stop, and nothing the model planned
        self.assertIn("emergency stop", json.dumps(reply).lower())

    def test_goal_step_after_a_stop_is_not_run(self):
        spec = dict(SPEC, goals=[{"name": "fill", "objective": "Fill the tank.", "done_when": "pressure > 9",
                                  "max_steps": 5, "timeout_s": 60}])
        holder = {}
        llm = Scripted(_call("start_pump"), hook=lambda: holder["rt"].emergency("button"))
        rt, ad = pump(llm, spec=spec)
        holder["rt"] = rt
        sup = Supervisor(rt)
        rt.supervisor = sup
        sup.start_goal("fill")
        sup.tick()
        self.assertEqual(names(ad), ["stop_pump"])
        self.assertFalse(sup.enabled)
        self.assertIsNone(sup.mission)

    def test_stop_trigger_fires_while_the_model_is_slow(self):
        spec = dict(SPEC, goals=[{"name": "fill", "objective": "Fill the tank.", "done_when": "pressure > 9",
                                  "max_steps": 5, "timeout_s": 60}])
        holder = {}

        def slow():
            holder["ad"].state["pressure"] = 7.0        # pressure climbs while the model thinks
            time.sleep(0.8)

        llm = Scripted(_call("set_speed", rpm=90), hook=slow)
        rt, ad = pump(llm, spec=spec)
        holder["ad"] = ad
        sup = Supervisor(rt)
        rt.supervisor = sup
        sup.start_goal("fill")
        t0 = time.monotonic()
        out = sup.tick()
        self.assertIn("stop_pump", names(ad))               # the trigger did not wait for the model
        self.assertNotIn("set_speed", names(ad))            # and the stale plan was dropped
        self.assertIn("discarded", out.get("step", {}))
        self.assertLess(time.monotonic() - t0, 5)


class EmergencyAlwaysGoesOut(unittest.TestCase):
    def test_stop_is_sent_while_another_call_hangs(self):
        rt, ad = pump()
        release = threading.Event()
        real = ad.call

        def call(name, args):
            if name == "set_speed":
                release.wait(10)                           # a stuck serial line holding the runtime lock
            return real(name, args)

        ad.call = call
        th = threading.Thread(target=rt.execute, args=("set_speed", {"rpm": 50}), daemon=True)
        th.start()
        time.sleep(0.1)
        t0 = time.monotonic()
        out = rt.emergency("button")
        took = time.monotonic() - t0
        release.set()
        th.join(5)
        self.assertTrue(out["ok"], out)
        self.assertIn("stop_pump", names(ad))
        self.assertLess(took, agent_mod.ESTOP_LOCK_WAIT_S + 1)

    def test_stop_is_sent_when_the_log_cannot_be_written(self):
        rt, ad = pump()
        d = tempfile.mkdtemp()
        rt.log_path = os.path.join(d, "no-such-dir", "calls.jsonl")   # every write fails with OSError
        out = rt.emergency("button")
        self.assertTrue(out["ok"], out)
        self.assertEqual(names(ad), ["stop_pump"])
        text, outcome = rt.execute("set_speed", {"rpm": 5})        # normal calls keep working too
        self.assertEqual(outcome, "ok", text)

    def test_stop_is_retried_once(self):
        rt, ad = pump()
        real, tries = ad.call, []

        def flaky(name, args):
            if name == "stop_pump":
                tries.append(1)
                if len(tries) == 1:
                    raise DeviceCallError("frame lost")
            return real(name, args)

        ad.call = flaky
        out = rt.emergency("button")
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(tries), 2)

    def test_adapter_bug_in_the_stop_is_reported_not_raised(self):
        rt, ad = pump()

        def broken(name, args):
            raise RuntimeError("bug")

        ad.call = broken
        out = rt.emergency("button")
        self.assertFalse(out["ok"])
        self.assertIn("physical stop", out["message"])

    def test_log_rotates(self):
        rt, ad = pump()
        d = tempfile.mkdtemp()
        rt.log_path = os.path.join(d, "calls.jsonl")
        with open(rt.log_path, "w") as f:
            f.write("x" * (agent_mod.LOG_ROTATE_BYTES + 10))
        rt.execute("set_speed", {"rpm": 5})
        self.assertTrue(os.path.exists(rt.log_path + ".1"))
        self.assertLess(os.path.getsize(rt.log_path), 10000)


class BadValues(unittest.TestCase):
    def test_nan_and_inf_are_refused(self):
        rt, ad = pump()
        for v in (math.nan, math.inf, -math.inf, "nan", "inf"):
            text, outcome = rt.execute("set_speed", {"rpm": v})
            self.assertEqual(outcome, "invalid", (v, text))
        self.assertEqual(names(ad), [])

    def test_missing_reading_blocks_not_and_not_equal(self):
        for init in ({"door_open": None}, {"mode": None}):
            rt, ad = pump(init=init)
            text, outcome = rt.execute("start_pump", {})
            self.assertEqual(outcome, "blocked", (init, text))
        rt, ad = pump()
        self.assertEqual(rt.execute("start_pump", {})[1], "ok")

    def test_rules_treat_none_as_unknown(self):
        for rule, env in (("not x", {"x": None}), ("x != 'a'", {"x": None}), ("x not in [1, 2]", {"x": None}),
                          ("not status.door", {"status": {"door": None}})):
            with self.assertRaises(RuleError, msg=rule):
                evaluate(compile_rule(rule), env)
        # Checking for a reading on purpose still works (kits build stop triggers this way).
        self.assertTrue(evaluate(compile_rule("x == None or not (x > 3)"), {"x": None}))
        self.assertFalse(evaluate(compile_rule("x != None"), {"x": None}))
        self.assertTrue(evaluate(compile_rule("not x"), {"x": False}))

    def test_bad_json_arguments_are_invalid_not_empty(self):
        got = OpenAICompat.from_openai({"choices": [{"message": {"tool_calls": [
            {"id": "a", "function": {"name": "set_speed", "arguments": "{rpm: 5"}}]}}]})
        args = got["message"]["tool_calls"][0]["function"]["arguments"]
        rt, ad = pump()
        self.assertEqual(rt.execute("set_speed", args)[1], "invalid")


class StopTriggersFailClosed(unittest.TestCase):
    def sup(self, init=None):
        rt, ad = pump(init=init)
        sup = Supervisor(rt)
        rt.supervisor = sup
        return rt, ad, sup

    def test_fail_closed_is_decided_by_the_call(self):
        dev = Device(SPEC, HERE)
        flags = {t.name: t.fail_closed for t in dev.triggers}
        self.assertEqual(flags, {"overpressure": True, "ready": False})
        spec = dict(SPEC, triggers=[{"name": "overpressure", "when": "pressure > 5", "call": "stop_pump", "fail_closed": False}])
        self.assertFalse(Device(spec, HERE).triggers[0].fail_closed)

    def test_missing_reading_fires_the_stop(self):
        rt, ad, sup = self.sup(init={"pressure": None})
        sup.tick()
        self.assertEqual(names(ad), ["stop_pump"])       # pressure unknown: stop
        sup.tick()
        self.assertEqual(names(ad), ["stop_pump"])       # once, not every tick

    def test_lost_status_fires_the_stop(self):
        rt, ad, sup = self.sup()
        real = ad.call

        def lost(name, args):
            if name == "get_status":
                raise DeviceCallError("no reply")
            return real(name, args)

        ad.call = lost
        out = sup.tick()
        self.assertEqual(names(ad), ["stop_pump"])
        self.assertIn("error", out)

    def test_other_triggers_do_not_fire_on_unknown(self):
        rt, ad, sup = self.sup(init={"pressure": None})
        sup.tick()
        self.assertNotIn("set_speed", names(ad))

    def test_trigger_exception_is_logged_and_others_run(self):
        spec = dict(SPEC, triggers=[{"name": "a", "when": "pressure > 5", "call": "set_speed", "args": {"rpm": 1}},
                                    {"name": "b", "when": "pressure > 5", "call": "stop_pump"}])
        rt, ad = pump(init={"pressure": 9}, spec=spec)
        sup = Supervisor(rt)
        real = ad.call

        def bug(name, args):
            if name == "set_speed":
                raise RuntimeError("driver bug")
            return real(name, args)

        ad.call = bug
        real_exec = rt.execute

        def exec_(name, args, source="model"):
            if name == "set_speed":
                raise RuntimeError("driver bug")
            return real_exec(name, args, source=source)

        rt.execute = exec_
        sup.tick()
        self.assertIn("stop_pump", names(ad))
        self.assertIn("driver bug", sup.last_error)


class BadModelOutput(unittest.TestCase):
    def test_garbage_replies_never_crash(self):
        for res in (None, [], "text", {"message": None}, {"message": {"content": 5}},
                    {"message": {"tool_calls": "x"}}, {"message": {"tool_calls": [None, 3, {"function": "x"}]}},
                    {"message": {"tool_calls": [{"function": {"name": None, "arguments": "[]"}}]}}):
            rt, ad = pump(Scripted(res))
            rt.handle("go")
            self.assertEqual(names(ad), [], res)

    def test_a_flood_of_calls_is_cut_off(self):
        flood = {"message": {"content": "", "tool_calls": [{"function": {"name": "set_speed", "arguments": {"rpm": i}}}
                                                          for i in range(50)]}}
        rt, ad = pump(Scripted(flood))
        rt.handle("go")
        self.assertLessEqual(len(ad.calls), agent_mod.MAX_CALLS_PER_TURN * agent_mod.MAX_STEPS)
        self.assertLessEqual(len(ad.calls), agent_mod.MAX_CALLS_PER_TURN * 2)

    def test_never_functions_never_run(self):
        rt, ad = pump(Scripted(_call("vent")))
        rt.handle("vent it")
        self.assertNotIn("vent", names(ad))

    def test_huge_reply_is_refused(self):
        class R:
            def read(self, n):
                return b"x" * n
        with self.assertRaises(ValueError):
            agent_mod._read_json(R())


class StateFiles(unittest.TestCase):
    def test_memory_skips_bad_lines(self):
        p = os.path.join(tempfile.mkdtemp(), "memory.jsonl")
        with open(p, "w") as f:
            f.write('[1, 2]\n"text"\n{broken\n{"id": 3, "kind": "note", "text": "ok"}\n')
        m = Memory(p)
        self.assertEqual([n["text"] for n in m.notes], ["ok"])

    def test_damaged_connection_file_is_refused(self):
        from korvena_edge import connect
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "device.json"), "w") as f:
            json.dump(SPEC, f)
        dev = Device.load(os.path.join(d, "device.json"))
        p = connect.path(dev)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write("{not json")
        with self.assertRaises(connect.ConnectionFileError):
            connect.saved(dev)
        os.remove(p)
        self.assertIsNone(connect.saved(dev))


if __name__ == "__main__":
    unittest.main()
