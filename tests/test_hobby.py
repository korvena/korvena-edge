"""Hobby-build safety: pump time limit (for_s triggers), camera parts, test preflight."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from korvena_edge.adapters import make_adapter  # noqa: E402
from korvena_edge.agent import Ollama, Runtime  # noqa: E402
from korvena_edge.cli import model_ready  # noqa: E402
from korvena_edge.device import Device, DeviceError  # noqa: E402
from korvena_edge.missions import Supervisor  # noqa: E402
from korvena_edge.parts import PartsError, normalize  # noqa: E402


def pump_device(for_s=10, extra=None):
    spec = {
        "name": "pump", "status_function": "status",
        "functions": [{"name": "status", "safety": "read", "description": "Status."},
                      {"name": "pump_on", "safety": "act", "description": "Pump on."},
                      {"name": "pump_off", "safety": "act", "description": "Pump off."}],
        "triggers": [{"name": "pump ran too long", "when": "pump", "for_s": for_s, "call": "pump_off", **(extra or {})}],
        "autonomy": {"enabled": True, "tick_s": 1}, "test_adapter": {"type": "sim"},
        "sim": {"state": {"pump": False},
                "functions": {"pump_on": {"set": {"pump": "True"}}, "pump_off": {"set": {"pump": "False"}}}},
    }
    dev = Device(spec)
    ad = make_adapter(dev, "test_adapter")
    rt = Runtime(dev, ad, None)
    sup = Supervisor(rt)
    sup.clock, sup.enabled = ad.now, True
    return rt, ad, sup


class PumpLimit(unittest.TestCase):
    def test_stops_after_limit_not_before(self):
        rt, ad, sup = pump_device()
        rt.execute("pump_on", {}, source="test")
        self.assertEqual(sup.tick()["fired"], [])
        ad.advance(6)
        self.assertEqual(sup.tick()["fired"], [])
        self.assertTrue(ad.sim.state["pump"])
        ad.advance(5)
        self.assertEqual(sup.tick()["fired"], ["pump ran too long"])
        self.assertFalse(ad.sim.state["pump"])

    def test_new_run_gets_full_time(self):
        rt, ad, sup = pump_device()
        rt.execute("pump_on", {}, source="test")
        sup.tick()
        ad.advance(8)
        rt.execute("pump_off", {}, source="test")
        sup.tick()  # rule false: the count resets
        rt.execute("pump_on", {}, source="test")
        sup.tick()
        ad.advance(8)
        self.assertEqual(sup.tick()["fired"], [])
        ad.advance(3)
        self.assertEqual(sup.tick()["fired"], ["pump ran too long"])

    def test_fires_again_if_still_on(self):
        rt, ad, sup = pump_device()
        rt.execute("pump_on", {}, source="test")
        sup.tick()
        ad.advance(11)
        sup.tick()
        rt.execute("pump_on", {}, source="test")  # turned back on before the next tick
        ad.advance(11)
        self.assertEqual(sup.tick()["fired"], ["pump ran too long"])

    def test_bad_specs_refused(self):
        with self.assertRaises(DeviceError):
            pump_device(for_s=0)
        with self.assertRaises(DeviceError):
            pump_device(extra={"every_s": 5})


class Camera(unittest.TestCase):
    def test_camera_part_says_why(self):
        with self.assertRaises(PartsError) as e:
            normalize([{"kind": "camera", "name": "cam"}])
        self.assertIn("not a part kind yet", str(e.exception))


class PartsLimit(unittest.TestCase):
    def test_pump_part_gets_time_limit(self):
        from korvena_edge.parts import spec_from_parts
        spec = spec_from_parts([{"kind": "pump", "name": "pump", "pin": 17, "max_on_s": 20}, {"kind": "light", "pin": 18}])
        self.assertEqual(spec["triggers"], [{"name": "pump on too long", "when": "pump_on", "for_s": 20, "call": "turn_off_pump"}])
        self.assertTrue(spec["autonomy"]["enabled"])
        Device({**spec, "name": "p"})  # the runtime accepts it


class TestPreflight(unittest.TestCase):
    def test_ollama_down_is_reported(self):
        msg = model_ready(Ollama("http://127.0.0.1:9", "qwen2.5:0.5b"))
        self.assertIn("not reachable", msg)

    def test_fake_model_needs_no_check(self):
        self.assertIsNone(model_ready(object()))


if __name__ == "__main__":
    unittest.main()
