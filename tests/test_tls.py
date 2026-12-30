"""Opt-in HTTPS for the playground: install.sh makes a self-signed certificate (KORVENA_EDGE_TLS=1) and serve
speaks HTTPS on the network port, with plain HTTP on 127.0.0.1 for the board's own tools (voice, MCP, doctor)."""
import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import types
import unittest
import urllib.request
from unittest import mock

from korvena_edge import server


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class TlsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cert, self.key = os.path.join(self.dir, "cert.pem"), os.path.join(self.dir, "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                        "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                        "-keyout", self.key, "-out", self.cert], check=True, capture_output=True)

    def test_https_on_the_network_port_and_http_on_loopback(self):
        port, local = free_port(), free_port()
        env = {"KORVENA_EDGE_TLS_CERT": self.cert, "KORVENA_EDGE_TLS_KEY": self.key,
               "KORVENA_EDGE_PORT": str(port), "KORVENA_EDGE_LOCAL_PORT": str(local)}
        rt = types.SimpleNamespace()
        with mock.patch.dict(os.environ, env):
            self.assertEqual(server.local_url(), f"http://127.0.0.1:{local}")
            srv, tls = server.listen(rt, "0.0.0.0", port, "tok")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.assertTrue(tls)
            self.assertEqual(rt.playground, {"host": "0.0.0.0", "port": port, "https": True})
            ctx = ssl.create_default_context(cafile=self.cert)
            with urllib.request.urlopen(f"https://127.0.0.1:{port}/health", context=ctx, timeout=5) as r:
                self.assertEqual(json.load(r), {"ok": True})
            # Plain HTTP on the network port gets no answer it can read.
            with self.assertRaises(Exception):
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5).read()
            # The board's own tools use plain HTTP on loopback.
            with urllib.request.urlopen(f"http://127.0.0.1:{local}/health", timeout=5) as r:
                self.assertEqual(json.load(r), {"ok": True})
        finally:
            srv.shutdown()
            srv.server_close()

    def test_plain_http_without_certificate(self):
        port = free_port()
        rt = types.SimpleNamespace()
        with mock.patch.dict(os.environ, {"KORVENA_EDGE_PORT": str(port)}, clear=False):
            os.environ.pop("KORVENA_EDGE_TLS_CERT", None)
            self.assertEqual(server.local_url(), f"http://127.0.0.1:{port}")
            srv, tls = server.listen(rt, "127.0.0.1", port, "tok")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.assertFalse(tls)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as r:
                self.assertEqual(json.load(r), {"ok": True})
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
