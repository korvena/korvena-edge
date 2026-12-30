"""Connecting the real machine from the playground (connect.py): look, map, try, use, go back."""
import hashlib
import json
import os
import shutil
import socketserver
import struct
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from korvena_edge import connect, setup  # noqa: E402
from korvena_edge.adapters import DeviceCallError, make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from test_adapters import serve  # noqa: E402


class ArmPlc(socketserver.BaseRequestHandler):
    """Unit 1. Coils 0-7 (coil 0 = e-stop, coil 1 = homed), holding 0-9 (holding 0 = x in tenths of mm),
    input 0 = a signed temperature (-5). Writes are kept, so a test sees what a command did."""
    coils = {}
    regs = {}

    def handle(self):
        s = self.request
        while True:
            head = s.recv(7)
            if len(head) < 7:
                return
            tid, _, length, unit = struct.unpack(">HHHB", head)
            pdu = s.recv(length - 1)
            if unit != 1:
                continue
            fc = pdu[0]
            addr, n = struct.unpack(">HH", pdu[1:5])
            if fc == 5:
                self.coils[addr] = n == 0xFF00
                out = pdu[:5]
            elif fc == 6:
                self.regs[addr] = n
                out = pdu[:5]
            elif fc == 1 and addr + n <= 8:
                bits = sum(1 << i for i in range(n) if self.coils.get(addr + i))
                out = bytes([fc, (n + 7) // 8]) + bits.to_bytes((n + 7) // 8, "little")
            elif fc == 3 and addr + n <= 12:
                out = bytes([fc, 2 * n]) + struct.pack(f">{n}H", *[self.regs.get(a, 0) for a in range(addr, addr + n)])
            elif fc == 4 and addr + n <= 1:
                out = bytes([fc, 2]) + struct.pack(">H", 0x10000 - 5)
            else:
                out = bytes([fc | 0x80, 2 if fc in (1, 3, 4) else 1])
            s.sendall(struct.pack(">HHHB", tid, 0, len(out) + 1, unit) + out)


class FakeLLM:
    model, url = "fake", None

    def chat(self, messages, tools):
        return {"message": {"content": "ok"}}


class ConnectTest(unittest.TestCase):
    def setUp(self):
        ArmPlc.coils, ArmPlc.regs = {1: True}, {0: 1234}
        self.srv = serve(ArmPlc)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.port = self.srv.server_address[1]
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.environ["KORVENA_EDGE_STATE"] = os.path.join(self.tmp, "state")
        self.addCleanup(os.environ.pop, "KORVENA_EDGE_STATE", None)
        self.bundle = os.path.join(self.tmp, "device")
        shutil.copytree(os.path.join(ROOT, "examples", "desk-arm"), self.bundle, ignore=shutil.ignore_patterns("__pycache__"))
        self.dev = Device.load(os.path.join(self.bundle, "device.json"))
        self.rt = Runtime(self.dev, make_adapter(self.dev), FakeLLM())
        self.addCleanup(connect._scans.clear)

    def read_spec(self):
        with open(os.path.join(self.bundle, "device.json"), "rb") as f:
            return f.read()

    def scan(self, **req):
        self.assertTrue(connect.start_scan(self.rt, {"type": "modbus", "host": "127.0.0.1", "port": self.port, **req}, count=20))
        for _ in range(300):
            s = connect.scan_state(self.rt)
            if s["state"] != "running":
                return s
            time.sleep(0.02)
        self.fail("scan did not finish")

    def choice(self, emergency=True):
        return {"base": {"type": "modbus", "host": "127.0.0.1", "port": self.port}, "unit": 1,
                "read": {"x": {"table": "holding", "address": 0, "scale": "0.1"}, "homed": {"table": "coil", "address": 1},
                         "estop": {"table": "coil", "address": 0}, "holding_weight": {"table": "input", "address": 0, "signed": True},
                         "z": {"table": "holding", "address": ""}},
                "commands": {"home": {"table": "holding", "address": 5, "value": "1"},
                             **({"emergency_stop": {"table": "coil", "address": 0, "value": "true"}} if emergency else {})}}

    def test_scan_only_reads_and_lists_what_it_found(self):
        s = self.scan()
        self.assertEqual(s["state"], "done", s)
        keys = {v["key"]: v["value"] for v in s["values"]}
        self.assertEqual(keys["hr_0"], 1234)
        self.assertTrue(keys["coil_1"])
        self.assertIn("ir_0", keys)
        self.assertEqual(ArmPlc.regs, {0: 1234})  # nothing written
        self.assertEqual(ArmPlc.coils, {1: True})
        bad = self.scan(unit="7")
        self.assertEqual(bad["state"], "fail")
        self.assertIn("no Modbus unit answered", bad["message"])

    def test_bad_requests_are_explained(self):
        with self.assertRaisesRegex(ValueError, "address"):
            connect.start_scan(self.rt, {"type": "modbus", "host": ""})
        with self.assertRaisesRegex(ValueError, "serial port"):
            connect.start_scan(self.rt, {"type": "modbus-rtu", "port": "COM3"})
        with self.assertRaisesRegex(ValueError, "not a command"):
            connect.build(self.rt, {**self.choice(), "commands": {"pick_up_everything": {"table": "coil", "address": 1, "value": "true"}}})
        with self.assertRaisesRegex(ValueError, r"switch \(coil\) or a setting"):
            connect.build(self.rt, {**self.choice(), "commands": {"home": {"table": "input", "address": 1, "value": "1"}}})

    def test_try_reads_through_the_mapping(self):
        ad = connect.build(self.rt, self.choice())
        got = connect.try_read(self.rt, ad)
        self.assertEqual(got, {"x": 123.4, "homed": True, "estop": False, "holding_weight": -5})
        self.assertNotIn("z", ad["functions"]["read_status"]["read"])
        self.assertEqual(ad["functions"]["home"], {"write": "holding", "address": 5, "value": 1})
        self.assertEqual(connect.problems(self.rt, ad), [])

    def test_no_real_machine_without_the_emergency_stop(self):
        ad = connect.build(self.rt, self.choice(emergency=False))
        self.assertIn("emergency stop", connect.problems(self.rt, ad)[0])
        with self.assertRaisesRegex(ValueError, "emergency stop"):
            connect.use(self.rt, ad)
        self.assertFalse(os.path.exists(connect.path(self.dev)))
        self.assertTrue(hasattr(self.rt.adapter, "inject"))

    def test_use_then_go_back(self):
        before = hashlib.sha256(self.read_spec()).hexdigest()
        setup.mark_stop(self.rt)
        out = connect.use(self.rt, connect.build(self.rt, self.choice()))
        self.assertIn("Modbus TCP 127.0.0.1", out["connected"])
        self.assertFalse(hasattr(self.rt.adapter, "inject"))
        self.assertEqual(self.rt.status()["x"], 123.4)
        items = {i["id"]: i for i in setup.checklist(self.rt)["items"]}
        self.assertEqual(items["machine"]["level"], "ok")
        self.assertIn("Modbus TCP", items["machine"]["title"])
        self.assertEqual(items["stop"]["level"], "todo")  # press STOP again, on the real machine
        self.rt.emergency(source="test")
        self.assertTrue(ArmPlc.coils.get(0))
        with self.assertRaisesRegex(DeviceCallError, "no Modbus mapping"):
            self.rt.adapter.call("pick_from_tray", {})  # not connected: the AI cannot use it
        self.assertEqual(before, hashlib.sha256(self.read_spec()).hexdigest())

        again = Runtime(self.dev, make_adapter(self.dev), FakeLLM())  # a restart keeps the connection
        self.assertFalse(hasattr(again.adapter, "inject"))
        self.assertEqual(again.status()["homed"], True)

        connect.disconnect(self.rt)
        self.assertTrue(hasattr(self.rt.adapter, "inject"))
        self.assertFalse(os.path.exists(connect.path(self.dev)))
        self.assertEqual(setup.checklist(self.rt)["items"][3]["level"], "todo")

    MANUAL = """Register map
Holding registers (FC 03)
40001  Arm X position   mm   0.1  R/W  0 - 3000
40002  Arm Y position   mm   0.1  R/W
40010  Parts on tray         RO
40011  Light bin count  RO
40012  Heavy bin count  RO
Coils
Coil 0  Emergency stop  R/W
Coil 1  Homed  RO
Coil 5  Home all axes  R/W
Coil 6  Reset emergency stop  R/W
Input registers
30001  Load weight  g  RO  signed
"""

    def test_manual_fills_in_the_mapping(self):
        r = connect.from_manual(self.rt, self.MANUAL)
        self.assertEqual(r["found"], 10)
        where = {k: (v["table"], v["address"]) for k, v in r["read"].items()}
        self.assertEqual(where["x"], ("holding", 0))
        self.assertEqual(where["tray_count"], ("holding", 9))   # 40010 is address 9
        self.assertEqual(where["light_bin"], ("holding", 10))   # not swapped with heavy_bin
        self.assertEqual(where["heavy_bin"], ("holding", 11))
        self.assertEqual(where["homed"], ("coil", 1))
        self.assertEqual(where["estop"], ("coil", 0))
        self.assertEqual(r["read"]["x"]["scale"], 0.1)
        self.assertTrue(r["read"]["holding_weight"]["signed"])
        self.assertNotIn("z", r["read"])                        # not in the manual: left for a person
        cmds = {k: (v["table"], v["address"], v["value"]) for k, v in r["commands"].items()}
        self.assertEqual(cmds["emergency_stop"], ("coil", 0, True))  # not "Reset emergency stop"
        self.assertEqual(cmds["reset_emergency_stop"], ("coil", 6, True))
        self.assertEqual(cmds["home"], ("coil", 5, True))           # "Homed" is read-only, so not that
        self.assertNotIn("move_to", r["commands"])                  # four arguments, one register: a person decides
        self.assertIn("Coil 0  Emergency stop", r["commands"]["emergency_stop"]["line"])
        ad = connect.build(self.rt, {"base": {"type": "modbus", "host": "127.0.0.1", "port": self.port}, "unit": 1,
                                     "read": r["read"], "commands": r["commands"]})
        self.assertEqual(connect.problems(self.rt, ad), [])
        self.assertEqual(connect.try_read(self.rt, ad)["x"], 123.4)
        self.assertEqual(connect.from_manual(self.rt, "no registers here")["found"], 0)
        ad["functions"]["read_status"]["read"]["z"] = {"table": "holding", "address": 30}
        with self.assertRaisesRegex(DeviceCallError, r"Could not read z \(holding 30\): Modbus exception 2"):
            connect.try_read(self.rt, ad)

    def test_routes(self):
        import threading
        from korvena_edge.server import make_handler
        from http.server import ThreadingHTTPServer
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.rt, "tok"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def call(p, body=None, tok="tok"):
            req = urllib.request.Request(base + p, data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)

        self.assertEqual(call("/api/connect", tok="wrong")[0], 401)
        code, st = call("/api/connect")
        self.assertEqual(code, 200)
        self.assertIsNone(st["connected"])
        self.assertIn("ports", st)
        self.assertIn("estop", [f["name"] for f in st["fields"]])
        self.assertEqual(call("/api/connect/scan", {"type": "modbus", "host": ""})[0], 400)
        code, r = call("/api/connect/manual", {"text": self.MANUAL})
        self.assertEqual((code, r["commands"]["emergency_stop"]["address"]), (200, 0))
        code, r = call("/api/connect/try", self.choice())
        self.assertEqual((code, r["readings"]["x"]), (200, 123.4))
        self.assertEqual(call("/api/connect/use", self.choice(emergency=False))[0], 400)
        code, r = call("/api/connect/use", self.choice())
        self.assertEqual(code, 200)
        self.assertFalse(call("/api/info")[1]["simulated"])
        self.assertTrue(call("/api/connect/disconnect", {})[0] == 200 and call("/api/info")[1]["simulated"])


if __name__ == "__main__":
    unittest.main()


class StoreApi(__import__("http.server").server.BaseHTTPRequestHandler):
    """A stand-in for an existing web API: GET /orders, GET /orders/<id>, POST /orders/<id>/refunds."""
    seen = []

    def log_message(self, *a):
        pass

    def _reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        StoreApi.seen.append(("GET", self.path, self.headers.get("X-API-Key")))
        if self.headers.get("X-API-Key") != "k-123":
            return self._reply(401, {"error": "no key"})
        if self.path == "/v1/orders":
            return self._reply(200, {"orders": {"A1001": {"total": 120, "refunded": 0, "status": "delivered"}}})
        if self.path.startswith("/v1/orders/"):
            return self._reply(200, {"id": self.path.rsplit("/", 1)[1], "total": 120})
        self._reply(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        StoreApi.seen.append(("POST", self.path, json.loads(self.rfile.read(n) or b"{}")))
        self._reply(200, {"ok": True})


class SoftwareConnectTest(unittest.TestCase):
    """A software AI (refund desk) connected to an existing web API with an API key."""

    def setUp(self):
        import http.server
        import threading
        StoreApi.seen = []
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StoreApi)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.environ["KORVENA_EDGE_STATE"] = os.path.join(self.tmp, "state")
        self.addCleanup(os.environ.pop, "KORVENA_EDGE_STATE", None)
        self.bundle = os.path.join(self.tmp, "device")
        shutil.copytree(os.path.join(ROOT, "examples", "refunds"), self.bundle, ignore=shutil.ignore_patterns("__pycache__"))
        self.dev = Device.load(os.path.join(self.bundle, "device.json"))
        self.rt = Runtime(self.dev, make_adapter(self.dev), FakeLLM())

    def req(self, key="k-123"):
        return {"base": {"type": "http", "base_url": self.url + "/", "api_key": key, "api_key_header": "X-API-Key"},
                "routes": {"get_status": {"method": "GET", "path": "orders"},
                           "lookup_order": {"method": "GET", "path": "/orders/{order_id}"},
                           "issue_refund": {"method": "POST", "path": "/orders/{order_id}/refunds"},
                           "delete_customer_data": {"method": "DELETE", "path": "/customers"}}}

    def test_try_use_and_call_through_the_routes(self):
        ad = connect.build(self.rt, self.req())
        self.assertNotIn("delete_customer_data", ad["routes"])  # never-allowed actions are not connected
        self.assertEqual(ad["routes"]["get_status"], {"method": "GET", "path": "/orders"})
        tried = connect.try_read(self.rt, ad)
        self.assertEqual(tried["tried"], "get_status")
        self.assertIn("orders", tried["answer"])
        self.assertTrue(all(m == "GET" for m, *_ in StoreApi.seen))  # trying only reads
        self.assertEqual(connect.problems(self.rt, ad), [])
        spec = os.path.join(self.bundle, "device.json")
        with open(spec, "rb") as f:
            before = f.read()
        self.assertIn("web service", connect.use(self.rt, ad)["connected"])
        with open(spec, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(os.stat(connect.path(self.dev)).st_mode & 0o777, 0o600)
        text, outcome = self.rt.execute("issue_refund", {"order_id": "A1001", "amount": 20}, source="playground")
        self.assertEqual(outcome, "ok", text)
        self.assertIn(("POST", "/v1/orders/A1001/refunds", {"amount": 20}), StoreApi.seen)
        st = connect.state(self.rt)  # the key never goes back to the page; leaving it empty keeps it
        self.assertEqual(st["adapter"]["api_key"], "")
        self.assertTrue(st["adapter"]["has_key"])
        self.assertEqual(connect.build(self.rt, self.req(key=""))["api_key"], "k-123")

    def test_wrong_key_and_bad_addresses_are_explained(self):
        with self.assertRaisesRegex(DeviceCallError, "401"):
            connect.try_read(self.rt, connect.build(self.rt, self.req(key="wrong")))
        with self.assertRaisesRegex(ValueError, "https://"):
            connect.build(self.rt, {"base": {"type": "http", "base_url": "shop.example.com"}})
        bad = self.req()
        bad["routes"]["lookup_order"]["path"] = "/orders/{id}"
        with self.assertRaisesRegex(ValueError, "no input called id"):
            connect.build(self.rt, bad)
        self.assertTrue(connect.problems(self.rt, {"type": "http", "routes": {}}))
