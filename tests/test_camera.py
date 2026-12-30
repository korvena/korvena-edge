"""Camera readings of gauges and displays, with a fake camera and a fake vision model.
python3 -m unittest discover -s tests
"""
import base64
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge.adapters import DeviceCallError, make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.camera import Camera, clean, grab  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class Fake(BaseHTTPRequestHandler):
    """/snap.jpg is the camera; /api/chat answers what the 'gauge' shows (Fake.answer)."""
    answer = {"pressure_bar": 3.5, "lamp": False, "screen": "Home"}
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = JPEG if self.path == "/snap.jpg" else b"<html>not an image</html>"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Fake.seen.append(req)
        body = json.dumps({"message": {"content": json.dumps(Fake.answer)}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


READINGS = {
    "pressure_bar": {"describe": "round gauge labelled PRESSURE, bar", "type": "number", "min": 0, "max": 10, "max_step": 2},
    "lamp": {"describe": "red lamp top right lit", "type": "boolean"},
    "screen": {"describe": "HMI screen title", "type": "string", "options": ["Home", "Alarm"]},
}


class CameraTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        Fake.answer = {"pressure_bar": 3.5, "lamp": False, "screen": "Home"}
        Fake.seen.clear()

    def spec(self, adapter, **cam):
        return {
            "name": "boiler", "model": "x", "status_function": "get_status",
            "functions": [{"name": "get_status", "safety": "read", "description": "status"},
                          {"name": "open_valve", "safety": "act", "description": "open the steam valve",
                           "requires": [{"rule": "pressure_bar < 6", "message": "pressure too high or unknown"}]}],
            "adapter": adapter,
            "test_adapter": {"type": "simulated", "status": {"pressure_bar": 1}},
            "camera": {"source": f"{self.base}/snap.jpg", "every_s": 3600, "readings": READINGS, **cam},
        }

    def test_frame_sources(self):
        self.assertEqual(grab(f"{self.base}/snap.jpg"), JPEG)
        with self.assertRaisesRegex(DeviceCallError, "JPEG or PNG"):
            grab(f"{self.base}/page")
        p = os.path.join(tempfile.mkdtemp(), "f.png")
        open(p, "wb").write(PNG)
        self.assertEqual(grab(p), PNG)
        self.assertEqual(grab([sys.executable, "-c", f"import sys; sys.stdout.buffer.write(open({p!r},'rb').read())"]), PNG)
        with self.assertRaisesRegex(DeviceCallError, "exited 3"):
            grab([sys.executable, "-c", "import sys; sys.exit(3)"])

    def test_values_are_checked(self):
        vals, why = clean(READINGS, {"pressure_bar": "4,5", "lamp": "lit", "screen": "Recipe"})
        self.assertEqual(vals, {"pressure_bar": 4.5, "lamp": True, "screen": None})
        self.assertIn("not one of", why["screen"])
        self.assertIsNone(clean(READINGS, {"pressure_bar": 12})[0]["pressure_bar"])          # off the dial
        self.assertIsNone(clean(READINGS, {"pressure_bar": 9}, last={"pressure_bar": 3})[0]["pressure_bar"])  # jump
        self.assertEqual(clean(READINGS, {"pressure_bar": 4}, last={"pressure_bar": 3})[0]["pressure_bar"], 4.0)
        self.assertIsNone(clean(READINGS, {"pressure_bar": True})[0]["pressure_bar"])

    def test_dial_cross_check(self):
        dial = {"p": {"describe": "gauge", "type": "number", "min": 0, "max": 10, "dial": True}}
        self.assertEqual(clean(dial, {"p": 7}, brackets={"p": (6, 8)})[0]["p"], 7.0)
        vals, why = clean(dial, {"p": 7}, brackets={"p": (1, 2)})       # far-off read: dropped
        self.assertIsNone(vals["p"])
        self.assertIn("cross-check", why["p"])
        self.assertIsNone(clean(dial, {"p": 7}, brackets={"p": None})[0]["p"])

    def test_asks_the_vision_model_with_the_frame(self):
        cam = Camera({"source": f"{self.base}/snap.jpg", "readings": READINGS, "model": "qwen2.5vl:3b"}, self.base)
        self.assertEqual(cam.read(), {"pressure_bar": None, "lamp": None, "screen": None})   # nothing read yet
        self.assertTrue(cam.step())
        self.assertEqual(cam.read(), {"pressure_bar": 3.5, "lamp": False, "screen": "Home"})
        req = Fake.seen[-1]
        self.assertEqual(req["model"], "qwen2.5vl:3b")
        self.assertEqual(base64.b64decode(req["messages"][0]["images"][0]), JPEG)
        self.assertEqual(req["format"]["properties"]["screen"]["enum"], ["Home", "Alarm", None])
        self.assertIn("never guess", req["messages"][0]["content"])
        cam.at -= 10_000                                                                     # goes stale
        self.assertIsNone(cam.read()["pressure_bar"])
        self.assertEqual(cam.report()["frames"], 1)

    def test_watch_only_machine_and_fail_closed_rules(self):
        os.environ["OLLAMA_URL"] = self.base
        self.addCleanup(os.environ.pop, "OLLAMA_URL", None)
        dev = Device(self.spec({"type": "camera"}), HERE)
        ad = make_adapter(dev)
        self.addCleanup(ad.camera.stop)
        ad.camera.step()
        self.assertEqual(ad.call("get_status", {})["pressure_bar"], 3.5)
        with self.assertRaisesRegex(DeviceCallError, "only watched"):
            ad.call("open_valve", {})
        # a precondition on a reading the model could not make out blocks the action
        rt = Runtime(dev, ad, None)
        Fake.answer = {"pressure_bar": None, "lamp": True, "screen": "Alarm"}
        ad.camera.step()
        r = rt.execute("open_valve", {}, source="test")[1]
        self.assertEqual(r, "blocked")

    def test_adds_readings_to_a_control_adapter(self):
        os.environ["OLLAMA_URL"] = self.base
        self.addCleanup(os.environ.pop, "OLLAMA_URL", None)
        d = tempfile.mkdtemp()
        open(os.path.join(d, "handlers.py"), "w").write(
            "opened = []\ndef get_status():\n    return {'valve_open': bool(opened)}\ndef open_valve():\n    opened.append(1)\n    return 'ok'\n")
        dev = Device(self.spec({"type": "python", "module": "handlers.py"}), d)
        ad = make_adapter(dev)
        self.addCleanup(ad.camera.stop)
        ad.camera.step()
        self.assertEqual(ad.call("get_status", {}), {"valve_open": False, "pressure_bar": 3.5, "lamp": False, "screen": "Home"})
        rt = Runtime(dev, ad, None)
        self.assertEqual(rt.execute("open_valve", {}, source="test")[1], "ok")
        self.assertTrue(ad.call("get_status", {})["valve_open"])
        # tests never use the camera
        self.assertNotIn("camera", type(make_adapter(dev, "test_adapter")).__name__.lower())

    def test_bad_config(self):
        for cam, msg in [({"source": "rtsp://x/stream", "readings": READINGS}, "RTSP"),
                         ({"source": "/tmp/x.jpg", "readings": {}}, "at least one"),
                         ({"source": "/tmp/x.jpg", "readings": {"p": {"type": "number"}}}, "describe"),
                         ({"source": "/tmp/x.jpg", "readings": {"p": {"describe": "x", "type": "float"}}}, "type")]:
            spec = self.spec({"type": "camera"})
            spec["camera"] = cam
            with self.assertRaisesRegex(DeviceError, msg):
                Device(spec, HERE)
        spec = self.spec({"type": "camera"})
        del spec["camera"]
        with self.assertRaisesRegex(DeviceError, "camera"):
            Device(spec, HERE)


if __name__ == "__main__":
    unittest.main()
