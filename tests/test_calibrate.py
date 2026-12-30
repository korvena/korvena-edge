"""Fitting the simulator to a trace of a "real" machine (itself a simulator with other numbers).
python3 -m unittest discover -s tests
"""
import copy
import json
import os
import random
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge.calibrate import Trace, calibrate, load_trace, tunables  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from korvena_edge.sim import SimAdapter  # noqa: E402

SPEC = {
    "name": "tank and heater", "model": "x", "status_function": "get_status",
    "functions": [
        {"name": "get_status", "safety": "read", "description": "status"},
        {"name": "pump_start", "safety": "act", "description": "start the fill pump"},
        {"name": "pump_stop", "safety": "act", "description": "stop the fill pump"},
        {"name": "set_heater", "safety": "act", "description": "heater setpoint",
         "parameters": {"type": "object", "required": ["target"], "properties": {"target": {"type": "number", "minimum": 0, "maximum": 90}}}},
    ],
    "sim": {
        "state": {"tank_l": 100, "pump_on": False, "inflow_l_s": 2.0, "drain_l_s": 0.5, "temp_c": 20, "setpoint_c": 20},
        "hidden": ["setpoint_c"],
        "dynamics": [{"var": "tank_l", "change": "inflow_l_s * pump_on - drain_l_s", "min": 0, "max": 500},
                     {"var": "temp_c", "approach": "setpoint_c", "tau_s": 30}],
        "functions": {"pump_start": {"set": {"pump_on": "True"}}, "pump_stop": {"set": {"pump_on": "False"}},
                      "set_heater": {"set": {"setpoint_c": "args.target"}}},
    },
}
PLAN = [(10, "pump_start", {}), (40, "set_heater", {"target": 60}), (250, "pump_stop", {}),
        (500, "set_heater", {"target": 35}), (620, "pump_start", {}), (800, "pump_stop", {}), (900, "set_heater", {"target": 70})]


def real_trace(drain=0.9, tau=75, seconds=1200, noise=0.05):
    """What the machine 'really' did: the same sim with other numbers, read every 5 s with some noise."""
    spec = copy.deepcopy(SPEC)
    spec["sim"]["state"]["drain_l_s"] = drain
    spec["sim"]["dynamics"][1]["tau_s"] = tau
    ad = SimAdapter(Device(spec, HERE))
    rnd, rows, t0, plan = random.Random(7), [], 1_700_000_000.0, list(PLAN)
    for step in range(0, seconds + 1):
        while plan and plan[0][0] <= step:
            _, name, args = plan.pop(0)
            ad.call(name, args)
            rows.append({"t": t0 + step, "call": name, "args": args})
        if step % 5 == 0:
            st = ad.call("get_status", {})
            rows.append({"t": t0 + step, "status": {k: (round(v + rnd.gauss(0, noise), 3) if isinstance(v, float) else v)
                                                    for k, v in st.items()}})
        ad.advance(1)
    return rows


class CalibrateTest(unittest.TestCase):
    def test_tunables(self):
        self.assertEqual(sorted(tunables(SPEC["sim"])), ["dynamics.1.tau_s", "state.drain_l_s", "state.inflow_l_s"])
        self.assertEqual(tunables({**SPEC["sim"], "calibrate": ["state.drain_l_s", "state.nope"]}), ["state.drain_l_s"])

    def test_recovers_the_real_numbers(self):
        t = time.time()
        res = calibrate(Device(SPEC, HERE), real_trace())
        r = res["report"]
        drain = res["sim"]["state"]["drain_l_s"]
        tau = res["sim"]["dynamics"][1]["tau_s"]
        self.assertAlmostEqual(drain, 0.9, delta=0.09)
        self.assertAlmostEqual(tau, 75, delta=12)
        self.assertAlmostEqual(res["sim"]["state"]["inflow_l_s"], 2.0, delta=0.2)
        self.assertGreater(r["improvement_pct"], 80)
        self.assertLess(r["fields"]["tank_l"]["rmse_after"], r["fields"]["tank_l"]["rmse_before"] / 3)
        self.assertNotIn("note", r)
        self.assertLess(time.time() - t, 60)
        self.assertEqual(SPEC["sim"]["state"]["drain_l_s"], 0.5)        # the input spec is not changed
        Device({**SPEC, "sim": res["sim"]}, HERE)

    def test_missing_effect_is_reported(self):
        rows = real_trace()
        import math
        for r in rows:                                    # something the sim does not model: a periodic draw
            if "status" in r:
                r["status"]["tank_l"] = round(r["status"]["tank_l"] + 80 * math.sin((r["t"] - rows[0]["t"]) / 60 * 2 * math.pi), 3)
        r = calibrate(Device(SPEC, HERE), rows)["report"]
        self.assertIn("tank_l", r.get("note", ""))

    def test_refuses_without_data(self):
        with self.assertRaisesRegex(ValueError, "too short|no readings"):
            calibrate(Device(SPEC, HERE), real_trace(seconds=8))
        with self.assertRaisesRegex(ValueError, "no readings"):
            calibrate(Device(SPEC, HERE), [{"t": 1, "status": {"other": 1}}] * 5)

    def test_trace_file(self):
        d = tempfile.mkdtemp()
        tr = Trace(os.path.join(d, "trace.jsonl"), max_bytes=400)
        for i in range(30):
            tr.status({"tank_l": i, "note": "x" * 100, "nested": {"no": 1}})
            tr.call("pump_start", {}, "ok")
            tr.call("pump_stop", {}, "device_error")       # failed calls did not change the machine
        rows = tr.read()
        self.assertTrue(os.path.exists(tr.path + ".1"))
        self.assertTrue(all("nested" not in (r.get("status") or {}) and "note" not in (r.get("status") or {}) for r in rows))
        self.assertFalse(any(r.get("call") == "pump_stop" for r in rows))
        with open(tr.path, "a") as f:
            f.write('{"t": 1, "sta')                       # cut short by a power cut
        self.assertEqual(len(load_trace(tr.path)), len(load_trace(open(tr.path).read())))


if __name__ == "__main__":
    unittest.main()
