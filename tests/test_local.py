"""`korvena-edge run` helpers (no Ollama needed)."""
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from korvena_edge import local  # noqa: E402
from korvena_edge.cli import build  # noqa: E402
from korvena_edge.device import Device  # noqa: E402

PRINTER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "printer", "device.json")


class Run(unittest.TestCase):
    def test_finds_device_in_bundle_layout(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "device"))
        open(os.path.join(d, "device", "device.json"), "w").close()
        cwd = os.getcwd()
        os.chdir(d)
        try:
            self.assertEqual(local.find_device(), "device/device.json")
        finally:
            os.chdir(cwd)
        with self.assertRaises(SystemExit):
            local.find_device(os.path.join(d, "missing.json"))

    def test_free_port_skips_a_busy_one(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            busy = s.getsockname()[1]
            self.assertNotEqual(local.free_port("127.0.0.1", busy), busy)

    def test_model_without_tag_matches_latest(self):
        tags = {"models": [{"name": "phi4-mini:latest"}, {"name": "qwen3.5:2b"}]}
        with mock.patch.object(local, "_get", return_value=tags):
            self.assertTrue(local.has_model("x", "phi4-mini"))
            self.assertTrue(local.has_model("x", "qwen3.5:2b"))
            self.assertFalse(local.has_model("x", "qwen3.5:4b"))

    def test_unreachable_machine_falls_back_to_simulated(self):
        spec = json.load(open(PRINTER))
        spec["adapter"] = {"type": "http", "base_url": "http://127.0.0.1:9", "timeout_s": 1}
        spec["test_adapter"] = {"type": "simulated", "status": {"hotend_c": 25}}
        d = tempfile.mkdtemp()
        path = os.path.join(d, "device.json")
        json.dump(spec, open(path, "w"))
        dev = Device.load(path)
        args = types.SimpleNamespace(device=path, model="m", ollama="http://127.0.0.1:9", num_ctx=2048,
                                     log=None, simulated=False)
        rt, machine = local.pick_adapter(build, args, (dev, {"state": "dev"}))
        self.assertTrue(machine.startswith("simulated"))
        self.assertEqual(rt.status()["hotend_c"], 25)

    def test_browser_opens_once_the_page_answers(self):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        with mock.patch.object(local.webbrowser, "open") as op:
            local.open_when_ready(url, timeout=5)
            for _ in range(50):
                if op.called:
                    break
                time.sleep(0.1)
        srv.shutdown()
        op.assert_called_once_with(url)


if __name__ == "__main__":
    unittest.main()
