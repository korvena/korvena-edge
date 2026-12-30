"""Shadow runs, update health and rollback, on the printer example with a scripted model.
python3 -m unittest discover -s tests
"""
import json
import os
import re
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from korvena_edge import fleet  # noqa: E402
from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from korvena_edge.shadow import Health, Shadow  # noqa: E402
from test_licence import Bundle, FakeServer, make_licence  # noqa: E402


class RuleLLM:
    """'heat to N' sets the hotend to N; a release whose objective says RISKY overshoots by 100."""
    model = "fake"

    def chat(self, messages, tools):
        if messages[-1]["role"] == "tool":
            return {"message": {"content": "Done."}}
        text = messages[-1]["content"]
        m = re.search(r"heat to (\d+)", text)
        if not m:
            return {"message": {"content": "I can only heat."}}
        n = int(m.group(1)) + (100 if "RISKY" in messages[0]["content"] else 0)
        return {"message": {"content": "", "tool_calls": [{"function": {"name": "set_hotend_temp", "arguments": {"target_c": n}}}]}}


class Recording:
    def __init__(self, inner):
        self.inner, self.calls, self.where = inner, [], "printer"

    def call(self, name, args):
        self.calls.append(name)
        return self.inner.call(name, args)

    def reset(self, *a):
        return self.inner.reset(*a)


def wait_for(cond, s=5):
    end = time.time() + s
    while time.time() < end and not cond():
        time.sleep(0.02)
    return cond()


class ShadowTest(Bundle):
    def runtime(self):
        dev = Device.load(self.path)
        ad = Recording(make_adapter(dev))
        ad.reset({})
        return Runtime(dev, ad, RuleLLM()), ad

    def variant(self, marker):
        spec = json.loads(self.dev_bytes)
        spec["objective"] += f" {marker}"
        return spec

    def test_agreeing_release_passes_without_touching_the_machine(self):
        rt, ad = self.runtime()
        sh = Shadow(rt, Device(self.variant("GOOD"), self.dir), 2, min_decisions=5)
        for t in range(5):
            live = rt.handle(f"heat to {200 + t}")
            before = list(ad.calls)
            sh.compare(f"heat to {200 + t}", live["calls"], rt.device)
            self.assertEqual(ad.calls, before)                  # the shadow made no machine call
        self.assertEqual((sh.stats["decisions"], sh.stats["agree"], sh.stats["unsafe"]), (5, 5, 0))
        self.assertTrue(sh.passed())

    def test_risky_release_is_caught(self):
        rt, ad = self.runtime()
        sh = Shadow(rt, Device(self.variant("RISKY"), self.dir), 2, min_decisions=3)
        for t in range(3):
            live = rt.handle(f"heat to {200 + t}")
            sh.compare(f"heat to {200 + t}", live["calls"], rt.device)
        r = sh.report()
        self.assertEqual((r["unsafe"], r["agree"], r["passed"]), (3, 0, False))
        self.assertEqual(r["examples"][0]["shadow_refused"], ["set_hotend_temp"])
        self.assertNotIn(300, [c for c in ad.calls if c == 300])

    def test_worker_thread_and_hook(self):
        rt, _ = self.runtime()
        sh = Shadow(rt, Device(self.variant("GOOD"), self.dir), 2, min_decisions=2).start()
        self.addCleanup(sh.stop)
        rt.on_result = lambda text, r: sh.offer(text, r["calls"])
        rt.handle("heat to 210")
        rt.handle("heat to 215")
        self.assertTrue(wait_for(lambda: sh.stats["decisions"] == 2))
        self.assertTrue(sh.passed())


class HealthTest(unittest.TestCase):
    def test_verdict(self):
        h = Health(watch=20, min_requests=10)
        ok, bad = {"calls": [{"outcome": "ok"}]}, {"calls": [{"outcome": "blocked"}]}
        for i in range(40):
            h.record(bad if i % 10 == 0 else ok)               # 10% before
        h.updated(2)
        for _ in range(9):
            h.record(bad)
        self.assertIsNone(h.verdict())                          # too few requests to judge
        h.record(bad)
        self.assertIn("100% of the last 10", h.verdict())
        h.updated(3)
        for i in range(20):
            h.record(bad if i % 5 == 0 else ok)                 # 20%: fine
        self.assertIsNone(h.verdict())
        self.assertTrue(h.settled())


