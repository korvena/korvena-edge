import collections
import json
import os
import tempfile
import time
import types
import unittest

from korvena_edge import fleet


def fake_rt():
    return types.SimpleNamespace(events=collections.deque(maxlen=1000), licence={}, stats={},
                                 started=time.time(), on_event=None)


class UnsentEventsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg = {"url": "http://127.0.0.1:9/edge", "token": "t"}

    def make(self, rt):
        return fleet.Fleet(rt, self.cfg, key=None, state=self.dir, bundle=self.dir)

    def log(self, rt, ts, text):
        e = {"ts": ts, "kind": "blocked", "name": "turn_on_light", "args": {}, "message": "m", "text": text}
        rt.events.append(e)
        rt.on_event(e)

    def test_events_survive_a_restart(self):
        rt = fake_rt()
        self.make(rt)
        self.log(rt, 100.0, "first")
        self.log(rt, 200.0, "second")
        rt2 = fake_rt()  # the device restarts: memory is gone
        self.make(rt2)
        self.assertEqual([e["text"] for e in rt2.events], ["first", "second"])

    def test_sent_events_are_dropped(self):
        rt = fake_rt()
        f = self.make(rt)
        self.log(rt, 100.0, "first")
        self.log(rt, 200.0, "second")
        f._save(cursor=100.0)  # a check-in sent the first one
        f._rewrite()
        rt2 = fake_rt()
        self.make(rt2)
        self.assertEqual([e["text"] for e in rt2.events], ["second"])

    def test_cut_off_line_is_skipped(self):
        rt = fake_rt()
        self.make(rt)
        self.log(rt, 100.0, "first")
        with open(os.path.join(self.dir, "events.jsonl"), "a") as fh:
            fh.write('{"ts": 300, "kind": "blo')  # power cut mid-write
        rt2 = fake_rt()
        self.make(rt2)
        self.assertEqual([e["text"] for e in rt2.events], ["first"])

    def test_file_stays_bounded_when_offline(self):
        rt = fake_rt()
        rt.events = collections.deque(maxlen=5)
        self.make(rt)
        for i in range(40):
            self.log(rt, float(i + 1), str(i))
        with open(os.path.join(self.dir, "events.jsonl")) as fh:
            self.assertLessEqual(len(fh.readlines()), 11)


if __name__ == "__main__":
    unittest.main()


class UrgentCheckinTest(unittest.TestCase):
    """An emergency stop or rollback wakes the check-in loop; ordinary events wait."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.rt = fake_rt()
        self.f = fleet.Fleet(self.rt, {"url": "http://127.0.0.1:9/edge", "token": "t"}, key=None, state=self.dir, bundle=self.dir)

    def ev(self, kind):
        e = {"ts": time.time(), "kind": kind, "name": "x", "args": {}, "message": "m", "text": None}
        self.rt.events.append(e)
        self.rt.on_event(e)

    def test_urgent_events_wake_the_loop(self):
        for kind in ("emergency", "rolled_back", "device_error", "blocked"):
            self.f.wake.clear()
            self.ev(kind)
            self.assertTrue(self.f.wake.is_set(), kind)

    def test_ordinary_events_wait_for_the_schedule(self):
        for kind in ("anomaly", "operator_note", "wear", "pause"):
            self.ev(kind)
        self.assertFalse(self.f.wake.is_set())

    def test_woken_loop_checks_in_but_not_faster_than_the_gap(self):
        calls = []
        self.f.checkin = lambda: calls.append(time.monotonic()) or 3600
        old = fleet.MIN_GAP_S
        fleet.MIN_GAP_S = 0.3
        try:
            self.f.start(first_s=0)
            time.sleep(0.1)
            self.ev("emergency")
            time.sleep(0.6)
        finally:
            fleet.MIN_GAP_S = old
        self.assertEqual(len(calls), 2)  # the first check-in, then one for the emergency stop
        self.assertGreaterEqual(calls[1] - calls[0], 0.29)


class PlaygroundAddressTest(unittest.TestCase):
    def test_reported_only_when_reachable_on_the_network(self):
        from types import SimpleNamespace
        from korvena_edge import fleet as fl
        self.assertIsNone(fl.playground_info(SimpleNamespace()))
        self.assertIsNone(fl.playground_info(SimpleNamespace(playground={"host": "127.0.0.1", "port": 8700})))
        info = fl.playground_info(SimpleNamespace(playground={"host": "0.0.0.0", "port": 8700}))
        self.assertEqual(info["port"], 8700)
        self.assertLessEqual(len(info["addresses"]), 3)
        for a in info["addresses"]:
            self.assertRegex(a, r"^[A-Za-z0-9.-]+$")
            self.assertFalse(a.startswith("127."))


class DeviceSecretTest(unittest.TestCase):
    """The server gives each board its own secret at the first check-in; the board keeps it (0600) and sends it."""

    def test_secret_is_saved_and_sent(self):
        import http.server
        import threading
        bodies = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                bodies.append(body)
                out = {"ok": True, "next_checkin_s": 900}
                if body.get("device_secret") is None:
                    out["device_secret"] = "s3cret-from-server"
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            d = tempfile.mkdtemp()
            cfg = {"url": f"http://127.0.0.1:{srv.server_port}/edge", "token": "t"}
            def rt():
                r = fake_rt()
                r.adapter = None
                return r
            f = fleet.Fleet(rt(), cfg, key=None, state=d, bundle=d)
            f.checkin()
            self.assertIn("device_secret", bodies[0])
            self.assertIsNone(bodies[0]["device_secret"])
            path = os.path.join(d, "device-secret")
            self.assertEqual(open(path).read(), "s3cret-from-server")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            # A restart reads it back and sends it
            f2 = fleet.Fleet(rt(), cfg, key=None, state=d, bundle=d)
            f2.checkin()
            self.assertEqual(bodies[1]["device_secret"], "s3cret-from-server")
            self.assertEqual(bodies[1]["device_id"], bodies[0]["device_id"])
        finally:
            srv.shutdown()
