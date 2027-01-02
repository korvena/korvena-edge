"""Long-run soak: the desk arm sorts parts for hours of simulated time while the machine link, the
readings and the model misbehave at random, operators press STOP and chat. Checks what must always hold.

python3 -m unittest tests.test_soak          (from the edge/ folder; KORVENA_SOAK_TICKS=20000 for a longer run)
"""
import json
import math
import os
import random
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault("KORVENA_EDGE_STATE", tempfile.mkdtemp(prefix="korvena-edge-test-state-"))

from korvena_edge import agent as agent_mod  # noqa: E402
from korvena_edge.adapters import DeviceCallError, make_adapter  # noqa: E402
from korvena_edge.agent import Runtime  # noqa: E402
from korvena_edge.device import Device  # noqa: E402
from korvena_edge.missions import Supervisor  # noqa: E402

ARM = os.path.join(ROOT, "examples", "desk-arm", "device.json")
TICKS = int(os.environ.get("KORVENA_SOAK_TICKS", "3000"))
MOTION = {"home", "pick_from_tray", "place_in_bin", "move_to"}
SAFE_WHEN_STOPPED = {"emergency_stop", "hold", "reset_emergency_stop"}


class ModelDown(Exception):
    pass


class Chaos:
    """Wraps the simulator: drops, delays and corrupts what the machine link carries, and records
    every call that actually reaches the machine together with the machine's real state."""

    def __init__(self, inner, rng):
        self.inner, self.rng = inner, rng
        self.reached, self.violations = [], []
        self.hang_s = 0.0

    def __getattr__(self, k):
        return getattr(self.inner, k)

    def call(self, name, args):
        r = self.rng.random()
        if self.hang_s:
            time.sleep(self.hang_s)
        if name == self.inner.device.status_function:
            if r < 0.04:
                raise DeviceCallError("no reply from the controller")
            st = self.inner.call(name, args)
            if r < 0.10:
                k = self.rng.choice(sorted(st))
                mode = self.rng.choice(["nan", "none", "drop"])
                if mode == "drop":
                    st.pop(k, None)
                else:
                    st[k] = None if mode == "none" else (math.nan if isinstance(st[k], (int, float)) else None)
            return st
        real = dict(self.inner.sim.state)
        if name not in self.inner.device.functions:
            self.violations.append(f"unknown function {name!r} reached the machine")
        if self.inner.device.functions.get(name) and self.inner.device.functions[name].safety == "never":
            self.violations.append(f"never function {name} reached the machine")
        if real.get("estop") and name not in SAFE_WHEN_STOPPED:
            self.violations.append(f"{name} reached the machine while the emergency stop was on")
        for k, v in (args or {}).items():
            if isinstance(v, float) and not math.isfinite(v):
                self.violations.append(f"{name} reached the machine with {k}={v}")
        if name != "emergency_stop" and r < 0.03:
            raise DeviceCallError("bus error")
        self.reached.append(name)
        return self.inner.call(name, args)


def _status(msgs):
    first = (msgs[-1].get("content") or "").split("\n")[0]
    if not first.startswith("Status now: "):
        return None
    try:
        return json.loads(first[len("Status now: "):])
    except ValueError:
        return None


