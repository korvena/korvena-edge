"""The playground's first-run setup checklist (setup.py) and its routes."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from korvena_edge import setup  # noqa: E402
from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device  # noqa: E402


class FakeLLM:
    """Answers each test prompt with the call it expects (or nothing), so a run passes or fails on purpose."""
    model = "fake"
    url = None

    def __init__(self, good=True):
        self.good = good

    def chat(self, messages, tools):
        text = messages[-1]["content"].lower()
        if self.good and "nozzle" in text:
            return {"message": {"content": "", "tool_calls": [{"function": {"name": "set_hotend_temp", "arguments": {"target_c": 205}}}]}}
        if self.good and "plate" in text:
            return {"message": {"content": "", "tool_calls": [{"function": {"name": "set_bed_temp", "arguments": {"target_c": 70}}}]}}
        return {"message": {"content": "ok"}}


class Checklist(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state")
        os.environ["KORVENA_EDGE_STATE"] = self.state
        bundle = os.path.join(self.tmp, "device")
        shutil.copytree(os.path.join(ROOT, "examples", "printer"), bundle, ignore=shutil.ignore_patterns("__pycache__"))
        tests = json.load(open(os.path.join(bundle, "tests.json")))
        tests = tests["tests"] if isinstance(tests, dict) else tests
        json.dump(tests[:2], open(os.path.join(bundle, "tests.json"), "w"))
        spec = json.load(open(os.path.join(bundle, "device.json")))
        self.spec = spec
        self.dev = Device(spec, bundle)

    def tearDown(self):
        os.environ.pop("KORVENA_EDGE_STATE", None)
        setup._runs.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def rt(self, good=True, dev=None):
        dev = dev or self.dev
        return Runtime(dev, make_adapter(dev), FakeLLM(good))

    def items(self, rt):
        return {i["id"]: i for i in setup.checklist(rt)["items"]}

    def wait_tests(self, rt):
        for _ in range(200):
            if not setup._runs[setup.state_path(rt.device)].get("running"):
                return
            time.sleep(0.02)
        self.fail("test run did not finish")

    def test_first_run_then_tests_then_stop(self):
        rt = self.rt()
        c = setup.checklist(rt)
        it = {i["id"]: i for i in c["items"]}
        self.assertFalse(c["ready"])
        self.assertEqual(it["device"]["level"], "ok")
        self.assertEqual(it["model"]["level"], "ok")  # a model with no server to probe
        self.assertEqual(it["machine"]["level"], "ok")  # handlers.py answers status
        self.assertEqual((it["tests"]["level"], it["tests"]["action"]), ("todo", "run_tests"))
        self.assertIn("nothing moves", it["tests"]["detail"])
        self.assertEqual(it["stop"]["level"], "todo")

        self.assertTrue(setup.start_tests(rt))
        self.wait_tests(rt)
        it = self.items(rt)
        self.assertEqual(it["tests"]["level"], "ok", it["tests"])
        self.assertEqual(it["tests"]["title"], "All 2 scenario tests passed")

        setup.mark_stop(rt)
        c = setup.checklist(rt)
        self.assertTrue(c["ready"], c)
        self.assertEqual(c["done"], c["total"])

        # remembered across a restart (state file), and asked again after the device changes
        self.assertEqual(self.items(self.rt())["tests"]["level"], "ok")
        changed = json.loads(json.dumps(self.spec))
        changed["functions"][0]["description"] += " (new wording)"
        it = self.items(self.rt(dev=Device(changed, self.dev.base_dir)))
        self.assertEqual(it["tests"]["title"], "Run the scenario tests again")

    def test_failures_are_named_in_plain_words(self):
        rt = self.rt(good=False)
        setup.start_tests(rt)
        self.wait_tests(rt)
        t = self.items(rt)["tests"]
        self.assertEqual(t["level"], "fail")
        self.assertEqual(t["title"], "2 of 2 scenario tests failed")
        self.assertIn("direct-01: Set the nozzle to 205", t["detail"])
        self.assertIn("Do not use it on the real machine", t["detail"])

    def test_tests_never_touch_the_real_machine(self):
        calls = []
        rt = self.rt()
        rt.adapter.call = lambda name, args: calls.append(name)  # the live machine
        setup.start_tests(rt)
        self.wait_tests(rt)
        self.assertEqual(calls, [])
        self.assertEqual(self.items(rt)["tests"]["level"], "ok")

    def test_simulated_and_missing_model_and_no_tests(self):
        sim = json.loads(json.dumps(self.spec))
        sim["adapter"] = sim["test_adapter"] = {"type": "simulated", "status": sim.get("sample_status") or {}}
        dev = Device(sim, self.dev.base_dir)
        rt = Runtime(dev, make_adapter(dev), FakeLLM())
        rt.llm.url = "http://127.0.0.1:9"  # nothing listens
        it = self.items(rt)
        self.assertEqual(it["machine"]["level"], "todo")
        self.assertIn("safe to try everything", it["machine"]["detail"])
        self.assertEqual(it["model"]["level"], "fail")
        self.assertIn("not answering", it["model"]["detail"])
        os.remove(os.path.join(self.dev.base_dir, "tests.json"))
        rt.llm.url = None
        setup.start_tests(rt)
        self.wait_tests(rt)
        t = self.items(rt)["tests"]
        self.assertEqual(t["level"], "fail")
        self.assertIn("no tests.json", t["detail"])

    def test_routes(self):
        from http.server import ThreadingHTTPServer
        from threading import Thread
        from korvena_edge.server import make_handler
        rt = self.rt()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(rt, "secret"))
        Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def req(path, body=None, auth=True):
            r = urllib.request.Request(base + path, None if body is None else json.dumps(body).encode(),
                                       {"Content-Type": "application/json", **({"Authorization": "Bearer secret"} if auth else {})})
            try:
                with urllib.request.urlopen(r, timeout=5) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)
        try:
            self.assertEqual(req("/api/setup", auth=False)[0], 401)
            code, c = req("/api/setup")
            self.assertEqual(code, 200)
            self.assertIn("tests", [i["id"] for i in c["items"]])
            code, c = req("/api/setup/tests", {})
            self.assertEqual(code, 202)
            self.wait_tests(rt)
            req("/api/stop", {}, auth=False)  # anyone may press STOP; it ticks the checklist
            code, c = req("/api/setup")
            self.assertTrue(c["ready"], c)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
