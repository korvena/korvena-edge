"""Post-quantum licences: a fixture signed by the real backend code with RSA and ML-DSA-65."""
import base64
import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge import licence  # noqa: E402

FIX = json.load(open(os.path.join(HERE, "fixtures", "hybrid-licence.json")))
NOW = datetime.fromisoformat("2027-01-01T00:00:00+00:00").timestamp()


class PqLicenceTest(unittest.TestCase):
    def run_with(self, trust, lic):
        d = tempfile.mkdtemp()
        dev = os.path.join(d, "device", "device.json")
        os.makedirs(os.path.dirname(dev))
        open(dev, "w").write(FIX["device_json"])
        open(os.path.join(d, "device", "tests.json"), "w").write(FIX["tests_json"])
        json.dump(lic, open(os.path.join(d, "device", "licence.json"), "w"))
        tp = os.path.join(d, "trust.json")
        json.dump(trust, open(tp, "w"))
        return licence.select(dev, os.path.join(d, "state"), tp, now=NOW)[1]

    def test_both_signatures(self):
        info = self.run_with(FIX["trust"], FIX["licence"])
        self.assertEqual((info["state"], info["algs"]), ("ok", ["ML-DSA-65", "RS256"]))

    def test_missing_or_tampered_pq_signature(self):
        lic = copy.deepcopy(FIX["licence"])
        lic["signatures"] = [s for s in lic["signatures"] if s["alg"] != "ML-DSA-65"]
        self.assertIn("no ML-DSA-65 signature", self.run_with(FIX["trust"], lic)["message"])
        lic = copy.deepcopy(FIX["licence"])
        pq = next(s for s in lic["signatures"] if s["alg"] == "ML-DSA-65")
        raw = bytearray(base64.b64decode(pq["sig"]))
        raw[7] ^= 4
        pq["sig"] = base64.b64encode(raw).decode()
        self.assertIn("ML-DSA-65 licence signature does not match", self.run_with(FIX["trust"], lic)["message"])

    def test_rsa_still_checked_when_pq_is_fine(self):
        lic = copy.deepcopy(FIX["licence"])
        lic["signature"] = lic["signatures"][0]["sig"] = base64.b64encode(b"\x01" * 256).decode()
        self.assertEqual(self.run_with(FIX["trust"], lic)["state"], "invalid")

    def test_older_runtime_trust_file(self):
        t = {k: v for k, v in FIX["trust"].items() if k != "keys"}  # one bare RSA JWK, as older bundles ship
        self.assertEqual(self.run_with(t, FIX["licence"])["algs"], ["RS256"])

    def test_pq_only_and_unknown_algorithms(self):
        pq_only = {"keys": [k for k in FIX["trust"]["keys"] if k["alg"] == "ML-DSA-65"]}
        self.assertEqual(self.run_with(pq_only, FIX["licence"])["state"], "ok")  # RSA can be retired by shipping this
        future = {"keys": FIX["trust"]["keys"] + [{"alg": "SLH-DSA-SHA2-128s", "pub": "AA"}]}
        self.assertIn("cannot check SLH-DSA", self.run_with(future, FIX["licence"])["message"])


if __name__ == "__main__":
    unittest.main()