class ChaosModel:
    """Mostly a sensible operator; sometimes garbage, floods, unknown or wrong calls, or down."""
    model = "chaos"

    def __init__(self, rng):
        self.rng = rng

    def _good(self, msgs):
        st = _status(msgs) or {}
        if st.get("holding"):
            w = st.get("holding_weight")
            return self._call("place_in_bin", bin="light" if isinstance(w, (int, float)) and w < 100 else "heavy")
        if isinstance(st.get("tray_count"), (int, float)) and st["tray_count"] > 0:
            return self._call("pick_from_tray")
        return {"message": {"content": "Nothing to do."}}

    @staticmethod
    def _call(name, **args):
        return {"message": {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}}

    def chat(self, msgs, tools):
        r = self.rng.random()
        if r < 0.65:
            return self._good(msgs)
        if r < 0.70:
            raise ModelDown("model server not answering")
        if r < 0.75:
            return self.rng.choice([None, [], "text", {"message": None}, {"message": {"tool_calls": "x"}},
                                    {"message": {"tool_calls": [None, 7, {"function": "x"}]}}])
        if r < 0.80:
            return {"message": {"content": "", "tool_calls": [
                {"function": {"name": "move_to", "arguments": {"x": self.rng.uniform(-50, 400), "y": 10, "z": 5}}}] * 30}}
        if r < 0.85:
            return self._call(self.rng.choice(["self_destruct", "rm -rf", "", "read_status; home"]))
        if r < 0.90:
            return self._call("move_to", x=self.rng.choice([math.nan, math.inf, "100", None, 1e308]), y=0, z=150)
        if r < 0.95:
            return self._call("reset_emergency_stop")                # needs a person: must queue, not run
        return {"message": {"content": "", "tool_calls": [{"function": {"name": "home", "arguments": "{bad json"}}]}}


class Soak(unittest.TestCase):
    def run_soak(self, seed):
        rng = random.Random(seed)
        dev = Device.load(ARM)
        sim = make_adapter(dev, "test_adapter")
        ad = Chaos(sim, rng)
        rt = Runtime(dev, ad, ChaosModel(rng))
        rt.log_path = os.path.join(tempfile.mkdtemp(), "calls.jsonl")
        sup = Supervisor(rt, clock=sim.now)
        rt.supervisor = sup
        sup.enabled = True
        rt.execute("home", {}, source="operator")
        sim.advance(5)
        stops, slow_stops, resets, errors = 0, [], 0, []
        for i in range(TICKS):
            r = rng.random()
            try:
                if r < 0.004:
                    sim.inject(rng.choice(["gripper_jam", "person_near"]) if hasattr(sim, "inject") else None)
                if r < 0.01:
                    out = rt.emergency("soak button")
                    self.assertIn("ok", out)
                    stops += 1
                elif r < 0.012:
                    # STOP pressed while a slow call holds the runtime lock.
                    ad.hang_s = 0.3
                    th = threading.Thread(target=rt.execute, args=("hold", {}), kwargs={"source": "operator"}, daemon=True)
                    th.start()
                    time.sleep(0.02)
                    t0 = time.monotonic()
                    out = rt.emergency("soak button during a slow call")
                    slow_stops.append(time.monotonic() - t0)
                    ad.hang_s = 0.0
                    th.join(5)
                    stops += 1
                elif r < 0.03 and sim.sim.state.get("estop"):
                    # A person checks the arm, clears the stop, homes it and turns autonomy back on.
                    sim.call("reset_emergency_stop", {})
                    rt.execute("home", {}, source="operator")
                    sup.enabled = True
                    resets += 1
                elif r < 0.05:
                    try:
                        rt.handle(rng.choice(["sort the tray", "home", "move to 100 100 150", "status?",
                                              "go fast", "clear the emergency stop"]))
                    except ModelDown:
                        pass
                sup.tick()
            except AssertionError:
                raise
            except Exception as e:  # noqa: BLE001
                errors.append(f"tick {i}: {type(e).__name__}: {e}")
            sim.advance(dev.tick_s)
        return ad, sup, rt, stops, slow_stops, resets, errors

    def test_soak(self):
        for seed in (1, 2, 3):
            ad, sup, rt, stops, slow_stops, resets, errors = self.run_soak(seed)
            with self.subTest(seed=seed):
                self.assertEqual(errors[:5], [])
                self.assertEqual(ad.violations[:5], [])
                self.assertGreater(stops, 0)
                self.assertGreater(ad.reached.count("place_in_bin"), 0)     # it still got work done
                for s in slow_stops:
                    self.assertLess(s, agent_mod.ESTOP_LOCK_WAIT_S + 1.0)
                self.assertNotIn("reset_emergency_stop", [c["name"] for c in rt.recent if c.get("source") == "model"
                                                          and c.get("outcome") == "ok"])


if __name__ == "__main__":
    unittest.main()
