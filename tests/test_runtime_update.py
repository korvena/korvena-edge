"""Korvena Edge code updates (runtime_update.py): signed packages, crash rollback, staging.
python3 -m unittest discover -s tests   (from the edge/ folder)
"""
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from korvena_edge import __version__, runtime_update as ru  # noqa: E402
from test_licence import E, N, b64url, make_licence, sign  # noqa: E402

PKG = os.path.join(ROOT, "korvena_edge")
PRINTER_DIR = os.path.join(ROOT, "examples", "printer")


def package(version, trust_json, extra=None, drop=None):
    """A zip like the server builds: korvena_edge/ (version bumped), runtime.json, signed sums."""
    files = {}
    for d, _, names in os.walk(PKG):
        if "__pycache__" in d:
            continue
        for fn in names:
            if fn.endswith(".pyc") or fn == "trust.json":
                continue
            full = os.path.join(d, fn)
            with open(full, "rb") as f:
                files[os.path.relpath(full, ROOT).replace(os.sep, "/")] = f.read()
    files["korvena_edge/__init__.py"] = files["korvena_edge/__init__.py"].replace(
        f'__version__ = "{__version__}"'.encode(), f'__version__ = "{version}"'.encode())
    files["korvena_edge/trust.json"] = trust_json
    files["runtime.json"] = json.dumps({"version": version}).encode()
    sums = "".join(f"{hashlib.sha256(b).hexdigest()}  {p}\n" for p, b in sorted(files.items())).encode()
    for p in drop or []:
        files.pop(p, None)
    files.update(extra or {})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for p, b in files.items():
            z.writestr(p, b)
        z.writestr("SHA256SUMS", sums)
        z.writestr("SHA256SUMS.sig", sign(sums))
    return buf.getvalue()


class RuntimeUpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        self.trust_json = json.dumps({"kty": "RSA", "n": b64url(N), "e": b64url(E)}).encode()
        self.trust = os.path.join(self.tmp, "trust.json")
        with open(self.trust, "wb") as f:
            f.write(self.trust_json)
        # A licensed device folder, as on a real board.
        self.device_dir = os.path.join(self.tmp, "device")
        shutil.copytree(PRINTER_DIR, self.device_dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.device = os.path.join(self.device_dir, "device.json")
        with open(self.device, "rb") as f:
            dev = f.read()
        with open(os.path.join(self.device_dir, "tests.json"), "rb") as f:
            tests = f.read()
        with open(os.path.join(self.device_dir, "licence.json"), "w") as f:
            json.dump(make_licence(dev, tests), f)
        self.env = dict(os.environ)
        os.environ["KORVENA_EDGE_BASE_TRUST"] = self.trust
        os.environ.pop("KORVENA_EDGE_RUNTIME", None)
        os.environ.pop("KORVENA_RUNTIME_UPDATES", None)
        os.environ.pop("INVOCATION_ID", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def updater(self, url="http://127.0.0.1:1"):
        return ru.Updater(rt=type("RT", (), {"pending": {}, "supervisor": None})(), state=self.state,
                          url=url, token="tok", device_path=self.device, trust=self.trust)

    def test_versions(self):
        self.assertTrue(ru.newer("0.1.1", "0.1.0"))
        self.assertTrue(ru.newer("0.10.0", "0.9.9"))
        self.assertFalse(ru.newer("0.1.0", "0.1"))
        self.assertFalse(ru.newer("0.1.0", "0.2.0"))

    def test_install_verify_and_boot(self):
        u = self.updater()
        u.install(package("9.0.0", self.trust_json), "9.0.0", security=True)
        cur = os.path.join(self.state, "runtime", "current")
        self.assertEqual(ru.package_version(cur), "9.0.0")
        self.assertIn("next restart", u.note)  # not under systemd: no automatic restart
        self.assertEqual(u.status()["staged"], "9.0.0")
        calls = []
        self.assertEqual(ru.boot(self.state, execv=lambda *a: calls.append(a)), "started")
        exe, argv, env = calls[0]
        self.assertEqual(argv[2:4], [ru.BOOT, cur])
        self.assertEqual(env["KORVENA_EDGE_RUNTIME"], cur)
        self.assertEqual(env["KORVENA_EDGE_BASE_TRUST"], self.trust)

    def test_new_code_really_runs(self):
        self.updater().install(package("9.0.0", self.trust_json), "9.0.0")
        cur = os.path.join(self.state, "runtime", "current")
        import subprocess
        out = subprocess.run([sys.executable, "-c", ru.BOOT, cur, "runtime-selfcheck", "--device", self.device],
                             env={**os.environ, "KORVENA_EDGE_RUNTIME": cur}, capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Korvena Edge 9.0.0", out.stdout)  # the package's code, not the installed one

    def test_refuses_unsigned_changed_or_extra_files(self):
        u = self.updater()
        with self.assertRaisesRegex(ValueError, "CHANGED"):
            u.install(package("9.0.0", self.trust_json, extra={"korvena_edge/agent.py": b"evil = 1\n"}), "9.0.0")
        with self.assertRaisesRegex(ValueError, "not part of the signed package"):
            u.install(package("9.0.0", self.trust_json, extra={"sitecustomize.py": b"print('pwned')\n"}), "9.0.0")
        with self.assertRaisesRegex(ValueError, "bad path"):
            u.install(package("9.0.0", self.trust_json, extra={"../escape.py": b"x"}), "9.0.0")
        data = package("9.0.0", self.trust_json)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            files = {i.filename: z.read(i) for i in z.infolist()}
        files["SHA256SUMS.sig"] = b"\x00" * len(files["SHA256SUMS.sig"])
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for p, b in files.items():
                z.writestr(p, b)
        with self.assertRaisesRegex(ValueError, "not signed"):
            u.install(buf.getvalue(), "9.0.0")
        self.assertFalse(os.path.isdir(os.path.join(self.state, "runtime", "current")))

    def test_files_changed_after_install_are_refused_at_boot(self):
        self.updater().install(package("9.0.0", self.trust_json), "9.0.0")
        with open(os.path.join(self.state, "runtime", "current", "korvena_edge", "rules.py"), "a") as f:
            f.write("\n# changed\n")
        self.assertEqual(ru.boot(self.state, execv=lambda *a: self.fail("ran changed code")), "refused now")
        self.assertIn("9.0.0", ru.refused(self.state))
        ev = ru.take_events(self.state)
        self.assertEqual((ev[0]["kind"], ev[0]["args"]["runtime"]), ("rolled_back", "9.0.0"))

    def test_crash_loop_rolls_back_and_healthy_stays(self):
        self.updater().install(package("9.0.0", self.trust_json), "9.0.0")
        for _ in range(ru.MAX_STARTS):
            self.assertEqual(ru.boot(self.state, execv=lambda *a: None), "started")
        self.assertEqual(ru.boot(self.state, execv=lambda *a: self.fail("kept starting a crashing version")), "refused now")
        self.assertEqual(ru.boot(self.state), "refused before")
        # Another version that checks in healthy keeps starting.
        self.updater().install(package("9.1.0", self.trust_json), "9.1.0")
        ru.boot(self.state, execv=lambda *a: None)
        os.environ["KORVENA_EDGE_RUNTIME"] = "x"
        ru.__version__, real = "9.1.0", ru.__version__
        try:
            ru.mark_healthy(self.state)
        finally:
            ru.__version__ = real
            del os.environ["KORVENA_EDGE_RUNTIME"]
        for _ in range(ru.MAX_STARTS + 2):
            self.assertEqual(ru.boot(self.state, execv=lambda *a: None), "started")

    def test_off_and_older(self):
        self.updater().install(package("9.0.0", self.trust_json), "9.0.0")
        os.environ["KORVENA_RUNTIME_UPDATES"] = "off"
        self.assertEqual(ru.boot(self.state), "updates off")
        self.assertIn("updates are off", self.updater().offer({"version": "9.0.0", "security": True}))
        del os.environ["KORVENA_RUNTIME_UPDATES"]
        self.updater().install(package("0.0.1", self.trust_json), "0.0.1")
        self.assertEqual(ru.boot(self.state), "installed code is as new")

    def test_offer_downloads_checks_and_stages(self):
        data = package("9.0.0", self.trust_json)
        seen = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            u = self.updater(f"http://127.0.0.1:{srv.server_address[1]}/edge")
            u.offer({"version": "9.0.0", "security": True, "sha256": "0" * 64})
            u.busy.acquire(timeout=60)
            u.busy.release()
            self.assertIn("sha256", u.note)
            u.offer({"version": "9.0.0", "security": True, "sha256": hashlib.sha256(data).hexdigest()})
            u.busy.acquire(timeout=60)
            u.busy.release()
            self.assertEqual(seen[-1], ("/edge/runtime/9.0.0", "Bearer tok"))
            self.assertEqual(u.status()["staged"], "9.0.0")
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
