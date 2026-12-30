"""Licence checks and fleet check-in, with an RSA key made here in pure Python.
python3 -m unittest discover -s tests   (from the edge/ folder)
"""
import base64
import hashlib
import json
import os
import random
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from korvena_edge import fleet, licence  # noqa: E402
from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from test_runtime import FakeLLM  # noqa: E402

PRINTER = os.path.join(ROOT, "examples", "printer")
RNG = random.Random(7)


def _prime(bits):
    while True:
        n = RNG.getrandbits(bits) | (3 << (bits - 2)) | 1
        if any(n % p == 0 for p in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)):
            continue
        d, r = n - 1, 0
        while d % 2 == 0:
            d, r = d // 2, r + 1
        for _ in range(24):  # Miller-Rabin
            x = pow(RNG.randrange(2, n - 2), d, n)
            if x in (1, n - 1):
                continue
            for _ in range(r - 1):
                x = pow(x, 2, n)
                if x == n - 1:
                    break
            else:
                break
        else:
            return n


def _keypair():
    e = 65537
    while True:
        p, q = _prime(512), _prime(512)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e:
            return p * q, e, pow(e, -1, phi)


N, E, D = _keypair()
b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
b64url = lambda i: base64.urlsafe_b64encode(i.to_bytes((i.bit_length() + 7) // 8, "big")).decode().rstrip("=")  # noqa: E731
sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731


def sign(msg):
    k = (N.bit_length() + 7) // 8
    t = licence.DIGEST_INFO + hashlib.sha256(msg).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), D, N).to_bytes(k, "big")


def make_licence(dev, tests, release=1, days=30, model_id="m_1", model=None, **extra):
    now = time.time()
    files = {"device.json": sha(dev), "tests.json": sha(tests), **({"model.gguf": sha(model)} if model else {})}
    p = {"v": 1, "licence_id": f"lic_{release}_{days}", "account": "acc_1", "model_id": model_id, "name": "printer",
         "release": release, "files": files,
         "issued_at": iso(now), "expires_at": iso(now + days * 86400), "plan": "pro", **extra}
    raw = json.dumps(p).encode()
    return {"payload": b64(raw), "signature": b64(sign(raw))}