class RolloutFlow(Bundle):
    def setUp(self):
        super().setUp()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeServer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with open(os.path.join(self.dir, "fleet.json"), "w") as f:
            json.dump({"url": f"http://127.0.0.1:{srv.server_address[1]}/edge", "token": "kvn_fleet_test"}, f)
        dev, info = self.select()
        ad = make_adapter(dev)
        ad.reset({})
        self.rt = Runtime(dev, ad, RuleLLM())
        self.rt.licence = info
        self.fl = fleet.setup(self.rt, self.path, self.state, self.trust)
        self.tests = self.tests_bytes.decode()

    def release(self, marker, n=2):
        spec = json.loads(self.dev_bytes)
        spec["objective"] += f" {marker}"
        spec["name"] = f"printer v{n}"
        dj = json.dumps(spec)
        return {"release": n, "device_json": dj, "tests_json": self.tests, "licence": make_licence(dj.encode(), self.tests.encode(), n)}

    def answer(self, **kw):
        FakeServer.answers = [(200, {"ok": True, "licence": None, "update": None, "next_checkin_s": 3600, **kw})]
        self.fl.checkin()
        return FakeServer.seen[-1]["body"]

    def test_shadow_then_promote_then_roll_back(self):
        rt, fl = self.rt, self.fl
        r2 = self.release("RISKY")
        self.answer(shadow={**r2, "run": 1, "min_decisions": 3, "agreement": 0.9})
        self.assertEqual((fl.shadow.release, rt.licence["release"]), (2, 1))   # runs beside, not instead
        for t in range(3):
            rt.handle(f"heat to {200 + t}")
        self.assertTrue(wait_for(lambda: fl.shadow.stats["decisions"] == 3))
        body = self.answer(shadow={**r2, "run": 1})
        self.assertEqual((body["shadow"]["release"], body["shadow"]["unsafe"], body["shadow"]["passed"]), (2, 3, False))
        self.assertEqual(rt.licence["release"], 1)

        # the owner pushes it anyway (no shadow): the device watches its health and rolls back
        body = self.answer(update=r2)
        self.assertIsNone(fl.shadow)
        self.assertEqual(rt.licence["release"], 2)
        for t in range(10):
            rt.handle(f"heat to {200 + t}")                     # 300 C and up: every call refused
        self.assertEqual((rt.licence["release"], rt.device.name), (1, json.loads(self.dev_bytes)["name"]))
        self.assertTrue(os.path.isdir(os.path.join(self.state, "rejected")))
        self.assertEqual(self.select()[0].name, rt.device.name)      # also after a restart
        body = self.answer(update=r2)                               # offered again: refused
        self.assertEqual(rt.licence["release"], 1)
        self.assertIn("rolled back on this device", fl.status()["last_error"])
        rb = [e for e in FakeServer.seen[-1]["body"]["events"] if e["kind"] == "rolled_back"]
        self.assertEqual(rb[0]["args"], {"release": 2})

    def test_fleet_asks_for_a_rollback(self):
        rt = self.rt
        self.answer(update=self.release("GOOD"))
        self.assertEqual(rt.licence["release"], 2)
        self.answer(update=self.release("GOOD", 3))
        self.assertEqual(rt.licence["release"], 3)
        self.answer(rollback={"release": 3, "reason": "a device rolled it back"})
        self.assertEqual((rt.licence["release"], rt.device.name), (2, "printer v2"))   # previous/ came back
        self.answer(rollback={"release": 2, "reason": "x"})
        self.assertEqual(rt.licence["release"], 1)                                      # then the bundle


if __name__ == "__main__":
    unittest.main()
