"""device.json format versions: old files upgrade on load, newer ones are refused."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge import spec  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402

BASE = {"name": "fan", "model": "x", "functions": [{"name": "fan_on", "safety": "act", "description": "fan on"}]}


class SpecTest(unittest.TestCase):
    def test_unversioned_is_current(self):
        d = Device(dict(BASE), HERE)
        self.assertEqual(d.spec["spec_version"], spec.CURRENT)
        self.assertEqual(d.upgraded_from, [])

    def test_newer_refused(self):
        with self.assertRaisesRegex(DeviceError, "update the runtime"):
            Device({**BASE, "spec_version": spec.CURRENT + 1}, HERE)
        with self.assertRaisesRegex(DeviceError, "whole number"):
            Device({**BASE, "spec_version": "2"}, HERE)

    def test_migration_chain(self):
        # A pretend format 2 renames "goal" to "objective", format 3 adds a default; both run in order.
        steps = {1: lambda s: {**{k: v for k, v in s.items() if k != "goal"}, "objective": s.get("goal", "")},
                 2: lambda s: {**s, "autonomy": s.get("autonomy", {"tick_s": 5})}}
        old = {**BASE, "goal": "keep cool"}
        new, passed = spec.upgrade(old, steps, current=3)
        self.assertEqual((new["objective"], new["autonomy"], new["spec_version"], passed), ("keep cool", {"tick_s": 5}, 3, [2, 3]))
        self.assertIn("goal", old)  # input untouched
        with self.assertRaisesRegex(spec.SpecVersionError, "no upgrade from"):
            spec.upgrade(old, {1: steps[1]}, current=3)

    def test_cli_upgrade(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "device.json")
        json.dump(BASE, open(p, "w"))
        r = subprocess.run([sys.executable, "-m", "korvena_edge", "upgrade-spec", "--device", p],
                           cwd=os.path.dirname(HERE), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.load(open(p))["spec_version"], spec.CURRENT)
        self.assertTrue(os.path.exists(p + ".bak"))


if __name__ == "__main__":
    unittest.main()