class Bundle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.dir = os.path.join(self.tmp, "device")
        shutil.copytree(PRINTER, self.dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.path = os.path.join(self.dir, "device.json")
        self.state = os.path.join(self.tmp, "state")
        self.trust = os.path.join(self.tmp, "trust.json")
        with open(self.trust, "w") as f:
            json.dump({"kty": "RSA", "n": b64url(N), "e": b64url(E)}, f)
        self.dev_bytes, self.tests_bytes = self.read("device.json"), self.read("tests.json")
        self.write_licence(self.dir, make_licence(self.dev_bytes, self.tests_bytes))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def read(self, name, d=None):
        with open(os.path.join(d or self.dir, name), "rb") as f:
            return f.read()

    def write_licence(self, d, lic):
        with open(os.path.join(d, "licence.json"), "w") as f:
            json.dump(lic, f)

    def select(self, **kw):
        return licence.select(self.path, self.state, kw.get("trust", self.trust))

    def v2(self):
        spec = json.loads(self.dev_bytes)
        spec["name"] = "printer v2"
        return json.dumps(spec)


class Licence(Bundle):
    def test_bundled_model_hash(self):
        os.makedirs(os.path.join(self.tmp, "model"))
        gguf = os.path.join(self.tmp, "model", "model.gguf")
        with open(gguf, "wb") as f:
            f.write(b"GGUF weights")
        self.assertTrue(licence.model_check(self.path, self.select()[1])[0])  # licence predates model hashes
        self.write_licence(self.dir, make_licence(self.dev_bytes, self.tests_bytes, model=b"GGUF weights"))
        self.assertEqual(licence.model_check(self.path, self.select()[1]), (True, "model/model.gguf matches the licence"))
        with open(gguf, "ab") as f:
            f.write(b"!")
        ok, msg = licence.model_check(self.path, self.select()[1])
        self.assertFalse(ok)
        self.assertIn("does not match", msg)

    def test_valid_licence_loads(self):
        dev, info = self.select()
        self.assertEqual((info["state"], info["release"], info["source"]), ("ok", 1, "bundle"))
        self.assertEqual(dev.base_dir, self.dir)
        self.assertEqual(licence.gate(info), (False, ""))

    def test_tampered_device_json_refused(self):
        with open(self.path, "ab") as f:
            f.write(b" ")
        _, info = self.select()
        self.assertEqual(info["state"], "invalid")
        fatal, msg = licence.gate(info)
        self.assertTrue(fatal)
        self.assertIn("changed or are not from Korvena", msg)

    def test_bad_signature_refused(self):
        lic = make_licence(self.dev_bytes, self.tests_bytes)
        lic["signature"] = b64(bytes(len(base64.b64decode(lic["signature"]))))
        self.write_licence(self.dir, lic)
        self.assertEqual(self.select()[1]["state"], "invalid")

    def test_expired_within_grace_warns(self):
        self.write_licence(self.dir, make_licence(self.dev_bytes, self.tests_bytes, days=-3))
        _, info = self.select()
        self.assertEqual(info["state"], "grace")
        fatal, msg = licence.gate(info)
        self.assertFalse(fatal)
        self.assertIn("keeps working", msg)

    def test_expired_long_ago_still_runs(self):
        """A machine that never connects must keep working: expiry only stops updates."""
        self.write_licence(self.dir, make_licence(self.dev_bytes, self.tests_bytes, days=-2000))
        _, info = self.select()
        self.assertEqual(info["state"], "expired")
        fatal, msg = licence.gate(info)
        self.assertFalse(fatal)
        self.assertIn("keeps working", msg)

    def test_production_unit(self):
        """A production unit licence names its serial; it runs after expiry like any other."""
        self.write_licence(self.dir, make_licence(self.dev_bytes, self.tests_bytes, days=-30, unit="U-ABCDEFGH23", units=40))
        _, info = self.select()
        self.assertEqual((info["unit"], info["units"]), ("U-ABCDEFGH23", 40))
        self.assertFalse(licence.gate(info)[0])
        self.assertIn("production unit U-ABCDEFGH23 (40 machines)", licence.describe(info))
        self.write_licence(self.dir, make_licence(self.dev_bytes, self.tests_bytes))
        _, info = self.select()
        self.assertIsNone(info["unit"])
        self.assertNotIn("production unit", licence.describe(info))

    def test_verify_bundle_sums(self):
        rows = sorted(f"{sha(self.read(n))}  device/{n}" for n in ("device.json", "tests.json"))
        sums = ("\n".join(rows) + "\n").encode()
        with open(os.path.join(self.tmp, "SHA256SUMS"), "wb") as f:
            f.write(sums)
        with open(os.path.join(self.tmp, "SHA256SUMS.sig"), "wb") as f:
            f.write(sign(sums))
        ok, lines = licence.verify_bundle(self.tmp, trust=self.trust)
        self.assertTrue(ok, lines)
        self.assertIn("2 of 2 match", lines[-1])
        with open(self.path, "ab") as f:
            f.write(b" ")
        ok, lines = licence.verify_bundle(self.tmp, trust=self.trust)
        self.assertFalse(ok)
        self.assertIn("CHANGED device/device.json", lines)
        with open(os.path.join(self.tmp, "SHA256SUMS"), "wb") as f:
            f.write(sums.replace(b"device/tests.json", b"device/other.json"))
        ok, lines = licence.verify_bundle(self.tmp, trust=self.trust)
        self.assertFalse(ok)
        self.assertIn("not signed", lines[0])

    def test_no_trust_means_dev_mode(self):
        os.remove(os.path.join(self.dir, "licence.json"))
        dev, info = self.select(trust=os.path.join(self.tmp, "missing.json"))
        self.assertEqual(info["state"], "dev")
        self.assertFalse(licence.gate(info)[0])
        self.assertEqual(licence.summary(info)["state"], "dev")

    def test_update_for_another_model_refused(self):
        cur = os.path.join(self.state, "current")
        os.makedirs(cur)
        new = self.v2().encode()
        for name, data in (("device.json", new), ("tests.json", self.tests_bytes)):
            with open(os.path.join(cur, name), "wb") as f:
                f.write(data)
        self.write_licence(cur, make_licence(new, self.tests_bytes, release=5, model_id="m_other"))
        dev, info = self.select()
        self.assertEqual(info["dir"], self.dir)
        self.assertNotEqual(dev.name, "printer v2")

    def test_newer_release_in_state_wins(self):
        cur = os.path.join(self.state, "current")
        os.makedirs(cur)
        new = self.v2().encode()
        for name, data in (("device.json", new), ("tests.json", self.tests_bytes)):
            with open(os.path.join(cur, name), "wb") as f:
                f.write(data)
        self.write_licence(cur, make_licence(new, self.tests_bytes, release=2))
        dev, info = self.select()
        self.assertEqual((dev.name, info["release"], info["dir"]), ("printer v2", 2, cur))
        self.assertEqual(dev.base_dir, self.dir)  # handlers.py still comes from the bundle
        ad = make_adapter(dev)
        ad.reset({})
        self.assertIn("print_state", Runtime(dev, ad, FakeLLM([])).status())
        with open(os.path.join(cur, "device.json"), "ab") as f:  # a changed update loses to the bundle
            f.write(b" ")
        dev, info = self.select()
        self.assertEqual((info["release"], info["dir"]), (1, self.dir))


class FakeServer(BaseHTTPRequestHandler):
    answers, seen = [], []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeServer.seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        code, obj = FakeServer.answers.pop(0)
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class CheckIn(Bundle):
    def test_update_renewal_events_and_errors(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeServer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with open(os.path.join(self.dir, "fleet.json"), "w") as f:
            json.dump({"url": f"http://127.0.0.1:{srv.server_address[1]}/edge", "token": "kvn_fleet_test"}, f)
        dev, info = self.select()
        ad = make_adapter(dev)
        ad.reset({"print_state": "printing"})
        rt = Runtime(dev, ad, FakeLLM([[("extrude", {"length_mm": 20})], "The hotend is cold."]))
        rt.licence = info
        fl = fleet.setup(rt, self.path, self.state, self.trust)
        self.assertIs(rt.fleet, fl)
        rt.handle("extrude 20mm")
        rt.handle("It's SMOKING, kill it!")

        # 1. renewal for the running release: stored in state/current with a copy of the bundle files
        renewed = make_licence(self.dev_bytes, self.tests_bytes, days=90)
        FakeServer.answers = [(200, {"ok": True, "licence": renewed, "update": None, "next_checkin_s": 3600})]
        self.assertEqual(fl.checkin(), 3600)
        sent = FakeServer.seen[-1]
        self.assertEqual((sent["path"], sent["auth"]), ("/edge/checkin", "Bearer kvn_fleet_test"))
        b = sent["body"]
        self.assertEqual((b["release"], b["device_id"], b["stats"]["requests"]), (1, fl.device_id, 2))
        kinds = {e["kind"]: e for e in b["events"]}
        self.assertEqual(kinds["blocked"]["text"], "extrude 20mm")
        self.assertEqual(kinds["emergency"]["text"], "It's SMOKING, kill it!")
        cur = os.path.join(self.state, "current")
        self.assertEqual(self.read("device.json", cur), self.dev_bytes)
        self.assertGreater(rt.licence["days_left"], 80)
        self.assertEqual(json.loads(self.read("licence.json", cur)), renewed)

        # 2. signed update to release 2: swapped in, base_dir stays the bundle, events not sent twice
        new, tests = self.v2(), self.tests_bytes.decode()
        up = {"release": 2, "device_json": new, "tests_json": tests, "licence": make_licence(new.encode(), tests.encode(), 2)}
        rt.pending[99] = {"id": 99}
        FakeServer.answers = [(200, {"ok": True, "licence": None, "update": up, "next_checkin_s": 7200})]
        self.assertEqual(fl.checkin(), 7200)
        self.assertEqual(FakeServer.seen[-1]["body"]["events"], [])
        self.assertEqual((rt.device.name, rt.device.base_dir, rt.licence["release"], rt.pending), ("printer v2", self.dir, 2, {}))
        self.assertTrue(os.path.isdir(os.path.join(self.state, "previous")))
        self.assertEqual(self.select()[0].name, "printer v2")  # survives a restart

        # 3. an update whose files do not match its licence is refused
        bad = dict(up, release=3, device_json=new + " ", licence=make_licence(new.encode(), tests.encode(), 3))
        FakeServer.answers = [(200, {"ok": True, "licence": None, "update": bad, "next_checkin_s": 7200})]
        fl.checkin()
        self.assertIn("update refused", fl.status()["last_error"])
        self.assertEqual(rt.licence["release"], 2)

        # 4. device limit reached, then no server at all: logged, backed off, still running
        FakeServer.answers = [(402, {"error": "device limit"})]
        self.assertEqual(fl.checkin(), 60)
        self.assertIn("402", fl.status()["last_error"])
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        fl.url = f"http://127.0.0.1:{port}/edge"
        self.assertEqual(fl.checkin(), 120)
        self.assertEqual(rt.device.name, "printer v2")

        # status shows both
        from korvena_edge.server import make_handler
        api = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(rt, "t"))
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.server_close)
        self.addCleanup(api.shutdown)
        req = urllib.request.Request(f"http://127.0.0.1:{api.server_address[1]}/api/status", headers={"Authorization": "Bearer t"})
        with urllib.request.urlopen(req, timeout=5) as r:
            st = json.load(r)
        self.assertEqual((st["licence"]["state"], st["licence"]["release"]), ("ok", 2))
        self.assertEqual(st["fleet"]["device_id"], fl.device_id)
        self.assertTrue(st["fleet"]["last_error"])


if __name__ == "__main__":
    unittest.main()
