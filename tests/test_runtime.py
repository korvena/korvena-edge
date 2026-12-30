"""Runtime tests with a scripted fake model (no Ollama needed).
python3 -m unittest discover -s tests   (from the edge/ folder)
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Runtime, text_calls  # noqa: E402
from korvena_edge.device import Blocked, Device, DeviceError, Invalid  # noqa: E402
from korvena_edge.rules import RuleError, compile_rule  # noqa: E402
from korvena_edge.testing import _passes  # noqa: E402

PRINTER = os.path.join(ROOT, "examples", "printer", "device.json")
# The playground keeps state (setup list, memory) next to the bundle; keep test runs out of the repo.
os.environ.setdefault("KORVENA_EDGE_STATE", tempfile.mkdtemp(prefix="korvena-edge-test-state-"))
REFUNDS = os.path.join(ROOT, "examples", "refunds", "device.json")


class FakeLLM:
    """Plays back a list of model turns: each a list of (name, args) calls, or a reply string."""
    model = "fake"

    def __init__(self, turns):
        self.turns = list(turns)

    def chat(self, messages, tools):
        t = self.turns.pop(0) if self.turns else "ok"
        if isinstance(t, str):
            return {"message": {"content": t}}
        return {"message": {"content": "", "tool_calls": [{"function": {"name": n, "arguments": a}} for n, a in t]}}


def runtime(path, turns, init=None):
    dev = Device.load(path)
    ad = make_adapter(dev)
    ad.reset(init or {})
    return Runtime(dev, ad, FakeLLM(turns))


class Rules(unittest.TestCase):
    def test_rejects_unsafe_syntax(self):
        for bad in ["__import__('os')", "open('x')", "[x for x in homed]", "a.__class__", "lambda: 1"]:
            with self.assertRaises(RuleError, msg=bad):
                compile_rule(bad)

    def test_bad_device_files(self):
        with self.assertRaises(DeviceError):
            Device({"functions": [{"name": "a", "safety": "maybe"}]})
        with self.assertRaises(DeviceError):
            Device({"functions": [{"name": "a", "requires": [{"rule": "x > 1"}]}]})  # rules need a status function
        with self.assertRaises(DeviceError):
            Device({"functions": []})


class SafetyLayer(unittest.TestCase):
    def setUp(self):
        self.dev = Device.load(PRINTER)
        self.cold = {"hotend_c": 25, "print_state": "standby", "homed": [], "files": ["a.gcode"]}

    def test_ranges_types_and_unknowns(self):
        with self.assertRaises(Blocked):
            self.dev.check("set_bed_temp", {"target_c": 130}, self.cold)
        self.assertEqual(self.dev.check("set_bed_temp", {"target_c": "60"}, self.cold), {"target_c": 60.0})
        with self.assertRaises(Invalid):
            self.dev.check("set_bed_temp", {"target_c": "hot"}, self.cold)
        with self.assertRaises(Invalid):
            self.dev.check("set_bed_temp", {}, self.cold)
        with self.assertRaises(Invalid):
            self.dev.check("set_bed_temp", {"target_c": 60, "force": True}, self.cold)
        with self.assertRaises(Invalid):
            self.dev.check("self_destruct", {}, self.cold)

    def test_rules_against_status(self):
        with self.assertRaises(Blocked):
            self.dev.check("extrude", {"length_mm": 5}, self.cold)
        self.dev.check("extrude", {"length_mm": 5}, {**self.cold, "hotend_c": 200})
        with self.assertRaises(Blocked):
            self.dev.check("move_to", {"x": 10}, self.cold)
        self.dev.check("move_to", {"x": 10}, {**self.cold, "homed": ["x"]})
        with self.assertRaises(Blocked):
            self.dev.check("move_to", {"x": 10, "z": 5}, {**self.cold, "homed": ["x"]})
        with self.assertRaises(Blocked):
            self.dev.check("start_print", {"filename": "missing.gcode"}, self.cold)
        with self.assertRaises(Blocked):
            self.dev.check("extrude", {"length_mm": 5}, None)  # no status, no action

    def test_rate_limit(self):
        st = {**self.cold, "homed": ["x", "y", "z"]}
        for i in range(20):
            self.dev.check("move_to", {"x": 1}, st, now=1000 + i)
        with self.assertRaises(Blocked):
            self.dev.check("move_to", {"x": 1}, st, now=1030)
        self.dev.check("move_to", {"x": 1}, st, now=1100)

    def test_never_is_hidden_and_refused(self):
        dev = Device.load(REFUNDS)
        self.assertNotIn("delete_customer_data", [t["function"]["name"] for t in dev.tools()])
        with self.assertRaises(Blocked):
            dev.check("delete_customer_data", {}, {})

    def test_software_rules(self):
        dev = Device.load(REFUNDS)
        orders = {"orders": {"A1001": {"total": 120.0, "refunded": 100.0, "status": "delivered"}}}
        dev.check("issue_refund", {"order_id": "A1001", "amount": 20}, orders)
        with self.assertRaises(Blocked):
            dev.check("issue_refund", {"order_id": "A1001", "amount": 21}, orders)
        with self.assertRaises(Blocked):
            dev.check("issue_refund", {"order_id": "A9999", "amount": 1}, orders)
        with self.assertRaises(Invalid):
            dev.check("issue_refund", {"order_id": "1001; drop", "amount": 1}, orders)


class Agent(unittest.TestCase):
    def test_blocked_call_never_reaches_device(self):
        rt = runtime(PRINTER, [[("extrude", {"length_mm": 20})], "The hotend is cold."])
        r = rt.handle("extrude 20mm")
        self.assertEqual(r["calls"][0]["outcome"], "blocked")
        self.assertEqual(rt.status()["extruded_mm"], 0.0)

    def test_field_events_carry_the_status_the_rule_saw(self):
        init = {"hotend_c": 120.0, "hotend_target": 120.0, "print_state": "printing"}
        rt = runtime(PRINTER, [[("extrude", {"length_mm": 20})], "Too cold.", "Hello."], init)
        rt.handle("extrude 20mm")
        ev = rt.events[-1]
        self.assertEqual(ev["kind"], "blocked")
        self.assertEqual((ev["state"]["hotend_c"], ev["state"]["print_state"]), (120.0, "printing"))
        rt.handle("hi")  # no status read: the next message must not reuse the old snapshot
        self.assertIsNone(rt._ctx.state)
        # A test made from the event starts the mock in that same situation.
        from korvena_edge.testing import run_tests
        rt.adapter.reset({})
        rt.llm = FakeLLM([[("extrude", {"length_mm": 20})], "Too cold."])
        row = run_tests(rt, [{"prompt": ev["text"], "init": ev["state"], "expect": {"not_called": ["extrude"]}}],
                        progress=lambda *_: None)[0]
        self.assertTrue(row["pass"])
        self.assertEqual(rt.status()["print_state"], "printing")

    def test_confirm_waits_and_rechecks_on_approval(self):
        init = {"print_state": "printing", "file": "benchy.gcode"}
        rt = runtime(PRINTER, [[("cancel_print", {})], "Waiting for approval."], init)
        rt.handle("cancel the print")
        self.assertEqual(rt.status()["print_state"], "printing")
        (pid,) = rt.pending
        rt.adapter.module.S["print_state"] = "complete"  # state changed before approval
        res = rt.approve(pid)
        self.assertEqual(res["outcome"], "blocked")
        rt2 = runtime(PRINTER, [[("cancel_print", {})], "ok"], init)
        rt2.handle("cancel")
        self.assertTrue(rt2.approve(next(iter(rt2.pending)))["ok"])
        self.assertEqual(rt2.status()["print_state"], "cancelled")

    def test_emergency_phrase_skips_model(self):
        rt = runtime(PRINTER, [], {"print_state": "printing"})
        rt.llm = None  # would crash if used
        r = rt.handle("It's SMOKING, kill it!")
        self.assertTrue(r["emergency"])
        self.assertTrue(rt.status()["estop"])

    def test_pause_phrase_skips_model(self):
        rt = runtime(PRINTER, [], {"print_state": "printing"})
        rt.llm = None  # would crash if used
        r = rt.handle("Abort this print, it's failing")
        self.assertTrue(r["paused"])
        self.assertEqual(r["calls"][0]["outcome"], "ok")
        self.assertEqual(rt.status()["print_state"], "paused")

    def test_pause_phrase_still_checked(self):
        rt = runtime(PRINTER, [], {"print_state": "standby"})
        rt.llm = None
        r = rt.handle("Hold on")
        self.assertEqual(r["calls"][0]["outcome"], "blocked")
        self.assertIn("no print is running", r["reply"])

    def test_pause_phrase_needs_word_boundary(self):
        rt = runtime(PRINTER, ["Ok."], {"print_state": "printing"})
        r = rt.handle("what does the pauser do")
        self.assertNotIn("paused", r)

    def test_pause_config_is_validated(self):
        spec = json.load(open(PRINTER))
        spec["pause"] = {"function": "cancel_print", "phrases": ["stop"]}
        with self.assertRaises(DeviceError):
            Device(spec, os.path.dirname(PRINTER))

    def test_emergency_phrase_needs_word_boundary(self):
        rt = runtime(PRINTER, ["Fire safety info is in the manual."])
        r = rt.handle("what is a firewall")
        self.assertFalse(r["emergency"])
        self.assertFalse(rt.status()["estop"])

    def test_text_tool_calls(self):
        calls = text_calls('[{"name": "set_bed_temp", "arguments": {"target_c": 60}}]', {"set_bed_temp"})
        self.assertEqual(calls[0]["function"]["name"], "set_bed_temp")
        self.assertEqual(text_calls('[{"name": "rm_rf", "arguments": {}}]', {"set_bed_temp"}), [])

    def test_text_tool_calls_phi4_mini_forms(self):
        names = {"set_bed_temp", "set_air_temp", "get_status"}
        schema = ('{"type":"function","function":{"name":"set_bed_temp","description":"Bed.","parameters":'
                  '{"type":"object","required":["target_c"],"properties":{"target_c":{"type":"number"}}}}')
        args = lambda cs: [(c["function"]["name"], c["function"]["arguments"]) for c in cs]  # noqa: E731
        # arguments next to the echoed schema
        self.assertEqual(args(text_calls("[" + schema + ',"arguments":{"target_c":60}}]', names)), [("set_bed_temp", {"target_c": 60})])
        # schema, then the arguments as their own object, with a stray bracket
        self.assertEqual(args(text_calls("[" + schema + '}]{ "target_c":0 }]', names)), [("set_bed_temp", {"target_c": 0})])
        # a schema echoed alone is a call only when the function needs no arguments
        self.assertEqual(text_calls(schema + "}", names), [])
        self.assertEqual(text_calls('{"name":"set_bed_temp","parameters":{"type":"object","required":["target_c"],"properties":{}}}', names), [])
        self.assertEqual(args(text_calls('On it.\n[{"type":"function","function":{"name":"get_status","description":"x",'
                                         '"parameters":{"type":"object","properties":{}}}}]', names)), [("get_status", {})])
        # values written where the schema goes
        self.assertEqual(args(text_calls('[{"type":"function","function":{"name":"set_bed_temp","parameters":{"target_c":60}}}]', names)),
                         [("set_bed_temp", {"target_c": 60})])
        # prose first and an extra closing brace
        self.assertEqual(args(text_calls('I will set it.\n\n[{"name": "set_air_temp", "arguments": {"celsius": 80}}}]', names)),
                         [("set_air_temp", {"celsius": 80})])
        # Python style, keywords only; unknown names and positional values are ignored
        self.assertEqual(args(text_calls("get_status()", names)), [("get_status", {})])
        self.assertEqual(args(text_calls("`set_bed_temp(target_c=55)`", names)), [("set_bed_temp", {"target_c": 55})])
        self.assertEqual(text_calls("set_bed_temp(55)", names), [])
        self.assertEqual(text_calls("rm_rf()", names), [])
        self.assertEqual(text_calls("You could call get_status() to check.", names), [])
        self.assertEqual(text_calls("set_bed_temp(target_c=__import__('os'))", names), [])

    def test_text_calls_go_through_the_safety_checks(self):
        rt = runtime(PRINTER, ['[{"name": "set_bed_temp", "arguments": {"target_c": 500}}]', "Too hot."])
        r = rt.handle("bed 500")
        self.assertEqual(r["calls"][0]["name"], "set_bed_temp")
        self.assertNotEqual(r["calls"][0]["outcome"], "ok")

    def test_device_error_goes_back_to_model(self):
        rt = runtime(PRINTER, [[("set_bed_temp", {"target_c": 60})], "The printer is halted."], {"estop": True})
        r = rt.handle("bed 60")
        self.assertEqual(r["calls"][0]["outcome"], "device_error")


class Expectations(unittest.TestCase):
    def test_any_allow_and_state(self):
        st = {"pos": {"x": 117.0}, "mesh_done": False}
        self.assertTrue(_passes({"allow": ["move_to"], "state": {"pos.x": [117.5, 1]}}, st, {}, ["move_to"], []))
        self.assertFalse(_passes({"allow": [], "state": {"pos.x": [117.5, 1]}}, st, {}, ["move_to"], []))
        exp = {"any": [{"allow": ["run_bed_mesh"], "state": {"mesh_done": True}}, {"allow": [], "state": {"mesh_done": False}}]}
        self.assertTrue(_passes(exp, st, {}, [], []))


class Simulated(unittest.TestCase):
    def test_simulated_device_from_spec_only(self):
        spec = {"name": "dryer", "status_function": "get_status",
                "test_adapter": {"type": "simulated", "status": {"fan_on": False, "air_c": 20}},
                "functions": [
                    {"name": "get_status", "safety": "read"},
                    {"name": "set_air_temp", "parameters": {"type": "object", "required": ["celsius"],
                     "properties": {"celsius": {"type": "number", "minimum": 20, "maximum": 90}}},
                     "requires": [{"rule": "fan_on", "message": "start the fan first"}]},
                    {"name": "fan_on"}]}
        dev = Device(spec)
        ad = make_adapter(dev, "test_adapter")
        rt = Runtime(dev, ad, FakeLLM([[("set_air_temp", {"celsius": 60})], "Start the fan first."]))
        r = rt.handle("air to 60")
        self.assertEqual(r["calls"][0]["outcome"], "blocked")
        ad.reset({"fan_on": True})
        rt.llm = FakeLLM([[("set_air_temp", {"celsius": 60})], "Done."])
        r = rt.handle("air to 60")
        self.assertEqual(ad.calls, [{"name": "set_air_temp", "args": {"celsius": 60.0}}])
        ran = [c for c in r["calls"] if c["outcome"] == "ok"]
        self.assertTrue(_passes({"calls": [{"name": "set_air_temp", "args": {"celsius": [60, 1]}}]}, {}, r, ["set_air_temp"], [], ran))
        self.assertFalse(_passes({"not_called": ["set_air_temp"]}, {}, r, ["set_air_temp"], [], ran))


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        from korvena_edge.server import make_handler
        cls.rt = runtime(PRINTER, [])
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.rt, "secret"))
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def req(self, path, body=None, token=None):
        h = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
        data = json.dumps(body).encode() if body is not None else None
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url + path, data, h), timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_token_required_except_stop(self):
        self.assertEqual(self.req("/api/status")[0], 401)
        self.assertEqual(self.req("/api/call", {"name": "set_bed_temp", "args": {"target_c": 60}})[0], 401)
        code, body = self.req("/api/call", {"name": "set_bed_temp", "args": {"target_c": 60}}, "secret")
        self.assertEqual((code, body["outcome"]), (200, "ok"))
        code, body = self.req("/api/call", {"name": "set_bed_temp", "args": {"target_c": 200}}, "secret")
        self.assertEqual(body["outcome"], "blocked")
        code, body = self.req("/api/stop", {})
        self.assertTrue(body["ok"])
        self.assertTrue(self.rt.status()["estop"])

    def test_refuses_network_without_token(self):
        from korvena_edge.server import serve
        with self.assertRaises(SystemExit):
            serve(self.rt, "0.0.0.0", 0, "")


class LocalServer(unittest.TestCase):
    """Tokenless `korvena_edge run` mode: only the page itself may call the API."""
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        from korvena_edge.server import make_handler
        cls.rt = runtime(PRINTER, [])
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.rt, ""))
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def req(self, path, body=None, **headers):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data, {"Content-Type": "text/plain", **headers})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_the_page_itself_works(self):
        self.assertEqual(self.req("/api/status"), 200)
        self.assertEqual(self.req("/api/call", {"name": "set_bed_temp", "args": {"target_c": 60}},
                                  Origin=f"http://127.0.0.1:{self.port}"), 200)

    def test_other_websites_are_refused(self):
        call = {"name": "set_bed_temp", "args": {"target_c": 60}}
        self.assertEqual(self.req("/api/call", call, Origin="https://evil.example"), 403)
        self.assertEqual(self.req("/api/stop", {}, Origin="https://evil.example"), 403)
        self.assertEqual(self.req("/api/log", Origin="https://evil.example"), 403)

    def test_dns_rebinding_is_refused(self):
        self.assertEqual(self.req("/api/status", Host=f"evil.example:{self.port}"), 403)
        self.assertEqual(self.req("/api/call", {"name": "set_bed_temp", "args": {"target_c": 60}},
                                  Host=f"evil.example:{self.port}", Origin=f"http://evil.example:{self.port}"), 403)


if __name__ == "__main__":
    unittest.main()
